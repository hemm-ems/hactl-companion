"""``DELETE /v1/config/file`` and ``GET /v1/config/tree``: a removal moves, never unlinks (C-18).

Each refusal is asserted twice: by its status and message, and by the disk
being byte-identical afterwards, so a refusal that happened after something
moved cannot pass.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import core_api, trash
from companion.backups import BACKUP_DIRNAME

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

TRASH = Path(BACKUP_DIRNAME) / trash.TRASH_DIRNAME


def _tree(root: Path) -> dict[str, Any]:
    """Every entry under ``root`` (links as their target text, files as bytes), dot-names included."""
    found: dict[str, Any] = {}
    for walk_root, dirs, files in os.walk(root):
        for name in [*files, *dirs]:
            path = Path(walk_root) / name
            rel = str(path.relative_to(root))
            if path.is_symlink():
                found[rel] = ("link", os.readlink(path))
            elif path.is_file():
                found[rel] = path.read_bytes()
    return found


def _seed(root: Path, files: dict[str, str]) -> None:
    for rel, body in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")


async def _rm(client: TestClient, headers: dict[str, str], path: str, *, apply: bool = False) -> Any:
    params = {"path": path}
    if apply:
        params["dry_run"] = "false"
    return await client.delete("/v1/config/file", params=params, headers=headers)


def _batches(root: Path) -> list[Path]:
    return sorted(p for p in (root / TRASH).iterdir() if p.is_dir()) if (root / TRASH).is_dir() else []


Report = core_api.ConfigReport
CLEAN = Report(True, (), ())
WARNED = Report(True, (), ("Invalid config for 'input_number' at packages/energy.yaml, line 2: required key 'max'",))


class CheckCalls(list[str]):
    """Each check_config call, recorded; ``answers`` are what the calls return (or raise), in order.

    The last answer repeats, so a single answer stands for every call.
    """

    answers: list[Any] = [CLEAN]  # noqa: RUF012 - replaced per test, never mutated


@pytest.fixture
def check_calls(monkeypatch: pytest.MonkeyPatch) -> CheckCalls:
    calls = CheckCalls()

    async def _report() -> core_api.ConfigReport:
        answer = calls.answers[min(len(calls), len(calls.answers) - 1)]
        calls.append("check_config")
        if isinstance(answer, Exception):
            raise answer
        return answer  # type: ignore[no-any-return]

    monkeypatch.setattr(core_api, "check_config_report", _report)
    return calls


# ---------------------------------------------------------------------------
# The move: dry run, apply, the trash and its manifest
# ---------------------------------------------------------------------------


async def test_dry_run_is_the_default_and_moves_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"notebooks/a.ipynb": "{}", "notebooks/sub/b.txt": "b"})
    before = _tree(config_dir)

    resp = await _rm(client, auth_headers, "notebooks")
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert body == {
        "status": "dry_run",
        "path": "notebooks",
        "kind": "dir",
        "files": 2,
        "bytes": 3,
        "moved": ["notebooks/a.ipynb", "notebooks/sub/b.txt"],
        "loaded": False,
        "summary": {
            "top_level": {
                "path": "notebooks",
                "files": 1,
                "bytes": 2,
                "newest": body["summary"]["top_level"]["newest"],
            },
            "subdirs": [
                {"path": "notebooks/sub", "files": 1, "bytes": 1, "newest": body["summary"]["subdirs"][0]["newest"]}
            ],
        },
    }
    assert _tree(config_dir) == before


async def test_an_unloaded_tree_lands_in_the_trash_with_a_manifest(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    files = {
        "appdaemon/apps/hello.py": "print('hi')\n",
        "appdaemon/.venv/lib.txt": "x" * 10,
        "appdaemon/a.yaml": "a: 1",
    }
    _seed(config_dir, files)

    resp = await _rm(client, auth_headers, "appdaemon", apply=True)
    assert resp.status == 200, await resp.text()
    body = await resp.json()

    assert body["status"] == "moved"
    assert body["validated"] is False and body["loaded"] is False
    assert check_calls == [], "a path Home Assistant does not load must not be validated"
    assert body["moved"] == sorted(files)
    assert body["trash"] == f"{TRASH}/{body['trash_id']}"
    assert not (config_dir / "appdaemon").exists()

    batch = config_dir / body["trash"]
    for rel, content in files.items():
        assert (batch / rel).read_text(encoding="utf-8") == content, rel

    manifest = json.loads((config_dir / (body["trash"] + trash.MANIFEST_SUFFIX)).read_text(encoding="utf-8"))
    assert manifest["path"] == "appdaemon" and manifest["trash_id"] == body["trash_id"]
    rows = {row["path"]: row for row in manifest["entries"]}
    assert set(rows) == set(files)
    for rel, content in files.items():
        assert rows[rel]["size"] == len(content.encode())
        assert rows[rel]["sha256"] == hashlib.sha256(content.encode()).hexdigest()


async def test_a_single_file_keeps_its_relative_path_in_the_trash(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"esphome/archive/old_node.yaml": "esphome:\n  name: old\n"})
    resp = await _rm(client, auth_headers, "esphome/archive/old_node.yaml", apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    assert body["kind"] == "file" and body["moved"] == ["esphome/archive/old_node.yaml"]
    assert (config_dir / body["trash"] / "esphome/archive/old_node.yaml").is_file()
    assert (config_dir / "esphome/archive").is_dir(), "only the named path moves, never its parent"


async def test_the_dry_run_lists_exactly_what_the_apply_moves(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {f"old/{n:02}.txt": "x" for n in range(25)})
    dry = await (await _rm(client, auth_headers, "old")).json()
    applied = await (await _rm(client, auth_headers, "old", apply=True)).json()
    assert dry["moved"] == applied["moved"] and len(dry["moved"]) == 25
    assert {k: v for k, v in dry.items() if k != "status"} == {
        k: v for k, v in applied.items() if k in dry and k != "status"
    }


# ---------------------------------------------------------------------------
# The listing and the summary (hactl #246, D-15): every path, and one row per
# first-level subfolder with its files, bytes and newest mtime
# ---------------------------------------------------------------------------

# 2024-03-01T10:00:00Z and 2026-11-29T14:02:05Z: an untouched sample and today's own work.
OLD_MTIME = 1709287200
NEW_MTIME = 1795960925


def _nested_tree(root: Path) -> dict[str, str]:
    """30 files over nested subfolders, an empty subfolder and a symlinked one, with fixed mtimes.

    ``nb/example`` is a 20-file clone two levels deep, all old; ``nb/mine``
    holds 7 files, one of them new; 3 files sit directly in ``nb``.
    """
    files = {f"nb/example/pkg/m{n:02}.py": "x" * (n + 1) for n in range(12)}
    files |= {f"nb/example/docs/d{n}.md": "doc" for n in range(8)}
    files |= {f"nb/mine/work{n}.ipynb": "{}" for n in range(6)}
    files |= {"nb/mine/deep/er/notes.txt": "notes!", "nb/a.txt": "a", "nb/.hidden": "hh", "nb/b.txt": "bb"}
    _seed(root, files)
    (root / "nb/empty").mkdir()
    (root / "nb/linked").symlink_to("example", target_is_directory=True)
    for rel in files:
        os.utime(root / rel, (OLD_MTIME, OLD_MTIME))
    os.utime(root / "nb/mine/deep/er/notes.txt", (NEW_MTIME, NEW_MTIME))
    os.utime(root / "nb/b.txt", (NEW_MTIME, NEW_MTIME))
    os.utime(root / "nb/linked", (OLD_MTIME, OLD_MTIME), follow_symlinks=False)
    return files


OLD_ISO = "2024-03-01T10:00:00+00:00"
NEW_ISO = "2026-11-29T14:02:05+00:00"


def _nested_summary(files: dict[str, str]) -> dict[str, Any]:
    def size(prefix: str) -> int:
        return sum(len(body) for rel, body in files.items() if rel.startswith(prefix))

    return {
        "top_level": {"path": "nb", "files": 4, "bytes": 1 + 2 + 2 + len("example"), "newest": NEW_ISO},
        "subdirs": [
            {"path": "nb/empty", "files": 0, "bytes": 0, "newest": None},
            {"path": "nb/example", "files": 20, "bytes": size("nb/example/"), "newest": OLD_ISO},
            {"path": "nb/mine", "files": 7, "bytes": size("nb/mine/"), "newest": NEW_ISO},
        ],
    }


async def test_the_dry_run_lists_every_path_of_a_nested_tree(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Never a sample: 31 entries (30 files and a symlink) come back, sorted (#246)."""
    files = _nested_tree(config_dir)
    body = await (await _rm(client, auth_headers, "nb")).json()
    assert body["files"] == 31
    assert body["moved"] == sorted([*files, "nb/linked"])


