"""Tests for automation CRUD endpoints (Phase 5)."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient


async def test_list_automations(client: TestClient, auth_headers: dict[str, str]) -> None:
    """Should list every automation Home Assistant loads, the package's included (C-15, #189).

    The fixture's `packages/security.yaml` defines "Security Alert" (no `id:`)
    under `automation:`. It used to be missing here: the read saw only
    automations.yaml.
    """
    resp = await client.get("/v1/config/automations", headers=auth_headers)
    assert resp.status == 200
    data = await resp.json()
    automations = data["automations"]
    assert len(automations) == 4
    ids = [a["id"] for a in automations]
    assert "automation.door_light" in ids
    assert "automation.morning_coffee" in ids
    assert "automation.sunset_lights" in ids
    package = next(a for a in automations if a["alias"] == "Security Alert")
    assert package["id"] == ""


async def test_list_automations_metadata(client: TestClient, auth_headers: dict[str, str]) -> None:
    """Automation list should include alias and description."""
    resp = await client.get("/v1/config/automations", headers=auth_headers)
    data = await resp.json()
    sunset = next(a for a in data["automations"] if a["id"] == "automation.sunset_lights")
    assert sunset["alias"] == "Turn on lights at sunset"
    assert "sunset" in sunset["description"].lower()


async def test_get_automation_by_id(client: TestClient, auth_headers: dict[str, str]) -> None:
    """Should return a single automation by id."""
    resp = await client.get("/v1/config/automation?id=automation.door_light", headers=auth_headers)
    assert resp.status == 200
    data = await resp.json()
    assert data["id"] == "automation.door_light"
    assert "Door Light" in data["content"]


async def test_get_automation_not_found(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.get("/v1/config/automation?id=nonexistent", headers=auth_headers)
    assert resp.status == 404


async def test_get_automation_missing_id(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.get("/v1/config/automation", headers=auth_headers)
    assert resp.status == 400


async def test_update_automation_dry_run(client: TestClient, auth_headers: dict[str, str]) -> None:
    """PUT with dry_run=true should return diff."""
    new_body = """id: automation.door_light
alias: Door Light Updated
trigger:
  - platform: state
    entity_id: binary_sensor.front_door
    to: "on"
action:
  - service: light.turn_on
    target:
      entity_id: light.hallway_new
"""
    resp = await client.put(
        "/v1/config/automation?id=automation.door_light&dry_run=true",
        data=new_body,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "dry_run"
    assert "diff" in data


async def test_update_automation_apply(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    """PUT with dry_run=false should update and create backup."""
    new_body = """id: automation.door_light
alias: Door Light Updated
trigger:
  - platform: state
    entity_id: binary_sensor.front_door
    to: "on"
action:
  - service: light.turn_on
    target:
      entity_id: light.hallway_new
"""
    resp = await client.put(
        "/v1/config/automation?id=automation.door_light&dry_run=false",
        data=new_body,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "applied"
    assert data["reloaded"] is True

    # Verify backup
    backups = list((config_dir / ".hactl_backups").glob("automations.yaml.bak.*"))
    assert len(backups) >= 1

    # Verify updated
    resp2 = await client.get("/v1/config/automation?id=automation.door_light", headers=auth_headers)
    data2 = await resp2.json()
    assert "Updated" in data2["content"]


async def test_create_automation(
    client: TestClient, auth_headers: dict[str, str], core_api_calls: list[tuple[str, str]]
) -> None:
    """POST should create a new automation and trigger a reload."""
    new_body = """id: automation.new_test
alias: New Test Automation
trigger:
  - platform: time
    at: "12:00:00"
action:
  - service: notify.mobile_app
    data:
      message: "Noon!"
"""
    resp = await client.post(
        "/v1/config/automation",
        data=new_body,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 201
    data = await resp.json()
    assert data["id"] == "automation.new_test"
    assert data["reloaded"] is True
    assert ("automation", "reload") in core_api_calls


async def test_create_automation_duplicate(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = """id: automation.door_light
alias: Duplicate
trigger: []
action: []
"""
    resp = await client.post(
        "/v1/config/automation",
        data=body,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 409


async def test_create_automation_missing_id(client: TestClient, auth_headers: dict[str, str]) -> None:
    body = """alias: No ID
