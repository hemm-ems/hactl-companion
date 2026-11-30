"""#230 / D-14 — a YAML helper is deleted wherever the read path finds it, and addressed by every form it prints.

Before: ``DELETE /v1/config/helper`` answered 409 for a helper written inline in
``configuration.yaml`` or in a package (it splices only at a document's root),
while ``hactl helper delete``'s dry run promised the delete. And a YAML helper
was found only by its bare key: ``helper cat input_boolean.x`` answered 404 for
a helper ``helper ls`` listed.

Now a helper under a key goes through ``DELETE /v1/config/block``'s removal
(``blockrm.plan_entry``): its own lines cut and proven, ``check_config`` before
and after, backup first, undone when the cut adds an error. ``preview=true``
makes every check and writes nothing.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from ruamel.yaml import YAML

from companion import blockrm, core_api, surgical

if TYPE_CHECKING:
    from aiohttp.test_utils import TestClient

INLINE = """\
homeassistant:
  name: Test
input_boolean:
  keep_me:
    name: Keep Me
  # the guest switch
  drop_me:
    name: Drop Me
input_number:
  level:
    min: 0
    max: 10
  other_level:
    min: 0
    max: 5
timer:
  only_timer:
    duration: '00:01:00'
# trailing section
shell_command:
  hello: echo hi
"""

PACKAGE_CONFIG = """\
homeassistant:
  name: Test
  packages: !include_dir_named packages
"""

PACKAGE = """\
timer:
  pkg_timer:
    duration: '00:02:00'
input_boolean:
  pkg_flag:
    name: Pkg Flag
  pkg_other:
    name: Pkg Other