async def test_the_summary_counts_each_first_level_subfolder(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """One row per first-level subfolder, everything below it counted; the target's own entries apart (D-15).

    A symlink to a directory is an entry of its parent, never a subfolder (it
    is moved as the link); an empty subfolder is a row with nothing counted and
    no newest mtime. The rows add up to the answer's totals.
    """
    files = _nested_tree(config_dir)
    body = await (await _rm(client, auth_headers, "nb")).json()
    summary = body["summary"]
    assert summary == _nested_summary(files)
    rows = [summary["top_level"], *summary["subdirs"]]
    assert sum(row["files"] for row in rows) == body["files"]
    assert sum(row["bytes"] for row in rows) == body["bytes"]


async def test_the_summary_is_the_same_in_the_dry_run_and_the_apply(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    files = _nested_tree(config_dir)
    dry = await (await _rm(client, auth_headers, "nb")).json()
    applied = await (await _rm(client, auth_headers, "nb", apply=True)).json()
    assert applied["status"] == "moved"
    assert dry["summary"] == applied["summary"] == _nested_summary(files)
    assert dry["moved"] == applied["moved"]


async def test_the_summary_of_a_file_is_the_file_alone(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"old.yaml": "a: 1\n"})
    os.utime(config_dir / "old.yaml", (OLD_MTIME, OLD_MTIME))
    body = await (await _rm(client, auth_headers, "old.yaml")).json()
    assert body["summary"] == {
        "top_level": {"path": "old.yaml", "files": 1, "bytes": 5, "newest": OLD_ISO},
        "subdirs": [],
    }


async def test_two_moves_in_one_second_get_their_own_batches(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"a.txt": "a", "b.txt": "b"})
    first = await (await _rm(client, auth_headers, "a.txt", apply=True)).json()
    second = await (await _rm(client, auth_headers, "b.txt", apply=True)).json()
    assert first["trash_id"] != second["trash_id"]
    assert (config_dir / first["trash"] / "a.txt").is_file() and (config_dir / second["trash"] / "b.txt").is_file()


