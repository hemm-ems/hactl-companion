"""The ``esphome`` and ``entries`` search sources against a real Home Assistant (hactl #199).

The unit tier proves the readers on a hand-written ``core.config_entries``. What
only a live stack can prove is that the file looks the way the reader assumes
when HA itself wrote it: helper entries are created here through HA's own
config-flow API (``group``, ``min_max``, ``template``, the three wirings the
issue names), HA saves them about a second later (``SAVE_DELAY``), and only then
does the scan have to find their source entities, under ``options``.

Observed here rather than read from HA's source:

* a schema-flow helper's entry has ``data == {}`` and the whole input in
  ``options`` (what makes "options only" lose nothing for helpers);
* what HA writes for ``subentries`` on a helper entry (an empty list);
* no hit on a live instance ever comes from outside ``options``, with HA's own
  onboarding entries (``met``, ``sun``, ...) in the same file.

Self-contained: every id carries a ``ref199`` prefix, the entries are removed
again, and the ESPHome files live in a directory this module owns.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Iterator
from typing import Any

import pytest
import requests

from tests.integration.conftest import COMPOSE_FILE

SOURCE = "sensor.ref199_source"
ESPHOME_SOURCE = "sensor.ref199_esphome_source"
SECRET_TARGET = "sensor.ref199_in_secrets"
ESPHOME_DIR = "esphome/ref199"

_NODE = f"""\
substitutions:
  room: ref199
esphome:
  name: ref199-node
  <<: !include common.yaml
wifi:
  password: !secret ref199_wifi
sensor:
  - platform: homeassistant
    id: src
    entity_id: {ESPHOME_SOURCE}
  - platform: template
    name: "${{room}} copy"
    lambda: !lambda |-
      return id(src).state;
"""


def _container_python(script: str) -> str:
    """Run ``script`` in the companion container, which shares HA's /config volume."""
    result = subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, "exec", "-T", "companion", "python3", "-"],
        input=script,
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )
    return result.stdout


def _seed_esphome() -> None:
    files = {
        f"{ESPHOME_DIR}/node.yaml": _NODE,
        f"{ESPHOME_DIR}/common.yaml": "platform: esp32\nboard: esp32dev\n",
        f"{ESPHOME_DIR}/.esphome/build/node.yaml": f"x: {SECRET_TARGET}\n",
        f"{ESPHOME_DIR}/secrets.yaml": f"ref199_wifi: {SECRET_TARGET}\n",
    }
    _container_python(
        "from pathlib import Path\n"
        + "".join(
            f"p = Path('/config') / {path!r}\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text({body!r})\n"
            for path, body in files.items()
        )
    )


def _stored_entries() -> list[dict[str, Any]]:
    """``core.config_entries`` exactly as HA wrote it, read past the companion's guard."""
    out = _container_python(
        "import json, pathlib\n"
        "p = pathlib.Path('/config/.storage/core.config_entries')\n"
        "print(p.read_text() if p.exists() else 'null')\n"
    )
    doc = json.loads(out)
    return [] if doc is None else list(doc["data"]["entries"])


def _flow(ha_url: str, headers: dict[str, str], handler: str, *steps: dict[str, Any]) -> str:
    """Run a config flow to its end through HA's REST API and return the new entry's id."""
    r = requests.post(
        f"{ha_url}/api/config/config_entries/flow", json={"handler": handler}, headers=headers, timeout=30
    )
    assert r.status_code == 200, r.text
    result = r.json()
    for step in steps:
        r = requests.post(
            f"{ha_url}/api/config/config_entries/flow/{result['flow_id']}", json=step, headers=headers, timeout=30
        )
        assert r.status_code == 200, f"{handler} {step}: {r.text}"
        result = r.json()
    assert result["type"] == "create_entry", f"{handler}: flow ended in {result}"
    return str(result["result"]["entry_id"])


@pytest.fixture(scope="module")
def helper_entries(ha_url: str, ha_token: str, _ha_ready: None) -> Iterator[dict[str, str]]:
    """domain -> entry_id for three helpers whose options reference ``SOURCE``."""
    headers = {"Authorization": f"Bearer {ha_token}"}
    created: dict[str, str] = {}
    try:
        created["group"] = _flow(
            ha_url,
            headers,
            "group",
            {"next_step_id": "sensor"},
            {"name": "ref199 group", "entities": [SOURCE, "sensor.ref199_other"], "hide_members": False, "type": "max"},
        )
        created["min_max"] = _flow(
            ha_url,
            headers,
            "min_max",
            {"name": "ref199 minmax", "entity_ids": [SOURCE], "type": "max", "round_digits": 2},
        )
        created["template"] = _flow(
            ha_url,
            headers,
            "template",
            {"next_step_id": "sensor"},
            {"name": "ref199 template", "state": f"{{{{ states('{SOURCE}') | float(0) * 2 }}}}"},
        )
        _seed_esphome()
        yield created
    finally:
        for entry_id in created.values():
            requests.delete(f"{ha_url}/api/config/config_entries/entry/{entry_id}", headers=headers, timeout=30)
        _container_python(f"import shutil\nshutil.rmtree('/config/{ESPHOME_DIR}', ignore_errors=True)\n")


