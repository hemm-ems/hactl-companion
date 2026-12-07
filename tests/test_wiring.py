"""Tests for `companion.wiring` — proving HA reads a file before writing to it (C-10)."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

from companion.wiring import (
    NotWiredError,
    UnresolvedWiringError,
    domain_keys,
    readable_domain_files,
    wired_target,
)
from companion.yaml_resolver import ConfigYamlError


def _cfg(tmp_path: Path, text: str) -> Path:
    (tmp_path / "configuration.yaml").write_text(text, encoding="utf-8")
    return tmp_path


def test_bare_key_resolves_to_the_included_file(tmp_path: Path) -> None:
    _cfg(tmp_path, "template: !include template.yaml\n")
    assert wired_target(tmp_path, "template", "template.yaml") == (tmp_path / "template.yaml").resolve()


def test_follows_the_include_rather_than_the_conventional_name(tmp_path: Path) -> None:
    """`template: !include my_templates.yaml` means HA reads *that* file.

    Writing to the conventional `template.yaml` because it is the usual name
    would produce a file HA never reads — D46 again, one level down. The whole
    route family resolves through here so a create and the list that follows it
    cannot disagree about which file is real.
    """
    _cfg(tmp_path, "template: !include my_templates.yaml\n")
    assert wired_target(tmp_path, "template", "template.yaml") == (tmp_path / "my_templates.yaml").resolve()


def test_labelled_domain_key_counts_as_wiring(tmp_path: Path) -> None:
    """HA's extract_domain_configs matches `<domain> <label>`, so this is real config.

    Verified against a live instance in
    tests/integration/test_live.py::TestIncludeWiring::test_labelled_domain_key_is_live_config.
    A guard that only accepted the bare key would refuse a working setup, and a
    guard that refuses working setups gets deleted.
    """
    _cfg(tmp_path, "automation ui: !include automations.yaml\n")
    assert domain_keys({"automation ui": 1, "automation": 2, "automations": 3}, "automation") == [
        "automation ui",
        "automation",
    ]
    assert wired_target(tmp_path, "automation", "automations.yaml") == (tmp_path / "automations.yaml").resolve()


def test_similarly_named_domain_is_not_wiring(tmp_path: Path) -> None:
    """`automations:` (plural) is a different key and must not satisfy the guard."""
    _cfg(tmp_path, "automations: !include automations.yaml\n")
    with pytest.raises(NotWiredError, match="no top-level 'automation:' key"):
        wired_target(tmp_path, "automation", "automations.yaml")


def test_missing_key_is_refused(tmp_path: Path) -> None:
    _cfg(tmp_path, "automation: !include automations.yaml\n")
    with pytest.raises(NotWiredError, match=r"never reads template\.yaml"):
        wired_target(tmp_path, "template", "template.yaml")


def test_inline_definition_is_refused(tmp_path: Path) -> None:
    _cfg(tmp_path, "template:\n  - sensor:\n      - name: Inline\n")
    with pytest.raises(NotWiredError, match="inline"):
        wired_target(tmp_path, "template", "template.yaml")


def test_include_dir_is_refused_with_the_tag_named(tmp_path: Path) -> None:
    _cfg(tmp_path, "automation: !include_dir_merge_list automations/\n")
    with pytest.raises(NotWiredError, match="!include_dir_merge_list"):
        wired_target(tmp_path, "automation", "automations.yaml")


def test_several_includes_are_refused_as_ambiguous(tmp_path: Path) -> None:
    """Two labelled keys, neither the conventional file: guessing is not allowed.

    Picking one would put the entry in a file the user did not choose. The
    refusal names both so the caller can write the one they meant with
    PUT /v1/config/file.
    """
    _cfg(tmp_path, "automation ui: !include ui_autos.yaml\nautomation manual: !include manual_autos.yaml\n")
    with pytest.raises(NotWiredError, match="ambiguous"):
        wired_target(tmp_path, "automation", "automations.yaml")


def test_conventional_file_wins_when_several_are_wired(tmp_path: Path) -> None:
    """Ambiguity only when there is nothing to prefer — the conventional name is a tie-break."""
    _cfg(tmp_path, "automation ui: !include automations.yaml\nautomation manual: !include manual_autos.yaml\n")
    assert wired_target(tmp_path, "automation", "automations.yaml") == (tmp_path / "automations.yaml").resolve()


def test_include_outside_the_config_dir_is_refused(tmp_path: Path) -> None:
    """The include target is user-authored input and gets the same containment check as a query param (C-3)."""
    _cfg(tmp_path, "template: !include ../escape.yaml\n")
    with pytest.raises(NotWiredError, match="outside the config directory"):
        wired_target(tmp_path, "template", "template.yaml")


def test_include_of_a_denied_file_is_refused(tmp_path: Path) -> None:
    _cfg(tmp_path, "template: !include secrets.yaml\n")
    with pytest.raises(NotWiredError, match="denied"):
        wired_target(tmp_path, "template", "template.yaml")


def test_include_of_a_storage_path_is_refused(tmp_path: Path) -> None:
    """`.storage` is denied by directory, not by filename — a `!include` pointed
    at it (a user-authored configuration.yaml is untrusted input, same as a
    query param) gets the same refusal `secrets.yaml` does."""
    _cfg(tmp_path, "template: !include .storage/core.config_entries\n")
    with pytest.raises(NotWiredError, match="denied"):
        wired_target(tmp_path, "template", "template.yaml")


def test_packages_mechanism_is_named_in_the_refusal(tmp_path: Path) -> None:
    """The blind spot must be stated, not silently mis-advised.

    A domain configured from inside a package file has no top-level key, so the
    plain refusal would tell the user to add an `!include` they may not want.
    """
    _cfg(tmp_path, "homeassistant:\n  packages: !include_dir_named packages\n")
    with pytest.raises(NotWiredError, match="packages"):
        wired_target(tmp_path, "template", "template.yaml")


def test_unparseable_configuration_is_refused_not_raised_raw(tmp_path: Path) -> None:
    """A broken configuration.yaml must not escape as a YAML exception.

    It reaches this module from *read* routes too, and a raw ParserError there
    is a 500 on `GET /v1/config/scripts` — a route that never had to read
    configuration.yaml at all before the guard existed.
    """
    _cfg(tmp_path, "template: [unclosed\n")
    with pytest.raises(NotWiredError, match="could not be read as YAML"):
        wired_target(tmp_path, "template", "template.yaml")


def test_missing_configuration_is_refused(tmp_path: Path) -> None:
    with pytest.raises(NotWiredError, match="not found"):
        wired_target(tmp_path, "template", "template.yaml")


@pytest.mark.parametrize(
    "config_text",
    [
        "automation: !include automations.yaml\n",
        "",
    ],
    ids=["domain-absent", "empty"],
)
def test_read_paths_fall_back_instead_of_failing(tmp_path: Path, config_text: str) -> None:
    """Read/update/delete must keep working on a config the create path refuses.

    Refusing them would strand a user who needs to inspect or clean up a file HA
    ignores — and the fallback has to be the conventional name, which is the
    file such an entry is actually in. Only for a domain with no key at all,
    even under the strict read (D-27). An unreadable configuration.yaml is not
    "no key": see the next test.
    """
    _cfg(tmp_path, config_text)
    files = readable_domain_files(tmp_path, "template", "template.yaml", strict=True, list_entries=True)
    assert [entry.path for entry in files] == [(tmp_path / "template.yaml").resolve()]


@pytest.mark.parametrize("strict", [True, False], ids=["strict", "lenient"])
@pytest.mark.parametrize(
    "config_text",
    ["template: [unclosed\n", "template: !include a.yaml\ntemplate: !include a.yaml\n"],
    ids=["unparseable", "duplicate-key"],
)
def test_an_unreadable_configuration_is_a_config_error_not_unwired(
    tmp_path: Path, config_text: str, strict: bool
) -> None:
    """#194 review: folding "unreadable" into "unwired" made the conventional file answer — and DELETE edit it.

    Nothing proves Home Assistant reads that file; it is a 422 naming
    configuration.yaml (D-23, D-27), raised for the middleware to answer.
    """
    _cfg(tmp_path, config_text)
    (tmp_path / "template.yaml").write_text("[]\n", encoding="utf-8")
    with pytest.raises(ConfigYamlError, match=r"configuration\.yaml"):
        readable_domain_files(tmp_path, "template", "template.yaml", strict=strict, list_entries=True)


def test_a_strict_read_refuses_an_include_it_does_not_resolve(tmp_path: Path) -> None:
    """D-27: `!include_dir_named` takes ids from file names; the strict read says so instead of guessing.

    The lenient read (helpers) skipped it and fell back to the conventional
    file — a `scripts.yaml` HA does not load when the domain is wired elsewhere.
    """
    _cfg(tmp_path, "script: !include_dir_named scripts\n")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "morning.yaml").write_text("sequence: []\n", encoding="utf-8")
    (tmp_path / "scripts.yaml").write_text("leftover:\n  sequence: []\n", encoding="utf-8")

    with pytest.raises(UnresolvedWiringError, match="!include_dir_named"):
        readable_domain_files(tmp_path, "script", "scripts.yaml", strict=True)
    assert [e.path.name for e in readable_domain_files(tmp_path, "script", "scripts.yaml")] == ["scripts.yaml"], (
        "the lenient read changed — the helper routes rely on it (D-27)"
    )


def test_a_dir_list_member_is_one_entry_for_a_list_domain(tmp_path: Path) -> None:
    """D-27: for automation/template a `!include_dir_list` file is one entry carrying its own id."""
    _cfg(tmp_path, "automation: !include_dir_list autos\n")
    (tmp_path / "autos").mkdir()
    (tmp_path / "autos" / "one.yaml").write_text("id: one\ntrigger: []\naction: []\n", encoding="utf-8")

    files = readable_domain_files(tmp_path, "automation", "automations.yaml", strict=True, list_entries=True)
    assert [(e.path.name, e.kind, e.writable) for e in files] == [("one.yaml", "single", False)]
    with pytest.raises(UnresolvedWiringError):
        readable_domain_files(tmp_path, "automation", "automations.yaml", strict=True)


def test_a_wired_domain_with_empty_directories_reads_as_empty(tmp_path: Path) -> None:
    """D-27: wired to an empty merge directory is zero entries, not the leftover conventional file."""
    _cfg(tmp_path, "automation: !include_dir_merge_list autos\n")
    (tmp_path / "autos").mkdir()
    (tmp_path / "automations.yaml").write_text("- id: leftover\n", encoding="utf-8")

    assert readable_domain_files(tmp_path, "automation", "automations.yaml", strict=True, list_entries=True) == []


async def test_broken_configuration_is_a_422_on_reading_scripts(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """Regression: routing reads through the guard must not add a 500.

    Before the guard, `GET /v1/config/scripts` never opened configuration.yaml.
    Routing it through wiring resolution made a malformed configuration.yaml
    raise ruamel's ParserError out of the handler — a 500 on a read that used to
    work. It then fell back to scripts.yaml, a file nothing proved HA reads
    (#194 review); now it is a 422 naming the file, which hactl does not retry.
    """
    (config_dir / "configuration.yaml").write_text("script: [unclosed\n", encoding="utf-8")

    resp = await client.get("/v1/config/scripts", headers=auth_headers)
    assert resp.status == 422, f"answered {resp.status}: {await resp.text()}"
    assert "configuration.yaml" in (await resp.json())["error"]["message"]


async def test_create_refusal_reaches_the_caller_as_a_json_envelope(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """C-8: the refusal is an error envelope, not a bare text body."""
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n", encoding="utf-8")

    resp = await client.post(
        "/v1/config/template?domain=sensor",
        data='name: "New"\nunique_id: tpl_probe\nstate: "{{ 1 }}"\n',
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 400
    assert resp.content_type == "application/json"
    body = await resp.json()
    assert body["error"]["code"] == 400
    assert "template: !include template.yaml" in body["error"]["message"]


def test_conventional_fallback_is_contained_too(tmp_path: Path) -> None:
    """C-3 holds for the fallback name, not only for the `!include` target.

    The include branch was guarded from the start; the conventional-name branch
    was not, because at the call sites people look at it is a literal
    (`automations.yaml`). The helper routes build theirs from the `?domain=`
    query parameter, so "it is a literal" was true of some callers and not of
    the class — the shape of every C-3 hole this project has had.
    """
    (tmp_path / "configuration.yaml").write_text("homeassistant:\n  name: Home\n", encoding="utf-8")

    with pytest.raises(NotWiredError):
        readable_domain_files(tmp_path, "automation", "../outside.yaml", strict=True)
    with pytest.raises(NotWiredError):
        readable_domain_files(tmp_path, "automation", "secrets.yaml", strict=True)

    # The guard still lets an ordinary name through — a check that refuses
    # everything is not a check.
    files = readable_domain_files(tmp_path, "automation", "automations.yaml", strict=True)
    assert [entry.path for entry in files] == [(tmp_path / "automations.yaml").resolve()]
