"""C-15 for automations, scripts and templates, asked of a live Home Assistant (#189, D-25..D-27).

The unit sweep (`tests/test_c15_reads.py`) encodes, per wiring layout, which
entries Home Assistant loads. This module is where those answers come from: a
probe tree is wired into configuration.yaml, HA restarts on it, and what HA has
live is the oracle the companion's routes must agree with.

* `automation <label>: !include_dir_merge_list <dir>` — HA loads the members'
  lists (nested files included); the routes list, read, update and delete there.
* `automation <label>: !include_dir_list <dir>` — HA loads each file as ONE
  automation, with or without an `id:`; an id-less one has no `attributes.id`
  and its `friendly_name` is its alias (D-26's entity_id bridge). The routes
  read them and refuse to write, naming the file (D-25).
* `script:` written inline beside a leftover `scripts.yaml` — HA loads only the
  inline mapping; the routes list it, refuse to write configuration.yaml, and
  never read or edit the leftover.
* `template <label>: !include_dir_merge_list <dir>` — HA loads the blocks; the
  routes list, read and update them in the member file.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
import requests

from tests.integration.test_live import (
    _drop,
    _entity_is_live,
    _read_config_file,
    _restart_ha_core,
    _seed_files,
    _strip_domain_keys,
    _write_config_file,
)

ML_DIR = "c15_auto_ml"
DL_DIR = "c15_auto_dl"
TPL_DIR = "c15_tpl"

ML_FILE = f"{ML_DIR}/nested/members.yaml"
DL_FILE = f"{DL_DIR}/one.yaml"

FILES = {
    ML_FILE: "- id: c15_ml_probe\n  alias: C15 ML Probe\n  trigger: []\n  action: []\n",
    DL_FILE: "id: c15_dl_probe\nalias: C15 DL Probe\ntrigger: []\naction: []\n",
    f"{DL_DIR}/noid.yaml": "alias: C15 Noid Probe\ntrigger: []\naction: []\n",
    f"{TPL_DIR}/sensors.yaml": (
        "- sensor:\n    - unique_id: c15_tpl_probe\n      name: C15 Tpl Probe\n      state: '1'\n"
    ),
}

INLINE_SCRIPT = "script:\n  c15_inline_probe:\n    alias: C15 Inline Probe\n    sequence: []\n"
LEFTOVER_SCRIPTS = "c15_leftover_script:\n  alias: C15 Leftover\n  sequence: []\n"

WIRING = (
    f"automation c15ml: !include_dir_merge_list {ML_DIR}\n"
    f"automation c15dl: !include_dir_list {DL_DIR}\n"
    f"template c15: !include_dir_merge_list {TPL_DIR}\n"
)


def _state(ha_url: str, ha_token: str, entity_id: str) -> dict[str, Any] | None:
    r = requests.get(f"{ha_url}/api/states/{entity_id}", headers={"Authorization": f"Bearer {ha_token}"}, timeout=15)
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _reload(ha_url: str, ha_token: str, domain: str) -> None:
    requests.post(
        f"{ha_url}/api/services/{domain}/reload",
        headers={"Authorization": f"Bearer {ha_token}"},
        json={},
        timeout=90,
    )


def _get(companion_url: str, auth_headers: dict[str, str], path: str, **params: str) -> requests.Response:
    return requests.get(f"{companion_url}{path}", params=params, headers=auth_headers, timeout=30)


@pytest.fixture(scope="module")
def wired(companion_url: str, ha_url: str, ha_token: str, _ha_ready: None) -> Iterator[None]:
    auth_headers = {"Authorization": f"Bearer {ha_token}"}  # the conftest fixture is function-scoped
    original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
    assert original is not None
    original_scripts = _read_config_file(companion_url, auth_headers, "scripts.yaml")
    _seed_files({**FILES, "scripts.yaml": LEFTOVER_SCRIPTS})
    try:
        config = _strip_domain_keys(original, "script").rstrip("\n") + "\n" + INLINE_SCRIPT + WIRING
        r = _write_config_file(companion_url, auth_headers, "configuration.yaml", config)
        assert r.status_code == 200, f"HA rejected the probe wiring: {r.text}"
        # A restart, not reloads: a freshly onboarded HA has no `template:`, so
        # template.reload does not exist yet (see _restart_ha_core). The template
        # probe is the settle condition — it cannot render before HA read the tree.
        _restart_ha_core(ha_url, ha_token, "sensor.c15_tpl_probe", "1")
        yield
    finally:
        _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
        if original_scripts is None:
            _drop("scripts.yaml")
        else:
            _seed_files({"scripts.yaml": original_scripts})
        _drop(ML_DIR, DL_DIR, TPL_DIR)
        for domain in ("automation", "script", "template"):
            _reload(ha_url, ha_token, domain)


@pytest.mark.usefixtures("wired")
class TestC15AgainstHomeAssistant:
    def test_home_assistant_loads_what_the_routes_list(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        """The oracle half: every probe HA has live is listed; the leftover HA ignores is not."""
        for entity in (
            "automation.c15_ml_probe",
            "automation.c15_dl_probe",
            "automation.c15_noid_probe",
            "script.c15_inline_probe",
            "sensor.c15_tpl_probe",
        ):
            assert _entity_is_live(ha_url, ha_token, entity), f"HA did not load {entity}; the layout premise is wrong"
        assert not _entity_is_live(ha_url, ha_token, "script.c15_leftover_script"), (
            "HA loaded scripts.yaml although `script:` is written inline — then the leftover is not a leftover"
        )

        autos = _get(companion_url, auth_headers, "/v1/config/automations")
        assert autos.status_code == 200, autos.text
        aliases = {a["alias"]: a["id"] for a in autos.json()["automations"]}
        assert aliases.get("C15 ML Probe") == "c15_ml_probe", aliases
        assert aliases.get("C15 DL Probe") == "c15_dl_probe", aliases
        assert aliases.get("C15 Noid Probe") == "", aliases

        scripts = _get(companion_url, auth_headers, "/v1/config/scripts")
        assert scripts.status_code == 200, scripts.text
        ids = {s["id"] for s in scripts.json()["scripts"]}
        assert "c15_inline_probe" in ids and "c15_leftover_script" not in ids, ids

        templates = _get(companion_url, auth_headers, "/v1/config/templates")
        assert templates.status_code == 200, templates.text
        assert "c15_tpl_probe" in {t["unique_id"] for t in templates.json()["templates"]}

    def test_an_id_less_automation_has_no_attributes_id_and_its_alias_as_friendly_name(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        """D-26's bridge for an automation without `id:`, observed rather than assumed."""
        noid = _state(ha_url, ha_token, "automation.c15_noid_probe")
        assert noid is not None
        assert "id" not in noid["attributes"], noid["attributes"]
        assert noid["attributes"].get("friendly_name") == "C15 Noid Probe", noid["attributes"]
        with_id = _state(ha_url, ha_token, "automation.c15_dl_probe")
        assert with_id is not None and with_id["attributes"].get("id") == "c15_dl_probe", with_id

        r = _get(companion_url, auth_headers, "/v1/config/automation", id="automation.c15_noid_probe")
        assert r.status_code == 200, r.text
        assert r.json()["id"] == "" and "C15 Noid Probe" in r.json()["content"]

    def test_a_dir_list_member_is_read_and_its_writes_are_refused_naming_the_file(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        r = _get(companion_url, auth_headers, "/v1/config/automation", id="c15_dl_probe")
        assert r.status_code == 200, r.text
        before = _read_config_file(companion_url, auth_headers, DL_FILE)
        put = requests.put(
            f"{companion_url}/v1/config/automation",
            params={"id": "c15_dl_probe", "dry_run": "false"},
            data="id: c15_dl_probe\nalias: Renamed\ntrigger: []\naction: []\n",
            headers=auth_headers,
            timeout=30,
        )
        assert put.status_code == 409 and DL_FILE in put.text, f"{put.status_code}: {put.text}"
        delete = requests.delete(
            f"{companion_url}/v1/config/automation", params={"id": "c15_dl_probe"}, headers=auth_headers, timeout=30
        )
        assert delete.status_code == 409 and DL_FILE in delete.text, f"{delete.status_code}: {delete.text}"
        assert _read_config_file(companion_url, auth_headers, DL_FILE) == before
        assert _entity_is_live(ha_url, ha_token, "automation.c15_dl_probe")

    def test_an_inline_script_is_refused_and_the_leftover_never_touched(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        r = _get(companion_url, auth_headers, "/v1/config/script", id="c15_inline_probe")
        assert r.status_code == 200 and "C15 Inline Probe" in r.json()["content"], r.text
        put = requests.put(
            f"{companion_url}/v1/config/script",
            params={"id": "c15_inline_probe", "dry_run": "false"},
            data="alias: Renamed\nsequence: []\n",
            headers=auth_headers,
            timeout=30,
        )
        assert put.status_code == 409 and "configuration.yaml" in put.text, f"{put.status_code}: {put.text}"
        gone = requests.delete(
            f"{companion_url}/v1/config/script",
            params={"id": "c15_leftover_script"},
            headers=auth_headers,
            timeout=30,
        )
        assert gone.status_code == 404, f"the leftover HA does not load was reachable: {gone.status_code} {gone.text}"
        assert _read_config_file(companion_url, auth_headers, "scripts.yaml") == LEFTOVER_SCRIPTS
        assert _entity_is_live(ha_url, ha_token, "script.c15_inline_probe")

    def test_a_split_template_member_is_updated_where_it_lives(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        r = _get(companion_url, auth_headers, "/v1/config/template", id="c15_tpl_probe")
        assert r.status_code == 200, r.text
        put = requests.put(
            f"{companion_url}/v1/config/template",
            params={"id": "c15_tpl_probe", "dry_run": "false"},
            data="unique_id: c15_tpl_probe\nname: C15 Tpl Probe\nstate: '2'\n",
            headers=auth_headers,
            timeout=60,
        )
        assert put.status_code == 200 and put.json().get("reloaded") is True, put.text
        state = _state(ha_url, ha_token, "sensor.c15_tpl_probe")
        assert state is not None and state["state"] == "2", f"HA did not pick up the edit: {state}"

    def test_an_automation_resolves_by_every_form_through_every_verb(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        """D-26 live: the merge-dir member is read by id, alias and entity_id; updated; deleted by entity_id."""
        for reference in ("c15_ml_probe", "C15 ML Probe", "automation.c15_ml_probe"):
            r = _get(companion_url, auth_headers, "/v1/config/automation", id=reference)
            assert r.status_code == 200, f"{reference}: {r.text}"
            assert r.json()["id"] == "c15_ml_probe", f"{reference}: the answer's id is the config id"

        put = requests.put(
            f"{companion_url}/v1/config/automation",
            params={"id": "automation.c15_ml_probe", "dry_run": "false"},
            data="id: c15_ml_probe\nalias: C15 ML Renamed\ntrigger: []\naction: []\n",
            headers=auth_headers,
            timeout=60,
        )
        assert put.status_code == 200 and put.json().get("reloaded") is True, put.text
        assert "C15 ML Renamed" in (_read_config_file(companion_url, auth_headers, ML_FILE) or "")
        state = _state(ha_url, ha_token, "automation.c15_ml_probe")
        assert state is not None and state["attributes"].get("friendly_name") == "C15 ML Renamed", state

        delete = requests.delete(
            f"{companion_url}/v1/config/automation",
            params={"id": "automation.c15_ml_probe"},
            headers=auth_headers,
            timeout=60,
        )
        assert delete.status_code == 200 and delete.json().get("reloaded") is True, delete.text
        assert "c15_ml_probe" not in (_read_config_file(companion_url, auth_headers, ML_FILE) or "")
        assert not _entity_is_live(ha_url, ha_token, "automation.c15_ml_probe")
