"""Tests for the /v1/ref/scan and /v1/ref/replace endpoints."""

from __future__ import annotations

from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient

from companion import loadgraph


async def test_ref_scan_returns_hits(client: TestClient, auth_headers: dict[str, str], config_dir: Path) -> None:
    (config_dir / "configuration.yaml").write_text("sensor:\n  value: sensor.gone\n", encoding="utf-8")

    resp = await client.get("/v1/ref/scan?target=sensor.gone", headers=auth_headers)

    assert resp.status == 200
    data = await resp.json()
    assert data["target"] == "sensor.gone"
    assert data["hits"] == [{"location": "configuration.yaml", "path": "sensor.value", "matched_value": "sensor.gone"}]


async def test_ref_scan_finds_target_embedded_in_jinja_template(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text(
        "sensor:\n  value_template: \"{{ states('sensor.zisterne_liter') }}\"\n", encoding="utf-8"
    )

    resp = await client.get("/v1/ref/scan?target=sensor.zisterne_liter", headers=auth_headers)

    assert resp.status == 200
    data = await resp.json()
    assert data["hits"] == [
        {"location": "configuration.yaml", "path": "sensor.value_template", "matched_value": "sensor.zisterne_liter"}
    ]


async def test_ref_scan_boundary_rejects_longer_token(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("a: sensor.foo_bar\nb: asensor.foo\n", encoding="utf-8")

    resp = await client.get("/v1/ref/scan?target=sensor.foo", headers=auth_headers)

    assert resp.status == 200
    data = await resp.json()
    assert data["hits"] == []


async def test_ref_scan_missing_target_is_400(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    resp = await client.get("/v1/ref/scan", headers=auth_headers)
    assert resp.status == 400


async def test_ref_scan_requires_auth(client: TestClient, config_dir: Path) -> None:
    resp = await client.get("/v1/ref/scan?target=sensor.gone")
    assert resp.status == 401


async def test_ref_entities_enumerates_shaped_leaves(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("note: hello\nsensor:\n  value: light.kitchen\n", encoding="utf-8")

    resp = await client.get("/v1/ref/entities", headers=auth_headers)

    assert resp.status == 200
    data = await resp.json()
    assert {
        "location": "configuration.yaml",
        "path": "sensor.value",
        "key": "value",
        "matched_value": "light.kitchen",
    } in data["entities"]
    # The non-entity-shaped scalar "hello" is not enumerated.
    assert all(e["matched_value"] != "hello" for e in data["entities"])


async def test_ref_entities_finds_token_embedded_in_jinja_template(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text(
        "sensor:\n  value_template: \"{{ states('sensor.zisterne_liter') }}\"\n", encoding="utf-8"
    )

    resp = await client.get("/v1/ref/entities", headers=auth_headers)

    assert resp.status == 200
    data = await resp.json()
    assert {
        "location": "configuration.yaml",
        "path": "sensor.value_template",
        "key": "value_template",
        "matched_value": "sensor.zisterne_liter",
    } in data["entities"]


async def test_ref_entities_requires_auth(client: TestClient, config_dir: Path) -> None:
    resp = await client.get("/v1/ref/entities")
    assert resp.status == 401


async def test_ref_replace_dry_run_reports_but_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    cfg = config_dir / "configuration.yaml"
    original = "sensor:\n  value: sensor.gone\n"
    cfg.write_text(original, encoding="utf-8")

    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.gone", "new": "sensor.new", "dry_run": True},
        headers=auth_headers,
    )

    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "dry_run"
    assert data["changes"] == [
        {
            "location": "configuration.yaml",
            "path": "sensor.value",
            "before": "sensor.gone",
            "after": "sensor.new",
            "include_chains": [[{"file": "configuration.yaml"}]],
        }
    ]
    assert cfg.read_text(encoding="utf-8") == original


async def test_ref_replace_reports_both_entries_through_a_shared_include(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    (config_dir / "automations.yaml").write_text(
        "- id: prod_heating\n  trigger: !include common/trigger.yaml\n"
        "- id: '002'\n  trigger: !include common/trigger.yaml\n"
    )
    common = config_dir / "common"
    common.mkdir()
    (common / "trigger.yaml").write_text("entity_id: !include sensors.yaml\n")
    leaf = common / "sensors.yaml"
    leaf.write_text("- sensor.gone\n")

    for dry_run in (True, False):
        resp = await client.post(
            "/v1/ref/replace",
            json={"old": "sensor.gone", "new": "sensor.new", "dry_run": dry_run, "sources": "config"},
            headers=auth_headers,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["changes"] == [
            {
                "location": "common/sensors.yaml",
                "path": "[0]",
                "before": "sensor.gone",
                "after": "sensor.new",
                "include_chains": [
                    [
                        {"file": "configuration.yaml", "path": "automation"},
                        {"file": "automations.yaml", "entry_id": entry, "path": "trigger"},
                        {"file": "common/trigger.yaml", "path": "entity_id"},
                        {"file": "common/sensors.yaml"},
                    ]
                    for entry in ("prod_heating", "002")
                ],
            }
        ]
        assert body["searched"][0]["files"] == 4
        assert leaf.read_text() == ("- sensor.gone\n" if dry_run else "- sensor.new\n")


async def test_ref_replace_refuses_too_many_mounts_before_writing(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loadgraph, "MAX_MOUNTS", 2)
    root = config_dir / "configuration.yaml"
    original = "value: sensor.gone\na: !include common.yaml\nb: !include common.yaml\n"
    root.write_text(original)
    (config_dir / "common.yaml").write_text("value: sensor.gone\n")
    resp = await client.post(
        "/v1/ref/replace", json={"old": "sensor.gone", "new": "sensor.new", "dry_run": False}, headers=auth_headers
    )
    assert resp.status == 409
    assert root.read_text() == original
    assert not (config_dir / ".hactl_backups").exists()


async def test_ref_replace_apply_rewrites_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    cfg = config_dir / "configuration.yaml"
    cfg.write_text("sensor:\n  value: sensor.gone\n", encoding="utf-8")

    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.gone", "new": "sensor.new", "dry_run": False},
        headers=auth_headers,
    )

    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "applied"
    text = cfg.read_text(encoding="utf-8")
    assert "sensor.new" in text
    assert "sensor.gone" not in text


async def test_ref_replace_rewrites_token_embedded_in_jinja_template(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    cfg = config_dir / "configuration.yaml"
    cfg.write_text("sensor:\n  value_template: \"{{ states('sensor.zisterne_liter') }} plus 1\"\n", encoding="utf-8")

    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.zisterne_liter", "new": "sensor.zisterne_neu", "dry_run": False},
        headers=auth_headers,
    )

    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "applied"
    assert data["changes"] == [
        {
            "location": "configuration.yaml",
            "path": "sensor.value_template",
            "include_chains": [[{"file": "configuration.yaml"}]],
            "before": "sensor.zisterne_liter",
            "after": "sensor.zisterne_neu",
        }
    ]
    text = cfg.read_text(encoding="utf-8")
    assert "{{ states('sensor.zisterne_neu') }} plus 1" in text
    assert "sensor.zisterne_liter" not in text


async def test_ref_replace_boundary_leaves_longer_token_untouched(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    cfg = config_dir / "configuration.yaml"
    original = "a: sensor.foo_bar\nb: asensor.foo\n"
    cfg.write_text(original, encoding="utf-8")

    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.foo", "new": "sensor.new", "dry_run": False},
        headers=auth_headers,
    )

    assert resp.status == 200
    data = await resp.json()
    assert data["changes"] == []
    assert cfg.read_text(encoding="utf-8") == original


async def test_ref_replace_defaults_to_dry_run(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    cfg = config_dir / "configuration.yaml"
    original = "sensor:\n  value: sensor.gone\n"
    cfg.write_text(original, encoding="utf-8")

    # No dry_run in body → safe default (report only, no write).
    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.gone", "new": "sensor.new"},
        headers=auth_headers,
    )

    assert resp.status == 200
    data = await resp.json()
    assert data["status"] == "dry_run"
    assert cfg.read_text(encoding="utf-8") == original


async def test_ref_replace_missing_old_is_400(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    resp = await client.post("/v1/ref/replace", json={"new": "sensor.new"}, headers=auth_headers)
    assert resp.status == 400


async def test_ref_replace_requires_auth(client: TestClient, config_dir: Path) -> None:
    resp = await client.post("/v1/ref/replace", json={"old": "sensor.gone", "new": "sensor.new"})
    assert resp.status == 401


async def test_ref_replace_with_an_unconstructible_replacement_is_200_and_applies_everywhere(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """``2020-13-45`` spliced into a plain scalar is a malformed timestamp.

    Verifying that splice must not turn into a 500, in the preview or the
    apply, and must not leave the rename applied to some files only.
    """
    old = "binary_sensor.door_old"
    (config_dir / "configuration.yaml").write_text(
        f"automation: !include automations.yaml\nsensor:\n  value: '{old}'\n", encoding="utf-8"
    )
    (config_dir / "automations.yaml").write_text(
        f"- id: a\n  trigger:\n    - platform: state\n      entity_id: {old}\n  action: []\n", encoding="utf-8"
    )

    for dry_run in (True, False):
        resp = await client.post(
            "/v1/ref/replace", json={"old": old, "new": "2020-13-45", "dry_run": dry_run}, headers=auth_headers
        )
        assert resp.status == 200, await resp.text()
        reformatted = {c["location"]: c.get("reformatted") for c in (await resp.json())["changes"]}
        assert reformatted == {"automations.yaml": True, "configuration.yaml": None}

    assert old not in (config_dir / "configuration.yaml").read_text(encoding="utf-8")
    assert old not in (config_dir / "automations.yaml").read_text(encoding="utf-8")