trigger: []
action: []
"""
    resp = await client.post(
        "/v1/config/automation",
        data=body,
        headers={**auth_headers, "Content-Type": "text/plain"},
    )
    assert resp.status == 400


async def test_delete_automation(
    client: TestClient, auth_headers: dict[str, str], core_api_calls: list[tuple[str, str]]
) -> None:
    """DELETE should remove the automation and trigger a reload."""
    resp = await client.delete("/v1/config/automation?id=automation.sunset_lights", headers=auth_headers)
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "deleted"
    assert data["reloaded"] is True
    assert ("automation", "reload") in core_api_calls

    resp2 = await client.get("/v1/config/automation?id=automation.sunset_lights", headers=auth_headers)
    assert resp2.status == 404


async def test_delete_automation_not_found(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.delete("/v1/config/automation?id=nonexistent", headers=auth_headers)
    assert resp.status == 404


async def test_delete_automation_by_alias(
    client: TestClient, auth_headers: dict[str, str], core_api_calls: list[tuple[str, str]]
) -> None:
    """DELETE should find the automation by alias when id doesn't match."""
    resp = await client.delete(
        "/v1/config/automation?id=Turn on lights at sunset",
        headers=auth_headers,
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "deleted"
    assert ("automation", "reload") in core_api_calls

    resp2 = await client.get("/v1/config/automation?id=automation.sunset_lights", headers=auth_headers)
    assert resp2.status == 404


async def test_delete_automation_by_live_entity_id(
    client: TestClient,
    auth_headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """DELETE should fall back to /api/states when id/alias don't match the config file."""
    from companion import core_api

    async def _fake_get_states() -> list[dict[str, object]]:
        return [
            {
                "entity_id": "automation.sunset_lights_live",
                "attributes": {"id": "automation.sunset_lights"},
            }
        ]

    monkeypatch.setattr(core_api, "get_states", _fake_get_states)

    resp = await client.delete(
        "/v1/config/automation?id=automation.sunset_lights_live",
        headers=auth_headers,
    )
    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "deleted"

    resp2 = await client.get("/v1/config/automation?id=automation.sunset_lights", headers=auth_headers)
    assert resp2.status == 404


# ---------------------------------------------------------------------------
# D-26: one resolver for GET, PUT and DELETE — config id, entity_id, alias
# ---------------------------------------------------------------------------

LIVE_SUNSET = {"entity_id": "automation.sunset_live", "attributes": {"id": "automation.sunset_lights"}}
#: An automation without `id:` has no `attributes.id`; its friendly_name is its alias.
LIVE_SECURITY = {"entity_id": "automation.security_alert", "attributes": {"friendly_name": "Security Alert"}}


def _states(monkeypatch: pytest.MonkeyPatch, states: list[dict[str, object]] | None) -> None:
    from companion import core_api

    async def _fake_get_states() -> list[dict[str, object]] | None:
        return states

    monkeypatch.setattr(core_api, "get_states", _fake_get_states)


SUNSET_BODY = "id: automation.sunset_lights\nalias: Sunset Renamed\ntrigger: []\naction: []\n"


@pytest.mark.parametrize(
    "reference", ["automation.sunset_lights", "automation.sunset_live", "Turn on lights at sunset"]
)
@pytest.mark.parametrize("verb", ["GET", "PUT", "DELETE"])
async def test_every_verb_resolves_every_form_to_the_same_automation(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    verb: str,
    reference: str,
) -> None:
    """D-26: the reference a GET resolves is the one PUT and DELETE act on — and no other."""
    _states(monkeypatch, [LIVE_SUNSET])
    params = {"id": reference}
    if verb == "GET":
        resp = await client.get("/v1/config/automation", params=params, headers=auth_headers)
        assert resp.status == 200, await resp.text()
        body = await resp.json()
        assert body["id"] == "automation.sunset_lights", "the answer's id is the config id, not an echo"
        assert "Turn on lights at sunset" in body["content"]
        return
    if verb == "PUT":
        resp = await client.put(
            "/v1/config/automation", params={**params, "dry_run": "false"}, data=SUNSET_BODY, headers=auth_headers
        )
        assert resp.status == 200, await resp.text()
        text = (config_dir / "automations.yaml").read_text(encoding="utf-8")
        assert "Sunset Renamed" in text and "Door Light" in text and "Morning Coffee" in text
        return
    resp = await client.delete("/v1/config/automation", params=params, headers=auth_headers)
    assert resp.status == 200, await resp.text()
    text = (config_dir / "automations.yaml").read_text(encoding="utf-8")
    assert "sunset" not in text.lower() and "Door Light" in text and "Morning Coffee" in text


async def test_get_answers_the_config_id_so_a_client_can_tell_an_id_from_an_alias(
    client: TestClient, auth_headers: dict[str, str]
) -> None:
    """hactl proves a config id by the GET answering with that very id (hactl D-88): an alias must not."""
    resp = await client.get("/v1/config/automation", params={"id": "Morning Coffee"}, headers=auth_headers)
    assert resp.status == 200
    assert (await resp.json())["id"] == "automation.morning_coffee"


@pytest.mark.parametrize("verb", ["GET", "PUT", "DELETE"])
async def test_a_reference_naming_two_automations_is_refused_by_every_verb(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, verb: str
) -> None:
    """D-26: one automation's config id that is another's alias is ambiguous — never settled by an order.

    The old DELETE matched the id first and the alias only after: with the id
    removed by another writer in between, the same string deleted a different
    automation without a word.
    """
    path = config_dir / "automations.yaml"
    path.write_text(
        path.read_text(encoding="utf-8")
        + "\n- id: shadow\n  alias: automation.door_light\n  trigger: []\n  action: []\n",
        encoding="utf-8",
    )
    before = path.read_bytes()
    params = {"id": "automation.door_light"}
    if verb == "GET":
        resp = await client.get("/v1/config/automation", params=params, headers=auth_headers)
    elif verb == "PUT":
        resp = await client.put(
            "/v1/config/automation", params={**params, "dry_run": "false"}, data=SUNSET_BODY, headers=auth_headers
        )
    else:
        resp = await client.delete("/v1/config/automation", params=params, headers=auth_headers)
    text = await resp.text()
    assert resp.status == 409, text
    assert "'automation.door_light'" in text and "'shadow'" in text, "the refusal lists every candidate"
    assert path.read_bytes() == before


async def test_an_automation_without_an_id_resolves_by_its_entity_id(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-26: no `attributes.id`, so the entity's friendly_name is matched against id-less aliases.

    The fixture's id-less automation sits in a package, so the read answers and
    the write half refuses naming the package file (C-15).
    """
    _states(monkeypatch, [LIVE_SECURITY])
    resp = await client.get("/v1/config/automation", params={"id": "automation.security_alert"}, headers=auth_headers)
    assert resp.status == 200, await resp.text()
    body = await resp.json()
    assert body["id"] == "" and "Security Alert" in body["content"]

    before = (config_dir / "packages" / "security.yaml").read_bytes()
    resp = await client.delete(
        "/v1/config/automation", params={"id": "automation.security_alert"}, headers=auth_headers
    )
    assert resp.status == 409, await resp.text()
    assert "packages/security.yaml" in await resp.text()
    assert (config_dir / "packages" / "security.yaml").read_bytes() == before


async def test_an_entity_id_is_not_answered_404_when_the_states_cannot_be_read(
    client: TestClient, auth_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """D-26: a confident 'not found' about an instance this service could not read is a lie; 503."""
    _states(monkeypatch, None)
    resp = await client.delete("/v1/config/automation", params={"id": "automation.sunset_live"}, headers=auth_headers)
    assert resp.status == 503, await resp.text()

    # A config id still resolves without the states.
    resp = await client.get("/v1/config/automation", params={"id": "automation.sunset_lights"}, headers=auth_headers)
    assert resp.status == 200, await resp.text()
