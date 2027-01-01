"""The opt-in ``esphome`` and ``entries`` search sources of the ``ref`` routes (hactl #199).

What these pin, in the order the request reaches them:

* ``sources`` is parsed strictly: an unknown or empty name is a 400 on every
  route, never a quiet config-only answer;
* a request that does not name ``sources`` is answered exactly as before the
  parameter existed, with both new sources seeded on disk (Jan's decision of
  2026-11-26: hactl's policy verdicts use the default);
* ``esphome``: the merge-key and tag shapes a real house carries parse, ``.esphome/``
  and ``secrets.yaml`` are never opened, a file that does not parse is a
  ``skipped`` record and never a 500, a missing directory is ``present: false``;
* ``entries``: ``options`` only. The ``data`` and subentry payloads hold
  credentials (C-3) and no term, regex or target ever surfaces them; template
  Jinja in options is found; ``grep`` reads helper domains only;
* ``ref replace`` writes neither source and reports their hits as ``unwritable``
  (C-19).
"""

from __future__ import annotations

import json
import pathlib
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient

from companion.refscan import SKIP_UNPARSEABLE, SKIP_UNREADABLE
from companion.refsources import (
    ALL_SOURCES,
    DEFAULT_SOURCES,
    ESPHOME_UNWRITABLE_REASON,
    GREP_ENTRY_DOMAINS,
    SourcesError,
    entry_unwritable_reason,
    load_esphome_tree,
    parse_sources,
)
from tests.refsources_fixture import (
    DATA_SECRET,
    ENTRIES,
    OPTION_API_KEY,
    SUBENTRY_SECRET,
    seed_all,
    seed_config_entries,
    seed_esphome,
)

ALL = "config,esphome,entries"


@pytest.fixture
def seeded(config_dir: Path) -> Path:
    seed_all(config_dir)
    return config_dir


async def _get(client: TestClient, auth_headers: dict[str, str], route: str, **params: str) -> dict[str, Any]:
    resp = await client.get(route, params=params, headers=auth_headers)
    assert resp.status == 200, await resp.text()
    body: dict[str, Any] = await resp.json()
    return body


async def _replace(client: TestClient, auth_headers: dict[str, str], **body: Any) -> dict[str, Any]:
    resp = await client.post("/v1/ref/replace", json=body, headers=auth_headers)
    assert resp.status == 200, await resp.text()
    payload: dict[str, Any] = await resp.json()
    return payload


def _locations(body: dict[str, Any]) -> set[str]:
    return {h["location"] for h in body["hits"]}


# ---------------------------------------------------------------------------
# Parsing `sources`
# ---------------------------------------------------------------------------


def test_parse_sources_default_and_order() -> None:
    assert parse_sources(None) == DEFAULT_SOURCES == ("config",)
    assert parse_sources("entries,config,entries") == ("config", "entries")
    assert parse_sources(" esphome ") == ("esphome",)
    assert parse_sources(ALL) == ALL_SOURCES


@pytest.mark.parametrize("raw", ["", ",", "config,", "esphom", "config,dashboards", "CONFIG"])
def test_parse_sources_refuses(raw: str) -> None:
    with pytest.raises(SourcesError):
        parse_sources(raw)


@pytest.mark.parametrize(
    ("method", "url", "kwargs"),
    [
        ("GET", "/v1/ref/grep?term=gone&sources=esphom", {}),
        ("GET", "/v1/ref/scan?target=sensor.gone&sources=", {}),
        ("GET", "/v1/ref/entities?sources=config,esphom", {}),
        ("POST", "/v1/ref/replace", {"json": {"old": "sensor.gone", "new": "sensor.x", "sources": "nope"}}),
        ("POST", "/v1/ref/replace", {"json": {"old": "sensor.gone", "new": "sensor.x", "sources": ["config"]}}),
    ],
)
async def test_an_unknown_source_is_400(
    client: TestClient, auth_headers: dict[str, str], seeded: Path, method: str, url: str, kwargs: dict[str, Any]
) -> None:
    resp = await client.request(method, url, headers=auth_headers, **kwargs)
    assert resp.status == 400, await resp.text()
    assert "sources" in (await resp.json())["error"]["message"]