"""


def _inline(config_dir: Path, text: str = INLINE) -> Path:
    path = config_dir / "configuration.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def _package(config_dir: Path) -> Path:
    (config_dir / "configuration.yaml").write_text(PACKAGE_CONFIG, encoding="utf-8")
    (config_dir / "packages").mkdir(exist_ok=True)
    path = config_dir / "packages" / "house.yaml"
    path.write_text(PACKAGE, encoding="utf-8")
    return path


def _registry(config_dir: Path, *rows: tuple[str, str, str]) -> None:
    """``.storage/core.entity_registry`` holding ``(platform, unique_id, entity_id)`` rows."""
    (config_dir / ".storage").mkdir(exist_ok=True)
    entities = [{"platform": p, "unique_id": u, "entity_id": e} for p, u, e in rows]
    (config_dir / ".storage" / "core.entity_registry").write_text(
        json.dumps({"version": 1, "data": {"entities": entities}}), encoding="utf-8"
    )


def _loaded(path: Path) -> object:
    return YAML(typ="safe").load(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# the delete, inline
# ---------------------------------------------------------------------------


async def test_an_inline_helper_is_deleted_and_nothing_else_changes(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, core_api_calls: list[tuple[str, str]]
) -> None:
    path = _inline(config_dir)

    resp = await client.delete("/v1/config/helper?id=drop_me&domain=input_boolean", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["status"] == "deleted"
    assert body["id"] == "drop_me"
    assert body["domain"] == "input_boolean"
    assert body["path"] == "configuration.yaml"
    assert body["lines"] == [6, 8]
    assert body["comments"] == 1
    assert body["validated"] is True
    assert body["backup"].startswith("configuration.yaml.bak.")
    assert body["reloaded"] is True
    # Only the entry and the comment above it went; every other byte is the old byte.
    assert path.read_text(encoding="utf-8") == INLINE.replace(
        "  # the guest switch\n  drop_me:\n    name: Drop Me\n", ""
    )
    assert ("input_boolean", "reload") in core_api_calls


async def test_a_second_domain_inline_is_deleted_too(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    path = _inline(config_dir)

    resp = await client.delete("/v1/config/helper?id=other_level", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    loaded = _loaded(path)
    assert isinstance(loaded, dict)
    assert loaded["input_number"] == {"level": {"min": 0, "max": 10}}


async def test_the_last_helper_under_its_key_leaves_the_key_empty(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Home Assistant loads ``timer:`` (null) as a domain with no timers — verified live (D-14)."""
    path = _inline(config_dir)

    resp = await client.delete("/v1/config/helper?id=only_timer&domain=timer", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    text = path.read_text(encoding="utf-8")
    assert text == INLINE.replace("  only_timer:\n    duration: '00:01:00'\n", "")
    loaded = _loaded(path)
    assert isinstance(loaded, dict)
    assert loaded["timer"] is None
    assert loaded["shell_command"] == {"hello": "echo hi"}


async def test_a_package_helper_is_deleted(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    path = _package(config_dir)

    for helper_id, domain in (("pkg_flag", "input_boolean"), ("pkg_timer", "timer")):
        resp = await client.delete(f"/v1/config/helper?id={helper_id}&domain={domain}", headers=auth_headers)
        assert resp.status == 200, await resp.text()
        assert (await resp.json())["path"] == "packages/house.yaml"

    loaded = _loaded(path)
    assert loaded == {"timer": None, "input_boolean": {"pkg_other": {"name": "Pkg Other"}}}


# ---------------------------------------------------------------------------
# the guard: validation, refusal, preview
# ---------------------------------------------------------------------------


async def test_a_cut_that_breaks_the_config_is_undone(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = _inline(config_dir)
    answers = iter([core_api.ConfigReport(True, (), ()), core_api.ConfigReport(False, ("Invalid config",), ())])

    async def _report() -> core_api.ConfigReport:
        return next(answers)

    monkeypatch.setattr(core_api, "check_config_report", _report)

    resp = await client.delete("/v1/config/helper?id=drop_me&domain=input_boolean", headers=auth_headers)

    assert resp.status == 400, await resp.text()
    assert "Backup restored" in await resp.text()
    assert path.read_text(encoding="utf-8") == INLINE


async def test_a_cut_that_cannot_be_proven_is_refused_in_the_preview_and_the_apply_alike(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """An anchored helper another one aliases: the cut would break the alias, so neither says it can."""
    text = INLINE.replace("  keep_me:\n    name: Keep Me\n", "  keep_me: &base\n    name: Keep Me\n").replace(
        "  drop_me:\n    name: Drop Me\n", "  drop_me: *base\n"
    )
    path = _inline(config_dir, text)

    for query in ("&preview=true", ""):
        resp = await client.delete(f"/v1/config/helper?id=keep_me&domain=input_boolean{query}", headers=auth_headers)
        assert resp.status == 409, f"{query}: {resp.status} {await resp.text()}"
        assert "cannot be deleted" in await resp.text()
        assert "Nothing was written" in await resp.text()
    assert path.read_text(encoding="utf-8") == text


async def test_the_preview_names_the_lines_and_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, core_api_calls: list[tuple[str, str]]
) -> None:
    path = _inline(config_dir)

    resp = await client.delete("/v1/config/helper?id=input_boolean.drop_me&preview=true", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body == {
        "status": "preview",
        "id": "drop_me",
        "domain": "input_boolean",
        "path": "configuration.yaml",
        "lines": [6, 8],
        "comments": 1,
    }
    assert path.read_text(encoding="utf-8") == INLINE
    assert core_api_calls == []
    assert not (config_dir / ".hactl_backups").exists()


async def test_an_unrecognized_preview_value_is_refused_and_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Read as false it would delete, read as true it would hide a typo: neither."""
    path = _inline(config_dir)

    resp = await client.delete("/v1/config/helper?id=drop_me&preview=maybe", headers=auth_headers)

    assert resp.status == 400, await resp.text()
    assert path.read_text(encoding="utf-8") == INLINE


async def test_a_root_level_helper_preview_names_its_file_and_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    before = (config_dir / "input_boolean.yaml").read_text(encoding="utf-8")
    helper_id = next(iter(YAML(typ="safe").load(before)))

    resp = await client.delete(f"/v1/config/helper?id={helper_id}&preview=true", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    assert await resp.json() == {
        "status": "preview",
        "id": helper_id,
        "domain": "input_boolean",
        "path": "input_boolean.yaml",
    }
    assert (config_dir / "input_boolean.yaml").read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# address forms
# ---------------------------------------------------------------------------


async def test_a_yaml_helper_is_read_by_key_and_by_entity_id(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _inline(config_dir)

    for helper_id in ("drop_me", "input_boolean.drop_me"):
        resp = await client.get(f"/v1/config/helper?id={helper_id}", headers=auth_headers)
        assert resp.status == 200, f"{helper_id}: {await resp.text()}"
        body = await resp.json()
        assert body["id"] == "drop_me"
        assert body["domain"] == "input_boolean"
        assert body["source"] == "yaml"
        assert body["path"] == "configuration.yaml"
        assert body["entity_id"] == "input_boolean.drop_me"
        assert "Drop Me" in body["content"]


async def test_a_renamed_yaml_helper_is_found_by_its_registry_entity_id(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """A YAML helper's registry row can be renamed (verified live); the registry is the fact."""
    path = _inline(config_dir)
    _registry(config_dir, ("input_boolean", "drop_me", "input_boolean.guest_switch"))

    shown = await client.get("/v1/config/helper?id=input_boolean.guest_switch", headers=auth_headers)
    assert shown.status == 200, await shown.text()
    assert (await shown.json())["entity_id"] == "input_boolean.guest_switch"
    assert (await shown.json())["id"] == "drop_me"

    resp = await client.delete("/v1/config/helper?id=input_boolean.guest_switch", headers=auth_headers)
    assert resp.status == 200, await resp.text()
    assert "drop_me" not in path.read_text(encoding="utf-8")


async def test_an_entity_id_names_one_domain_where_the_bare_key_is_ambiguous(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    text = INLINE.replace("  other_level:\n", "  drop_me:\n")
    path = _inline(config_dir, text)

    ambiguous = await client.delete("/v1/config/helper?id=drop_me", headers=auth_headers)
    assert ambiguous.status == 409, await ambiguous.text()
    assert path.read_text(encoding="utf-8") == text

    resp = await client.delete("/v1/config/helper?id=input_number.drop_me", headers=auth_headers)
    assert resp.status == 200, await resp.text()
    loaded = _loaded(path)
    assert isinstance(loaded, dict)
    assert "drop_me" in loaded["input_boolean"]
    assert "drop_me" not in loaded["input_number"]


async def test_a_root_level_helper_is_deleted_by_entity_id(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    before = (config_dir / "input_boolean.yaml").read_text(encoding="utf-8")
    helper_id = next(iter(YAML(typ="safe").load(before)))

    resp = await client.delete(f"/v1/config/helper?id=input_boolean.{helper_id}", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["status"] == "deleted"
    assert body["id"] == helper_id
    loaded = YAML(typ="safe").load((config_dir / "input_boolean.yaml").read_text(encoding="utf-8")) or {}
    assert helper_id not in loaded


async def test_the_storage_header_no_longer_says_delete_is_yaml_only(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """#230 item 4: hactl helper delete removes a storage helper since #180."""
    (config_dir / ".storage").mkdir(exist_ok=True)
    (config_dir / ".storage" / "input_boolean").write_text(
        json.dumps({"data": {"items": [{"id": "ui_flag", "name": "UI Flag"}]}}), encoding="utf-8"
    )

    resp = await client.get("/v1/config/helper?id=input_boolean.ui_flag", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    content = (await resp.json())["content"]
    assert content.startswith("# source: storage")
    assert "YAML helpers only" not in content
    assert "hactl helper delete" in content


# ---------------------------------------------------------------------------
# the cut itself
# ---------------------------------------------------------------------------


def test_the_only_entry_under_a_key_is_refused_unless_an_empty_parent_is_asked_for(tmp_path: Path) -> None:
    path = _inline(tmp_path)

    with pytest.raises(blockrm.BlockRefusedError) as refused:
        blockrm.plan_entry(tmp_path, path, ["timer", "only_timer"])
    assert "only entry under its parent" in refused.value.reason

    plan = blockrm.plan_entry(tmp_path, path, ["timer", "only_timer"], empty_parent=True)
    assert plan.cut.text == "  only_timer:\n    duration: '00:01:00'\n"
    assert plan.domain == "timer"


def test_an_empty_parent_is_never_the_files_only_entry() -> None:
    yaml = YAML()
    source = "only_timer:\n  duration: 1\n"
    composed = yaml.compose(source)
    with pytest.raises(surgical.SpliceRefusedError):
        surgical.splice_out(source, [(composed, 0)], yaml.load(source), ["only_timer"], yaml, empty_parent=True)


def test_plan_entry_takes_keys_literally(tmp_path: Path) -> None:
    """A labelled domain key holds a space and an address would split a dotted key: the path is never parsed."""
    path = _inline(tmp_path, "input_boolean extra:\n  a:\n    name: A\n  b:\n    name: B\n")

    plan = blockrm.plan_entry(tmp_path, path, ["input_boolean extra", "a"])

    assert plan.cut.text == "  a:\n    name: A\n"
    with pytest.raises(blockrm.BlockRefusedError) as missing:
        blockrm.plan_entry(tmp_path, path, ["input_boolean", "a"])
    assert missing.value.status == 404