def _scan(companion_url: str, headers: dict[str, str], target: str, sources: str) -> dict[str, Any]:
    r = requests.get(
        f"{companion_url}/v1/ref/scan", params={"target": target, "sources": sources}, headers=headers, timeout=60
    )
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def _scan_until(
    companion_url: str, headers: dict[str, str], target: str, sources: str, want: int, timeout: float = 20
) -> dict[str, Any]:
    """Poll past HA's debounced save (``SAVE_DELAY`` = 1 s) until ``want`` hits are visible."""
    deadline = time.monotonic() + timeout
    while True:
        body = _scan(companion_url, headers, target, sources)
        if len(body["hits"]) >= want or time.monotonic() > deadline:
            return body
        time.sleep(0.5)


def test_ha_writes_helper_input_to_options_only(helper_entries: dict[str, str]) -> None:
    """The observation the `entries` source rests on: for these helpers, nothing is in `data`."""
    deadline = time.monotonic() + 20
    while True:
        stored = {e["entry_id"]: e for e in _stored_entries()}
        if set(helper_entries.values()) <= stored.keys() or time.monotonic() > deadline:
            break
        time.sleep(0.5)

    for domain, entry_id in helper_entries.items():
        entry = stored[entry_id]
        assert entry["domain"] == domain
        assert entry["data"] == {}, f"{domain}: HA put user input in data: {entry['data']}"
        assert SOURCE in json.dumps(entry["options"]), f"{domain}: options lack the source: {entry['options']}"
        assert entry.get("subentries", []) == [], f"{domain}: a helper entry carries subentries: {entry}"


def test_scan_finds_the_source_in_every_helper_entry(
    companion_url: str, ha_token: str, helper_entries: dict[str, str]
) -> None:
    headers = {"Authorization": f"Bearer {ha_token}"}

    body = _scan_until(companion_url, headers, SOURCE, "entries", want=3)

    found = {(h["domain"], h["entry_id"], h["location"], h["path"]) for h in body["hits"]}
    assert found == {
        ("group", helper_entries["group"], f"config_entry:{helper_entries['group']}", "options.entities[0]"),
        ("min_max", helper_entries["min_max"], f"config_entry:{helper_entries['min_max']}", "options.entity_ids[0]"),
        ("template", helper_entries["template"], f"config_entry:{helper_entries['template']}", "options.state"),
    }
    entries_row = body["searched"][0]
    assert entries_row["source"] == "entries" and entries_row["present"] is True
    assert entries_row["entries"] >= 3


