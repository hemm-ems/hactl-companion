"""#230 / D-14 against a live Home Assistant: inline YAML helpers, what HA does with them, and the delete.

Two halves. The oracle tests ask Home Assistant the questions the design rests
on, so the answers are observed rather than assumed (2026-11-30, HA in
``docker-compose.integration.yaml``):

* an inline YAML helper HAS an entity-registry row (platform ``<domain>``,
  unique_id ``<key>``, no config entry), and that row can be renamed;
* removing the key and reloading the domain removes the entity AND the row:
  no ghost;
* removing the key without a reload, then restarting, leaves a ghost
  (``unavailable``, ``restored: true``, row kept), and a later reload does not
  clear it — which is why hactl still removes the orphaned row after a delete;
* an empty domain key (``timer:``, null) is valid config at the top level and
  in a package, and its reload succeeds.

The route tests then delete inline helpers through ``DELETE
/v1/config/helper`` in two domains (one of them ``timer``, the last entry under
its key), by both address forms, preview first.
"""

from __future__ import annotations

import subprocess
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import requests

from tests.integration.test_live import (
    RM_COMPOSE_FILE,
    _entity_is_live,
    _ha_check_config,
    _read_config_file,
    _restart_ha_core,
    _strip_domain_keys,
    _write_config_file,
)

DOMAINS = ("input_boolean", "input_number", "timer")

INLINE = (
    "input_boolean:\n"
    "  inl_keep:\n"
    "    name: Inline Keep\n"
    "  # the guest switch\n"
    "  inl_drop:\n"
    "    name: Inline Drop\n"
    "input_number:\n"
    "  inl_num_keep:\n"
    "    min: 0\n"
    "    max: 10\n"
    "  inl_num_drop:\n"
    "    min: 0\n"
    "    max: 10\n"
    "timer:\n"
    "  inl_timer_only:\n"
    "    duration: '00:01:00'\n"
)


def _reload(ha_url: str, ha_token: str, domain: str) -> None:
    r = requests.post(
        f"{ha_url}/api/services/{domain}/reload",
        headers={"Authorization": f"Bearer {ha_token}"},
        json={},
        timeout=90,
    )
    assert r.status_code == 200, f"{domain}.reload: {r.status_code} {r.text[:300]}"


def _state(ha_url: str, ha_token: str, entity_id: str) -> dict[str, Any] | None:
    r = requests.get(f"{ha_url}/api/states/{entity_id}", headers={"Authorization": f"Bearer {ha_token}"}, timeout=15)
    if r.status_code == 404:
        return None
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _registry_row(ha_ws_command: Callable[..., Any], entity_id: str) -> dict[str, Any] | None:
    for row in ha_ws_command("config/entity_registry/list"):
        if row["entity_id"] == entity_id:
            return dict(row)
    return None


def _wait(predicate: Callable[[], bool], what: str, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.5)
    raise AssertionError(f"timed out waiting for {what}")


@pytest.fixture
def inline_config(
    companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str, _ha_ready: None
) -> Iterator[str]:
    """configuration.yaml with the three domains written inline, loaded; the original back afterwards."""
    original = _read_config_file(companion_url, auth_headers, "configuration.yaml")
    assert original is not None
    base = original
    for domain in DOMAINS:
        base = _strip_domain_keys(base, domain)
    base = base.rstrip("\n") + "\n"
    written = _write_config_file(companion_url, auth_headers, "configuration.yaml", base + INLINE)
    assert written.status_code == 200, written.text
    for domain in DOMAINS:
        _reload(ha_url, ha_token, domain)
    _wait(lambda: _entity_is_live(ha_url, ha_token, "timer.inl_timer_only"), "the inline helpers to load")
    try:
        yield base
    finally:
        _write_config_file(companion_url, auth_headers, "configuration.yaml", original)
        for domain in DOMAINS:
            _reload(ha_url, ha_token, domain)


# ---------------------------------------------------------------------------
# oracle: what Home Assistant does
# ---------------------------------------------------------------------------


