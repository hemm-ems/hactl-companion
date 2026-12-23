"""``/v1/config/split``, ``/v1/config/backups`` and ``PUT``'s preview check (C-25, D-33, D-34).

A refusal is asserted by status, text *and* a byte-identical disk; a split by
the exact text of both files and by the resolved config being the one before.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from companion import atomicio, core_api, split
from companion.backups import BACKUP_DIRNAME, backup_dir, list_backups, make_backup
from tests.test_config_block_rm import check_calls  # noqa: F401 (a fixture)
from tests.test_config_rm import CLEAN, WARNED, CheckCalls

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

MESSY = """\
# my house
homeassistant:
  name: Home
  packages: !include_dir_named packages

default_config:


http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 172.30.33.0/24
sensor:   # everything that measures
  # the cellar
  - platform: rest
    resource: "http://10.0.0.2/x"   # local
    password: !secret goe
    value_template: >-
      {{ value_json.a
         + 1 }}

  - platform: time_date
    display_options:
      - 'time'
 # further left, still inside

{ws}

# belongs to input_number
input_number:
  limit:
    min: 0
    max: 22
input_boolean:
  guest_mode:
    name: Guest
timer:
flow: {a: 1, b: 2}
automation: !include automations.yaml
""".replace("{ws}", "  \n    ")

SENSOR = """\
# the cellar
- platform: rest
  resource: "http://10.0.0.2/x"   # local
  password: !secret goe
  value_template: >-
    {{ value_json.a
       + 1 }}

- platform: time_date
  display_options:
    - 'time'