def test_no_live_hit_comes_from_outside_options(
    companion_url: str, ha_token: str, helper_entries: dict[str, str]
) -> None:
    """HA's onboarding entries share the file; a pattern matching anything still reaches options only."""
    headers = {"Authorization": f"Bearer {ha_token}"}
    _scan_until(companion_url, headers, SOURCE, "entries", want=3)

    r = requests.get(
        f"{companion_url}/v1/ref/grep",
        params={"term": ".", "regex": "true", "sources": "entries"},
        headers=headers,
        timeout=60,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["hits"], "the helpers' options should match `.`"
    assert all(h["path"].startswith("options") for h in body["hits"]), body["hits"]
    assert {h["domain"] for h in body["hits"]} <= {"group", "min_max", "template"}
    assert body["searched"][0]["scope"] == "helpers"


def test_esphome_node_is_searched_and_secrets_never(
    companion_url: str, ha_token: str, helper_entries: dict[str, str]
) -> None:
    headers = {"Authorization": f"Bearer {ha_token}"}

    hit = _scan(companion_url, headers, ESPHOME_SOURCE, "esphome")
    hidden = _scan(companion_url, headers, SECRET_TARGET, "config,esphome,entries")

    assert [(h["location"], h["path"]) for h in hit["hits"]] == [(f"{ESPHOME_DIR}/node.yaml", "sensor[0].entity_id")]
    assert "skipped" not in hit, hit["skipped"]
    assert hidden["hits"] == []


def test_replace_reports_both_sources_unwritable_and_leaves_them(
    companion_url: str, ha_token: str, helper_entries: dict[str, str]
) -> None:
    headers = {"Authorization": f"Bearer {ha_token}"}
    _scan_until(companion_url, headers, SOURCE, "entries", want=3)
    before = {e["entry_id"]: e["options"] for e in _stored_entries()}

    r = requests.post(
        f"{companion_url}/v1/ref/replace",
        json={"old": SOURCE, "new": "sensor.ref199_renamed", "dry_run": False, "sources": "entries"},
        headers=headers,
        timeout=60,
    )
    assert r.status_code == 200, r.text
    body = r.json()

    assert body["changes"] == []
    assert {u["entry_id"] for u in body["unwritable"]} == set(helper_entries.values())
    assert all(u["reason"] == f"config entry {u['entry_id']} (use the options flow)" for u in body["unwritable"])
    after = {e["entry_id"]: e["options"] for e in _stored_entries()}
    assert {k: after[k] for k in helper_entries.values()} == {k: before[k] for k in helper_entries.values()}


def _entities(companion_url: str, headers: dict[str, str], **params: str) -> dict[str, Any]:
    r = requests.get(f"{companion_url}/v1/ref/entities", params=params, headers=headers, timeout=60)
    assert r.status_code == 200, r.text
    body: dict[str, Any] = r.json()
    return body


def test_entities_enumerates_the_esphome_node_and_the_helper_options(
    companion_url: str, ha_token: str, helper_entries: dict[str, str]
) -> None:
    """hactl-companion #169: ``ref validate`` needs the ids that live only outside the YAML config."""
    headers = {"Authorization": f"Bearer {ha_token}"}
    _scan_until(companion_url, headers, SOURCE, "entries", want=3)

    plain = _entities(companion_url, headers)
    body = _entities(companion_url, headers, sources="esphome,entries")

    found = {(e["source"], e["location"], e["path"], e["matched_value"]) for e in body["entities"]}
    assert ("esphome", f"{ESPHOME_DIR}/node.yaml", "sensor[0].entity_id", ESPHOME_SOURCE) in found
    for domain, path in (("group", "options.entities[0]"), ("min_max", "options.entity_ids[0]")):
        entry_id = helper_entries[domain]
        assert ("entries", f"config_entry:{entry_id}", path, SOURCE) in found, (domain, sorted(found))
    template = [e for e in body["entities"] if e.get("entry_id") == helper_entries["template"]]
    assert {(e["path"], e["matched_value"], e["domain"]) for e in template} == {("options.state", SOURCE, "template")}
    # HA's onboarding entries (met, sun, ...) share the file and are not helpers: never read.
    assert {e["domain"] for e in body["entities"] if e["source"] == "entries"} <= {"group", "min_max", "template"}
    assert SECRET_TARGET not in json.dumps(body), "an ESPHome secrets.yaml or build file was read"
    assert [(r["source"], r["present"]) for r in body["searched"]] == [("esphome", True), ("entries", True)]
    assert body["searched"][1]["scope"] == "helpers"
    # Without `sources` both ids are invisible: the gap #169 reported.
    assert not {SOURCE, ESPHOME_SOURCE} & {e["matched_value"] for e in plain["entities"]}
    assert "searched" not in plain


MENTIONS_DIR = "esphome/ref247"


def test_skipped_node_says_whether_it_mentions_the_ids(companion_url: str, ha_token: str, _ha_ready: None) -> None:
    """hactl #247 (D-16), in the shipped image over the real /config volume.

    The real house's node had a prose line without its `#` and `- <<: !include` items; it named none of the
    ids a delete was about, and every reference check went partial. With `ids` it says so, per file.
    """
    headers = {"Authorization": f"Bearer {ha_token}"}
    broken = "esphome:\n  name: ref247\npackages:\n  - <<: !include common.yaml\nthis note lost its hash\n"
    files = {
        f"{MENTIONS_DIR}/quiet.yaml": broken,
        f"{MENTIONS_DIR}/names_it.yaml": broken + f"sensor:\n  - entity_id: {ESPHOME_SOURCE}\n",
        f"{MENTIONS_DIR}/secrets.yaml": f"pw: {ESPHOME_SOURCE}\n",
    }
    _container_python(
        "from pathlib import Path\n"
        + "".join(
            f"p = Path('/config') / {path!r}\np.parent.mkdir(parents=True, exist_ok=True)\np.write_text({body!r})\n"
            for path, body in files.items()
        )
    )
    try:
        plain = requests.get(
            f"{companion_url}/v1/ref/scan",
            params={"target": ESPHOME_SOURCE, "sources": "esphome"},
            headers=headers,
            timeout=60,
        )
        asked = requests.get(
            f"{companion_url}/v1/ref/scan",
            params={"target": ESPHOME_SOURCE, "sources": "esphome", "ids": ESPHOME_SOURCE},
            headers=headers,
            timeout=60,
        )
        assert plain.status_code == 200, plain.text
        assert asked.status_code == 200, asked.text
        ours = [s for s in asked.json()["skipped"] if s["location"].startswith(MENTIONS_DIR)]
        assert ours == [
            {"location": f"{MENTIONS_DIR}/names_it.yaml", "reason": "unparseable", "mentions": True},
            {"location": f"{MENTIONS_DIR}/quiet.yaml", "reason": "unparseable", "mentions": False},
        ]
        assert all("mentions" not in s for s in plain.json()["skipped"]), plain.json()["skipped"]
    finally:
        _container_python(f"import shutil\nshutil.rmtree('/config/{MENTIONS_DIR}', ignore_errors=True)\n")