class TestHaOracleInlineHelpers:
    def test_an_inline_helper_has_a_registry_row_that_can_be_renamed(
        self, inline_config: str, ha_url: str, ha_token: str, ha_ws_command: Callable[..., Any]
    ) -> None:
        for domain, key in (
            ("input_boolean", "inl_drop"),
            ("input_number", "inl_num_drop"),
            ("timer", "inl_timer_only"),
        ):
            row = _registry_row(ha_ws_command, f"{domain}.{key}")
            assert row is not None, f"{domain}.{key}: no registry row"
            assert row["platform"] == domain
            assert row["unique_id"] == key
            assert row["config_entry_id"] is None

        renamed = ha_ws_command(
            "config/entity_registry/update",
            entity_id="input_boolean.inl_keep",
            new_entity_id="input_boolean.inl_keep_renamed",
        )
        assert renamed["entity_entry"]["entity_id"] == "input_boolean.inl_keep_renamed"
        assert renamed["entity_entry"]["unique_id"] == "inl_keep"
        ha_ws_command(
            "config/entity_registry/update",
            entity_id="input_boolean.inl_keep_renamed",
            new_entity_id="input_boolean.inl_keep",
        )

    def test_a_removed_key_and_a_reload_leave_no_entity_and_no_registry_row(
        self,
        inline_config: str,
        companion_url: str,
        auth_headers: dict[str, str],
        ha_url: str,
        ha_token: str,
        ha_ws_command: Callable[..., Any],
    ) -> None:
        dropped = (
            INLINE.replace("  # the guest switch\n  inl_drop:\n    name: Inline Drop\n", "")
            .replace("  inl_num_drop:\n    min: 0\n    max: 10\n", "")
            .replace("  inl_timer_only:\n    duration: '00:01:00'\n", "")
        )
        assert dropped.endswith("timer:\n"), "the last timer leaves its key empty"
        written = _write_config_file(companion_url, auth_headers, "configuration.yaml", inline_config + dropped)
        assert written.status_code == 200, written.text
        # An empty (null) domain key is valid config.
        assert _ha_check_config(ha_url, ha_token)["result"] == "valid"

        for domain in DOMAINS:
            _reload(ha_url, ha_token, domain)

        for entity_id in ("input_boolean.inl_drop", "input_number.inl_num_drop", "timer.inl_timer_only"):
            assert _state(ha_url, ha_token, entity_id) is None, f"{entity_id} is still there after the reload"
            assert _registry_row(ha_ws_command, entity_id) is None, f"{entity_id}: the reload left its row"
        assert _entity_is_live(ha_url, ha_token, "input_boolean.inl_keep")

    def test_a_removed_key_without_a_reload_is_a_ghost_after_a_restart_and_a_reload_keeps_it(
        self,
        inline_config: str,
        companion_url: str,
        auth_headers: dict[str, str],
        ha_url: str,
        ha_token: str,
        ha_ws_command: Callable[..., Any],
    ) -> None:
        dropped = INLINE.replace("  # the guest switch\n  inl_drop:\n    name: Inline Drop\n", "")
        written = _write_config_file(companion_url, auth_headers, "configuration.yaml", inline_config + dropped)
        assert written.status_code == 200, written.text

        _restart_ha_core(ha_url, ha_token, "input_boolean.inl_keep", "off")
        ghost = _state(ha_url, ha_token, "input_boolean.inl_drop")
        assert ghost is not None, "no ghost: then hactl's orphan cleanup has nothing to clean"
        assert ghost["state"] == "unavailable"
        assert ghost["attributes"].get("restored") is True
        assert _registry_row(ha_ws_command, "input_boolean.inl_drop") is not None

        _reload(ha_url, ha_token, "input_boolean")
        assert _state(ha_url, ha_token, "input_boolean.inl_drop") is not None, "a reload cleared the ghost"
        assert _registry_row(ha_ws_command, "input_boolean.inl_drop") is not None

        ha_ws_command("config/entity_registry/remove", entity_id="input_boolean.inl_drop")
        _wait(lambda: _state(ha_url, ha_token, "input_boolean.inl_drop") is None, "the ghost to go with its row")

    def test_an_empty_domain_key_in_a_package_is_valid_and_reloads(
        self, inline_config: str, companion_url: str, auth_headers: dict[str, str], ha_url: str, ha_token: str
    ) -> None:
        subprocess.run(
            ["docker", "compose", "-f", RM_COMPOSE_FILE, "exec", "-T", "companion", "python3", "-"],
            input=(
                "from pathlib import Path\n"
                "p = Path('/config/inl_pkgs'); p.mkdir(exist_ok=True)\n"
                "(p / 'one.yaml').write_text('timer:\\n')\n"
            ),
            text=True,
            check=True,
            timeout=60,
        )
        try:
            text = inline_config + INLINE + "homeassistant:\n  packages: !include_dir_named inl_pkgs\n"
            if "\nhomeassistant:" in "\n" + inline_config:
                pytest.skip("the stack's configuration.yaml already has a homeassistant: key")
            written = _write_config_file(companion_url, auth_headers, "configuration.yaml", text)
            assert written.status_code == 200, written.text
            assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
            _reload(ha_url, ha_token, "timer")
        finally:
            subprocess.run(
                [
                    "docker",
                    "compose",
                    "-f",
                    RM_COMPOSE_FILE,
                    "exec",
                    "-T",
                    "companion",
                    "rm",
                    "-rf",
                    "/config/inl_pkgs",
                ],
                check=False,
                timeout=60,
            )