async def test_missing_path_is_404(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await _rm(client, auth_headers, "does/not/exist.yaml", apply=True)
    assert resp.status == 404


# ---------------------------------------------------------------------------
# Containment: traversal, and symlinks (the parent is confined, the leaf is not followed)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["", ".", "./", "..", "../x", "a/../../x", "/etc/passwd", "a/.."])
async def test_traversal_and_the_config_root_are_400(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, path: str
) -> None:
    (config_dir / "a").mkdir()
    before = _tree(config_dir)
    for apply in (False, True):
        resp = await _rm(client, auth_headers, path, apply=apply)
        assert resp.status == 400, f"{path!r}: {resp.status} {await resp.text()}"
    assert _tree(config_dir) == before


async def test_a_symlink_to_configuration_yaml_moves_the_link_not_the_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    configuration = (config_dir / "configuration.yaml").read_bytes()
    (config_dir / "link.yaml").symlink_to("configuration.yaml")

    resp = await _rm(client, auth_headers, "link.yaml", apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    assert body["kind"] == "symlink" and body["moved"] == ["link.yaml"]

    assert (config_dir / "configuration.yaml").read_bytes() == configuration
    moved = config_dir / body["trash"] / "link.yaml"
    assert moved.is_symlink() and os.readlink(moved) == "configuration.yaml"
    manifest = json.loads((config_dir / (body["trash"] + trash.MANIFEST_SUFFIX)).read_text(encoding="utf-8"))
    assert manifest["entries"] == [
        {"path": "link.yaml", "size": len("configuration.yaml"), "symlink": "configuration.yaml"}
    ]


async def test_a_symlinked_directory_inside_a_tree_is_moved_as_the_link(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"keep/important.txt": "keep", "old/x.txt": "x"})
    (config_dir / "old" / "to_keep").symlink_to("../keep")

    body = await (await _rm(client, auth_headers, "old", apply=True)).json()
    assert body["moved"] == ["old/to_keep", "old/x.txt"]
    assert (config_dir / "keep/important.txt").read_text() == "keep", "the link's target must stay where it is"
    assert (config_dir / body["trash"] / "old/to_keep").is_symlink()


async def test_a_parent_symlinked_out_of_the_config_dir_is_400(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "victim.txt").write_text("v")
    (config_dir / "out").symlink_to(outside)
    resp = await _rm(client, auth_headers, "out/victim.txt", apply=True)
    assert resp.status == 400, await resp.text()
    assert (outside / "victim.txt").read_text() == "v"


async def test_a_parent_symlinked_into_storage_is_403(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {".storage/core.config_entries": "{}"})
    (config_dir / "st").symlink_to(".storage")
    resp = await _rm(client, auth_headers, "st/core.config_entries", apply=True)
    assert resp.status == 403, await resp.text()
    assert (config_dir / ".storage/core.config_entries").is_file()


async def test_a_special_file_is_refused(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    (config_dir / "old").mkdir()
    os.mkfifo(config_dir / "old" / "pipe")
    resp = await _rm(client, auth_headers, "old", apply=True)
    assert resp.status == 409 and "not a regular file" in await resp.text()
    assert (config_dir / "old" / "pipe").exists()


# ---------------------------------------------------------------------------
# The refuse list
# ---------------------------------------------------------------------------

REFUSED: dict[str, int] = {
    # the path guard (C-3)
    "secrets.yaml": 403,
    "packages/secrets.yaml": 403,
    ".storage": 403,
    ".storage/core.config_entries": 403,
    # Home Assistant's own files, at the root
    "configuration.yaml": 409,
    "automations.yaml": 409,
    "scripts.yaml": 409,
    "scenes.yaml": 409,
    "home-assistant_v2.db": 409,
    "home-assistant_v2.db-wal": 409,
    "home-assistant.log": 409,
    "home-assistant.log.1": 409,
    ".HA_VERSION": 409,
    "deps": 409,
    "deps/pkg/x.py": 409,
    # refused until a reference check exists (decided 2026-11-29)
    "custom_components": 409,
    "custom_components/thing/__init__.py": 409,
    "www": 409,
    "www/card.js": 409,
    "blueprints": 409,
    "blueprints/automation/x.yaml": 409,
    # hactl's own state (E-8), and the backups and trash
    "hactl": 409,
    "hactl/policy.yaml": 409,
    ".hactl_backups": 409,
    ".hactl_backups/automations.yaml.bak.20260101T000000": 409,
    ".hactl_backups/trash": 409,
    "packages/.hactl_backups": 409,
}


@pytest.mark.parametrize(("path", "status"), REFUSED.items(), ids=list(REFUSED))
async def test_the_refuse_list(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, path: str, status: int
) -> None:
    target = config_dir / path
    if not target.exists():
        if "." in target.name and target.name not in {".storage", ".hactl_backups"}:
            _seed(config_dir, {path: "x"})
        else:
            _seed(config_dir, {f"{path}/inner.txt": "x"})
    before = _tree(config_dir)
    for apply in (False, True):
        resp = await _rm(client, auth_headers, path, apply=apply)
        assert resp.status == status, f"{path} (apply={apply}): {resp.status} {await resp.text()}"
    assert _tree(config_dir) == before


@pytest.mark.parametrize("name", ["automations.yaml", "configuration.yaml", "home-assistant.log", "deps", "www"])
async def test_home_assistants_names_are_refused_only_at_the_root(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, name: str
) -> None:
    _seed(config_dir, {f"old_backup/{name}": "x"})
    resp = await _rm(client, auth_headers, "old_backup", apply=True)
    assert resp.status == 200, await resp.text()


@pytest.mark.parametrize(
    ("inner", "named"),
    [
        ("secrets.yaml", "secrets.yaml"),
        (".storage/x", ".storage"),
        (".hactl_backups/a.yaml.bak.1", ".hactl_backups"),
    ],
)
async def test_a_directory_holding_a_refused_path_is_refused_whole(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, inner: str, named: str
) -> None:
    _seed(config_dir, {"notebooks/keep.txt": "k", f"notebooks/{inner}": "s"})
    before = _tree(config_dir)
    for apply in (False, True):
        resp = await _rm(client, auth_headers, "notebooks", apply=apply)
        text = await resp.text()
        assert resp.status == 409, text
        assert f"notebooks/{named}" in text and "holds a refused path" in text, text
    assert _tree(config_dir) == before


# ---------------------------------------------------------------------------
# The include graph (C-15): plain !include refused, !include_dir_* validated
# ---------------------------------------------------------------------------


async def test_a_plain_include_target_is_refused_naming_the_includer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    before = _tree(config_dir)
    resp = await _rm(client, auth_headers, "input_boolean.yaml", apply=True)
    text = await resp.text()
    assert resp.status == 409, text
    assert "plain !include in configuration.yaml" in text, text
    assert _tree(config_dir) == before


async def test_a_directory_holding_a_plain_include_target_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"includes/sensors.yaml": "[]\n", "includes/notes.txt": "n"})
    with (config_dir / "configuration.yaml").open("a", encoding="utf-8") as f:
        f.write("sensor: !include includes/sensors.yaml\n")
    before = _tree(config_dir)
    resp = await _rm(client, auth_headers, "includes", apply=True)
    text = await resp.text()
    assert resp.status == 409 and "includes holds includes/sensors.yaml" in text, text
    assert _tree(config_dir) == before


