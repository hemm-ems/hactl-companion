"""Integration tests — live endpoints against real HA Core + companion Docker stack."""

from __future__ import annotations

import contextlib
import json
import re
import subprocess
import time
from collections.abc import Iterator
from typing import Any

import pytest
import requests


class TestStatus:
    """Integration tests for GET /v1/status."""

    def test_status_returns_200(self, companion_url: str) -> None:
        r = requests.get(f"{companion_url}/v1/status", timeout=10)
        assert r.status_code == 200

    def test_status_no_auth_required(self, companion_url: str) -> None:
        """Status is auth-exempt, same as health."""
        r = requests.get(f"{companion_url}/v1/status", timeout=10)
        assert r.status_code == 200

    def test_status_has_required_fields(self, companion_url: str) -> None:
        r = requests.get(f"{companion_url}/v1/status", timeout=10)
        data = r.json()
        for field in (
            "version",
            "supervisor_reachable",
            "has_ha_cli",
            "config_writable",
            "ingress_active",
            "auth_mode",
        ):
            assert field in data, f"missing: {field}"

    def test_status_response_matches_spec_fields(self, companion_url: str) -> None:
        """Response keys must be exactly the fields declared in the OpenAPI spec — no extras, no missing."""
        r = requests.get(f"{companion_url}/v1/status", timeout=10)
        data = r.json()
        expected = {"version", "supervisor_reachable", "has_ha_cli", "config_writable", "ingress_active", "auth_mode"}
        assert set(data.keys()) == expected, f"unexpected keys in /v1/status response: {set(data.keys()) ^ expected}"

    def test_status_supervisor_token_present_in_stack(self, companion_url: str) -> None:
        """Integration stack sets SUPERVISOR_TOKEN, so supervisor_reachable must be True."""
        r = requests.get(f"{companion_url}/v1/status", timeout=10)
        data = r.json()
        assert data["supervisor_reachable"] is True