# ---------------------------------------------------------------------------
# the route: DELETE /v1/config/helper on inline helpers
# ---------------------------------------------------------------------------


def _delete(companion_url: str, auth_headers: dict[str, str], **params: str) -> requests.Response:
    return requests.delete(f"{companion_url}/v1/config/helper", params=params, headers=auth_headers, timeout=120)


class TestHelperDeleteInline:
    def test_inline_helpers_are_deleted_in_two_domains_by_both_address_forms(
        self,
        inline_config: str,
        companion_url: str,
        auth_headers: dict[str, str],
        ha_url: str,
        ha_token: str,
        ha_ws_command: Callable[..., Any],
    ) -> None:
        # Read by both forms.
        for helper_id in ("inl_drop", "input_boolean.inl_drop"):
            shown = requests.get(
                f"{companion_url}/v1/config/helper", params={"id": helper_id}, headers=auth_headers, timeout=15
            )
            assert shown.status_code == 200, f"{helper_id}: {shown.text}"
            assert shown.json()["id"] == "inl_drop"
            assert shown.json()["path"] == "configuration.yaml"

        # The preview makes every check and changes nothing.
        before = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        preview = _delete(companion_url, auth_headers, id="input_boolean.inl_drop", preview="true")
        assert preview.status_code == 200, preview.text
        assert preview.json()["status"] == "preview"
        assert preview.json()["comments"] == 1
        assert _read_config_file(companion_url, auth_headers, "configuration.yaml") == before
        assert _entity_is_live(ha_url, ha_token, "input_boolean.inl_drop")

        # By entity_id: the entry and its comment go, HA reloads, the entity and its row are gone.
        deleted = _delete(companion_url, auth_headers, id="input_boolean.inl_drop")
        assert deleted.status_code == 200, deleted.text
        body = deleted.json()
        assert body["status"] == "deleted"
        assert body["lines"] == preview.json()["lines"]
        assert body["validated"] is True, "check_config did not run around the cut"
        assert body["reloaded"] is True
        assert body["backup"].startswith("configuration.yaml.bak.")
        after = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert after == before.replace("  # the guest switch\n  inl_drop:\n    name: Inline Drop\n", "")
        assert _state(ha_url, ha_token, "input_boolean.inl_drop") is None
        assert _registry_row(ha_ws_command, "input_boolean.inl_drop") is None
        assert _entity_is_live(ha_url, ha_token, "input_boolean.inl_keep")

        # By bare key and domain, in a second domain.
        deleted = _delete(companion_url, auth_headers, id="inl_num_drop", domain="input_number")
        assert deleted.status_code == 200, deleted.text
        assert _state(ha_url, ha_token, "input_number.inl_num_drop") is None
        assert _entity_is_live(ha_url, ha_token, "input_number.inl_num_keep")

    def test_the_last_timer_leaves_an_empty_key_home_assistant_accepts(
        self,
        inline_config: str,
        companion_url: str,
        auth_headers: dict[str, str],
        ha_url: str,
        ha_token: str,
        ha_ws_command: Callable[..., Any],
    ) -> None:
        deleted = _delete(companion_url, auth_headers, id="timer.inl_timer_only")
        assert deleted.status_code == 200, deleted.text
        assert deleted.json()["validated"] is True
        assert deleted.json()["reloaded"] is True

        text = _read_config_file(companion_url, auth_headers, "configuration.yaml")
        assert text is not None
        assert text.endswith("timer:\n")
        assert _ha_check_config(ha_url, ha_token)["result"] == "valid"
        assert _state(ha_url, ha_token, "timer.inl_timer_only") is None
        assert _registry_row(ha_ws_command, "timer.inl_timer_only") is None