async def test_an_include_reached_through_a_symlink_is_refused_both_ways(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """``!include link.yaml`` → ``real.yaml``: moving either breaks the include Home Assistant reads."""
    _seed(config_dir, {"real.yaml": "[]\n"})
    (config_dir / "link.yaml").symlink_to("real.yaml")
    with (config_dir / "configuration.yaml").open("a", encoding="utf-8") as f:
        f.write("sensor: !include link.yaml\n")
    for path in ("link.yaml", "real.yaml"):
        resp = await _rm(client, auth_headers, path, apply=True)
        assert resp.status == 409, f"{path}: {await resp.text()}"
    assert (config_dir / "link.yaml").is_symlink() and (config_dir / "real.yaml").is_file()


async def test_a_plain_include_inside_a_package_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _seed(config_dir, {"packages/withinc.yaml": "sensor: !include ../pkg_sensors.yaml\n", "pkg_sensors.yaml": "[]\n"})
    resp = await _rm(client, auth_headers, "pkg_sensors.yaml", apply=True)
    text = await resp.text()
    assert resp.status == 409 and "packages/withinc.yaml" in text, text


async def test_an_include_dir_member_is_validated_and_kept_when_valid(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    dry = await (await _rm(client, auth_headers, "packages/energy.yaml")).json()
    assert dry["loaded"] is True and check_calls == [], "the dry run must not validate"

    resp = await _rm(client, auth_headers, "packages/energy.yaml", apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    assert body["loaded"] is True and body["validated"] is True
    assert check_calls == ["check_config", "check_config"], "checked before the move and after it"
    assert (config_dir / body["trash"] / "packages/energy.yaml").is_file()


@pytest.mark.parametrize(
    ("answers", "status", "said"),
    [
        # HA 2026.11.2 reports an integration's broken config as a warning under "valid" (observed live).
        ([CLEAN, WARNED], 400, "adds: Invalid config for 'input_number'"),
        ([CLEAN, Report(False, ("Unable to read file /config/x.yaml",), ())], 400, "adds: Unable to read file"),
        ([CLEAN, core_api.CoreAPIUnavailableError("timeout")], 503, "Config validation could not run: timeout"),
    ],
    ids=["new-warning", "new-error", "unavailable-after"],
)
async def test_an_include_dir_member_that_breaks_the_config_is_moved_back(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    check_calls: CheckCalls,
    answers: list[Any],
    status: int,
    said: str,
) -> None:
    check_calls.answers = answers
    before = _tree(config_dir)

    resp = await _rm(client, auth_headers, "packages/energy.yaml", apply=True)
    text = await resp.text()
    assert resp.status == status, text
    assert said in text and "Moved back; nothing is in the trash." in text, text
    assert check_calls == ["check_config", "check_config"]
    assert _tree(config_dir) == before
    assert (config_dir / "packages/energy.yaml").is_file()
    assert _batches(config_dir) == [], "a moved-back batch must leave no batch directory behind"
    assert not list((config_dir / TRASH).glob("*" + trash.MANIFEST_SUFFIX)), "no manifest for a move that was undone"


async def test_unavailable_validation_before_the_move_moves_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    check_calls.answers = [core_api.CoreAPIUnavailableError("timeout")]
    before = _tree(config_dir)
    resp = await _rm(client, auth_headers, "packages/energy.yaml", apply=True)
    text = await resp.text()
    assert resp.status == 503 and "Nothing was moved" in text, text
    assert check_calls == ["check_config"]
    assert _tree(config_dir) == before and _batches(config_dir) == []


@pytest.mark.parametrize(
    "broken",
    [WARNED, Report(False, ("Integration error: already broken",), ())],
    ids=["warning", "invalid"],
)
async def test_a_problem_that_was_already_there_does_not_block_a_loaded_removal(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls, broken: Report
) -> None:
    """Spec §5.5: compare before and after, refuse only on a new problem; the cleanup may be the repair."""
    check_calls.answers = [broken, broken]
    resp = await _rm(client, auth_headers, "packages/energy.yaml", apply=True)
    body = await resp.json()
    assert resp.status == 200, body
    assert body["validated"] is True


async def test_a_removal_that_fixes_a_problem_is_kept(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    check_calls.answers = [WARNED, CLEAN]
    resp = await _rm(client, auth_headers, "packages/energy.yaml", apply=True)
    assert resp.status == 200, await resp.text()


async def test_without_a_validator_the_report_is_skipped(monkeypatch: pytest.MonkeyPatch) -> None:
    """No SUPERVISOR_TOKEN (a dev stack) is `skipped`, as on PUT: the move stands and `validated` says false.

    Asked of the helper, not the route: the same variable is the route's own auth (C-2), so a request
    without it is a 503 before the handler runs.
    """
    from companion.routes.config import _config_report

    monkeypatch.delenv("SUPERVISOR_TOKEN", raising=False)
    assert await _config_report() is False


async def test_the_include_dir_itself_is_validated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    body = await (await _rm(client, auth_headers, "packages", apply=True)).json()
    assert body["loaded"] is True and check_calls == ["check_config", "check_config"]


async def test_a_file_in_an_include_dir_that_ha_skips_is_not_validated(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """Home Assistant loads ``*.yaml`` only, and never a dot-name; neither needs validating."""
    _seed(config_dir, {"packages/README.md": "r", "packages/old.yml": "a: 1", "packages/.hidden/x.yaml": "a: 1"})
    for path in ("packages/README.md", "packages/old.yml", "packages/.hidden"):
        body = await (await _rm(client, auth_headers, path, apply=True)).json()
        assert body["loaded"] is False, (path, body)
    assert check_calls == []


async def test_an_unloaded_file_moves_while_the_config_is_already_invalid(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, check_calls: CheckCalls
) -> None:
    """An already-broken config must not block unrelated cleanup."""
    check_calls.answers = [Report(False, ("already broken",), ())]
    _seed(config_dir, {"notebooks/a.txt": "a"})
    resp = await _rm(client, auth_headers, "notebooks", apply=True)
    assert resp.status == 200, await resp.text()
    assert check_calls == []


async def test_an_unparseable_configuration_yaml_refuses_every_removal(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("homeassistant: [unclosed\n", encoding="utf-8")
    _seed(config_dir, {"notebooks/a.txt": "a"})
    resp = await _rm(client, auth_headers, "notebooks")
    text = await resp.text()
    assert resp.status == 409 and "configuration.yaml cannot be read" in text, text


async def test_an_unparseable_member_names_nothing_but_is_itself_still_loaded(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Home Assistant cannot parse it either, so what it would include is not loaded today."""
    _seed(config_dir, {"packages/broken.yaml": "a: [\n", "orphan.yaml": "[]\n"})
    body = await (await _rm(client, auth_headers, "packages/broken.yaml")).json()
    assert body["loaded"] is True
    body = await (await _rm(client, auth_headers, "orphan.yaml")).json()
    assert body["loaded"] is False


async def test_an_unknown_include_tag_is_400_not_a_hole_in_the_graph(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    with (config_dir / "configuration.yaml").open("a", encoding="utf-8") as f:
        f.write("sensor: !include_dir_merge_flat sensors\n")
    _seed(config_dir, {"sensors/a.yaml": "[]\n"})
    resp = await _rm(client, auth_headers, "sensors")
    text = await resp.text()
    assert resp.status == 400 and "!include_dir_merge_flat" in text, text


# ---------------------------------------------------------------------------
# The directory cap
# ---------------------------------------------------------------------------


async def test_a_directory_over_the_file_cap_is_refused_naming_the_numbers(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trash, "MAX_FILES", 3)
    _seed(config_dir, {f"big/{n}.txt": "x" for n in range(5)})
    before = _tree(config_dir)

    tree = await (await client.get("/v1/config/tree", params={"path": "big"}, headers=auth_headers)).json()
    assert tree["over_cap"] is True and tree["files"] == 4, tree

    resp = await _rm(client, auth_headers, "big", apply=True)
    text = await resp.text()
    assert resp.status == 409 and "more than 3 files or 500 MB" in text, text
    assert _tree(config_dir) == before


async def test_a_directory_over_the_byte_cap_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trash, "MAX_BYTES", 2_000_000)
    _seed(config_dir, {"big/a.bin": "x" * 1_500_000, "big/b.bin": "x" * 1_500_000})
    resp = await _rm(client, auth_headers, "big", apply=True)
    text = await resp.text()
    assert resp.status == 409 and "or 2 MB" in text, text
    assert (config_dir / "big/a.bin").is_file()


def test_the_cap_is_the_decided_one() -> None:
    assert (trash.MAX_FILES, trash.MAX_BYTES) == (5_000, 500_000_000)


async def test_a_single_file_is_not_held_to_the_directory_cap(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trash, "MAX_BYTES", 10)
    _seed(config_dir, {"old.db": "x" * 100})
    resp = await _rm(client, auth_headers, "old.db", apply=True)
    assert resp.status == 200, await resp.text()


# ---------------------------------------------------------------------------
# The rename fails: a refusal with nothing moved, never a copy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("code", [errno.EXDEV, errno.EBUSY, errno.EACCES])
async def test_a_failed_rename_is_a_refusal_with_nothing_moved_and_nothing_copied(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a"})
    before = _tree(config_dir)
    copies: list[str] = []

    def _refuse(src: Any, dst: Any) -> None:
        raise OSError(code, os.strerror(code), str(src))

    def _copy(*args: Any, **kwargs: Any) -> None:
        copies.append(str(args[0]))

    monkeypatch.setattr(trash.os, "rename", _refuse)
    for name in ("copy", "copy2", "copyfile", "copytree", "move"):
        monkeypatch.setattr(shutil, name, _copy)

    resp = await _rm(client, auth_headers, "notebooks", apply=True)
    text = await resp.text()
    assert resp.status == 409, text
    assert errno.errorcode[code] in text and "nothing moved" in text, text
    assert copies == []
    assert _tree(config_dir) == before
    assert _batches(config_dir) == [], "the batch prepared for a refused move must not stay behind"


async def test_another_filesystem_is_refused_before_anything_moves(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The dry run refuses where the apply would: the trash's device is asked up front."""
    _seed(config_dir, {"notebooks/a.txt": "a"})
    real_stat = os.stat
    trash_probe = str(config_dir)

    def _stat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        result = real_stat(path, *args, **kwargs)
        if str(path) == trash_probe:
            fields = list(result)
            fields[2] = result.st_dev + 1  # st_dev
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(trash.os, "stat", _stat)
    for apply in (False, True):
        resp = await _rm(client, auth_headers, "notebooks", apply=apply)
        text = await resp.text()
        assert resp.status == 409 and "another filesystem" in text, text
    assert (config_dir / "notebooks/a.txt").is_file()


def test_move_back_never_overwrites(config_dir: Path) -> None:
    _seed(config_dir, {"a.txt": "old"})
    root = config_dir.resolve()
    batch = trash.move_to_trash(root, root / "a.txt")
    _seed(config_dir, {"a.txt": "new"})
    with pytest.raises(OSError, match="exists again"):
        trash.move_back(batch)
    assert (config_dir / "a.txt").read_text() == "new" and batch.dest.read_text() == "old"


# ---------------------------------------------------------------------------
# GET /v1/config/tree
# ---------------------------------------------------------------------------


async def _get_tree(client: TestClient, headers: dict[str, str], path: str) -> Any:
    return await client.get("/v1/config/tree", params={"path": path}, headers=headers)


async def test_tree_describes_a_directory(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    _seed(config_dir, {f"nb/{n:02}.txt": "ab" for n in range(25)} | {"nb/.hidden/x": "x"})
    resp = await _get_tree(client, auth_headers, "nb")
    body = await resp.json()
    assert resp.status == 200, body
    assert body["kind"] == "dir" and body["files"] == 26 and body["bytes"] == 51
    assert body["paths"] == [f"nb/{n:02}.txt" for n in range(20)]
    assert body["truncated"] is True and body["over_cap"] is False


async def test_tree_describes_a_file_and_a_symlink(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "link.yaml").symlink_to("configuration.yaml")
    body = await (await _get_tree(client, auth_headers, "automations.yaml")).json()
    assert body["kind"] == "file" and body["files"] == 1 and body["paths"] == ["automations.yaml"]
    assert body["truncated"] is False
    body = await (await _get_tree(client, auth_headers, "link.yaml")).json()
    assert body["kind"] == "symlink" and body["bytes"] == len("configuration.yaml")


async def test_tree_reads_the_trash_back(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    _seed(config_dir, {"notebooks/a.txt": "a"})
    moved = await (await _rm(client, auth_headers, "notebooks", apply=True)).json()
    assert (await _get_tree(client, auth_headers, "notebooks")).status == 404
    body = await (await _get_tree(client, auth_headers, moved["trash"])).json()
    assert body["paths"] == [f"{moved['trash']}/notebooks/a.txt"]


@pytest.mark.parametrize(("path", "status"), [(".storage", 403), ("secrets.yaml", 403), (".", 400), ("../x", 400)])
async def test_tree_applies_the_path_guard(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, path: str, status: int
) -> None:
    _seed(config_dir, {".storage/core.config_entries": "{}", "secrets.yaml": "a: b"})
    assert (await _get_tree(client, auth_headers, path)).status == status


async def test_tree_never_enters_storage(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    _seed(config_dir, {"x/.storage/core.config_entries": "{}", "x/a.txt": "a"})
    body = await (await _get_tree(client, auth_headers, "x")).json()
    assert body["paths"] == ["x/a.txt"]