# further left, still inside
"""


def _seed(config_dir: Path, text: str = MESSY, rel: str = "configuration.yaml") -> Path:
    path = config_dir / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="") as stream:
        stream.write(text)
    return path


@pytest.fixture
def house(config_dir: Path) -> Path:
    _seed(config_dir)
    for name in ("sensor.yaml", "input_number.yaml"):
        (config_dir / name).unlink(missing_ok=True)
    return config_dir


def _disk(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file() and not p.is_symlink()}


async def _split(client: TestClient, headers: dict[str, str], key: str, *, apply: bool = False, **body: Any) -> Any:
    payload = {"path": "configuration.yaml", "key": key, **body}
    if apply:
        payload["dry_run"] = False
    return await client.post("/v1/config/split", headers=headers, json=payload)


async def _resolved(client: TestClient, headers: dict[str, str]) -> str:
    resp = await client.get("/v1/config/file?path=configuration.yaml", headers=headers)
    assert resp.status == 200, await resp.text()
    return str((await resp.json())["content"])


async def test_a_split_moves_the_bytes_and_loads_the_same(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    before_disk, before = _disk(house), await _resolved(client, auth_headers)

    dry = await _split(client, auth_headers, "sensor")
    assert dry.status == 200, await dry.text()
    plan = await dry.json()
    assert plan["moved"] == SENSOR
    assert plan["include"] == "sensor: !include sensor.yaml # everything that measures"
    assert (plan["target"], plan["loaded"], plan["lines"]) == ("sensor.yaml", True, [13, 25])
    assert _disk(house) == before_disk

    resp = await _split(client, auth_headers, "sensor", apply=True, base_sha256=plan["base_sha256"])
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert (body["status"], body["validated"]) == ("split", True)
    assert (house / "sensor.yaml").read_text(encoding="utf-8") == SENSOR
    start = MESSY.index("sensor:")
    end = MESSY.index("# belongs to")
    want = MESSY[:start] + plan["include"] + "\n\n" + MESSY[end:]
    assert (house / "configuration.yaml").read_text(encoding="utf-8") == want
    assert (backup_dir(house / "configuration.yaml") / body["backup"]).read_text(encoding="utf-8") == MESSY
    after = await _resolved(client, auth_headers)
    assert _parsed(after) == _parsed(before)


def _parsed(text: str) -> Any:
    from companion import surgical
    from companion.yaml_resolver import round_trip_yaml

    return surgical.ordered(surgical.plain(round_trip_yaml().load(text)))


async def test_crlf_and_a_last_block_without_newline(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    _seed(house, "a: 1\r\nsensor:\r\n  - platform: x\r\n    b: 2")
    resp = await _split(client, auth_headers, "sensor", apply=True)
    assert resp.status == 200, await resp.text()
    assert (house / "configuration.yaml").read_bytes() == b"a: 1\r\nsensor: !include sensor.yaml\r\n"
    assert (house / "sensor.yaml").read_bytes() == b"- platform: x\r\n  b: 2\r\n"


async def test_a_list_at_the_keys_own_column(client: TestClient, auth_headers: dict[str, str], house: Path) -> None:
    _seed(house, "sensor:\n- platform: x\n# between\n- platform: y\n# after\nother: 1\n")
    resp = await _split(client, auth_headers, "sensor", apply=True)
    assert resp.status == 200, await resp.text()
    assert (house / "sensor.yaml").read_text() == "- platform: x\n# between\n- platform: y\n"
    assert (house / "configuration.yaml").read_text() == "sensor: !include sensor.yaml\n# after\nother: 1\n"


async def test_a_named_target_in_a_new_directory(client: TestClient, auth_headers: dict[str, str], house: Path) -> None:
    resp = await _split(client, auth_headers, "input_number", apply=True, to="helpers/numbers.yaml")
    assert resp.status == 200, await resp.text()
    assert "input_number: !include helpers/numbers.yaml\n" in (house / "configuration.yaml").read_text()
    assert (house / "helpers/numbers.yaml").read_text() == "limit:\n  min: 0\n  max: 22\n"


@pytest.mark.parametrize(
    ("key", "body", "status", "needle"),
    [
        ("homeassistant", {}, 409, "auth_providers"),
        ("automation", {}, 409, "already !include automations.yaml"),
        ("timer", {}, 409, "nothing below it"),
        ("flow", {}, 409, "flow style"),
        ("nope", {}, 404, "not a top-level key"),
        ("input_boolean", {}, 409, "input_boolean.yaml already exists (Home Assistant does not load it)"),
        ("input_number", {"to": "automations.yaml"}, 409, "already exists (Home Assistant loads it)"),
        ("input_number", {"to": "packages/n.yaml"}, 409, "a second time"),
        ("input_number", {"to": "n.txt"}, 400, "not a *.yaml"),
        ("input_number", {"to": "../n.yaml"}, 400, "traversal"),
        ("input_number", {"to": "sub/secrets.yaml"}, 403, "denied"),
        ("input_number", {"to": f"{BACKUP_DIRNAME}/n.yaml"}, 409, BACKUP_DIRNAME),
        ("input_number", {"to": "hactl/n.yaml"}, 409, "hactl"),
        ("input_number", {"base_sha256": "0" * 64}, 409, "changed since the preview"),
        ("input_number", {"bogus": "x"}, 400, "Unknown field"),
        ("input_number", {"to": 5}, 400, "'to' must be"),
    ],
)
@pytest.mark.parametrize("apply", [False, True])
async def test_refusals_write_nothing(
    client: TestClient,
    auth_headers: dict[str, str],
    house: Path,
    key: str,
    body: dict[str, Any],
    status: int,
    needle: str,
    apply: bool,
) -> None:
    before = _disk(house)
    resp = await _split(client, auth_headers, key, apply=apply, **body)
    assert resp.status == status, await resp.text()
    assert needle in (await resp.json())["error"]["message"]
    assert _disk(house) == before


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("a:\n  x: &base {n: 1}\nb: *base\n", "anchor"),
        ("b: &base {n: 1}\na:\n  x: *base\n", "anchor"),
        ("a: &whole\n  x: 1\nb: 2\n", "own line"),
        ("a:\n  x: 1\nb: 2\nb: 3\n", "b more than once"),
    ],
)
async def test_text_that_cannot_stand_alone_is_refused(
    client: TestClient, auth_headers: dict[str, str], house: Path, text: str, needle: str
) -> None:
    _seed(house, text)
    before = _disk(house)
    resp = await _split(client, auth_headers, "a", apply=True)
    assert resp.status == 409, await resp.text()
    assert needle in (await resp.json())["error"]["message"]
    assert _disk(house) == before


async def test_a_relative_include_or_shadowed_secret_keeps_its_directory(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    _seed(house, "a:\n  x: !include part.yaml\nb:\n  y: !secret goe\n")
    _seed(house, "n: 1\n", "part.yaml")
    resp = await _split(client, auth_headers, "a", to="sub/a.yaml")
    assert resp.status == 409 and "relative to its own file" in await resp.text()
    assert (await _split(client, auth_headers, "a")).status == 200
    assert (await _split(client, auth_headers, "b", to="sub/b.yaml")).status == 200
    _seed(house, "goe: other\n", "sub/secrets.yaml")
    resp = await _split(client, auth_headers, "b", to="sub/b.yaml")
    assert resp.status == 409 and "secrets.yaml of its own" in await resp.text()


async def test_a_new_problem_or_a_dead_check_undoes_both_files(
    client: TestClient,
    auth_headers: dict[str, str],
    house: Path,
    check_calls: CheckCalls,  # noqa: F811
) -> None:
    for answers, status in (
        ([CLEAN, WARNED], 400),
        ([CLEAN, core_api.CoreAPIUnavailableError("down")], 503),
        ([core_api.CoreAPIUnavailableError("down")], 503),
    ):
        check_calls.clear()
        check_calls.answers = answers
        before = {k: v for k, v in _disk(house).items() if BACKUP_DIRNAME not in k}
        resp = await _split(client, auth_headers, "input_number", apply=True, to="new/deep/n.yaml")
        assert resp.status == status, await resp.text()
        assert {k: v for k, v in _disk(house).items() if BACKUP_DIRNAME not in k} == before
        assert not (house / "new").exists()


async def test_a_failing_second_write_removes_the_first(
    client: TestClient, auth_headers: dict[str, str], house: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = atomicio.atomic_write

    def _fail(target: Path, data: Any, **kwargs: Any) -> str:
        if target.name == "configuration.yaml":
            raise OSError(28, "No space left on device")
        return real(target, data, **kwargs)

    monkeypatch.setattr(atomicio, "atomic_write", _fail)
    resp = await _split(client, auth_headers, "input_number", apply=True)
    assert resp.status == 500 and "ENOSPC" in await resp.text()
    assert not (house / "input_number.yaml").exists()
    assert (house / "configuration.yaml").read_text() == MESSY


async def test_the_listing_names_targets_reasons_and_duplicates(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    _seed(house, MESSY + "scene:\n  - name: a\n    entities:\n      light.x: 'on'\ntimer:\n")
    resp = await client.get("/v1/config/split?path=configuration.yaml", headers=auth_headers)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    rows = {row["key"]: row for row in body["blocks"]}
    assert body["duplicates"] == ["timer"]
    assert (rows["sensor"]["line"], rows["sensor"]["lines"], rows["sensor"]["target"]) == (13, 13, "sensor.yaml")
    assert rows["sensor"]["recommended"] and rows["sensor"]["reason"] is None
    assert rows["scene"]["target"] == "scenes.yaml"
    assert "imports it once" in rows["http"]["reason"]
    assert "already exists" in rows["input_boolean"]["reason"]
    assert rows["homeassistant"]["target"] is None
    assert not rows["automation"]["recommended"]


async def test_listing_a_list_file_is_refused(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.get("/v1/config/split?path=automations.yaml", headers=auth_headers)
    assert resp.status == 409 and "nothing to split" in await resp.text()


def test_a_unicode_line_separator_is_not_a_line(tmp_path: Path) -> None:
    text = 'a:\n  x: "one\u2028two"\n  y: 1\nb: 2\n'
    _seed(tmp_path, text)
    plan = split.plan(tmp_path, tmp_path / "configuration.yaml", "a", None)
    assert plan.content == 'x: "one\u2028two"\ny: 1\n'


# --- PUT's preview check and refusals (D-34) ---


async def _put(client: TestClient, headers: dict[str, str], query: str, data: str = "x: 1\n") -> Any:
    return await client.put(f"/v1/config/file?{query}", data=data, headers={**headers, "Content-Type": "text/plain"})


async def test_put_refuses_a_file_that_changed_since_the_preview(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    base = (await (await _put(client, auth_headers, "path=configuration.yaml")).json())["base_sha256"]
    assert base == hashlib.sha256(MESSY.encode()).hexdigest()
    _seed(house, "other: 1\n")
    resp = await _put(client, auth_headers, f"path=configuration.yaml&dry_run=false&base_sha256={base}")
    assert resp.status == 409, await resp.text()
    assert (house / "configuration.yaml").read_text() == "other: 1\n"


async def test_put_creates_a_file_expected_to_be_absent_once(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    url = "path=new/dir/x.yaml&dry_run=false&base_sha256=none"
    assert (await _put(client, auth_headers, url)).status == 200
    assert (house / "new/dir/x.yaml").read_text() == "x: 1\n"
    assert (await _put(client, auth_headers, url, "x: 2\n")).status == 409
    assert (house / "new/dir/x.yaml").read_text() == "x: 1\n"


@pytest.mark.parametrize(
    ("path", "status"),
    [("hactl/x.yaml", 409), (f"{BACKUP_DIRNAME}/x.yaml", 409), ("python_scripts/x.py", 400), ("packages", 400)],
)
async def test_put_refuses_what_block_rm_refuses(
    client: TestClient, auth_headers: dict[str, str], house: Path, path: str, status: int
) -> None:
    before = _disk(house)
    assert (await _put(client, auth_headers, f"path={path}&dry_run=false")).status == status
    assert _disk(house) == before


# --- backups (D-34) ---


def test_two_backups_in_one_second_both_stay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return datetime(2026, 12, 23, 12, 0, 0, tzinfo=UTC)

    monkeypatch.setattr("companion.backups.datetime", _Frozen)
    path = tmp_path / "x.yaml"
    names = []
    for i in range(12):
        path.write_text(f"n: {i}\n")
        names.append(make_backup(path, base=tmp_path))
    assert names[:2] == ["x.yaml.bak.20261223T120000", "x.yaml.bak.20261223T120000-02"]
    kept = list_backups(path, base=tmp_path)
    assert [name for name, _size in kept] == list(reversed(names[2:]))
    assert (backup_dir(path) / str(names[-1])).read_text() == "n: 11\n"


async def test_restore_writes_the_backup_back_and_keeps_what_it_replaced(
    client: TestClient, auth_headers: dict[str, str], house: Path
) -> None:
    assert (await _split(client, auth_headers, "input_number", apply=True)).status == 200
    listed = await (await client.get("/v1/config/backups?path=configuration.yaml", headers=auth_headers)).json()
    name = listed["backups"][0]["name"]
    split_text = (house / "configuration.yaml").read_text()

    body = {"path": "configuration.yaml", "backup": name}
    dry = await (await client.post("/v1/config/backups/restore", headers=auth_headers, json=body)).json()
    assert "-input_number: !include input_number.yaml" in dry["diff"]
    assert (house / "configuration.yaml").read_text() == split_text

    body |= {"dry_run": False, "base_sha256": dry["base_sha256"]}
    resp = await client.post("/v1/config/backups/restore", headers=auth_headers, json=body)
    assert resp.status == 200, await resp.text()
    answer = await resp.json()
    assert (house / "configuration.yaml").read_text() == MESSY
    assert (backup_dir(house / "configuration.yaml") / answer["replaced"]).read_text() == split_text


@pytest.mark.parametrize("name", ["nope", "../configuration.yaml", "automations.yaml.bak.20260101T000000"])
async def test_restore_takes_only_a_listed_name(
    client: TestClient, auth_headers: dict[str, str], house: Path, name: str
) -> None:
    os.makedirs(house / BACKUP_DIRNAME, exist_ok=True)
    (house / BACKUP_DIRNAME / "automations.yaml.bak.20260101T000000").write_text("[]\n")
    body = {"path": "configuration.yaml", "backup": name, "dry_run": False}
    resp = await client.post("/v1/config/backups/restore", headers=auth_headers, json=body)
    assert resp.status == 404, await resp.text()
    assert (house / "configuration.yaml").read_text() == MESSY
