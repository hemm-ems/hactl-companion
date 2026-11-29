"""Inputs for the ``esphome`` and ``entries`` search sources (hactl #199).

The config-entry shape is the one ``homeassistant/config_entries.py``
(``ConfigEntry.as_storage_fragment``, HA 2026.11.2) writes, trimmed to the keys
this service reads plus the two it must never read (``data``, ``subentries``).
It is a unit-tier input only: ``tests/integration/test_refsources.py`` has HA
create real helper entries through its own flow API and write the file itself.

The ESPHome shapes are the ones the research probed against this service's
parser (workspace ``R2-198-199-inventory-grep.md``, #199) and that hactl's
realistic fixture carries from the reference house: a merge key whose value is
an ``!include`` (20+ sites there), ``!lambda``, ``!secret``, ``!extend``,
``!include {file, vars}`` and ``${substitutions}``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

#: A credential that must never appear in any response, whatever is searched.
DATA_SECRET = "sensor.leaked_from_data"
SUBENTRY_SECRET = "sensor.leaked_from_subentry"
OPTION_API_KEY = "hunter2_apikey_in_options"

ESPHOME_NODE = """\
substitutions:
  room: kitchen
esphome:
  name: probe-node
  <<: !include common/board.yaml
packages:
  wifi: !include {file: common/wifi.yaml, vars: {room: kitchen}}
wifi:
  password: !secret wifi_password
sensor:
  - platform: homeassistant
    id: outdoor
    entity_id: sensor.gone
  - platform: template
    name: "Kitchen ${room} copy"
    lambda: !lambda |-
      return id(outdoor).state;
  - id: !extend outdoor
    filters: []
on_boot:
  - homeassistant.action:
      action: light.turn_on
      data:
        entity_id: light.${room}_ceiling
"""

ESPHOME_BOARD = "platform: esp32\nboard: esp32dev\n"


def seed_esphome(config_dir: Path) -> None:
    """A node, its included fragments, a build cache and a secrets file that must stay unread."""
    esphome = config_dir / "esphome"
    (esphome / "common").mkdir(parents=True, exist_ok=True)
    (esphome / ".esphome" / "build").mkdir(parents=True, exist_ok=True)
    (esphome / "probe_node.yaml").write_text(ESPHOME_NODE, encoding="utf-8")
    (esphome / "common" / "board.yaml").write_text(ESPHOME_BOARD, encoding="utf-8")
    (esphome / "common" / "wifi.yaml").write_text("ssid: ${room}_net\n", encoding="utf-8")
    # Build output ESPHome regenerates; a hit here would be a copy, not a source.
    (esphome / ".esphome" / "build" / "probe_node.yaml").write_text("x: sensor.gone\n", encoding="utf-8")
    (esphome / "secrets.yaml").write_text("wifi_password: sensor.gone_secret_wifi\n", encoding="utf-8")


def _entry(entry_id: str, domain: str, title: str, options: dict[str, Any], **extra: Any) -> dict[str, Any]:
    return {
        "created_at": "2026-11-26T10:00:00.000000+00:00",
        "data": extra.pop("data", {}),
        "disabled_by": None,
        "discovery_keys": {},
        "domain": domain,
        "entry_id": entry_id,
        "minor_version": 1,
        "modified_at": "2026-11-26T10:00:00.000000+00:00",
        "options": options,
        "pref_disable_new_entities": False,
        "pref_disable_polling": False,
        "source": "user",
        "subentries": extra.pop("subentries", []),
        "title": title,
        "unique_id": None,
        "version": 1,
    }


#: entry_id -> entry. A group and a template helper reference sensor.gone; an
#: integration keeps a credential in `data` (matching the term) and an API key in
#: `options`; a subentry carries an entity id in its `data`.
ENTRIES: list[dict[str, Any]] = [
    _entry(
        "01GROUPENTRY",
        "group",
        "Probe group",
        {"group_type": "sensor", "entities": ["sensor.gone", "sensor.other"], "hide_members": False, "type": "max"},
    ),
    _entry(
        "01TEMPLATEENTRY",
        "template",
        "Probe template",
        {"template_type": "sensor", "state": "{{ states('sensor.gone') | float(0) * 2 }}"},
    ),
    _entry(
        "01CLOUDENTRY",
        "forecast_solar",
        "Probe integration",
        {"api_key": OPTION_API_KEY, "declination": 25},
        data={"password": DATA_SECRET, "username": "sensor.gone"},
        subentries=[
            {
                "data": {"entity_id": SUBENTRY_SECRET, "token": "sensor.gone"},
                "subentry_id": "01SUB",
                "subentry_type": "plane",
                "title": "Plane",
                "unique_id": None,
            }
        ],
    ),
]


def seed_config_entries(config_dir: Path, entries: list[dict[str, Any]] | None = None) -> Path:
    path = config_dir / ".storage" / "core.config_entries"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = {
        "version": 1,
        "minor_version": 5,
        "key": "core.config_entries",
        "data": {"entries": ENTRIES if entries is None else entries},
    }
    path.write_text(json.dumps(document, indent=2), encoding="utf-8")
    return path


def seed_all(config_dir: Path) -> None:
    """configuration.yaml with one hit, plus both extra sources."""
    (config_dir / "configuration.yaml").write_text("sensor:\n  value: sensor.gone\n", encoding="utf-8")
    seed_esphome(config_dir)
    seed_config_entries(config_dir)
