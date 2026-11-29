"""``DELETE /v1/config/block``: one YAML node out, every other byte kept (D-11).

Every refusal is asserted by its status and text *and* by the disk being
byte-identical afterwards; every removal by the exact bytes that went and the
exact file that is left, so a splice that touched one byte too many cannot pass.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import blockrm, core_api, surgical
from companion.backups import BACKUP_DIRNAME
from tests.test_config_rm import CLEAN, WARNED, CheckCalls, _tree

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient


@pytest.fixture
def check_calls(monkeypatch: pytest.MonkeyPatch) -> CheckCalls:
    calls = CheckCalls()
    calls.answers = [CLEAN]

    async def _report() -> core_api.ConfigReport:
        answer = calls.answers[min(len(calls), len(calls.answers) - 1)]
        calls.append("check_config")
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    monkeypatch.setattr(core_api, "check_config_report", _report)
    return calls


CONFIGURATION = """\
homeassistant:
  name: Test Home
  unit_system: metric
  time_zone: Europe/Berlin
  packages: !include_dir_named packages

automation: !include automations.yaml
script: !include scripts.yaml
template: !include template.yaml
input_boolean: !include input_boolean.yaml
input_number: !include input_number.yaml
counter: !include counter.yaml
timer: !include timer.yaml

shell_command:
    # the old backup, superseded by the add-on
    # (kept for a week)
    old_backup: >-
      rsync -a /config
      /backup   # not a comment: part of the scalar

    keep:   echo "hi"   # an inline comment


  # trailing comment, stays
sensor:
  - platform: time_date
    display_options:
      - date
      - time
  - platform: template
    sensors: {}
sensor old:
  - platform: uptime