# ---------------------------------------------------------------------------
# The default is today's answer
# ---------------------------------------------------------------------------


async def test_omitted_sources_is_the_old_response_byte_for_byte(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """Both extra sources hold the target, and none of it reaches a request that did not ask."""
    grep = await _get(client, auth_headers, "/v1/ref/grep", term="sensor.gone")
    scan = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone")
    replace = await _replace(client, auth_headers, old="sensor.gone", new="sensor.new")
    entities = await _get(client, auth_headers, "/v1/ref/entities")

    assert entities == {
        "entities": [
            {"location": "configuration.yaml", "path": "sensor.value", "key": "value", "matched_value": "sensor.gone"}
        ]
    }
    assert scan == {
        "target": "sensor.gone",
        "hits": [{"location": "configuration.yaml", "path": "sensor.value", "matched_value": "sensor.gone"}],
    }
    assert grep["hits"] == [
        {
            "location": "configuration.yaml",
            "path": "sensor.value",
            "key": "value",
            "kind": "value",
            "matched_value": "sensor.gone",
        }
    ]
    assert grep["sources"] == [{"location": "configuration.yaml", "key_hits": 0, "value_hits": 1}]
    assert "searched" not in grep
    assert replace == {
        "status": "dry_run",
        "changes": [
            {
                "location": "configuration.yaml",
                "path": "sensor.value",
                "before": "sensor.gone",
                "after": "sensor.new",
                "include_chains": [[{"file": "configuration.yaml"}]],
            }
        ],
    }


async def test_sources_config_is_the_default_search_with_the_new_fields(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    plain = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone")
    named = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="config")

    assert named["searched"] == [{"source": "config", "files": 1, "present": True}]
    assert [{k: v for k, v in h.items() if k != "source"} for h in named["hits"]] == plain["hits"]
    assert {h["source"] for h in named["hits"]} == {"config"}


# ---------------------------------------------------------------------------
# esphome
# ---------------------------------------------------------------------------


async def test_esphome_node_references_are_found(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="esphome")

    assert body["hits"] == [
        {
            "location": "esphome/probe_node.yaml",
            "path": "sensor[0].entity_id",
            "matched_value": "sensor.gone",
            "source": "esphome",
        }
    ]
    # probe_node.yaml, common/board.yaml, common/wifi.yaml — not the build cache, not secrets.yaml.
    assert body["searched"] == [{"source": "esphome", "files": 3, "present": True}]
    assert "skipped" not in body


@pytest.mark.parametrize(
    ("term", "location", "path"),
    [
        ("common/board.yaml", "esphome/probe_node.yaml", "esphome.<<"),  # `<<: !include` is an ordinary key
        ("id(outdoor).state", "esphome/probe_node.yaml", "sensor[1].lambda"),  # `!lambda` body as text
        ("common/wifi.yaml", "esphome/probe_node.yaml", "packages.wifi.file"),  # `!include {file, vars}`
        ("${room}", "esphome/probe_node.yaml", "sensor[1].name"),  # substitutions are text
        ("wifi_password", "esphome/probe_node.yaml", "wifi.password"),  # a secret's NAME, never its value
        ("esp32dev", "esphome/common/board.yaml", "board"),
    ],
)
async def test_esphome_shapes_parse_and_are_searchable_as_text(
    client: TestClient, auth_headers: dict[str, str], seeded: Path, term: str, location: str, path: str
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/grep", term=term, sources="esphome", case_sensitive="true")

    assert (location, path) in {(h["location"], h["path"]) for h in body["hits"] if h["kind"] == "value"}
    assert "skipped" not in body


def test_extend_and_alias_shapes() -> None:
    tree = load_esphome_tree("base: &b\n  x: sensor.anchor\nother:\n  <<: *b\n  id: !extend my_id\nn: 12\nf: on\n")

    assert tree["base"] == {"x": "sensor.anchor"}
    # The alias is reported once, where the anchor writes it.
    assert tree["other"] == {"<<": None, "id": "my_id"}
    assert tree["n"] is None  # a number is not text, the config half's rule


async def test_substitution_built_ids_are_a_stated_blind_spot(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """`light.${room}_ceiling` is `light.kitchen_ceiling` only after ESPHome substitutes; nothing here does."""
    body = await _get(client, auth_headers, "/v1/ref/scan", target="light.kitchen_ceiling", sources="esphome")
    assert body["hits"] == []


async def test_build_cache_and_secrets_are_never_opened(
    client: TestClient, auth_headers: dict[str, str], seeded: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[Path] = []
    real_read_text = pathlib.Path.read_text

    def spy(self: Path, *args: Any, **kwargs: Any) -> str:
        opened.append(self)
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "read_text", spy)
    grep = await _get(client, auth_headers, "/v1/ref/grep", term="gone", sources="esphome")
    scan = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="esphome")

    names = {p.relative_to(seeded).as_posix() for p in opened if p.is_relative_to(seeded)}
    assert "esphome/probe_node.yaml" in names, "the spy saw nothing: is the walk still using read_text?"
    assert not {n for n in names if n.endswith("secrets.yaml") or "/.esphome/" in n}
    for body in (grep, scan):
        assert not {loc for loc in _locations(body) if ".esphome" in loc or "secrets" in loc}
        assert "skipped" not in body  # excluded by definition, not "could not read"


async def test_an_unparseable_node_is_skipped_never_a_500(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    (seeded / "esphome" / "broken.yaml").write_text("sensor:\n  - platform: [\n", encoding="utf-8")
    (seeded / "esphome" / "latin1.yaml").write_bytes(b"name: k\xfcche\n")

    for route, params in (("/v1/ref/scan", {"target": "sensor.gone"}), ("/v1/ref/grep", {"term": "gone"})):
        body = await _get(client, auth_headers, route, sources="esphome", **params)
        assert body["skipped"] == [
            {"location": "esphome/broken.yaml", "reason": SKIP_UNPARSEABLE},
            {"location": "esphome/latin1.yaml", "reason": SKIP_UNPARSEABLE},
        ]
        assert "esphome/probe_node.yaml" in _locations(body), "the walk must go on past a broken node"
        assert body["searched"] == [{"source": "esphome", "files": 3, "present": True}]


async def test_no_esphome_directory_is_not_present_not_an_error(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="config,esphome")

    assert body["searched"][1] == {"source": "esphome", "files": 0, "present": False}
    assert "skipped" not in body


async def test_esphome_symlinked_out_of_the_config_dir_is_refused(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "node.yaml").write_text("x: sensor.gone\n", encoding="utf-8")
    (config_dir / "esphome").symlink_to(outside, target_is_directory=True)

    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="esphome")

    assert body["hits"] == []
    assert body["skipped"] == [{"location": "esphome", "reason": SKIP_UNREADABLE}]


# ---------------------------------------------------------------------------
# entries
# ---------------------------------------------------------------------------


async def test_entry_options_are_found_with_the_entry_identity(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="entries")

    assert body["hits"] == [
        {
            "location": "config_entry:01GROUPENTRY",
            "path": "options.entities[0]",
            "matched_value": "sensor.gone",
            "source": "entries",
            "entry_id": "01GROUPENTRY",
            "domain": "group",
            "title": "Probe group",
        },
        {
            # A template helper's Jinja: the case `ent related`'s whole-string match cannot see.
            "location": "config_entry:01TEMPLATEENTRY",
            "path": "options.state",
            "matched_value": "sensor.gone",
            "source": "entries",
            "entry_id": "01TEMPLATEENTRY",
            "domain": "template",
            "title": "Probe template",
        },
    ]
    assert body["searched"] == [{"source": "entries", "entries": len(ENTRIES), "present": True, "scope": "all"}]


async def test_entry_data_and_subentries_are_never_returned(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """The forecast_solar entry's `data` and subentry both contain `sensor.gone`; neither is a hit."""
    replies = [
        await client.get("/v1/ref/scan", params={"target": t, "sources": ALL}, headers=auth_headers)
        for t in ("sensor.gone", DATA_SECRET, SUBENTRY_SECRET)
    ]
    replies += [
        await client.get("/v1/ref/grep", params={"term": t, "sources": ALL}, headers=auth_headers)
        for t in ("leaked", "gone", "hunter2")
    ]
    replies.append(
        await client.get("/v1/ref/grep", params={"term": ".", "regex": "true", "sources": ALL}, headers=auth_headers)
    )
    replies.append(
        await client.post(
            "/v1/ref/replace",
            json={"old": "sensor.gone", "new": "sensor.new", "sources": ALL},
            headers=auth_headers,
        )
    )

    for resp in replies:
        assert resp.status == 200, await resp.text()
        body = await resp.json()
        # The request's own term is echoed back by design; everything else is what was read.
        text = json.dumps({k: v for k, v in body.items() if k not in ("target", "term")})
        for secret in (DATA_SECRET, SUBENTRY_SECRET, OPTION_API_KEY, "username", "token", "subentr"):
            assert secret not in text, f"{resp.url}: {secret!r} reached the response"
        for hit in body.get("hits", []) + body.get("unwritable", []):
            assert not hit["path"].startswith(("data", "subentries")), hit


async def test_scan_over_every_entry_reports_only_the_target(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """An option of a non-helper entry is matched, but the answer is the caller's own string and a path."""
    body = await _get(client, auth_headers, "/v1/ref/scan", target=OPTION_API_KEY, sources="entries")

    assert [(h["location"], h["path"], h["matched_value"]) for h in body["hits"]] == [
        ("config_entry:01CLOUDENTRY", "options.api_key", OPTION_API_KEY)
    ]


async def test_grep_reads_helper_entries_only(client: TestClient, auth_headers: dict[str, str], seeded: Path) -> None:
    body = await _get(client, auth_headers, "/v1/ref/grep", term="states(", sources="entries")

    assert [(h["location"], h["path"], h["key"], h["matched_value"]) for h in body["hits"]] == [
        ("config_entry:01TEMPLATEENTRY", "options.state", "state", "{{ states('sensor.gone') | float(0) * 2 }}")
    ]
    assert body["hits"][0]["domain"] == "template"
    assert body["sources"] == [
        {"location": "config_entry:01TEMPLATEENTRY", "source": "entries", "key_hits": 0, "value_hits": 1}
    ]
    helper_count = sum(1 for e in ENTRIES if e["domain"] in GREP_ENTRY_DOMAINS)
    assert body["searched"] == [{"source": "entries", "entries": helper_count, "present": True, "scope": "helpers"}]


async def test_grep_never_emits_the_options_wrapper_as_a_key_hit(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/grep", term="options", sources="entries")
    assert body["hits"] == []


async def test_no_config_entries_store_is_not_present(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="entries")

    assert body["searched"] == [{"source": "entries", "entries": 0, "present": False, "scope": "all"}]
    assert "skipped" not in body


@pytest.mark.parametrize("content", ["{not json", '{"data": {"entries": "nope"}}', "[]"])
async def test_an_unreadable_store_is_skipped(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, content: str
) -> None:
    store = seed_config_entries(config_dir)
    store.write_text(content, encoding="utf-8")

    body = await _get(client, auth_headers, "/v1/ref/scan", target="sensor.gone", sources="entries")

    assert body["hits"] == []
    assert body["skipped"] == [{"location": ".storage/core.config_entries", "reason": SKIP_UNPARSEABLE}]


async def test_the_path_guard_still_refuses_storage_to_the_config_walk(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """Reading `entries` is a fixed-key reader; an `!include` of the same file stays refused (C-3)."""
    (seeded / "configuration.yaml").write_text("x: !include .storage/core.config_entries\n", encoding="utf-8")

    body = await _get(client, auth_headers, "/v1/ref/grep", term="leaked", sources=ALL)

    assert body["hits"] == []
    assert body["skipped"] == [{"location": ".storage/core.config_entries", "reason": SKIP_UNREADABLE}]


# ---------------------------------------------------------------------------
# entities: the enumeration `ref validate` diffs, over every source (#169)
# ---------------------------------------------------------------------------


async def test_entities_sources_config_is_the_default_with_the_new_fields(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    plain = await _get(client, auth_headers, "/v1/ref/entities")
    named = await _get(client, auth_headers, "/v1/ref/entities", sources="config")

    assert named["searched"] == [{"source": "config", "files": 1, "present": True}]
    assert [{k: v for k, v in e.items() if k != "source"} for e in named["entities"]] == plain["entities"]
    assert {e["source"] for e in named["entities"]} == {"config"}
    assert "searched" not in plain, "an older companion's answer has no `searched`; the default must stay that way"


async def test_entities_over_esphome_reads_the_node_files_only(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/entities", sources="esphome")

    rows = {(e["location"], e["path"], e["key"], e["matched_value"]) for e in body["entities"]}
    assert ("esphome/probe_node.yaml", "sensor[0].entity_id", "entity_id", "sensor.gone") in rows
    # A `homeassistant.action` call names a service, the shape `key` tells apart, as in the config half.
    assert ("esphome/probe_node.yaml", "on_boot[0].homeassistant.action.action", "action", "light.turn_on") in rows
    assert {e["source"] for e in body["entities"]} == {"esphome"}
    assert not {e["location"] for e in body["entities"] if ".esphome" in e["location"] or "secrets" in e["location"]}
    assert "sensor.gone_secret_wifi" not in json.dumps(body), "secrets.yaml was read"
    assert body["searched"] == [{"source": "esphome", "files": 3, "present": True}]
    assert "skipped" not in body


async def test_entities_over_entries_reads_helper_options_with_the_entry_identity(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/entities", sources="entries")

    assert body["entities"] == [
        {
            "location": "config_entry:01GROUPENTRY",
            "path": "options.entities[0]",
            "key": "entities",
            "matched_value": "sensor.gone",
            "source": "entries",
            "entry_id": "01GROUPENTRY",
            "domain": "group",
            "title": "Probe group",
        },
        {
            "location": "config_entry:01GROUPENTRY",
            "path": "options.entities[1]",
            "key": "entities",
            "matched_value": "sensor.other",
            "source": "entries",
            "entry_id": "01GROUPENTRY",
            "domain": "group",
            "title": "Probe group",
        },
        {
            # A template helper's Jinja: one row per embedded token.
            "location": "config_entry:01TEMPLATEENTRY",
            "path": "options.state",
            "key": "state",
            "matched_value": "sensor.gone",
            "source": "entries",
            "entry_id": "01TEMPLATEENTRY",
            "domain": "template",
            "title": "Probe template",
        },
    ]
    helper_count = sum(1 for e in ENTRIES if e["domain"] in GREP_ENTRY_DOMAINS)
    assert body["searched"] == [{"source": "entries", "entries": helper_count, "present": True, "scope": "helpers"}]


async def test_entities_never_return_an_entity_shaped_credential(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    """D-10: entities sends back what it found, so a non-helper's options are never read, nor any data."""
    shaped = "my.secret_pw"
    seed_config_entries(
        seeded,
        [*ENTRIES, {**ENTRIES[2], "entry_id": "01MQTTENTRY", "domain": "mqtt", "options": {"password": shaped}}],
    )

    resp = await client.get("/v1/ref/entities", params={"sources": ALL}, headers=auth_headers)
    assert resp.status == 200, await resp.text()
    text = await resp.text()
    for secret in (shaped, DATA_SECRET, SUBENTRY_SECRET, OPTION_API_KEY, "01MQTTENTRY", "01CLOUDENTRY"):
        assert secret not in text, f"{secret!r} reached the response"


async def test_entities_with_every_source_orders_one_list(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/entities", sources=ALL)

    keys = [(e["location"], e["path"]) for e in body["entities"]]
    assert keys == sorted(keys)
    assert {e["source"] for e in body["entities"]} == {"config", "esphome", "entries"}
    assert [row["source"] for row in body["searched"]] == ["config", "esphome", "entries"]


async def test_entities_without_config_walks_no_config_file(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    body = await _get(client, auth_headers, "/v1/ref/entities", sources="esphome,entries")

    assert {e["source"] for e in body["entities"]} == {"esphome", "entries"}
    assert [row["source"] for row in body["searched"]] == ["esphome", "entries"]


# ---------------------------------------------------------------------------
# replace: searched, never written (C-19)
# ---------------------------------------------------------------------------


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and ".hactl_backups" not in p.parts
    }


@pytest.mark.parametrize("dry_run", [True, False])
async def test_replace_reports_esphome_and_entries_as_unwritable_and_writes_neither(
    client: TestClient, auth_headers: dict[str, str], seeded: Path, dry_run: bool
) -> None:
    before = _snapshot(seeded)

    body = await _replace(client, auth_headers, old="sensor.gone", new="sensor.new", dry_run=dry_run, sources=ALL)

    after = _snapshot(seeded)
    changed = {name for name in before if before[name] != after.get(name)}
    assert changed == (set() if dry_run else {"configuration.yaml"})
    assert body["changes"] == [
        {
            "location": "configuration.yaml",
            "path": "sensor.value",
            "before": "sensor.gone",
            "after": "sensor.new",
            "include_chains": [[{"file": "configuration.yaml"}]],
        }
    ]
    assert body["unwritable"] == [
        {
            "source": "entries",
            "location": "config_entry:01GROUPENTRY",
            "path": "options.entities[0]",
            "before": "sensor.gone",
            "after": "sensor.new",
            "reason": entry_unwritable_reason("01GROUPENTRY"),
            "entry_id": "01GROUPENTRY",
            "domain": "group",
            "title": "Probe group",
        },
        {
            "source": "entries",
            "location": "config_entry:01TEMPLATEENTRY",
            "path": "options.state",
            "before": "sensor.gone",
            "after": "sensor.new",
            "reason": entry_unwritable_reason("01TEMPLATEENTRY"),
            "entry_id": "01TEMPLATEENTRY",
            "domain": "template",
            "title": "Probe template",
        },
        {
            "source": "esphome",
            "location": "esphome/probe_node.yaml",
            "path": "sensor[0].entity_id",
            "before": "sensor.gone",
            "after": "sensor.new",
            "reason": ESPHOME_UNWRITABLE_REASON,
        },
    ]
    assert entry_unwritable_reason("01X") == "config entry 01X (use the options flow)"
    assert ESPHOME_UNWRITABLE_REASON == "esphome (reflash needed)"
    assert [row["source"] for row in body["searched"]] == ["config", "esphome", "entries"]


async def test_replace_without_config_writes_nothing(
    client: TestClient, auth_headers: dict[str, str], seeded: Path
) -> None:
    before = _snapshot(seeded)

    body = await _replace(client, auth_headers, old="sensor.gone", new="sensor.new", dry_run=False, sources="esphome")

    assert _snapshot(seeded) == before
    assert body["changes"] == []
    assert [u["location"] for u in body["unwritable"]] == ["esphome/probe_node.yaml"]


async def test_replace_with_nothing_unwritable_omits_the_field(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    seed_esphome(config_dir)
    body = await _replace(client, auth_headers, old="sensor.nowhere", new="sensor.new", sources=ALL)
    assert "unwritable" not in body