class TestRoot:
    def test_root_ok(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        r = requests.get(f"{companion_url}/", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        assert "hactl-companion" in r.text

    def test_root_multiple_slashes(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """Regression: GET //// must not 404 — normalize_path_middleware must fire in Docker."""
        r = requests.get(f"{companion_url}////", headers=auth_headers, timeout=10)
        assert r.status_code == 200


class TestHealth:
    def test_health_ok(self, companion_url: str) -> None:
        r = requests.get(f"{companion_url}/v1/health", timeout=10)
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "ok"
        assert "version" in data

    def test_health_no_auth_required(self, companion_url: str) -> None:
        r = requests.get(f"{companion_url}/v1/health", timeout=10)
        assert r.status_code == 200


class TestConfigRead:
    """Tests that read /config — requires HA to have written its initial files."""

    def test_list_files(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(f"{companion_url}/v1/config/files", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        files = r.json()["files"]
        assert isinstance(files, list)
        assert len(files) > 0
        # HA Core always creates configuration.yaml
        assert any("configuration" in f for f in files)

    def test_list_files_excludes_secrets(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        r = requests.get(f"{companion_url}/v1/config/files", headers=auth_headers, timeout=10)
        files = r.json()["files"]
        assert "secrets.yaml" not in files

    def test_read_configuration_yaml(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["path"] == "configuration.yaml"
        assert len(data["content"]) > 0

    def test_read_nonexistent_file(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "does_not_exist.yaml"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 404

    def test_path_traversal_rejected(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "../etc/passwd"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 400

    def test_secrets_yaml_denied(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "secrets.yaml"},
            headers=auth_headers,
            timeout=10,
        )
        # 403 if the file exists, 403 either way (deny-list checked before existence)
        assert r.status_code == 403

    def test_storage_config_entries_denied(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """`.storage/core.config_entries` is real on this instance (onboarding
        writes it) and, before the pathguard fix, was readable — cleartext
        integration credentials — through this exact route."""
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": ".storage/core.config_entries", "resolve": "false"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 403

    def test_storage_never_listed(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(f"{companion_url}/v1/config/files", headers=auth_headers, timeout=10)
        files = r.json()["files"]
        assert not any(".storage" in f for f in files)


class TestConfigWrite:
    """Tests that write to /config via the companion."""

    def test_dry_run_no_changes(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        # Read current content
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml"},
            headers=auth_headers,
            timeout=10,
        )
        content = r.json()["content"]

        # Dry-run with same content → empty diff
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml", "dry_run": "true"},
            data=content,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        assert r.json()["status"] == "dry_run"

    def test_write_new_file(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        yaml_content = "integration_test:\n  key: value\n"

        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "test-integration.yaml", "dry_run": "false"},
            data=yaml_content,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["status"] == "applied"
        # A brand-new file has nothing to back up, so no backup is reported.
        assert "backup" not in data

        # Verify the file is now readable
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "test-integration.yaml"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        assert "integration_test" in r.json()["content"]

        # Overwriting the now-existing file DOES produce a backup.
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "test-integration.yaml", "dry_run": "false"},
            data="integration_test:\n  key: value2\n",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        overwrite = r.json()
        assert overwrite["status"] == "applied"
        assert "backup" in overwrite

    def test_write_path_traversal_rejected(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "../etc/evil.yaml", "dry_run": "false"},
            data="evil: true\n",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 400

    def test_write_storage_denied(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        """The write route refuses `.storage` too — a guard on the read routes
        alone would leave the write side able to plant a file HA's own state
        machinery would then read back as its own. A harmless, never-before-seen
        key, deliberately not `core.config_entries` — this must never touch the
        real HA state the rest of the suite depends on, guard or no guard."""
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": ".storage/hactl_integration_probe", "dry_run": "false"},
            data="evil: true\n",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 403

    def test_write_invalid_yaml_rejected(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "bad.yaml", "dry_run": "false"},
            data=": invalid:\n  - :\n  [broken",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 400


class TestRefReplace:
    """Real cross-file literal scan + replace against the live /config volume.

    A mock can't prove the file on disk was actually rewritten, so this drives
    the whole path: seed a reference into automations.yaml (already in HA's
    default !include graph), scan for it, dry-run (must not write), then apply
    (must write) — verifying every step by reading the file back through the
    companion. Uses a unique literal so it never collides with other tests.
    """

    STALE = "binary_sensor.refscan_probe_stale"
    FRESH = "binary_sensor.refscan_probe_fresh"
    _SEED = (
        "- id: refscan_probe\n"
        "  alias: refscan probe\n"
        "  trigger:\n"
        "    - platform: state\n"
        f"      entity_id: {STALE}\n"
        "  action:\n"
        '    - delay: "00:00:01"\n'
    )

    def _read(self, companion_url: str, auth_headers: dict[str, str]) -> str:
        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "automations.yaml", "resolve": "false"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, r.text
        return r.json()["content"]

    def _seed(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "automations.yaml", "dry_run": "false"},
            data=self._SEED,
            headers=auth_headers,
            timeout=15,
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "applied"

    def test_scan_dry_run_then_apply(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        self._seed(companion_url, auth_headers)

        # Scan finds the literal in the file it actually lives in.
        r = requests.get(
            f"{companion_url}/v1/ref/scan",
            params={"target": self.STALE},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, r.text
        hits = r.json()["hits"]
        assert {"location": "automations.yaml", "path": "[0].trigger[0].entity_id", "matched_value": self.STALE} in hits

        # Dry-run reports the change but must not touch the file.
        r = requests.post(
            f"{companion_url}/v1/ref/replace",
            json={"old": self.STALE, "new": self.FRESH, "dry_run": True},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "dry_run"
        assert {
            "location": "automations.yaml",
            "path": "[0].trigger[0].entity_id",
            "before": self.STALE,
            "after": self.FRESH,
        } in body["changes"]
        assert self.STALE in self._read(companion_url, auth_headers)

        # Apply actually rewrites the on-disk file.
        r = requests.post(
            f"{companion_url}/v1/ref/replace",
            json={"old": self.STALE, "new": self.FRESH, "dry_run": False},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "applied"

        after = self._read(companion_url, auth_headers)
        assert self.FRESH in after
        assert self.STALE not in after

    def test_entities_enumerates_seeded_reference(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        # Self-contained: re-seed so this passes regardless of test order.
        self._seed(companion_url, auth_headers)

        r = requests.get(f"{companion_url}/v1/ref/entities", headers=auth_headers, timeout=10)
        assert r.status_code == 200, r.text
        values = {e["matched_value"] for e in r.json()["entities"]}
        assert self.STALE in values, f"{self.STALE} not enumerated; got {sorted(values)}"

    SPLICE_OLD = "binary_sensor.refsplice_probe_old"
    SPLICE_NEW = "binary_sensor.refsplice_probe_new"
    _HAND_MAINTAINED = f"""\
# Hand-maintained automations. A rename must not reformat them.
- id: refsplice_door
  alias: Refsplice Door
  trigger:
      - platform: state
        entity_id: {SPLICE_OLD}   # the door contact
  action:
      - service: persistent_notification.create
        data:
          message: Door:{{{{ states('{SPLICE_OLD}') }}}}:{{{{states.input_number.posclock_speed.state|int}}}}:tail
  mode: single

# Unrelated, and must come back byte for byte.
- id: refsplice_unrelated
  alias: Refsplice Unrelated
  description: |-
    Alle Phasen mit water=high und fan=high;
    zweiter Absatz bleibt erhalten.
  trigger:
      - platform: state
        entity_id: input_boolean.refsplice_other
  action: []
  mode: single
# dangling comment at end of file
"""

    def test_apply_changes_only_the_token_lines_and_ha_still_loads_the_file(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """C-14 for `ref replace` (#88): a byte diff, then HA's own reading of the result.

        The byte diff is the test of the defect. The old writer produced a file
        that parsed identically, so only the bytes show the difference. HA's
        verdict is the other half: a splice that keeps every byte but yields a
        file HA reads differently would pass the diff and still be wrong.
        """
        original = _read_config_file(companion_url, auth_headers, "automations.yaml")
        try:
            assert (
                _write_config_file(companion_url, auth_headers, "automations.yaml", self._HAND_MAINTAINED).status_code
                == 200
            )
            before = _read_config_file(companion_url, auth_headers, "automations.yaml")
            assert before == self._HAND_MAINTAINED

            r = requests.post(
                f"{companion_url}/v1/ref/replace",
                json={"old": self.SPLICE_OLD, "new": self.SPLICE_NEW, "dry_run": False},
                headers=auth_headers,
                timeout=30,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["status"] == "applied", body
            mine = [c for c in body["changes"] if c["location"] == "automations.yaml"]
            assert [c["path"] for c in mine] == ["[0].action[0].data.message", "[0].trigger[0].entity_id"], body
            assert not any("reformatted" in c for c in mine), f"fell back to a whole-file re-serialization: {body}"

            after = _read_config_file(companion_url, auth_headers, "automations.yaml")
            assert after == before.replace(self.SPLICE_OLD, self.SPLICE_NEW), (
                "bytes outside the two token occurrences changed"
            )

            check = requests.post(
                f"{ha_url}/api/config/core/check_config",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=90,
            )
            assert check.status_code == 200, check.text
            assert check.json()["result"] == "valid", check.json()
            _reload_automations(ha_url, ha_token)
            loaded = requests.get(
                f"{ha_url}/api/config/automation/config/refsplice_door",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=15,
            )
            assert loaded.status_code == 200, loaded.text
            trigger = loaded.json()["trigger"][0]
            assert trigger["entity_id"] == self.SPLICE_NEW, f"HA reads the spliced file differently: {trigger}"
        finally:
            if original is not None:
                _write_config_file(companion_url, auth_headers, "automations.yaml", original)


class TestHaReload:
    """Integration tests for POST /v1/ha/reload/{domain} against real HA.

    This stack wires CORE_API_URL + a real onboarding-issued token (see
    conftest.py's compose_up) so these calls hit real HA instead of the
    unreachable Supervisor proxy — the 502-on-unreachable-core-API fallback
    itself is covered at the unit level (tests/test_ha.py).
    """

    def test_reload_invalid_domain(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.post(f"{companion_url}/v1/ha/reload/evil_domain", headers=auth_headers, timeout=10)
        assert r.status_code == 400

    def test_reload_automation_succeeds(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        r = requests.post(f"{companion_url}/v1/ha/reload/automation", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


class TestAutomationsCRUD:
    """Integration tests for automation CRUD endpoints."""

    def test_create_and_list_automation(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        # First write an automations.yaml so endpoints work
        automations_yaml = """- id: integ_test_auto_1
  alias: Integration Test Auto
  trigger:
    - platform: time
      at: "12:00:00"
  action:
    - service: light.turn_on
"""
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "automations.yaml", "dry_run": "false"},
            data=automations_yaml,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200

        # List automations
        r = requests.get(f"{companion_url}/v1/config/automations", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        data = r.json()
        assert "automations" in data
        assert len(data["automations"]) >= 1

    def test_get_automation_by_id(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/automation",
            params={"id": "integ_test_auto_1"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["id"] == "integ_test_auto_1"
        assert "content" in data

    def test_create_and_delete_by_alias(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """HA derives entity_id from alias, not config id — deleting by the
        display identifier (alias) must still remove the config entry and
        the live entity, not just 404."""
        alias = "Integration Test Alias Delete Case"
        body = f"""id: integ_test_auto_alias_case
alias: {alias}
trigger:
  - platform: time
    at: "13:00:00"
action:
  - service: light.turn_on
"""
        r = requests.post(
            f"{companion_url}/v1/config/automation",
            data=body,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 201
        data = r.json()
        assert data["id"] == "integ_test_auto_alias_case"
        assert data["reloaded"] is True
        assert data["entity_id"], "expected HA to confirm a live entity_id for the new automation"
        assert data["entity_id"] != data["id"], "HA derives entity_id from alias, not id"

        # Delete by alias — the display identifier — not the config id.
        r = requests.delete(
            f"{companion_url}/v1/config/automation",
            params={"id": alias},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200

        r = requests.get(
            f"{companion_url}/v1/config/automation",
            params={"id": "integ_test_auto_alias_case"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 404

        r = requests.get(f"{companion_url}/v1/config/automations", headers=auth_headers, timeout=10)
        ids = [a["id"] for a in r.json()["automations"]]
        assert "integ_test_auto_alias_case" not in ids


class TestHelpersCRUD:
    """Integration tests for helper CRUD — asserts real HA entity materialization."""

    def test_create_helper_materializes_live_entity(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        # HA's default onboarding config doesn't wire up helper domains via
        # YAML — create the backing file, then add the !include ourselves.
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "input_boolean.yaml", "dry_run": "false"},
            data="# managed by hactl integration test\n",
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200

        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml", "resolve": "false"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        base_config = r.json()["content"]
        if "input_boolean:" not in base_config:
            new_config = base_config.rstrip("\n") + "\ninput_boolean: !include input_boolean.yaml\n"
            r = requests.put(
                f"{companion_url}/v1/config/file",
                params={"path": "configuration.yaml", "dry_run": "false"},
                data=new_config,
                headers=auth_headers,
                timeout=10,
            )
            assert r.status_code == 200

        body = "integ_test_toggle:\n  name: Integration Test Toggle\n"
        r = requests.post(
            f"{companion_url}/v1/config/helper",
            params={"domain": "input_boolean"},
            data=body,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 201
        data = r.json()
        assert data["id"] == "integ_test_toggle"
        assert data["entity_id"] == "input_boolean.integ_test_toggle"
        assert data["reloaded"] is True
        assert data["entity_created"] is True


class TestScriptsCRUD:
    """Integration tests for script CRUD endpoints."""

    def test_create_script_materializes_live_entity(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """HA's default onboarding config already wires `script:`, so — unlike
        helper/template — this needs no `!include` setup. entity_id is
        predictable (`script.<id>`, the mapping key the write filed under),
        proven live rather than merely returned: HA is asked directly whether
        the entity actually exists."""
        body = "integ_test_script_verify:\n  alias: Integration Verify Script\n  sequence: []\n"
        r = requests.post(
            f"{companion_url}/v1/config/script",
            data=body,
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=15,
        )
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["id"] == "integ_test_script_verify"
        assert data["entity_id"] == "script.integ_test_script_verify"
        assert data["reloaded"] is True
        assert data["entity_created"] is True

    def test_create_and_list_scripts(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        scripts_yaml = """integ_test_script:
  alias: Integration Test Script
  mode: single
  sequence:
    - service: light.turn_on
"""
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "scripts.yaml", "dry_run": "false"},
            data=scripts_yaml,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200

        r = requests.get(f"{companion_url}/v1/config/scripts", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        data = r.json()
        assert "scripts" in data
        assert len(data["scripts"]) >= 1

    def test_get_script_by_id(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/script",
            params={"id": "integ_test_script"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["id"] == "integ_test_script"


class TestTemplatesCRUD:
    """Integration tests for template CRUD endpoints."""

    def test_create_and_list_templates(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        templates_yaml = """- sensor:
    - name: "Integration Test Sensor"
      unique_id: integ_test_tpl_1
      state: "{{ 42 }}"
"""
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "template.yaml", "dry_run": "false"},
            data=templates_yaml,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200

        r = requests.get(f"{companion_url}/v1/config/templates", headers=auth_headers, timeout=10)
        assert r.status_code == 200
        data = r.json()
        assert "templates" in data
        assert len(data["templates"]) >= 1

    def test_get_template_by_id(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        r = requests.get(
            f"{companion_url}/v1/config/template",
            params={"id": "integ_test_tpl_1"},
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        data = r.json()
        assert data["unique_id"] == "integ_test_tpl_1"

    def test_create_template_reports_the_live_state_resolved_entity(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None, ha_url: str, ha_token: str
    ) -> None:
        """Unlike helper/script, a template entity_id cannot be predicted from
        unique_id (HA derives it from `name`) — proven here by NOT predicting
        it: the `entity_id` this create reports is read back from the
        response and independently confirmed live against HA, the same
        match `_poll_template_entity` performs (live states, NOT the entity
        registry — see decisions.md D-3, which this test reproduced live: the
        registry-reading first version of this poll failed here, red, because
        `.storage/core.entity_registry`'s on-disk write lagged the entity's
        own live state by roughly ten seconds).
        """
        # `template:` is not wired by HA's default onboarding config —
        # ensure it is, the same way test_create_non_sensor_block_full_crud
        # does, independently of whichever sibling test ran first. Wiring a
        # brand-new top-level domain into configuration.yaml is not enough on
        # its own: HA only registers `template.reload` as a callable service
        # when it boots having already read the key, so a restart is required
        # before the create below can see `reloaded: true` for real (measured
        # live: the reload otherwise 400s "Service not found", every time).
        base_config = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml", "resolve": "false"},
            headers=auth_headers,
            timeout=10,
        ).json()["content"]
        if "template:" not in base_config:
            seed = (
                '- sensor:\n    - name: "Integ Tpl Restart Seed"\n      '
                'unique_id: integ_tpl_restart_seed\n      state: "{{ 1 }}"\n'
            )
            r = requests.put(
                f"{companion_url}/v1/config/file",
                params={"path": "template.yaml", "dry_run": "false"},
                data=seed,
                headers=auth_headers,
                timeout=10,
            )
            assert r.status_code == 200

            new_config = base_config.rstrip("\n") + "\ntemplate: !include template.yaml\n"
            r = requests.put(
                f"{companion_url}/v1/config/file",
                params={"path": "configuration.yaml", "dry_run": "false"},
                data=new_config,
                headers=auth_headers,
                timeout=10,
            )
            assert r.status_code == 200

            _restart_ha_core(ha_url, ha_token, "sensor.integ_tpl_restart_seed", "1")

        body = 'name: "Integ Entity Verify"\nunique_id: integ_entity_verify\nstate: "{{ 7 }}"\n'
        r = requests.post(
            f"{companion_url}/v1/config/template?domain=sensor",
            data=body,
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=15,
        )
        assert r.status_code == 201, r.text
        data = r.json()
        assert data["reloaded"] is True
        assert data["unique_id"] == "integ_entity_verify"
        assert len(data["entities"]) == 1
        entity = data["entities"][0]
        assert entity["unique_id"] == "integ_entity_verify"
        assert entity["domain"] == "sensor"
        assert entity["created"] is True
        entity_id = entity["entity_id"]
        assert entity_id is not None
        assert _entity_is_live(ha_url, ha_token, entity_id)

    def test_create_non_sensor_block_full_crud(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None, ha_url: str, ha_token: str
    ) -> None:
        """A non-sensor domain (number) block: create -> HA-validated -> get/list -> delete.

        Proves Option C end-to-end against real HA: the block (with a verbatim
        ``set_value`` action template) is accepted by HA as valid config, and the
        domain-agnostic extraction makes the number entity visible to get/list/delete.

        Note: the companion's per-write ``template.reload`` reports ``reloaded=False``
        in this harness only because HA boots without any ``template:`` config, so
        the ``template.reload`` service is never registered (and can't be reloaded
        into existence without a restart) — a test-stack quirk, identical for the
        existing sensor path, not a real-world issue. HA validity is therefore
        asserted via ``check_config`` rather than the reload flag.
        """
        ha_hdr = {"Authorization": f"Bearer {ha_token}"}
        # Wire template.yaml into HA's config (default onboarding doesn't) so
        # check_config actually validates the file we write.
        seed = '- sensor:\n    - name: Seed\n      unique_id: integ_seed_tpl\n      state: "{{ 1 }}"\n'
        r = requests.put(
            f"{companion_url}/v1/config/file",
            params={"path": "template.yaml", "dry_run": "false"},
            data=seed,
            headers=auth_headers,
            timeout=10,
        )
        assert r.status_code == 200
        base_config = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "configuration.yaml", "resolve": "false"},
            headers=auth_headers,
            timeout=10,
        ).json()["content"]
        if "template:" not in base_config:
            new_config = base_config.rstrip("\n") + "\ntemplate: !include template.yaml\n"
            r = requests.put(
                f"{companion_url}/v1/config/file",
                params={"path": "configuration.yaml", "dry_run": "false"},
                data=new_config,
                headers=auth_headers,
                timeout=10,
            )
            assert r.status_code == 200

        number_block = """number:
  - name: "Integration Test Number"
    unique_id: integ_test_num
    state: "{{ 5 }}"
    set_value:
      - service: input_number.set_value
        target: {entity_id: input_number.integ_backing}
        data: {value: "{{ value }}"}
"""
        r = requests.post(
            f"{companion_url}/v1/config/template",
            data=number_block,
            headers={**auth_headers, "Content-Type": "text/plain"},
            timeout=15,
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["unique_id"] == "integ_test_num"
        assert "reloaded" in body  # field returned; value is harness-dependent (see docstring)

        # HA accepts the number template (verbatim action template included).
        chk = requests.post(f"{ha_url}/api/config/core/check_config", headers=ha_hdr, json={}, timeout=30)
        assert chk.status_code == 200, chk.text
        assert chk.json()["result"] == "valid", chk.text

        # Domain-agnostic extraction: the number entity is visible to get + list.
        got = requests.get(
            f"{companion_url}/v1/config/template",
            params={"id": "integ_test_num"},
            headers=auth_headers,
            timeout=10,
        )
        assert got.status_code == 200
        assert "set_value" in got.json()["content"]
        listed = requests.get(f"{companion_url}/v1/config/templates", headers=auth_headers, timeout=10).json()
        by_uid = {t["unique_id"]: t["domain"] for t in listed["templates"]}
        assert by_uid.get("integ_test_num") == "number"

        # Delete addressing works for a non-sensor domain.
        deleted = requests.delete(
            f"{companion_url}/v1/config/template",
            params={"id": "integ_test_num"},
            headers=auth_headers,
            timeout=15,
        )
        assert deleted.status_code == 200
        gone = requests.get(
            f"{companion_url}/v1/config/template",
            params={"id": "integ_test_num"},
            headers=auth_headers,
            timeout=10,
        )
        assert gone.status_code == 404


# --- C-13: a create never joins a block it did not write --------------------

# One user-owned block: a good sensor and, beside it, an entry HA will reject.
ISOLATION_USER_BLOCK = """\
- sensor:
    - name: Hactl Iso Neighbour
      unique_id: hactl_iso_neighbour
      state: "{{ 11 }}"
    - name: Hactl Iso Poison
      unique_id: hactl_iso_poison
      state: "{{ 1 }}"
      device_class: not_a_real_device_class
"""
ISOLATION_CREATED_ITEM = 'name: Hactl Iso Created\nunique_id: hactl_iso_created\nstate: "{{ 42 }}"\n'
ISOLATION_NEIGHBOUR = "sensor.hactl_iso_neighbour"
ISOLATION_CREATED = "sensor.hactl_iso_created"


def _restart_ha_core(ha_url: str, ha_token: str, settle_entity: str, settle_state: str, timeout: int = 300) -> None:
    """Restart HA Core in place, then wait for ``settle_entity`` to render.

    In place — the service call, not ``docker restart``: recreating the
    container re-randomises the published host port (measured: 54897 → 54920),
    and every later test in the session resolves HA through the session-scoped
    ``ha_url`` that was computed once, at compose time.

    A restart, rather than ``template.reload``, because a freshly onboarded HA
    has no ``template:`` configured, so the service does not exist yet and
    cannot be reloaded into existence. That is also what makes the wait
    self-synchronising: no template entity can exist until HA has come back up
    having read template.yaml, so the pre-restart process cannot satisfy this
    poll. Measured at ~6s locally.

    Both ends wait for HA's core state to be ``RUNNING``. A restart requested
    while HA is still starting (``/api/config`` state ``NOT_RUNNING``) answers
    200 and is silently dropped — measured 2026-10-30 on the integration
    stack: no downtime, the old process simply carries on. The settle entity
    renders while HA is still starting, so returning on it alone handed the
    next restart-using test a HA that would swallow its restart; that test
    then timed out with ``last seen: None`` on both CI lanes and locally.
    """
    hdr = {"Authorization": f"Bearer {ha_token}"}
    _wait_for_core_running(ha_url, hdr, timeout)
    r = requests.post(f"{ha_url}/api/services/homeassistant/restart", headers=hdr, json={}, timeout=90)
    assert r.status_code == 200, f"homeassistant.restart failed: {r.status_code} {r.text}"

    deadline = time.monotonic() + timeout
    last: str | None = None
    while time.monotonic() < deadline:
        try:
            s = requests.get(f"{ha_url}/api/states/{settle_entity}", headers=hdr, timeout=5)
            if s.status_code == 200:
                last = s.json()["state"]
                if last == settle_state:
                    _wait_for_core_running(ha_url, hdr, max(1.0, deadline - time.monotonic()))
                    return
        except requests.RequestException:
            pass
        time.sleep(2)
    raise AssertionError(f"{settle_entity} never reached {settle_state!r} after the restart (last seen: {last!r})")


def _wait_for_core_running(ha_url: str, hdr: dict[str, str], timeout: float) -> None:
    """Block until HA reports core state ``RUNNING`` — the only state that honours a restart."""
    deadline = time.monotonic() + timeout
    state: str | None = None
    while time.monotonic() < deadline:
        try:
            state = requests.get(f"{ha_url}/api/config", headers=hdr, timeout=5).json().get("state")
            if state == "RUNNING":
                return
        except (requests.RequestException, ValueError):
            pass
        time.sleep(1)
    raise AssertionError(f"HA core never reached RUNNING (last state: {state!r})")


class TestTemplateBlockIsolation:
    """C-13, with HA supplying both halves: the hazard and the protection."""

    def test_a_created_entry_survives_a_poisoned_neighbouring_block(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """The create's placement decision, measured where it actually matters.

        HA's unit of rejection is the whole top-level list item: one entity that
        fails validation takes its valid siblings with it. So this seeds a
        user-owned ``- sensor:`` block holding a good sensor *and* a bad one,
        creates an entry through the route, and asks HA what survived.

        Against the old behaviour the created entry was appended into that first
        existing block and went down with it — which is the live-fire P1: a bad
        payload could dark production sensors it had merely been filed next to.
        Against the current behaviour it is in a list item of its own and comes
        up, which simultaneously proves the premise the fix rests on (HA is
        perfectly happy with several top-level items declaring the same domain).

        The neighbour is asserted *dead* on purpose. Without it the test would
        still pass if HA had quietly started tolerating the bad entry, and it
        would be proving nothing at all.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        try:
            # File first, include second: wiring an `!include` at a file that is
            # not there yet fails HA's check_config, and C-6 then rolls the
            # configuration.yaml write back — which made this test pass only
            # when an earlier test happened to have created template.yaml.
            r = _write_config_file(companion_url, auth_headers, "template.yaml", ISOLATION_USER_BLOCK)
            assert r.status_code == 200, r.text

            if "template:" not in original:
                wired = original.rstrip("\n") + "\ntemplate: !include template.yaml\n"
                assert _write_config_file(companion_url, auth_headers, "configuration.yaml", wired).status_code == 200

            created = requests.post(
                f"{companion_url}/v1/config/template",
                params={"domain": "sensor"},
                data=ISOLATION_CREATED_ITEM,
                headers={**auth_headers, "Content-Type": "text/plain"},
                timeout=60,
            )
            assert created.status_code == 201, created.text

            # The user's bytes, unchanged and still first — the create appended.
            after = _read_config_file(companion_url, auth_headers, "template.yaml")
            assert after is not None
            assert after.startswith(ISOLATION_USER_BLOCK), (
                f"the create rewrote the user's block instead of appending after it:\n{after}"
            )
            assert "hactl_iso_created" in after

            # Recorded, not incidental: HA's config check does NOT see this.
            # A pre-write validity gate built on check_config would wave through
            # exactly the payload that darks a block, which is why there isn't
            # one. If this ever starts failing, HA has become able to answer the
            # question early and the gate becomes worth building.
            chk = requests.post(
                f"{ha_url}/api/config/core/check_config",
                headers={"Authorization": f"Bearer {ha_token}"},
                json={},
                timeout=120,
            )
            assert chk.status_code == 200, chk.text
            assert chk.json()["result"] == "valid", (
                "check_config now reports the invalid template entity — a pre-write gate has become "
                f"feasible and should be reconsidered: {chk.text}"
            )

            _restart_ha_core(ha_url, ha_token, ISOLATION_CREATED, "42")

            assert _entity_is_live(ha_url, ha_token, ISOLATION_CREATED), (
                "the created entry did not come up — either it was filed into the poisoned block, or HA "
                "has stopped accepting several top-level items for one domain (the premise of the fix)"
            )
            assert not _entity_is_live(ha_url, ha_token, ISOLATION_NEIGHBOUR), (
                f"{ISOLATION_NEIGHBOUR} is loaded despite an invalid sibling in its block — HA no longer "
                "drops the whole top-level item, so this test can no longer show what it claims to show"
            )
        finally:
            _write_config_file(
                companion_url,
                auth_headers,
                "template.yaml",
                '- sensor:\n    - name: Iso Cleanup\n      unique_id: hactl_iso_cleanup\n      state: "{{ 1 }}"\n',
            )
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)


def _container_logs(container_name: str) -> str:
    result = subprocess.run(
        ["docker", "logs", container_name],
        capture_output=True,
        text=True,
        timeout=10,
    )
    return result.stdout + result.stderr


class TestStartupLogs:
    """Verify that the companion logs key diagnostic info at startup."""

    def test_version_logged(self, compose_up: dict[str, str]) -> None:
        logs = _container_logs("companion-integration")
        assert "hactl-companion v" in logs, f"version not in startup logs:\n{logs[:500]}"

    def test_supervisor_token_status_logged(self, compose_up: dict[str, str]) -> None:
        logs = _container_logs("companion-integration")
        assert "supervisor token:" in logs, f"supervisor token status not in startup logs:\n{logs[:500]}"
        # In the integration stack SUPERVISOR_TOKEN is set, so it should say "present"
        assert "present" in logs, f"expected 'present' in logs:\n{logs[:500]}"


class TestAccessLogMiddleware:
    """Verify that the access log middleware emits entries for each request."""

    def test_successful_request_logged(
        self, compose_up: dict[str, str], auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        # Make a request and give the log a moment to flush
        requests.get(
            f"{compose_up['companion_url']}/v1/config/files",
            headers=auth_headers,
            timeout=10,
        )
        time.sleep(0.2)
        logs = _container_logs("companion-integration")
        assert "GET /v1/config/files" in logs, f"access log entry not found:\n{logs[-1000:]}"
        assert "status=200" in logs, f"status=200 not in access logs:\n{logs[-1000:]}"

    def test_auth_mode_bearer_logged(
        self, compose_up: dict[str, str], auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        requests.get(
            f"{compose_up['companion_url']}/v1/config/files",
            headers=auth_headers,
            timeout=10,
        )
        time.sleep(0.2)
        logs = _container_logs("companion-integration")
        assert "auth=bearer" in logs, f"auth=bearer not in access logs:\n{logs[-1000:]}"

    def test_spoofed_ingress_logged_as_bearer(self, compose_up: dict[str, str], _ha_ready: None) -> None:
        """A spoofed X-Ingress-Path from an untrusted source is treated as bearer auth and rejected.

        auth_mode reflects the decision actually taken, not the presence of the
        (client-controlled) header, so this request logs auth=bearer / status=401.
        """
        r = requests.get(
            f"{compose_up['companion_url']}/v1/config/files",
            headers={"X-Ingress-Path": "/api/hassio_ingress/test"},
            timeout=10,
        )
        assert r.status_code == 401
        time.sleep(0.2)
        logs = _container_logs("companion-integration")
        assert "auth=bearer" in logs, f"auth=bearer not in access logs:\n{logs[-1000:]}"

    def test_exempt_path_logged_as_none(self, compose_up: dict[str, str]) -> None:
        requests.get(f"{compose_up['companion_url']}/v1/health", timeout=10)
        time.sleep(0.2)
        logs = _container_logs("companion-integration")
        assert "auth=none" in logs, f"auth=none not in access logs:\n{logs[-1000:]}"

    def test_auth_failure_logged_at_warning(self, compose_up: dict[str, str]) -> None:
        requests.get(
            f"{compose_up['companion_url']}/v1/config/files",
            headers={"Authorization": "Bearer wrong-token"},
            timeout=10,
        )
        time.sleep(0.2)
        logs = _container_logs("companion-integration")
        assert "status=401" in logs, f"401 not logged:\n{logs[-1000:]}"


# ---------------------------------------------------------------------------
# C-10 / C-11 — include wiring and unknown include tags, against the live HA
# ---------------------------------------------------------------------------

WIRING_AUTOMATION_FILE = "automations_wiring_probe.yaml"
WIRING_AUTOMATION = "- id: hactl_wiring_probe\n  alias: Hactl Wiring Probe\n  trigger: []\n  action: []\n"
WIRING_ENTITY = "automation.hactl_wiring_probe"


def _read_config_file(companion_url: str, auth_headers: dict[str, str], path: str) -> str | None:
    """Raw (unresolved) content of a config file, or None if it does not exist."""
    r = requests.get(
        f"{companion_url}/v1/config/file",
        params={"path": path, "resolve": "false"},
        headers=auth_headers,
        timeout=15,
    )
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    return str(r.json()["content"])


def _write_config_file(companion_url: str, auth_headers: dict[str, str], path: str, content: str) -> requests.Response:
    return requests.put(
        f"{companion_url}/v1/config/file",
        params={"path": path, "dry_run": "false"},
        data=content,
        headers=auth_headers,
        timeout=60,
    )


def _strip_domain_keys(config_text: str, domain: str) -> str:
    """Remove every top-level `<domain>:` / `<domain> <label>:` line.

    Mirrors HA's own extract_domain_configs matching, so the resulting config is
    one where HA genuinely does not read the domain's file — not one where we
    merely removed the spelling we happened to think of.
    """
    key = re.compile(rf"^{re.escape(domain)}(| .+):")
    return "".join(line for line in config_text.splitlines(keepends=True) if not key.match(line))


def _entity_is_live(ha_url: str, ha_token: str, entity_id: str) -> bool:
    """Ask HA whether it currently has this entity loaded from config.

    Entity *presence* is not the answer. HA keeps a dropped entity in the entity
    registry and serves it back as a restored ghost — `state: unavailable` with
    a `restored: true` attribute — so a presence check reports "still there" for
    something HA has actually dropped. Which of the two shapes a dropped entity
    takes (absent, or ghost) depends only on whether it was ever registered
    before, so neither may count as loaded.
    """
    r = requests.get(f"{ha_url}/api/states/{entity_id}", headers={"Authorization": f"Bearer {ha_token}"}, timeout=15)
    if r.status_code != 200:
        return False
    state = r.json()
    return state["state"] != "unavailable" and not state.get("attributes", {}).get("restored")


def _automation_is_loaded(ha_url: str, ha_token: str, entity_id: str) -> bool:
    """Whether HA currently has this automation loaded (see :func:`_entity_is_live`)."""
    return _entity_is_live(ha_url, ha_token, entity_id)


def _reload_automations(ha_url: str, ha_token: str) -> None:
    r = requests.post(
        f"{ha_url}/api/services/automation/reload",
        headers={"Authorization": f"Bearer {ha_token}"},
        json={},
        timeout=90,
    )
    assert r.status_code == 200, f"automation.reload failed: {r.status_code} {r.text}"
    time.sleep(2)


class TestIncludeWiring:
    """C-10: HA reads a file because configuration.yaml includes it — never because of its name."""

    def test_labelled_domain_key_is_live_config(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """Both halves of D46, with HA as the oracle and the backing file never touched.

        The same bytes sit in `automations_wiring_probe.yaml` throughout. Only
        the `!include` in configuration.yaml changes, and HA's answer changes
        with it: the automation is loaded while the key is there and dropped
        when it is gone. That is the whole premise of the wiring guard, measured
        instead of assumed.

        It also settles the guard's one non-obvious modelling choice — that
        `automation <label>:` is real configuration (HA's
        `extract_domain_configs` matches `^<domain>(| .+)$`), which is why
        `wiring.domain_keys` accepts it. A guard that refused a labelled key
        would break a documented split-automation layout.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert (
            _write_config_file(companion_url, auth_headers, WIRING_AUTOMATION_FILE, WIRING_AUTOMATION).status_code
            == 200
        )

        try:
            labelled = original.rstrip("\n") + f"\nautomation hactlprobe: !include {WIRING_AUTOMATION_FILE}\n"
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", labelled)
            assert r.status_code == 200, f"HA rejected a labelled domain key: {r.text}"
            _reload_automations(ha_url, ha_token)
            assert _automation_is_loaded(ha_url, ha_token, WIRING_ENTITY), (
                f"HA did not load {WIRING_ENTITY} from 'automation hactlprobe: !include ...' — if HA no longer "
                "honours labelled domain keys, wiring.domain_keys must stop accepting them"
            )

            before = _read_config_file(companion_url, auth_headers, WIRING_AUTOMATION_FILE)
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", original).status_code == 200
            _reload_automations(ha_url, ha_token)
            after = _read_config_file(companion_url, auth_headers, WIRING_AUTOMATION_FILE)

            assert before == after, "the backing file changed; this test only proves anything if it did not"
            assert not _automation_is_loaded(ha_url, ha_token, WIRING_ENTITY), (
                f"HA still has {WIRING_ENTITY} loaded with no '{WIRING_AUTOMATION_FILE}' include in "
                "configuration.yaml — the file, not the include, would then be what makes HA read it, and "
                "the whole wiring guard would be unnecessary"
            )
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _reload_automations(ha_url, ha_token)

    def test_create_refuses_until_the_include_exists(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """D46 end to end on a real instance, in both directions.

        HA's default onboarding configuration.yaml wires `automation:`,
        `script:` and `scene:` and nothing else — so a stock instance is exactly
        the D46 case for `template:`, and this route used to answer 201 for an
        entity that could never appear.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        seed = '- sensor:\n    - name: Wiring Seed\n      unique_id: hactl_wiring_seed\n      state: "{{ 1 }}"\n'
        assert _write_config_file(companion_url, auth_headers, "template.yaml", seed).status_code == 200

        body = 'name: "Wiring Probe"\nunique_id: hactl_wiring_probe_tpl\nstate: "{{ 1 }}"\n'
        post_kwargs = {
            "params": {"domain": "sensor"},
            "data": body,
            "headers": {**auth_headers, "Content-Type": "text/plain"},
            "timeout": 30,
        }

        try:
            unwired = _strip_domain_keys(original, "template")
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", unwired).status_code == 200

            before = _read_config_file(companion_url, auth_headers, "template.yaml")
            r = requests.post(f"{companion_url}/v1/config/template", **post_kwargs)  # type: ignore[arg-type]
            assert r.status_code == 400, (
                f"answered {r.status_code} with no 'template:' key in configuration.yaml — HA never reads "
                f"template.yaml on this instance, so the entity could not appear (D46): {r.text}"
            )
            assert "template" in r.json()["error"]["message"]
            assert _read_config_file(companion_url, auth_headers, "template.yaml") == before, (
                "refused the create but wrote to template.yaml anyway"
            )

            wired = unwired.rstrip("\n") + "\ntemplate: !include template.yaml\n"
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", wired).status_code == 200
            r = requests.post(f"{companion_url}/v1/config/template", **post_kwargs)  # type: ignore[arg-type]
            assert r.status_code == 201, f"guard refused a properly wired instance: {r.text}"
            assert r.json()["unique_id"] == "hactl_wiring_probe_tpl"
        finally:
            requests.delete(
                f"{companion_url}/v1/config/template",
                params={"id": "hactl_wiring_probe_tpl"},
                headers=auth_headers,
                timeout=30,
            )
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)

    def test_home_assistant_refuses_any_tag_outside_its_vocabulary(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """The premise behind C-11's tag enumeration, asked of HA rather than assumed.

        `yaml_resolver.INCLUDE_TAGS | PRESERVED_TAGS` is claimed to be HA's
        entire YAML vocabulary. If that is true, HA must refuse to load anything
        else — which makes an unknown tag a *forward*-compatibility signal (an
        HA newer than this build) rather than an exotic user config, and that is
        precisely why resolving it to nothing would be so convincing and so
        wrong.

        The write goes through `PUT /v1/config/file`, which applies, asks HA's
        check_config, and rolls back on invalid (C-6) — so HA's verdict comes
        back in the refusal and the file is left as it was.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None

        for tag in ("!my_custom_thing", "!include_dir_merge_flat"):
            r = _write_config_file(
                companion_url, auth_headers, "configuration.yaml", original.rstrip("\n") + f"\nprobe_key: {tag} x\n"
            )
            assert r.status_code == 400, f"HA accepted the unknown tag {tag}: {r.status_code} {r.text}"
            assert "could not determine a constructor" in r.text, (
                f"HA refused {tag} for some other reason than an unknown tag: {r.text}"
            )
            assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == original, (
                "C-6 rollback did not restore configuration.yaml"
            )

    def test_unknown_include_tag_is_refused_by_a_live_route(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """C-11 through the whole stack: 400 with the tag named, and the file still readable.

        The file is not referenced from configuration.yaml, so HA never parses
        it and this is the one shape an unknown tag can legitimately have on
        disk today.
        """
        assert (
            _write_config_file(
                companion_url, auth_headers, "probe_unknown_tag.yaml", "thing: !include_dir_merge_flat somewhere\n"
            ).status_code
            == 200
        )

        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "probe_unknown_tag.yaml", "resolve": "true"},
            headers=auth_headers,
            timeout=15,
        )
        assert r.status_code == 400, f"resolved an unimplemented include tag instead of refusing: {r.text}"
        assert "!include_dir_merge_flat" in r.json()["error"]["message"]

        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": "probe_unknown_tag.yaml", "resolve": "false"},
            headers=auth_headers,
            timeout=15,
        )
        assert r.status_code == 200, "the escape hatch must stay open for exactly the file we refuse to resolve"
        assert "!include_dir_merge_flat" in r.json()["content"]


# ---------------------------------------------------------------------------
# C-14: a single-entry write rewrites only that entry's bytes
# ---------------------------------------------------------------------------

# A hand-maintained file: a header comment, a comment that introduces the entry
# below it, long unwrapped Jinja lines and non-default sequence indentation.
# Every one of those is something a whole-document re-serialization rewrites.
SURGICAL_AUTOMATIONS = """\
# Hand-maintained automations. A tool must not eat this comment.
- id: surgical_first
  alias: Surgical First
  trigger:
      - platform: state
        entity_id: input_boolean.surgical_probe
  action:
      - service: persistent_notification.create
        data:
          message: JansPos:{{ states.input_number.posclock_jan.state }}:{{states.input_number.posclock_speed.state|int}}
  mode: single

# The middle entry is the one every write below names.
- id: surgical_middle
  alias: Surgical Middle
  trigger: []
  action: []
  mode: single

- id: surgical_last
  alias: Surgical Last
  description: |-
    Alle Phasen mit water=high und fan=high;
    zweiter Absatz bleibt erhalten.
  trigger: []
  action: []
  mode: single
# dangling comment at end of file
"""

_UNTOUCHED_LINES = (
    "# Hand-maintained automations. A tool must not eat this comment.\n",
    "          message: JansPos:{{ states.input_number.posclock_jan.state }}:"
    "{{states.input_number.posclock_speed.state|int}}\n",
    "      - platform: state\n",
    "  description: |-\n",
    "# dangling comment at end of file\n",
)


class TestSurgicalWrites:
    """C-14 against a real Home Assistant, and the boundary of what it can cover."""

    def test_single_entry_write_keeps_every_other_byte_and_ha_still_loads_the_file(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """One automation updated; the other two byte-identical; HA reads the result.

        Both halves are the test. Byte preservation alone would be satisfied by a
        writer that produces a file Home Assistant refuses — so HA is asked
        whether the spliced file is still valid configuration and whether the
        edited automation is actually live, rather than being trusted to be.

        The unit tier proves the splice against fixtures; this proves the file it
        produces is one HA accepts, which no amount of in-process testing can.
        """
        original = _read_config_file(companion_url, auth_headers, "automations.yaml")
        try:
            assert (
                _write_config_file(companion_url, auth_headers, "automations.yaml", SURGICAL_AUTOMATIONS).status_code
                == 200
            )
            before = _read_config_file(companion_url, auth_headers, "automations.yaml")
            assert before == SURGICAL_AUTOMATIONS

            r = requests.put(
                f"{companion_url}/v1/config/automation",
                params={"id": "surgical_middle", "dry_run": "false"},
                data="id: surgical_middle\nalias: Surgical Middle Renamed\ntrigger: []\naction: []\nmode: single\n",
                headers=auth_headers,
                timeout=60,
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert "reformatted" not in body, f"fell back to a whole-file re-serialization: {body}"
            assert body["reloaded"] is True, body

            after = _read_config_file(companion_url, auth_headers, "automations.yaml")
            assert after is not None
            assert "Surgical Middle Renamed" in after
            for line in _UNTOUCHED_LINES:
                assert line in after, f"a line outside the edited entry was rewritten: {line!r}"

            # HA's own verdict on the file this write produced.
            check = requests.post(
                f"{ha_url}/api/config/core/check_config",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=90,
            )
            assert check.status_code == 200, check.text
            assert check.json()["result"] == "valid", check.json()
            _reload_automations(ha_url, ha_token)
            assert _automation_is_loaded(ha_url, ha_token, "automation.surgical_middle_renamed"), (
                "HA did not load the automation from the spliced file"
            )
        finally:
            if original is not None:
                _write_config_file(companion_url, auth_headers, "automations.yaml", original)

    def test_home_assistants_own_config_api_reserializes_the_whole_file(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """The boundary: HA's `/api/config/automation/config/<id>` rewrites everything.

        This is not a defect in this service and it is not fixable here — it is
        recorded because it decides where the fix can reach. `hactl auto apply`
        and `auto rollback` post to this endpoint rather than to
        `PUT /v1/config/automation`, so they keep reformatting whole files until
        hactl is changed to route through the companion. Asserting HA's behaviour
        instead of describing it means the day HA stops doing this, the claim
        fails instead of quietly becoming folklore.
        """
        original = _read_config_file(companion_url, auth_headers, "automations.yaml")
        try:
            assert (
                _write_config_file(companion_url, auth_headers, "automations.yaml", SURGICAL_AUTOMATIONS).status_code
                == 200
            )

            r = requests.post(
                f"{ha_url}/api/config/automation/config/surgical_middle",
                headers={"Authorization": f"Bearer {ha_token}"},
                json={"alias": "Surgical Middle Via HA", "trigger": [], "action": [], "mode": "single"},
                timeout=60,
            )
            assert r.status_code == 200, r.text

            after = _read_config_file(companion_url, auth_headers, "automations.yaml")
            assert after is not None
            assert "Surgical Middle Via HA" in after, "HA did not apply the edit — the comparison below is vacuous"
            survivors = [line for line in _UNTOUCHED_LINES if line in after]
            assert not survivors, (
                "HA's config API preserved lines outside the edited entry — the premise of the note in "
                f"INVARIANTS.md C-14 no longer holds, survivors: {survivors}"
            )
        finally:
            if original is not None:
                _write_config_file(companion_url, auth_headers, "automations.yaml", original)


# ---------------------------------------------------------------------------
# Storage-backed helpers and the create-layout probe, against the live HA
# ---------------------------------------------------------------------------

#: Minimal `<domain>/create` payloads for every helper domain this service can
#: read. Only the fields HA requires — the point is what HA writes back, not
#: what we send.
UI_HELPER_CREATES: dict[str, dict[str, object]] = {
    "input_boolean": {"name": "Live Bool", "icon": "mdi:toggle-switch"},
    "input_number": {"name": "Live Number", "min": 0, "max": 100},
    "input_select": {"name": "Live Select", "options": ["a", "b"]},
    "input_text": {"name": "Live Text"},
    "input_datetime": {"name": "Live Datetime", "has_date": True, "has_time": True},
    "input_button": {"name": "Live Button"},
    "counter": {"name": "Live Counter"},
    "timer": {"name": "Live Timer", "duration": "00:05:00"},
    "schedule": {"name": "Live Schedule", "monday": [{"from": "08:00:00", "to": "17:00:00"}]},
}


def _wait_for_helper(companion_url: str, auth_headers: dict[str, str], helper_id: str, timeout: int = 60):
    """Poll GET /v1/config/helper until it answers 200, or fail with the last body.

    HA persists a collection change to `.storage` on a delay, so a helper made a
    moment ago is genuinely not on disk yet. That freshness window is a property
    of HA, not of this lookup; the retry is here so the test measures the lookup.
    """
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        last = requests.get(
            f"{companion_url}/v1/config/helper", params={"id": helper_id}, headers=auth_headers, timeout=15
        )
        if last.status_code == 200:
            return last
        time.sleep(2)
    raise AssertionError(
        f"{helper_id} never became readable: {last.status_code if last else '-'} {last.text if last else ''}"
    )


class TestStorageHelpers:
    """A helper made the normal way — in HA's UI — must be readable here.

    On a UI-managed instance every helper is storage-backed, so a lookup that
    only searched the YAML files answered "Helper not found" for 100% of them
    while the listing beside it enumerated them all.
    """

    def test_ui_created_helpers_are_readable_in_every_domain(
        self,
        companion_url: str,
        auth_headers: dict[str, str],
        ha_ws_command,
        ha_url: str,
        ha_token: str,
        _ha_ready: None,
    ) -> None:
        """HA creates them, HA names them, and this service must find every one.

        The expected entity_id and definition come from HA's own create result
        and its live state at test time — never from a fixture, which could be
        wrong in the same direction as the code that reads it.
        """
        created: dict[str, dict] = {}
        try:
            for domain, payload in UI_HELPER_CREATES.items():
                created[domain] = ha_ws_command(f"{domain}/create", **payload)

            for domain, item in created.items():
                entity_id = f"{domain}.{item['id']}"
                state = requests.get(
                    f"{ha_url}/api/states/{entity_id}",
                    headers={"Authorization": f"Bearer {ha_token}"},
                    timeout=15,
                )
                assert state.status_code == 200, f"HA did not materialise {entity_id}: {state.text}"

                resp = _wait_for_helper(companion_url, auth_headers, entity_id)
                body = resp.json()
                assert body["id"] == entity_id
                assert body["domain"] == domain
                assert body["source"] == "storage", f"{entity_id} reported source={body['source']}"
                assert str(item["name"]) in body["content"], (
                    f"{entity_id}: definition does not carry the name HA reports: {body['content']}"
                )

                bare = requests.get(
                    f"{companion_url}/v1/config/helper",
                    params={"id": item["id"]},
                    headers=auth_headers,
                    timeout=15,
                )
                assert bare.status_code == 200, f"collection id {item['id']} did not resolve: {bare.text}"
        finally:
            for domain, item in created.items():
                # Cleanup is best-effort: a helper that never appeared must not
                # replace the real failure with a teardown error.
                with contextlib.suppress(AssertionError):
                    ha_ws_command(f"{domain}/delete", **{f"{domain}_id": item["id"]})

    def test_the_write_half_explains_instead_of_denying(
        self, companion_url: str, auth_headers: dict[str, str], ha_ws_command, _ha_ready: None
    ) -> None:
        """DELETE cannot act on a UI helper — and must say why, now that GET finds it.

        hactl resolves a delete target through GET before printing its plan, so a
        GET that resolves storage helpers while DELETE answers a bare 404 would
        turn a correct refusal into a confident plan for an impossible delete.
        """
        item = ha_ws_command("input_boolean/create", name="Live Refusal Probe")
        entity_id = f"input_boolean.{item['id']}"
        try:
            _wait_for_helper(companion_url, auth_headers, entity_id)
            r = requests.delete(
                f"{companion_url}/v1/config/helper", params={"id": entity_id}, headers=auth_headers, timeout=30
            )
            assert r.status_code == 409, f"answered {r.status_code}: {r.text}"
            assert "storage" in r.json()["error"]["message"]

            still = requests.get(
                f"{companion_url}/v1/config/helper", params={"id": entity_id}, headers=auth_headers, timeout=15
            )
            assert still.status_code == 200, "the refused delete removed the helper anyway"
        finally:
            ha_ws_command("input_boolean/delete", input_boolean_id=item["id"])


class TestWiringProbeAgreesWithTheCreate:
    """H-2 across the wire: what the probe predicts is what the create does.

    The unit tier sweeps this over every create route with a synthetic config
    dir. This is the layout that produced the defect on a real instance —
    `input_boolean:` written inline in configuration.yaml, which HA accepts and
    loads, so nothing short of the actual wiring resolution can tell that a
    create is impossible.
    """

    def test_inline_and_included_layouts_predict_their_own_create(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        stripped = _strip_domain_keys(original, "input_boolean")

        def probe() -> dict:
            r = requests.get(
                f"{companion_url}/v1/config/wiring",
                params={"domain": "input_boolean"},
                headers=auth_headers,
                timeout=15,
            )
            assert r.status_code == 200, r.text
            return dict(r.json())

        def create(helper_id: str) -> requests.Response:
            return requests.post(
                f"{companion_url}/v1/config/helper",
                params={"domain": "input_boolean"},
                data=f"{helper_id}:\n  name: Wiring Parity Probe\n",
                headers={**auth_headers, "Content-Type": "text/plain"},
                timeout=30,
            )

        try:
            inline = stripped.rstrip("\n") + "\ninput_boolean:\n  live_inline_flag:\n    name: Live Inline\n"
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", inline).status_code == 200, (
                "HA rejected an inline input_boolean mapping — then this is not the layout the real instance has"
            )
            verdict = probe()
            attempt = create("parity_probe_inline")
            assert verdict["wired"] is False, f"probe called an inline layout wired: {verdict}"
            assert attempt.status_code == 400, f"create succeeded on an inline layout: {attempt.text}"
            assert verdict["reason"] == attempt.json()["error"]["message"], (
                "probe and create refuse the same layout with different explanations"
            )

            assert (
                _write_config_file(companion_url, auth_headers, "input_boolean.yaml", "# parity probe\n").status_code
                == 200
            )
            wired = stripped.rstrip("\n") + "\ninput_boolean: !include input_boolean.yaml\n"
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", wired).status_code == 200
            verdict = probe()
            attempt = create("parity_probe_included")
            assert verdict["wired"] is True, f"probe called a wired layout unwired: {verdict}"
            assert attempt.status_code == 201, f"create refused a wired layout: {attempt.text}"
            assert verdict["file"] == "input_boolean.yaml", verdict
        finally:
            requests.delete(
                f"{companion_url}/v1/config/helper",
                params={"id": "parity_probe_included"},
                headers=auth_headers,
                timeout=30,
            )
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)


class TestInlineDomainIsReadable:
    """C-15 / live-fire #105: the helpers this service lists are the ones HA loaded.

    The unit tier proves the resolver opens the right files. It cannot prove the
    thing that actually matters, which is that those files are config Home
    Assistant honours — and that is the whole defect: the read path was refusing
    a layout HA loads perfectly well, on the grounds that a *create* into it
    would be unsafe. So HA is asked. The entity has to be live (not a restored
    ghost, `_entity_is_live`) and the listing has to contain it.
    """

    def test_a_helper_written_inline_is_loaded_by_ha_and_listed_here(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        stripped = _strip_domain_keys(original, "input_boolean")

        try:
            inline = stripped.rstrip("\n") + "\ninput_boolean:\n  inline_read_probe:\n    name: Inline Read Probe\n"
            assert _write_config_file(companion_url, auth_headers, "configuration.yaml", inline).status_code == 200

            # The probe entity itself is the settle condition: no `input_boolean`
            # can exist until HA has come back up having read the inline mapping,
            # so the pre-restart process cannot satisfy this poll. A fresh
            # input_boolean with no `initial:` comes up `off`.
            _restart_ha_core(ha_url, ha_token, "input_boolean.inline_read_probe", "off")
            assert _entity_is_live(ha_url, ha_token, "input_boolean.inline_read_probe"), (
                "HA did not load a helper written inline — then this is not the layout the reference "
                "instance has and the premise of #105 is wrong"
            )

            listed = requests.get(
                f"{companion_url}/v1/config/helpers",
                params={"domain": "input_boolean"},
                headers=auth_headers,
                timeout=15,
            )
            assert listed.status_code == 200, listed.text
            ids = [helper["id"] for helper in listed.json()["helpers"]]
            assert "inline_read_probe" in ids, (
                f"HA has the helper and this service lists {ids} — a configured instance reported as empty"
            )

            shown = requests.get(
                f"{companion_url}/v1/config/helper",
                params={"id": "inline_read_probe"},
                headers=auth_headers,
                timeout=15,
            )
            assert shown.status_code == 200, shown.text
            assert "Inline Read Probe" in shown.json()["content"]

            # And the update half refuses rather than splicing configuration.yaml,
            # with the file named. C-15's other direction, against real HA. (A
            # delete follows the read since D-14: test_helper_inline_delete.py.)
            refused = requests.put(
                f"{companion_url}/v1/config/helper",
                params={"id": "inline_read_probe", "domain": "input_boolean"},
                data="name: Renamed\n",
                headers=auth_headers,
                timeout=30,
            )
            assert refused.status_code == 409, f"{refused.status_code}: {refused.text}"
            assert "configuration.yaml" in refused.text
            assert _entity_is_live(ha_url, ha_token, "input_boolean.inline_read_probe"), (
                "the refused update removed the helper"
            )
        finally:
            # Restored WITHOUT a restart: the next test's `_ha_ready` does not
            # depend on this helper being gone, and a restart here would need a
            # settle entity from the original config that this class does not
            # own. The file on disk is what the following tests read.
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)


# ---------------------------------------------------------------------------
# C-18: `DELETE /v1/config/file` moves into the trash, asked of the real stack
# ---------------------------------------------------------------------------

RM_COMPOSE_FILE = "docker-compose.integration.yaml"


def _in_companion(script: str) -> str:
    """Run Python in the companion container (it shares HA's /config volume); return stdout."""
    result = subprocess.run(
        ["docker", "compose", "-f", RM_COMPOSE_FILE, "exec", "-T", "companion", "python3", "-"],
        input=script,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout


def _seed_files(files: dict[str, str]) -> None:
    """Write files straight into /config, past the path guard (dotfiles included)."""
    _in_companion(
        "from pathlib import Path\n"
        + "".join(
            f"p = Path('/config') / {path!r}\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text({body!r})\n"
            for path, body in files.items()
        )
    )


def _drop(*paths: str) -> None:
    _in_companion(
        "import shutil, os\n"
        + "".join(
            f"p = '/config/{p}'\n"
            "if os.path.isdir(p) and not os.path.islink(p): shutil.rmtree(p)\n"
            "elif os.path.lexists(p): os.unlink(p)\n"
            for p in paths
        )
    )


def _rm(companion_url: str, auth_headers: dict[str, str], path: str, *, apply: bool) -> requests.Response:
    params = {"path": path}
    if apply:
        params["dry_run"] = "false"
    return requests.delete(f"{companion_url}/v1/config/file", params=params, headers=auth_headers, timeout=90)


class TestConfigRm:
    """The removal route against real HA: its filesystem, its check_config, its include loader."""

    def test_config_rm_trash_is_on_the_config_filesystem_and_a_move_keeps_the_inode(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """The rename C-18 relies on is one device here: /config and its trash share st_dev, the inode survives.

        This answers the question for this rig only (one named Docker volume).
        The add-on's /config is the Supervisor's `homeassistant_config` bind
        mount, which this cannot observe; the route refuses EXDEV either way.
        """
        _seed_files({"hactl_rm_inode/probe.txt": "inode\n"})
        try:
            before = _in_companion(
                "import os\n"
                "os.makedirs('/config/.hactl_backups', exist_ok=True)\n"
                "print(os.stat('/config').st_dev, os.stat('/config/.hactl_backups').st_dev,"
                " os.lstat('/config/hactl_rm_inode/probe.txt').st_ino)\n"
            ).split()
            assert before[0] == before[1], f"/config and its .hactl_backups are on different devices: {before}"

            r = _rm(companion_url, auth_headers, "hactl_rm_inode", apply=True)
            assert r.status_code == 200, r.text
            body = r.json()
            after = _in_companion(
                f"import os\nprint(os.lstat('/config/{body['trash']}/hactl_rm_inode/probe.txt').st_ino)\n"
            )
            assert after.strip() == before[2], "the moved file has a new inode: the move copied instead of renaming"
        finally:
            _drop("hactl_rm_inode")

    def test_config_rm_of_an_unloaded_tree_lands_in_the_trash_with_a_manifest(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        files = {
            "hactl_rm_orphan/notes.txt": "orphan notes\n",
            "hactl_rm_orphan/sub/data.yaml": "a: 1\n",
            "hactl_rm_orphan/.hidden": "dot\n",
        }
        _seed_files(files)
        try:
            dry = _rm(companion_url, auth_headers, "hactl_rm_orphan", apply=False)
            assert dry.status_code == 200, dry.text
            assert dry.json()["status"] == "dry_run" and dry.json()["moved"] == sorted(files)
            assert _read_config_file(companion_url, auth_headers, "hactl_rm_orphan/notes.txt") is not None

            r = _rm(companion_url, auth_headers, "hactl_rm_orphan", apply=True)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["status"] == "moved" and body["loaded"] is False and body["validated"] is False
            assert body["moved"] == sorted(files)
            assert _read_config_file(companion_url, auth_headers, "hactl_rm_orphan/notes.txt") is None

            check = _in_companion(
                "import hashlib, json\n"
                f"m = json.load(open('/config/{body['trash']}.manifest.json'))\n"
                "bad = [e['path'] for e in m['entries'] if hashlib.sha256("
                f"open('/config/{body['trash']}/' + e['path'], 'rb').read()).hexdigest() != e['sha256']]\n"
                "print(json.dumps({'paths': sorted(e['path'] for e in m['entries']), 'bad': bad, 'path': m['path']}))\n"
            )
            manifest = json.loads(check)
            assert manifest == {"paths": sorted(files), "bad": [], "path": "hactl_rm_orphan"}, manifest
        finally:
            _drop("hactl_rm_orphan")

    def test_config_rm_lists_every_path_and_summarizes_each_subfolder(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """hactl #246, D-15: past 20 entries the dry run still names every one, with one row per subfolder.

        30 files in nested subfolders with fixed mtimes; the expected listing,
        counts, bytes and newest times are computed from the seed and read back
        out of the container's own filesystem, never from the route. The apply
        must move exactly the dry run's list, and the manifest must name it.
        """
        files = {f"hactl_rm246/example/pkg/m{n:02}.py": "x" * (n + 1) for n in range(12)}
        files |= {f"hactl_rm246/example/docs/d{n}.md": "doc" for n in range(8)}
        files |= {f"hactl_rm246/mine/work{n}.ipynb": "{}" for n in range(6)}
        files |= {"hactl_rm246/mine/deep/notes.txt": "notes!", "hactl_rm246/a.txt": "a", "hactl_rm246/.hidden": "hh"}
        files |= {"hactl_rm246/b.txt": "bb"}
        assert len(files) == 30
        _seed_files(files)
        old, new = 1709287200, 1795960925  # 2024-03-01T10:00:00Z, 2026-11-29T14:02:05Z
        _in_companion(
            "import os, json\n"
            f"for p in {sorted(files)!r}: os.utime('/config/' + p, ({old}, {old}))\n"
            "for p in ('hactl_rm246/mine/deep/notes.txt', 'hactl_rm246/b.txt'):\n"
            f"    os.utime('/config/' + p, ({new}, {new}))\n"
            "os.mkdir('/config/hactl_rm246/empty')\n"
        )
        try:
            # The volume's own view: every file under the tree, as the container's walk sees it.
            on_disk = json.loads(
                _in_companion(
                    "import os, json\nout = []\n"
                    "for d, _, fs in os.walk('/config/hactl_rm246'):\n"
                    "    out += [os.path.relpath(os.path.join(d, f), '/config') for f in fs]\n"
                    "print(json.dumps(sorted(out)))\n"
                )
            )
            assert on_disk == sorted(files)

            dry = _rm(companion_url, auth_headers, "hactl_rm246", apply=False)
            assert dry.status_code == 200, dry.text
            plan = dry.json()
            assert plan["status"] == "dry_run" and plan["files"] == 30
            assert plan["moved"] == on_disk, "the dry run must name every path, never a sample"

            def size(prefix: str) -> int:
                return sum(len(body) for rel, body in files.items() if rel.startswith(prefix))

            old_iso, new_iso = "2024-03-01T10:00:00+00:00", "2026-11-29T14:02:05+00:00"
            assert plan["summary"] == {
                "top_level": {"path": "hactl_rm246", "files": 3, "bytes": 5, "newest": new_iso},
                "subdirs": [
                    {"path": "hactl_rm246/empty", "files": 0, "bytes": 0, "newest": None},
                    {
                        "path": "hactl_rm246/example",
                        "files": 20,
                        "bytes": size("hactl_rm246/example/"),
                        "newest": old_iso,
                    },
                    {"path": "hactl_rm246/mine", "files": 7, "bytes": size("hactl_rm246/mine/"), "newest": new_iso},
                ],
            }
            assert plan["bytes"] == size("hactl_rm246/")

            r = _rm(companion_url, auth_headers, "hactl_rm246", apply=True)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["moved"] == plan["moved"] and body["summary"] == plan["summary"]
            in_trash = json.loads(
                _in_companion(
                    "import json\n"
                    f"m = json.load(open('/config/{body['trash']}.manifest.json'))\n"
                    "print(json.dumps(sorted(e['path'] for e in m['entries'])))\n"
                )
            )
            assert in_trash == plan["moved"], "the apply moved something other than what the dry run listed"
            assert _read_config_file(companion_url, auth_headers, "hactl_rm246/a.txt") is None
        finally:
            _drop("hactl_rm246")

    def test_config_rm_a_missing_include_target_is_invalid_per_check_config(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """Why a plain `!include` target is refused, not validated: HA's own check_config rejects its absence."""
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        _seed_files({"hactl_rm_included.yaml": "[]\n"})
        try:
            missing = original.rstrip("\n") + "\nsensor hactlrm: !include hactl_rm_absent.yaml\n"
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", missing)
            assert r.status_code == 400, f"HA accepted a config whose !include target is missing: {r.text}"
            assert "hactl_rm_absent.yaml" in r.text, r.text

            present = original.rstrip("\n") + "\nsensor hactlrm: !include hactl_rm_included.yaml\n"
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", present)
            assert r.status_code == 200, r.text
            for apply in (False, True):
                r = _rm(companion_url, auth_headers, "hactl_rm_included.yaml", apply=apply)
                assert r.status_code == 409, r.text
                assert "plain !include in configuration.yaml" in r.text, r.text
            assert _read_config_file(companion_url, auth_headers, "hactl_rm_included.yaml") == "[]\n"
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _drop("hactl_rm_included.yaml")

    def test_check_config_reports_a_broken_integration_as_a_warning_under_valid(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """The oracle the removal's validation is built on (D-7): the verdict alone misses a broken integration.

        `input_number` without its required `max:` leaves the integration unable
        to set up, and HA answers `"result": "valid"` with the error under
        `warnings`. So a removal compares every error and warning line before and
        after the move; the verdict would wave this through.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        _seed_files({"hactl_rm_oracle/min.yaml": "0\n"})
        try:
            _seed_files(
                {
                    "configuration.yaml": original.rstrip("\n")
                    + "\ninput_number:\n  hactl_rm_oracle: !include_dir_named hactl_rm_oracle\n"
                }
            )
            r = requests.post(
                f"{ha_url}/api/config/core/check_config",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=90,
            )
            assert r.status_code == 200, r.text
            answer = r.json()
            assert answer["result"] == "valid", answer
            assert "required key 'max' not provided" in (answer.get("warnings") or ""), answer
        finally:
            _seed_files({"configuration.yaml": original})
            _drop("hactl_rm_oracle")

    def test_config_rm_of_a_breaking_package_member_is_moved_back(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        """A package's `!include_dir_named` part holding a required key: its removal adds a problem, so it is undone.

        A `packages:` member on its own breaks nothing check_config can see when
        removed (packages are independent; nothing checks references), so the
        breaking member is one of a package's own `!include_dir_named` parts: the
        `max:` that `input_number` requires. HA reports the result as a warning
        under "valid" (the test above), which the before/after comparison catches.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert "\nhomeassistant:" not in "\n" + original, "the rig config already has a homeassistant: block"
        _seed_files(
            {
                "hactl_rm_pkgs/hactl_rm.yaml": "input_number:\n  hactl_rm_num: !include_dir_named ../hactl_rm_num\n",
                "hactl_rm_num/min.yaml": "0\n",
                "hactl_rm_num/max.yaml": "10\n",
                "hactl_rm_num/name.yaml": "Hactl RM\n",
            }
        )
        wired = original.rstrip("\n") + "\nhomeassistant:\n  packages: !include_dir_named hactl_rm_pkgs\n"
        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe package: {r.text}"

            dry = _rm(companion_url, auth_headers, "hactl_rm_num/max.yaml", apply=False)
            assert dry.status_code == 200 and dry.json()["loaded"] is True, dry.text

            r = _rm(companion_url, auth_headers, "hactl_rm_num/max.yaml", apply=True)
            assert r.status_code == 400, f"removing a required key was not refused: {r.text}"
            assert "required key 'max' not provided" in r.text and "Moved back" in r.text, r.text
            assert _read_config_file(companion_url, auth_headers, "hactl_rm_num/max.yaml") == "10\n"

            r = _rm(companion_url, auth_headers, "hactl_rm_num/name.yaml", apply=True)
            assert r.status_code == 200, r.text
            assert r.json()["loaded"] is True and r.json()["validated"] is True

            r = _rm(companion_url, auth_headers, "hactl_rm_pkgs", apply=True)
            assert r.status_code == 200, f"removing a whole package broke something check_config sees: {r.text}"
            assert r.json()["validated"] is True
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _drop("hactl_rm_pkgs", "hactl_rm_num")


def _restore(companion_url: str, auth_headers: dict[str, str], trash_id: str, *, apply: bool) -> requests.Response:
    body: dict[str, object] = {"trash_id": trash_id}
    if apply:
        body["dry_run"] = False
    return requests.post(f"{companion_url}/v1/config/trash/restore", json=body, headers=auth_headers, timeout=90)


def _listed(companion_url: str, auth_headers: dict[str, str], trash_id: str) -> list[dict[str, object]]:
    r = requests.get(f"{companion_url}/v1/config/trash", headers=auth_headers, timeout=30)
    assert r.status_code == 200, r.text
    return [row for row in r.json()["batches"] if row["trash_id"] == trash_id]


class TestConfigTrash:
    """The way back out of the trash against real HA: its filesystem, its check_config, its include loader."""

    def test_rm_then_restore_puts_back_the_same_inodes_and_bytes(
        self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None
    ) -> None:
        files = {"hactl_tr_tree/notes.txt": "notes\n", "hactl_tr_tree/sub/data.yaml": "a: 1\n"}
        _seed_files(files)
        survey = (
            "import os, json, hashlib\n"
            "rows = {}\n"
            "for d, _, names in os.walk('/config/hactl_tr_tree'):\n"
            "    for n in names:\n"
            "        p = os.path.join(d, n)\n"
            "        rows[os.path.relpath(p, '/config')] = [os.lstat(p).st_ino,"
            " hashlib.sha256(open(p, 'rb').read()).hexdigest()]\n"
            "print(json.dumps(rows, sort_keys=True))\n"
        )
        try:
            before = json.loads(_in_companion(survey))
            assert sorted(before) == sorted(files), before
            r = _rm(companion_url, auth_headers, "hactl_tr_tree", apply=True)
            assert r.status_code == 200, r.text
            moved = r.json()
            listed = _listed(companion_url, auth_headers, moved["trash_id"])
            assert len(listed) == 1 and listed[0]["occupied"] is False and "problem" not in listed[0], listed

            dry = _restore(companion_url, auth_headers, moved["trash_id"], apply=False)
            assert dry.status_code == 200 and dry.json()["status"] == "dry_run", dry.text
            assert _read_config_file(companion_url, auth_headers, "hactl_tr_tree/notes.txt") is None

            r = _restore(companion_url, auth_headers, moved["trash_id"], apply=True)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["status"] == "restored" and body["restored"] == sorted(files), body
            assert body["loaded"] is False and body["validated"] is False, body
            assert json.loads(_in_companion(survey)) == before, "the restore copied, or changed bytes"
            kept = _in_companion(
                "import os\n"
                f"print(os.path.lexists('/config/{moved['trash']}'),"
                f" os.path.isfile('/config/{moved['trash']}.restored.json'))\n"
            )
            assert kept.split() == ["False", "True"], f"scaffolding left or record missing: {kept}"
            assert _listed(companion_url, auth_headers, moved["trash_id"]) == []
            again = _restore(companion_url, auth_headers, moved["trash_id"], apply=True)
            assert again.status_code == 409 and "restored already" in again.text, again.text
        finally:
            _drop("hactl_tr_tree")

    def test_restoring_a_package_member_is_validated_and_the_config_valid(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """A validated restore against HA's own check_config: refused while it breaks the config, then accepted.

        `initial.yaml` holds an `initial` outside `min`..`max`, which HA reports
        (as a warning under "valid", D-7). Removing it removes a problem, so the
        removal passes; restoring it adds the problem back, so the restore is
        moved back into the trash. Once `max` admits the value, the same restore
        passes validated and check_config names nothing of the package.
        """
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert "\nhomeassistant:" not in "\n" + original, "the rig config already has a homeassistant: block"
        _seed_files(
            {
                "hactl_tr_pkgs/hactl_tr.yaml": "input_number:\n  hactl_tr_num: !include_dir_named ../hactl_tr_num\n",
                "hactl_tr_num/min.yaml": "0\n",
                "hactl_tr_num/max.yaml": "10\n",
                "hactl_tr_num/name.yaml": "Hactl TR\n",
            }
        )
        wired = original.rstrip("\n") + "\nhomeassistant:\n  packages: !include_dir_named hactl_tr_pkgs\n"

        def _hactl_lines() -> list[str]:
            r = requests.post(
                f"{ha_url}/api/config/core/check_config",
                headers={"Authorization": f"Bearer {ha_token}"},
                timeout=90,
            )
            assert r.status_code == 200, r.text
            answer = r.json()
            text = f"{answer.get('errors') or ''}\n{answer.get('warnings') or ''}"
            return [line for line in text.splitlines() if "hactl_tr" in line]

        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe package: {r.text}"
            _seed_files({"hactl_tr_num/initial.yaml": "50\n"})
            assert _hactl_lines(), "HA accepted an initial outside min..max: the probe no longer breaks anything"

            r = _rm(companion_url, auth_headers, "hactl_tr_num/initial.yaml", apply=True)
            assert r.status_code == 200, f"removing a problem was refused: {r.text}"
            moved = r.json()
            assert moved["loaded"] is True and moved["validated"] is True, moved
            assert _hactl_lines() == []

            dry = _restore(companion_url, auth_headers, moved["trash_id"], apply=False)
            assert dry.status_code == 200 and dry.json()["loaded"] is True, dry.text

            r = _restore(companion_url, auth_headers, moved["trash_id"], apply=True)
            assert r.status_code == 400, f"a restore that breaks the config was not refused: {r.text}"
            assert "Moved back into the trash" in r.text, r.text
            assert _read_config_file(companion_url, auth_headers, "hactl_tr_num/initial.yaml") is None
            assert len(_listed(companion_url, auth_headers, moved["trash_id"])) == 1

            _seed_files({"hactl_tr_num/max.yaml": "100\n"})
            r = _restore(companion_url, auth_headers, moved["trash_id"], apply=True)
            assert r.status_code == 200, r.text
            assert r.json()["validated"] is True, r.text
            assert _read_config_file(companion_url, auth_headers, "hactl_tr_num/initial.yaml") == "50\n"
            assert _hactl_lines() == [], "the restored config is not valid per HA"
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _drop("hactl_tr_pkgs", "hactl_tr_num")

    def test_trash_empty_after_an_rm(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> None:
        """An rm, back-dated, then emptied: only that batch goes, and only after an explicit dry_run false.

        Other tests leave batches in this rig's trash; the probe's manifest is
        back-dated to 2001 so a threshold of 20 years selects it alone.
        """
        _seed_files({"hactl_te_tree/notes.txt": "notes\n", "hactl_te_tree/sub/link_target.txt": "t\n"})
        _in_companion("import os\nos.symlink('/config/configuration.yaml', '/config/hactl_te_tree/to_conf')\n")
        threshold = 20 * 365 * 86400
        conf_before = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        try:
            r = _rm(companion_url, auth_headers, "hactl_te_tree", apply=True)
            assert r.status_code == 200, r.text
            moved = r.json()
            _in_companion(
                "import json\n"
                f"p = '/config/{moved['trash']}.manifest.json'\n"
                "m = json.load(open(p))\nm['created'] = '2001-01-01T00:00:00+00:00'\njson.dump(m, open(p, 'w'))\n"
            )
            empty = f"{companion_url}/v1/config/trash/empty"
            dry = requests.post(empty, json={"older_than_seconds": threshold}, headers=auth_headers, timeout=60)
            assert dry.status_code == 200, dry.text
            assert [row["trash_id"] for row in dry.json()["batches"]] == [moved["trash_id"]], dry.text
            assert dry.json()["batches"][0]["files"] == 3, dry.text
            assert len(_listed(companion_url, auth_headers, moved["trash_id"])) == 1

            r = requests.post(
                empty, json={"older_than_seconds": threshold, "dry_run": False}, headers=auth_headers, timeout=60
            )
            assert r.status_code == 200, r.text
            assert r.json()["status"] == "emptied", r.text
            assert _listed(companion_url, auth_headers, moved["trash_id"]) == []
            gone = _in_companion(
                f"import os\nprint(os.path.lexists('/config/{moved['trash']}'),"
                f" os.path.lexists('/config/{moved['trash']}.manifest.json'))\n"
            )
            assert gone.split() == ["False", "False"], gone
            assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == conf_before
        finally:
            _drop("hactl_te_tree")


def _block_rm(
    companion_url: str, auth_headers: dict[str, str], path: str, key: str, *, apply: bool
) -> requests.Response:
    params = {"path": path, "key": key}
    if apply:
        params["dry_run"] = "false"
    return requests.delete(f"{companion_url}/v1/config/block", params=params, headers=auth_headers, timeout=90)


def _ha_lines(ha_url: str, ha_token: str, needle: str) -> list[str]:
    """Every check_config error or warning line naming ``needle``."""
    answer = _ha_check_config(ha_url, ha_token)
    text = f"{answer.get('errors') or ''}\n{answer.get('warnings') or ''}"
    return [line for line in text.splitlines() if needle in line]


class TestConfigSplit:
    """``POST /v1/config/split`` (C-25) against real HA: split, broken split, and the way back."""

    def test_split_and_restore_keep_the_config_valid(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        block = (
            "\nshell_command:   # tools\n  # first\n  hactl_split_a: >-\n    echo a\n\n  hactl_split_b: echo b   # b\n"
        )
        wired = original.rstrip("\n") + "\n" + block

        def post(route: str, **body: object) -> requests.Response:
            return requests.post(f"{companion_url}/v1/config/{route}", json=body, headers=auth_headers, timeout=120)

        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, r.text
            dry = post("split", path="configuration.yaml", key="shell_command", to="hactl_split/tools.yaml")
            assert dry.status_code == 200, dry.text
            r = post(
                "split",
                path="configuration.yaml",
                key="shell_command",
                to="hactl_split/tools.yaml",
                base_sha256=dry.json()["base_sha256"],
                dry_run=False,
            )
            assert r.status_code == 200, r.text
            assert r.json()["validated"] is True
            assert _read_config_file(companion_url, auth_headers, "hactl_split/tools.yaml") == (
                "# first\nhactl_split_a: >-\n  echo a\n\nhactl_split_b: echo b   # b\n"
            )
            left = _read_config_file(companion_url, auth_headers, "configuration.yaml")
            assert left is not None and left.endswith("shell_command: !include hactl_split/tools.yaml # tools\n")
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"

            r = post("backups/restore", path="configuration.yaml", backup=r.json()["backup"], dry_run=False)
            assert r.status_code == 200, r.text
            assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == wired
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _drop("hactl_split")


class TestConfigBlockRm:
    """``DELETE /v1/config/block`` (D-11) against real HA: the cut file loads, a breaking cut is restored."""

    def test_block_rm_of_a_shell_command_child_keeps_the_config_valid(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert "\nshell_command" not in "\n" + original, "the rig config already has a shell_command: block"
        tail = (
            "\nshell_command:\n"
            "  # superseded by the add-on\n"
            "  hactl_brm_old: echo old\n"
            "  hactl_brm_keep: echo keep   # stays\n"
        )
        wired = original.rstrip("\n") + "\n" + tail
        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe shell_command: {r.text}"

            dry = _block_rm(
                companion_url, auth_headers, "configuration.yaml", "shell_command.hactl_brm_old", apply=False
            )
            assert dry.status_code == 200, dry.text
            body = dry.json()
            assert (body["status"], body["loaded"], body["domain"], body["comments"]) == (
                "dry_run",
                True,
                "shell_command",
                1,
            ), body
            assert body["removed"] == "  # superseded by the add-on\n  hactl_brm_old: echo old\n", body
            assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == wired

            r = _block_rm(companion_url, auth_headers, "configuration.yaml", "shell_command.hactl_brm_old", apply=True)
            assert r.status_code == 200, r.text
            assert r.json()["validated"] is True, r.text
            left = _read_config_file(companion_url, auth_headers, "configuration.yaml")
            assert left == wired.replace("  # superseded by the add-on\n  hactl_brm_old: echo old\n", ""), left
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
            assert _ha_lines(ha_url, ha_token, "shell_command") == []
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)

    def test_block_rm_of_a_nested_sensor_list_item(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        tail = "\nsensor hactl_brm:\n  - platform: time_date\n    display_options:\n      - date\n      - time\n"
        wired = original.rstrip("\n") + "\n" + tail
        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe sensor: {r.text}"
            r = _block_rm(
                companion_url, auth_headers, "configuration.yaml", "sensor hactl_brm[0].display_options[1]", apply=True
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert (body["domain"], body["removed"], body["validated"]) == ("sensor", "      - time\n", True), body
            left = _read_config_file(companion_url, auth_headers, "configuration.yaml")
            assert left == wired.replace("      - time\n", ""), left
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)

    def test_block_rm_of_a_key_in_a_package_under_include_dir_named(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert "\nhomeassistant:" not in "\n" + original, "the rig config already has a homeassistant: block"
        package = "shell_command:\n  hactl_brm_pkg_old: echo old\n  hactl_brm_pkg_keep: echo keep\n"
        _seed_files({"hactl_brm_pkgs/tools.yaml": package})
        wired = original.rstrip("\n") + "\nhomeassistant:\n  packages: !include_dir_named hactl_brm_pkgs\n"
        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe package: {r.text}"
            r = _block_rm(
                companion_url, auth_headers, "hactl_brm_pkgs/tools.yaml", "shell_command.hactl_brm_pkg_old", apply=True
            )
            assert r.status_code == 200, r.text
            body = r.json()
            assert (body["loaded"], body["domain"], body["validated"]) == (True, "shell_command", True), body
            left = _read_config_file(companion_url, auth_headers, "hactl_brm_pkgs/tools.yaml")
            assert left == "shell_command:\n  hactl_brm_pkg_keep: echo keep\n", left
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
            _drop("hactl_brm_pkgs")

    def test_a_breaking_block_rm_is_restored_byte_identical(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
    ) -> None:
        """A zone without its required ``latitude``: HA reports it, so the removal restores the backup."""
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert "\nzone" not in "\n" + original, "the rig config already has a zone: block"
        tail = "\nzone:\n  - name: Hactl BRM\n    latitude: 52.5\n    longitude: 13.4\n    radius: 100\n"
        wired = original.rstrip("\n") + "\n" + tail
        try:
            r = _write_config_file(companion_url, auth_headers, "configuration.yaml", wired)
            assert r.status_code == 200, f"HA rejected the probe zone: {r.text}"
            assert _ha_lines(ha_url, ha_token, "zone") == [], "the probe zone is already reported"

            r = _block_rm(companion_url, auth_headers, "configuration.yaml", "zone[0].latitude", apply=True)
            assert r.status_code == 400, f"removing a required key was not refused: {r.text}"
            assert "Config validation failed" in r.text and "Backup restored." in r.text, r.text
            assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == wired
        finally:
            _write_config_file(companion_url, auth_headers, "configuration.yaml", original)


VALIDATE_INCLUDE = "hactl_validate_numbers.yaml"
_NO_MAX_TAIL = "required key 'max' not provided"


def _ha_check_config(ha_url: str, ha_token: str) -> dict[str, Any]:
    r = requests.post(
        f"{ha_url}/api/config/core/check_config", headers={"Authorization": f"Bearer {ha_token}"}, timeout=90
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


class TestConfigWriteValidation:
    """C-6 / D-9 (#165): a write is compared with the config check before it, error AND warning lines.

    Observed on HA 2026.11.2 (this rig), and what the comparison is built on
    (``core_api.problem_key``):

    * an ``input_number`` without ``max`` answers ``"result": "valid"`` with the
      breakage under ``warnings`` (``Invalid config for 'input_number' at <file>,
      line N: required key 'max' not provided``) — the verdict alone kept it;
    * the line is the entry's position, so it moves when lines above it change;
    * while the config fails to load (a missing ``!include`` target), HA reports
      only that error: the warnings behind it are not reported at all.
    """

    @pytest.fixture
    def numbers_included(self, companion_url: str, auth_headers: dict[str, str], _ha_ready: None) -> Iterator[str]:
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None
        assert not re.search(r"^input_number( |:)", original, re.MULTILINE), "the rig grew an input_number key"
        _seed_files({VALIDATE_INCLUDE: "hactl_v_a:\n  min: 0\n  max: 1\n"})
        _seed_files({"configuration.yaml": original.rstrip("\n") + f"\ninput_number: !include {VALIDATE_INCLUDE}\n"})
        try:
            yield original
        finally:
            _seed_files({"configuration.yaml": original})
            _drop(VALIDATE_INCLUDE)

    def test_a_write_that_only_ha_warns_about_is_rolled_back_byte_for_byte(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, numbers_included: str
    ) -> None:
        assert not _ha_check_config(ha_url, ha_token).get("warnings"), "the rig's config is not clean to start with"
        before = _read_config_file(companion_url, auth_headers, VALIDATE_INCLUDE)

        r = _write_config_file(companion_url, auth_headers, VALIDATE_INCLUDE, "hactl_v_a:\n  min: 0\n")

        assert r.status_code == 400, f"HA's warning did not undo the write: {r.status_code} {r.text}"
        assert _NO_MAX_TAIL in r.text and "Backup restored" in r.text, r.text
        assert _read_config_file(companion_url, auth_headers, VALIDATE_INCLUDE) == before
        assert not _ha_check_config(ha_url, ha_token).get("warnings")

    def test_a_write_that_repairs_one_of_two_problems_passes(
        self, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, numbers_included: str
    ) -> None:
        """Fixing the first entry moves the second one's warning from line 3 to line 4; that is no new problem."""
        _seed_files({VALIDATE_INCLUDE: "hactl_v_a:\n  min: 0\nhactl_v_b:\n  min: 0\n"})
        warned = _ha_check_config(ha_url, ha_token)["warnings"] or ""
        assert warned.count(_NO_MAX_TAIL) == 2 and "line 3" in warned, warned

        r = _write_config_file(
            companion_url, auth_headers, VALIDATE_INCLUDE, "hactl_v_a:\n  min: 0\n  max: 1\nhactl_v_b:\n  min: 0\n"
        )

        assert r.status_code == 200, r.text
        assert r.json()["validated"] is True
        left = _ha_check_config(ha_url, ha_token)["warnings"] or ""
        assert left.count(_NO_MAX_TAIL) == 1 and "line 4" in left, f"the oracle moved: {left}"

    def test_a_load_failure_hides_the_warnings_behind_it(
        self, ha_url: str, ha_token: str, numbers_included: str
    ) -> None:
        """The blind spot D-9 records: nothing is compared while the config does not load."""
        _seed_files({VALIDATE_INCLUDE: "hactl_v_a:\n  min: 0\n"})
        assert _NO_MAX_TAIL in (_ha_check_config(ha_url, ha_token)["warnings"] or "")
        _seed_files(
            {
                "configuration.yaml": numbers_included.rstrip("\n")
                + f"\ninput_number: !include {VALIDATE_INCLUDE}\nsensor hactlv: !include hactl_v_absent.yaml\n"
            }
        )

        body = _ha_check_config(ha_url, ha_token)

        assert body["result"] == "invalid" and "hactl_v_absent.yaml" in (body["errors"] or ""), body
        assert not body.get("warnings"), f"HA now reports warnings behind a load failure: {body}"


MERGE_DIR = "esphome/ref166"
MERGE_SOURCE = "sensor.ref166_merge_source"
MERGE_NODE = f"""\
esphome:
  name: ref166-node
packages:
  wifi: !include common/wifi.yaml
  base: !include common/base.yaml
sensor:
  - <<: !include common_x.yaml
    name: one
  - <<: !include common_x.yaml
    platform: homeassistant
    entity_id: {MERGE_SOURCE}
text_sensor:
  - <<: !include common_z.yaml
    name: three
"""
MERGE_FILES = {
    f"{MERGE_DIR}/node.yaml": MERGE_NODE,
    f"{MERGE_DIR}/common/wifi.yaml": "wifi:\n  ssid: home\n",
    f"{MERGE_DIR}/common/base.yaml": "logger:\n  level: INFO\n",
    f"{MERGE_DIR}/common_x.yaml": "platform: template\nupdate_interval: 60s\n",
    f"{MERGE_DIR}/common_z.yaml": "platform: version\n",
    f"{MERGE_DIR}/broken.yaml": "sensor:\n  - platform: template\n    name: [unclosed\n",
}


class TestMergeKeyWithATag:
    """`- <<: !include x.yaml` in an ESPHome node, through the deployed stack (hactl-companion #166, D-13).

    Before the fix `GET /v1/config/file` answered a bare 500 for such a node and
    the only log line was aiohttp's `Error handling request`.
    """

    @pytest.fixture(autouse=True)
    def _seeded(self, _ha_ready: None) -> Iterator[None]:
        _seed_files(MERGE_FILES)
        yield
        _drop(MERGE_DIR, "hactl_merge_probe_inc.yaml")

    def test_config_file_resolves_the_node(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        import yaml as pyyaml

        r = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": f"{MERGE_DIR}/node.yaml"},
            headers=auth_headers,
            timeout=15,
        )

        assert r.status_code == 200, r.text
        content = r.json()["content"]
        assert "'<<'" not in content
        merged = pyyaml.safe_load(content)
        assert merged["sensor"][0] == {"platform": "template", "update_interval": "60s", "name": "one"}
        assert merged["sensor"][1] == {
            "platform": "homeassistant",
            "update_interval": "60s",
            "entity_id": MERGE_SOURCE,
        }
        assert merged["text_sensor"][0] == {"platform": "version", "name": "three"}
        assert merged["packages"] == {"wifi": {"wifi": {"ssid": "home"}}, "base": {"logger": {"level": "INFO"}}}

    def test_ref_grep_searches_the_node(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        r = requests.get(
            f"{companion_url}/v1/ref/grep",
            params={"term": MERGE_SOURCE, "sources": "esphome"},
            headers=auth_headers,
            timeout=60,
        )

        assert r.status_code == 200, r.text
        body = r.json()
        assert [(h["location"], h["path"]) for h in body["hits"]] == [(f"{MERGE_DIR}/node.yaml", "sensor[1].entity_id")]
        assert all(s["location"] != f"{MERGE_DIR}/node.yaml" for s in body.get("skipped", [])), body["skipped"]

    def test_a_yaml_error_is_a_typed_422_with_its_traceback_logged(
        self, companion_url: str, auth_headers: dict[str, str]
    ) -> None:
        path = f"{MERGE_DIR}/broken.yaml"

        r = requests.get(f"{companion_url}/v1/config/file", params={"path": path}, headers=auth_headers, timeout=15)

        assert r.status_code == 422, r.text
        error = r.json()["error"]
        assert error["code"] == 422
        assert error["message"].startswith(f"{path}: ")
        assert re.search(r"line \d+, column \d+", error["message"]), error["message"]
        assert "Traceback" not in error["message"] and "unclosed" not in error["message"]

        logs = _container_logs("companion-integration")
        line = logs.rfind(f"GET /v1/config/file {path}: ")
        assert line != -1, logs[-2000:]
        assert "Traceback (most recent call last)" in logs[line:], logs[line:][:2000]

        raw = requests.get(
            f"{companion_url}/v1/config/file",
            params={"path": path, "resolve": "false"},
            headers=auth_headers,
            timeout=15,
        )
        assert raw.status_code == 200, raw.text

    def test_home_assistant_refuses_a_tagged_merge_key(self, companion_url: str, auth_headers: dict[str, str]) -> None:
        """The premise for D-13 (2): HA does not read this shape, so loaders modelling HA keep refusing it.

        The companion's own pre-check now accepts the text, so the refusal that
        comes back is HA's check_config verdict, and C-6 rolls the file back.
        """
        _seed_files({"hactl_merge_probe_inc.yaml": "name: probe\n"})
        original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert original is not None

        r = _write_config_file(
            companion_url,
            auth_headers,
            "configuration.yaml",
            original.rstrip("\n") + "\nhactl_merge_probe:\n  <<: !include hactl_merge_probe_inc.yaml\n",
        )

        assert r.status_code == 400, f"HA accepted a tagged merge key: {r.status_code} {r.text}"
        assert "for merging" in r.text, r.text
        assert "Invalid YAML" not in r.text, f"the companion refused it before HA was asked: {r.text}"
        assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == original