"""


def _seed(config_dir: Path, text: str = CONFIGURATION, rel: str = "configuration.yaml") -> Path:
    path = config_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)
    return path


async def _block_rm(
    client: TestClient, headers: dict[str, str], key: str, *, path: str = "configuration.yaml", apply: bool = False
) -> Any:
    params = {"path": path, "key": key}
    if apply:
        params["dry_run"] = "false"
    return await client.delete("/v1/config/block", params=params, headers=headers)


def _outside_backups(tree: dict[str, Any]) -> dict[str, Any]:
    return {rel: body for rel, body in tree.items() if BACKUP_DIRNAME not in Path(rel).parts}


# ---------------------------------------------------------------------------
# Removals: the exact bytes, the exact rest
# ---------------------------------------------------------------------------


async def test_dry_run_is_the_default_and_shows_the_bytes_with_their_comments(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    _seed(config_dir)
    before = _tree(config_dir)

    resp = await _block_rm(client, auth_headers, "shell_command.old_backup")
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert body == {
        "status": "dry_run",
        "path": "configuration.yaml",
        "key": "shell_command.old_backup",
        "domain": "shell_command",
        "loaded": True,
        "removed": (
            "    # the old backup, superseded by the add-on\n"
            "    # (kept for a week)\n"
            "    old_backup: >-\n"
            "      rsync -a /config\n"
            "      /backup   # not a comment: part of the scalar\n"
        ),
        "lines": [16, 20],
        "comments": 2,
        "orphaned": [],
        "takes_effect": "after a restart of Home Assistant or a reload of shell_command",
    }
    assert _tree(config_dir) == before
    assert check_calls == []  # the dry run never validates


@pytest.mark.parametrize(
    ("key", "removed"),
    [
        # A top-level key: through its last content line, the blank line and comment after it stay.
        (
            "sensor old",
            "sensor old:\n  - platform: uptime\n",
        ),
        # A nested key with an inline comment; the two blank lines after it belong to what follows.
        ("shell_command.keep", '    keep:   echo "hi"   # an inline comment\n'),
        # A list item, from its dash through its nested list.
        ("sensor[0]", "  - platform: time_date\n    display_options:\n      - date\n      - time\n"),
        # A list item two levels down.
        ("sensor[0].display_options[1]", "      - time\n"),
        # A key inside a list item (not its first: the first shares the dash's line).
        ("sensor[1].sensors", "    sensors: {}\n"),
        # A key under homeassistant.
        ("homeassistant.unit_system", "  unit_system: metric\n"),
        # A deeper-indented comment directly above is the tail of the block before: it stays.
        (
            "sensor",
            "sensor:\n  - platform: time_date\n    display_options:\n      - date\n      - time\n"
            "  - platform: template\n    sensors: {}\n",
        ),
    ],
)
async def test_apply_cuts_exactly_the_node_and_keeps_every_other_byte(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    check_calls: CheckCalls,
    key: str,
    removed: str,
) -> None:
    target = _seed(config_dir)
    resp = await _block_rm(client, auth_headers, key, apply=True)
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert body["status"] == "removed"
    assert body["removed"] == removed
    assert body["validated"] is True
    assert check_calls == ["check_config", "check_config"]  # before and after (C-6, D-9)
    start = CONFIGURATION.index(removed)
    assert CONFIGURATION.count(removed) == 1
    assert target.read_text(encoding="utf-8") == CONFIGURATION[:start] + CONFIGURATION[start + len(removed) :]
    first, last = body["lines"]
    assert CONFIGURATION.splitlines(keepends=True)[first - 1 : last] == removed.splitlines(keepends=True)

    # The backup (C-5) holds the file exactly as it was.
    backup = config_dir / BACKUP_DIRNAME / body["backup"]
    assert backup.read_text(encoding="utf-8") == CONFIGURATION


async def test_a_comment_block_with_a_blank_line_under_it_stays(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    text = "logger:\n  default: info\n\n# --- shell commands ---\n\nshell_command:\n  a: echo a\n  b: echo b\n"
    _seed(config_dir, text, "extra.yaml")
    resp = await _block_rm(client, auth_headers, "logger", path="extra.yaml", apply=True)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["comments"] == 0
    assert (
        config_dir / "extra.yaml"
    ).read_text() == "\n# --- shell commands ---\n\nshell_command:\n  a: echo a\n  b: echo b\n"


async def test_crlf_line_endings_survive(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    text = "shell_command:\r\n  a: echo a\r\n  b: echo b\r\nlogger:\r\n  default: info\r\n"
    target = _seed(config_dir, text, "extra.yaml")
    resp = await _block_rm(client, auth_headers, "shell_command.a", path="extra.yaml", apply=True)
    assert resp.status == 200, await resp.text()
    assert target.read_bytes() == b"shell_command:\r\n  b: echo b\r\nlogger:\r\n  default: info\r\n"


async def test_a_file_home_assistant_does_not_load_is_not_validated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    _seed(config_dir, "a: 1\nb: 2\n", "notes/scratch.yaml")
    resp = await _block_rm(client, auth_headers, "a", path="notes/scratch.yaml", apply=True)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert (body["loaded"], body["domain"], body["validated"]) == (False, None, False)
    assert body["takes_effect"] == "never by itself: Home Assistant does not load this file"
    assert check_calls == []
    assert (config_dir / "notes/scratch.yaml").read_text() == "b: 2\n"


async def test_a_package_key_is_owned_by_the_domain_inside_the_package(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, "shell_command:\n  pkg_old: echo old\n  pkg_keep: echo keep\n", "packages/tools.yaml")
    resp = await _block_rm(client, auth_headers, "shell_command.pkg_old", path="packages/tools.yaml")
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert (body["loaded"], body["domain"]) == (True, "shell_command")


async def test_an_include_pointer_goes_and_its_target_is_named_orphaned(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, CONFIGURATION + "shell_command extra: !include shell_extra.yaml\n")
    _seed(config_dir, "extra_one: echo one\n", "shell_extra.yaml")
    resp = await _block_rm(client, auth_headers, "shell_command extra", apply=True)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["orphaned"] == ["shell_extra.yaml"]
    assert body["removed"] == "shell_command extra: !include shell_extra.yaml\n"
    assert (config_dir / "shell_extra.yaml").read_text() == "extra_one: echo one\n"  # it stays on disk


# ---------------------------------------------------------------------------
# Validation: a new problem, or a check that cannot run, restores the file
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answers", "status"),
    [
        ([CLEAN, WARNED], 400),
        ([CLEAN, core_api.CoreAPIUnavailableError("HTTP 502")], 503),
    ],
)
async def test_a_removal_that_breaks_the_config_is_rolled_back_byte_identical(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    check_calls: CheckCalls,
    answers: list[Any],
    status: int,
) -> None:
    _seed(config_dir)
    before = _tree(config_dir)
    check_calls.answers = answers
    resp = await _block_rm(client, auth_headers, "homeassistant.time_zone", apply=True)
    assert resp.status == status, await resp.text()
    assert "Backup restored." in await resp.text()
    assert _outside_backups(_tree(config_dir)) == _outside_backups(before)


async def test_a_problem_already_there_does_not_block(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    _seed(config_dir)
    check_calls.answers = [WARNED, WARNED]
    resp = await _block_rm(client, auth_headers, "shell_command.keep", apply=True)
    assert resp.status == 200, await resp.text()
    assert (await resp.json())["validated"] is True


async def test_a_check_that_cannot_run_before_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    _seed(config_dir)
    before = _tree(config_dir)
    check_calls.answers = [core_api.CoreAPIUnavailableError("HTTP 502")]
    resp = await _block_rm(client, auth_headers, "shell_command.keep", apply=True)
    assert resp.status == 503
    assert "Nothing was written." in await resp.text()
    assert _tree(config_dir) == before


async def test_a_file_changed_since_the_plan_is_not_written(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _seed(config_dir)
    real_plan = blockrm.plan

    def plan_then_edit(root: Path, path: Path, key: str) -> blockrm.BlockPlan:
        found = real_plan(root, path, key)
        target.write_text(CONFIGURATION + "logger:\n", encoding="utf-8")
        return found

    monkeypatch.setattr(blockrm, "plan", plan_then_edit)
    resp = await _block_rm(client, auth_headers, "shell_command.keep", apply=True)
    assert resp.status == 409
    assert "changed since it was read" in await resp.text()
    assert target.read_text() == CONFIGURATION + "logger:\n"
    assert not (config_dir / BACKUP_DIRNAME).exists()


# ---------------------------------------------------------------------------
# Refusals: status, text, and the disk untouched
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("rel", "text", "key", "status", "says"),
    [
        # Typed owners, wherever they are wired, naming their own delete.
        ("configuration.yaml", CONFIGURATION, "automation", 409, "hactl auto delete"),
        ("configuration.yaml", CONFIGURATION, "script", 409, "hactl script delete"),
        ("configuration.yaml", CONFIGURATION, "counter", 409, "hactl helper delete"),
        ("automations.yaml", None, "[0]", 409, "hactl auto delete"),
        ("automations.yaml", None, "[0].alias", 409, "hactl auto delete"),
        ("packages/security.yaml", None, "automation", 409, "hactl auto delete"),
        ("configuration.yaml", CONFIGURATION, "homeassistant.packages", 409, "hactl auto delete"),
        # Reformatting needed: no whole-file fallback.
        ("extra.yaml", "a: {x: 1, y: 2}\nb: 1\n", "a.x", 409, surgical.REFORMAT_NEEDED),
        ("extra.yaml", "s:\n  - p: a\n    q: b\n  - p: c\nb: 1\n", "s[0].p", 409, surgical.REFORMAT_NEEDED),
        ("extra.yaml", "base: &b\n  x: 1\nuse: *b\nc: 1\n", "base", 409, "it defines &b"),
        ("extra.yaml", "l:\n  - &x a\n  - *x\n  - b\nc: 1\n", "l[1]", 409, "an entry here is an alias"),
        ("extra.yaml", "l:\n  - &x a\n  - *x\n  - b\nc: 1\n", "l[2]", 409, "an entry here is an alias"),
        # Would leave a null or an empty file.
        ("extra.yaml", "a:\n  only: 1\nb: 1\n", "a.only", 409, "remove the parent"),
        ("extra.yaml", "a: 1\n", "a", 409, "DELETE /v1/config/file"),
        # Addressing.
        ("extra.yaml", "a: 1\nb: 2\n", "c", 404, "c is not in extra.yaml"),
        ("extra.yaml", "a.b: 1\na:\n  b: 2\n  c: 3\n", "a.b", 400, "more than one node"),
        ("configuration.yaml", CONFIGURATION, "automation[0]", 404, "automations.yaml"),
        # Files.
        ("extra.txt", "a: 1\nb: 2\n", "a", 400, "not a YAML file"),
        ("hactl/policy.yaml", "a: 1\nb: 2\n", "a", 409, "E-8"),
        (f"{BACKUP_DIRNAME}/old.yaml", "a: 1\nb: 2\n", "a", 409, BACKUP_DIRNAME),
        ("broken.yaml", "a: [1\nb: 2\n", "a", 409, "does not parse"),
    ],
)
async def test_refusals_write_nothing(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    check_calls: CheckCalls,
    rel: str,
    text: str | None,
    key: str,
    status: int,
    says: str,
) -> None:
    if text is not None:
        _seed(config_dir, text, rel)
    before = _tree(config_dir)
    resp = await _block_rm(client, auth_headers, key, path=rel, apply=True)
    assert resp.status == status, await resp.text()
    assert says in await resp.text()
    assert _tree(config_dir) == before
    assert check_calls == []


@pytest.mark.parametrize(
    ("path", "status"),
    [("secrets.yaml", 403), (".storage/core.config_entries", 403), ("../outside.yaml", 400), ("nope.yaml", 404)],
)
async def test_path_refusals(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, path: str, status: int
) -> None:
    _seed(config_dir, "a: 1\nb: 2\n", "secrets.yaml")
    before = _tree(config_dir)
    resp = await _block_rm(client, auth_headers, "a", path=path, apply=True)
    assert resp.status == status, await resp.text()
    assert _tree(config_dir) == before


async def test_a_missing_key_parameter_is_a_400(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.delete("/v1/config/block", params={"path": "configuration.yaml"}, headers=auth_headers)
    assert resp.status == 400


async def test_typed_config_through_a_merge_include_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, CONFIGURATION + "automation extra: !include_dir_merge_list automations\n")
    _seed(config_dir, "- id: one\n  alias: One\n  triggers: []\n  actions: []\n", "automations/one.yaml")
    before = _tree(config_dir)
    resp = await _block_rm(client, auth_headers, "automation extra", apply=True)
    assert resp.status == 409
    assert "automations/one.yaml" in await resp.text()
    assert _tree(config_dir) == before


async def test_an_empty_typed_domain_key_may_go(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, CONFIGURATION + "input_text:\n")
    resp = await _block_rm(client, auth_headers, "input_text", apply=True)
    assert resp.status == 200, await resp.text()
    assert (config_dir / "configuration.yaml").read_text() == CONFIGURATION


# ---------------------------------------------------------------------------
# The splice itself
# ---------------------------------------------------------------------------


def test_a_hash_line_inside_a_block_scalar_is_never_taken_for_a_comment(tmp_path: Path) -> None:
    text = "a: |\n  line\n  # not a comment\nb: 1\nc: 2\n"
    target = tmp_path / "configuration.yaml"
    target.write_text(text)
    found = blockrm.plan(tmp_path.resolve(), target.resolve(), "b")
    assert (found.cut.text, found.cut.comments) == ("b: 1\n", 0)


def test_every_address_ref_scan_prints_resolves_back(tmp_path: Path) -> None:
    from companion.refscan import render_path

    text = "a:\n  b:\n    - x: 1\n      y: 2\n    - z\n  1: one\nc d: 3\n"
    target = tmp_path / "configuration.yaml"
    target.write_text(text)
    yaml = blockrm._yaml()
    composed = yaml.compose(open(target))  # noqa: SIM115 - read once
    for path in (["a", "b", 0, "y"], ["a", "b", 1], ["a", 1], ["c d"]):
        found, _include = blockrm.resolve(composed, render_path(path))
        assert [f.path for f in found] == [path]


def test_trailing_comments_after_the_last_child_stay(tmp_path: Path) -> None:
    text = "a:\n  x: 1\n  y: 2\n  # about b\nb: 1\n"
    target = tmp_path / "configuration.yaml"
    target.write_text(text)
    found = blockrm.plan(tmp_path.resolve(), target.resolve(), "a.y")
    assert found.cut.result == "a:\n  x: 1\n  # about b\nb: 1\n"
    assert os.path.exists(target)
