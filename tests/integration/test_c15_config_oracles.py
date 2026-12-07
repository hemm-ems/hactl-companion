"""What Home Assistant loads from packages and from a duplicate top-level key (#194 review).

The unit tests in `tests/test_c15_reads.py` encode two answers, and this module
asks a live Home Assistant for them:

* **Every package form.** `homeassistant: packages:` is a mapping of package
  NAME to the package's config however it is written — inline, one
  `<name>: !include` per package, `packages: !include file`,
  `!include_dir_merge_named`. Only under `!include_dir_named` is a file's top
  level the domains. A script in each form is live in HA, listed by the
  companion, and a create of its id is a conflict.
* **A duplicate top-level key.** Home Assistant loads `configuration.yaml` with
  the same key twice — the LAST one wins — where ruamel refuses the document.
  The companion therefore cannot reproduce HA's reading, and every typed read
  answers 422 naming configuration.yaml (D-27) rather than falling back to the
  conventional file.

Both write `configuration.yaml` past the companion (`_seed_files`), because the
config file route asks HA's check_config first, and reload rather than restart:
`script.reload` re-reads the whole file, packages merged.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
import requests

from tests.integration.test_live import _drop, _entity_is_live, _read_config_file, _seed_files, _strip_domain_keys

PKG_DIR = "c15_pkgs"


def _service(ha_url: str, ha_token: str, domain: str, service: str) -> None:
    r = requests.post(
        f"{ha_url}/api/services/{domain}/{service}",
        headers={"Authorization": f"Bearer {ha_token}"},
        json={},
        timeout=90,
    )
    assert r.status_code == 200, f"{domain}.{service}: {r.status_code} {r.text}"


@pytest.fixture
def original_config(companion_url: str, ha_url: str, ha_token: str, _ha_ready: None) -> Iterator[str]:
    """configuration.yaml as found; restored (and re-read by HA) afterwards."""
    auth = {"Authorization": f"Bearer {ha_token}"}
    original = _read_config_file(companion_url, auth, "configuration.yaml")
    assert original is not None
    try:
        yield original
    finally:
        _seed_files({"configuration.yaml": original})
        _drop(PKG_DIR)
        _service(ha_url, ha_token, "script", "reload")


def _top_level_keys(text: str) -> set[str]:
    return {line.split(":", 1)[0] for line in text.splitlines() if line and not line[0].isspace() and ":" in line}


def _script(name: str) -> str:
    return f"      script:\n        {name}:\n          alias: {name}\n          sequence: []\n"


#: form -> (the `homeassistant:` block, the files it reads). Each defines one
#: script, `c15_pkg_<form>`, the way that form nests it.
PACKAGE_FORMS: dict[str, tuple[str, dict[str, str]]] = {
    "inline": ("homeassistant:\n  packages:\n    c15_inline:\n" + _script("c15_pkg_inline"), {}),
    "per-package-include": (
        f"homeassistant:\n  packages:\n    c15_each: !include {PKG_DIR}/each.yaml\n",
        {f"{PKG_DIR}/each.yaml": "script:\n  c15_pkg_each:\n    alias: c15_pkg_each\n    sequence: []\n"},
    ),
    "include": (
        f"homeassistant:\n  packages: !include {PKG_DIR}/all.yaml\n",
        {f"{PKG_DIR}/all.yaml": "c15_all:\n  script:\n    c15_pkg_all:\n      sequence: []\n"},
    ),
    "merge-named": (
        f"homeassistant:\n  packages: !include_dir_merge_named {PKG_DIR}\n",
        {f"{PKG_DIR}/nested/m.yaml": "c15_merged:\n  script:\n    c15_pkg_merged:\n      sequence: []\n"},
    ),
}

SCRIPT_OF = {
    "inline": "c15_pkg_inline",
    "per-package-include": "c15_pkg_each",
    "include": "c15_pkg_all",
    "merge-named": "c15_pkg_merged",
}


@pytest.mark.parametrize("form", list(PACKAGE_FORMS))
def test_every_package_form_is_read_where_home_assistant_reads_it(
    original_config: str, companion_url: str, ha_url: str, ha_token: str, form: str
) -> None:
    assert "homeassistant" not in _top_level_keys(original_config), "the probe would add a duplicate key"
    block, files = PACKAGE_FORMS[form]
    script_id = SCRIPT_OF[form]
    _seed_files({**files, "configuration.yaml": original_config.rstrip("\n") + "\n" + block})
    _service(ha_url, ha_token, "script", "reload")

    assert _entity_is_live(ha_url, ha_token, f"script.{script_id}"), (
        f"HA did not load the {form} package's script; the layout premise is wrong"
    )
    auth = {"Authorization": f"Bearer {ha_token}"}
    listed = requests.get(f"{companion_url}/v1/config/scripts", headers=auth, timeout=30)
    assert listed.status_code == 200, listed.text
    ids = {s["id"] for s in listed.json()["scripts"]}
    assert script_id in ids, f"{form}: HA loads {script_id}, the companion lists {sorted(ids)}"

    created = requests.post(
        f"{companion_url}/v1/config/script",
        data=f"{script_id}:\n  sequence: []\n",
        headers={**auth, "Content-Type": "text/plain"},
        timeout=60,
    )
    assert created.status_code == 409, f"{form}: a second {script_id} was created: {created.text}"


def test_home_assistant_loads_a_duplicate_top_level_key_and_the_companion_refuses_it(
    original_config: str, companion_url: str, ha_url: str, ha_token: str
) -> None:
    """The oracle behind D-27's duplicate-key row: HA loads the file, the LAST key winning."""
    duplicated = (
        _strip_domain_keys(original_config, "script").rstrip("\n")
        + "\nscript:\n  c15_dup_first:\n    sequence: []\nscript:\n  c15_dup_second:\n    sequence: []\n"
    )
    _seed_files({"configuration.yaml": duplicated})

    hdr = {"Authorization": f"Bearer {ha_token}"}
    check = requests.post(f"{ha_url}/api/config/core/check_config", headers=hdr, timeout=90)
    assert check.status_code == 200, check.text
    assert check.json().get("result") == "valid", f"HA's check_config refuses a duplicate key: {check.json()}"

    _service(ha_url, ha_token, "script", "reload")
    assert _entity_is_live(ha_url, ha_token, "script.c15_dup_second"), "HA did not load the second `script:`"
    assert not _entity_is_live(ha_url, ha_token, "script.c15_dup_first"), "HA loaded the FIRST `script:` too"

    listed = requests.get(f"{companion_url}/v1/config/scripts", headers=hdr, timeout=30)
    assert listed.status_code == 422, f"{listed.status_code}: {listed.text}"
    assert "configuration.yaml" in listed.json()["error"]["message"], listed.text
