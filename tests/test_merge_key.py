"""A merge key whose value is a tag, ``<<: !include x.yaml`` (hactl-companion #166, D-13).

ESPHome merges a file into a list item this way, and the reference house has
20+ such sites under ``esphome/``. ruamel's round-trip loader refused every one
of them (``ConstructorError: expected a mapping or list of mappings for
merging, but found scalar``), so ``GET /v1/config/file`` answered a bare 500 for
the node file. Here ``<<`` with a tagged value is an ordinary key, and a real
YAML merge is still a merge.
"""

from __future__ import annotations

import logging
import re
from io import StringIO
from pathlib import Path

import pytest
import yaml
from aiohttp.test_utils import TestClient
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

from companion.refscan import SkipLog
from companion.refsources import iter_esphome_trees
from companion.yaml_resolver import ConfigYamlError, MergeKey, YamlResolver, round_trip_yaml

# The house's shape: three `- <<: !include` list items (two under `sensor:`, one
# under `text_sensor:`) and two plain includes under `packages:`.
NODE = """\
esphome:
  name: merge-node
packages:
  wifi: !include common/wifi.yaml
  base: !include common/base.yaml
sensor:
  - <<: !include common_x.yaml
    name: one
  - <<: !include common_y.yaml
    platform: homeassistant
    entity_id: sensor.outdoor_temperature
text_sensor:
  - <<: !include common_z.yaml
    name: three
"""

COMMON = {
    "common/wifi.yaml": "wifi:\n  ssid: home\n",
    "common/base.yaml": "logger:\n  level: INFO\n",
    "common_x.yaml": "platform: template\nupdate_interval: 60s\n",
    "common_y.yaml": "accuracy_decimals: 1\n",
    "common_z.yaml": "platform: version\n",
}


def _write_node(root: Path, directory: str = "esphome") -> Path:
    node_dir = root / directory
    for rel, body in COMMON.items():
        (node_dir / rel).parent.mkdir(parents=True, exist_ok=True)
        (node_dir / rel).write_text(body)
    node = node_dir / "merge.yaml"
    node.write_text(NODE)
    return node


# ---------------------------------------------------------------------------
# The resolver
# ---------------------------------------------------------------------------


def test_tagged_merge_key_is_an_ordinary_key_unresolved(tmp_path: Path) -> None:
    _write_node(tmp_path)
    data = YamlResolver(tmp_path).load("esphome/merge.yaml", resolve=False)

    first = data["sensor"][0]
    assert list(first) == ["<<", "name"]
    assert isinstance(next(iter(first)), MergeKey)
    assert str(first["<<"].tag) == "!include"
    assert first["<<"].value == "common_x.yaml"
    assert data["text_sensor"][0]["<<"].value == "common_z.yaml"


def test_tagged_merge_key_resolved_holds_the_included_content(tmp_path: Path) -> None:
    _write_node(tmp_path)
    data = YamlResolver(tmp_path).load("esphome/merge.yaml", resolve=True)

    assert data["sensor"][0] == {"<<": {"platform": "template", "update_interval": "60s"}, "name": "one"}
    assert data["sensor"][1]["<<"] == {"accuracy_decimals": 1}
    assert data["text_sensor"][0] == {"<<": {"platform": "version"}, "name": "three"}
    assert data["packages"]["base"] == {"logger": {"level": "INFO"}}


def test_resolved_text_reads_back_as_the_merge_esphome_makes(tmp_path: Path) -> None:
    """`<<` is dumped plain, so any YAML reader applies the merge the node file means."""
    _write_node(tmp_path)
    resolver = YamlResolver(tmp_path)
    text = resolver.dump_to_string(resolver.load("esphome/merge.yaml", resolve=True))

    assert "'<<'" not in text and '"<<"' not in text
    merged = yaml.safe_load(text)
    assert merged["sensor"][0] == {"platform": "template", "update_interval": "60s", "name": "one"}
    assert merged["sensor"][1] == {
        "accuracy_decimals": 1,
        "platform": "homeassistant",
        "entity_id": "sensor.outdoor_temperature",
    }
    assert merged["text_sensor"][0] == {"platform": "version", "name": "three"}


def test_round_trip_keeps_the_directive(tmp_path: Path) -> None:
    _write_node(tmp_path)
    resolver = YamlResolver(tmp_path)
    text = resolver.dump_to_string(resolver.load("esphome/merge.yaml", resolve=False))

    assert "- <<: !include common_x.yaml" in text
    assert "- <<: !include common_z.yaml" in text


def test_a_real_merge_is_still_a_merge() -> None:
    """Anchors, aliases and lists of them: HA supports these, and nothing about them changes."""
    source = (
        "base: &base {platform: template, unit: W}\n"
        "extra: &extra {icon: mdi:flash}\n"
        "one:\n  <<: *base\n  name: one\n"
        "two:\n  <<: [*base, *extra]\n  name: two\n"
        "three:\n  <<: {platform: inline}\n  name: three\n"
    )
    data = round_trip_yaml().load(source)

    assert dict(data["one"]) == {"platform": "template", "unit": "W", "name": "one"}
    assert dict(data["two"]) == {"platform": "template", "unit": "W", "icon": "mdi:flash", "name": "two"}
    assert dict(data["three"]) == {"platform": "inline", "name": "three"}
    assert not any(isinstance(key, MergeKey) for key in [*data["one"], *data["two"], *data["three"]])


def test_a_tagged_mapping_is_not_merged_into_the_item() -> None:
    """ESPHome's `!include {file, vars}`: `file` and `vars` are the include's arguments, not the item's keys."""
    data = round_trip_yaml().load("- <<: !include {file: x.yaml, vars: {n: 1}}\n  name: one\n")

    assert list(data[0]) == ["<<", "name"]
    assert dict(data[0]["<<"]) == {"file": "x.yaml", "vars": {"n": 1}}


def test_an_untagged_scalar_merge_is_still_an_error(tmp_path: Path) -> None:
    (tmp_path / "bad.yaml").write_text("a:\n  <<: common.yaml\n")

    with pytest.raises(ConfigYamlError) as caught:
        YamlResolver(tmp_path).load("bad.yaml", resolve=True)

    err = caught.value
    assert isinstance(err, YAMLError)
    assert (err.location, err.line, err.column) == ("bad.yaml", 2, 7)
    assert "for merging" in err.problem


def test_a_yaml_error_in_an_include_names_the_included_file(tmp_path: Path) -> None:
    (tmp_path / "top.yaml").write_text("child: !include sub/child.yaml\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "child.yaml").write_text("ok: 1\nbroken: [unclosed\n")

    with pytest.raises(ConfigYamlError) as caught:
        YamlResolver(tmp_path).load("top.yaml", resolve=True)

    assert caught.value.location == "sub/child.yaml"
    assert caught.value.line is not None


def test_a_yaml_error_unresolved_names_the_file(tmp_path: Path) -> None:
    (tmp_path / "dup.yaml").write_text("a: 1\na: 2\n")

    with pytest.raises(ConfigYamlError) as caught:
        YamlResolver(tmp_path).load("dup.yaml", resolve=False)

    assert caught.value.location == "dup.yaml"
    assert caught.value.line == 2


def test_the_error_text_never_quotes_the_source(tmp_path: Path) -> None:
    """ruamel's own str() prints the offending line; a secret written inline must not reach a response."""
    (tmp_path / "leak.yaml").write_text("wifi:\n  ssid: home\n\tpassword: hunter2-very-secret\n")

    with pytest.raises(ConfigYamlError) as caught:
        YamlResolver(tmp_path).load("leak.yaml", resolve=True)

    assert "hunter2-very-secret" in str(caught.value.__cause__)  # what the cause would have leaked
    message = caught.value.describe()
    assert message.startswith("leak.yaml: ") and "line 3, column 1" in message
    assert "hunter2-very-secret" not in message and str(caught.value) == message


# ---------------------------------------------------------------------------
# Every round-trip loader is classified (D-13 (2))
# ---------------------------------------------------------------------------

# Modules that construct a raw `YAML()` on purpose, and why. Everything else
# that reads YAML must go through `round_trip_yaml()`, so a new loader cannot
# quietly be the one that still refuses an ESPHome node file.
RAW_YAML_ALLOWED: dict[str, str] = {
    "yaml_resolver.py": "round_trip_yaml() itself",
    "openapi.py": "dumps the spec; reads nothing",
    "refsources.py": "compose only; no constructor runs, so no merge is applied",
    "loadgraph.py": "models what HA loads, and HA refuses a tagged merge key",
    "wiring.py": "models HA's wiring of configuration.yaml, which HA refuses with a tagged merge key",
    "routes/automations.py": "automations.yaml, a file HA loads",
    "routes/scripts.py": "scripts.yaml, a file HA loads",
    "routes/templates.py": "template.yaml, a file HA loads",
    "routes/helpers.py": "helper YAML files HA loads",
}


def test_every_round_trip_loader_is_classified() -> None:
    src = Path(__file__).resolve().parent.parent / "src" / "companion"
    raw = {
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if re.search(r"(?<![\w.])YAML\(", path.read_text(encoding="utf-8"))
    }
    assert raw == set(RAW_YAML_ALLOWED), (
        "a module builds a raw ruamel YAML(): use yaml_resolver.round_trip_yaml(), or classify it here with a reason"
    )


# ---------------------------------------------------------------------------
# GET /v1/config/file and its siblings
# ---------------------------------------------------------------------------


async def test_get_config_file_resolves_a_node_with_merge_includes(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _write_node(config_dir)

    resp = await client.get("/v1/config/file?path=esphome/merge.yaml", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    merged = yaml.safe_load((await resp.json())["content"])
    assert merged["sensor"][0] == {"platform": "template", "update_interval": "60s", "name": "one"}
    assert merged["text_sensor"][0] == {"platform": "version", "name": "three"}


async def test_get_config_file_yaml_error_is_a_typed_422(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "esphome").mkdir()
    (config_dir / "esphome" / "broken.yaml").write_text("sensor:\n  - platform: template\n    name: [unclosed\n")

    resp = await client.get("/v1/config/file?path=esphome/broken.yaml", headers=auth_headers)

    assert resp.status == 422
    body = await resp.json()
    assert body["error"]["code"] == 422
    message = body["error"]["message"]
    assert message.startswith("esphome/broken.yaml: ")
    assert re.search(r"line \d+, column \d+", message), message
    assert "Traceback" not in message and "unclosed" not in message

    raw = await client.get("/v1/config/file?path=esphome/broken.yaml&resolve=false", headers=auth_headers)
    assert raw.status == 200


async def test_get_config_file_yaml_error_in_an_include_names_that_file(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "outer.yaml").write_text("inner: !include inner.yaml\n")
    (config_dir / "inner.yaml").write_text("a: 1\na: 2\n")

    resp = await client.get("/v1/config/file?path=outer.yaml", headers=auth_headers)

    assert resp.status == 422
    assert (await resp.json())["error"]["message"].startswith("inner.yaml: ")


async def test_get_config_file_circular_include_is_a_typed_422(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "loop_a.yaml").write_text("b: !include loop_b.yaml\n")
    (config_dir / "loop_b.yaml").write_text("a: !include loop_a.yaml\n")

    resp = await client.get("/v1/config/file?path=loop_a.yaml", headers=auth_headers)

    assert resp.status == 422
    message = (await resp.json())["error"]["message"]
    assert "loop_a.yaml" in message and "ircular" in message


async def test_get_config_file_yaml_error_is_logged_with_its_traceback(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (config_dir / "broken.yaml").write_text("a: [unclosed\n")

    with caplog.at_level(logging.WARNING, logger="companion.routes.config"):
        resp = await client.get("/v1/config/file?path=broken.yaml", headers=auth_headers)

    assert resp.status == 422
    logged = [r for r in caplog.records if r.name == "companion.routes.config"]
    assert len(logged) == 1
    assert logged[0].exc_info is not None
    assert "broken.yaml" in logged[0].getMessage()


async def test_get_config_block_reads_a_node_with_merge_includes(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _write_node(config_dir)

    resp = await client.get("/v1/config/block?path=esphome/merge.yaml&id=text_sensor", headers=auth_headers)

    assert resp.status == 200, await resp.text()
    assert "- <<: !include common_z.yaml" in (await resp.json())["content"]


async def test_put_config_file_accepts_a_node_with_merge_includes(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    (config_dir / "esphome").mkdir()

    resp = await client.put("/v1/config/file?path=esphome/new.yaml&dry_run=true", data=NODE, headers=auth_headers)

    assert resp.status == 200, await resp.text()
    assert (await resp.json())["status"] == "dry_run"


# ---------------------------------------------------------------------------
# The reference sweep
# ---------------------------------------------------------------------------


def _package_with_merge(config_dir: Path) -> None:
    """The shape inside the include graph (HA refuses it there; the walk still has to read it)."""
    (config_dir / "packages" / "merge_probe.yaml").write_text(
        "sensor:\n  - <<: !include ../merge_defaults.yaml\n    entity_id: sensor.merge_probe_source\n"
    )
    (config_dir / "merge_defaults.yaml").write_text("platform: min_max\nentity_ids:\n  - sensor.merge_probe_default\n")


async def test_ref_scan_reads_a_graph_file_with_a_tagged_merge_key(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _package_with_merge(config_dir)

    own = await client.get("/v1/ref/scan?target=sensor.merge_probe_source", headers=auth_headers)
    included = await client.get("/v1/ref/scan?target=sensor.merge_probe_default", headers=auth_headers)

    assert own.status == 200, await own.text()
    body = await own.json()
    assert [(h["location"], h["path"]) for h in body["hits"]] == [("packages/merge_probe.yaml", "sensor[0].entity_id")]
    assert "skipped" not in body
    # The include under `<<` is followed: its file is swept as its own file.
    assert [h["location"] for h in (await included.json())["hits"]] == ["merge_defaults.yaml"]


async def test_ref_replace_splices_a_graph_file_with_a_tagged_merge_key(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _package_with_merge(config_dir)

    resp = await client.post(
        "/v1/ref/replace",
        json={"old": "sensor.merge_probe_source", "new": "sensor.merge_probe_renamed", "dry_run": False},
        headers=auth_headers,
    )

    assert resp.status == 200, await resp.text()
    changes = (await resp.json())["changes"]
    assert [(c["location"], c.get("reformatted", False)) for c in changes] == [("packages/merge_probe.yaml", False)]
    text = (config_dir / "packages" / "merge_probe.yaml").read_text()
    assert text == ("sensor:\n  - <<: !include ../merge_defaults.yaml\n    entity_id: sensor.merge_probe_renamed\n")


def test_esphome_source_reads_the_node_and_each_include_as_its_own_file(tmp_path: Path) -> None:
    """The ESPHome reader composes without a constructor; it read this shape before #166 too."""
    _write_node(tmp_path)
    skipped = SkipLog()

    trees = dict(iter_esphome_trees(tmp_path, skipped=skipped, searched=None))

    assert not skipped, skipped.files()
    assert trees["esphome/merge.yaml"]["sensor"][1] == {
        "<<": "common_y.yaml",
        "platform": "homeassistant",
        "entity_id": "sensor.outdoor_temperature",
    }
    assert set(trees) == {"esphome/merge.yaml", *(f"esphome/{rel}" for rel in COMMON)}


def test_esphome_source_logs_why_a_file_is_unparseable(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """The house's `unparseable` came with no cause anywhere; the next one names its problem and position."""
    (tmp_path / "esphome").mkdir()
    (tmp_path / "esphome" / "tabbed.yaml").write_text("sensor:\n  - platform: template\n\tname: x # secret-ish\n")
    skipped = SkipLog()

    with caplog.at_level(logging.WARNING, logger="companion.refsources"):
        assert list(iter_esphome_trees(tmp_path, skipped=skipped, searched=None)) == []

    assert [(f.location, f.reason) for f in skipped.files()] == [("esphome/tabbed.yaml", "unparseable")]
    messages = [r.getMessage() for r in caplog.records if r.name == "companion.refsources"]
    assert len(messages) == 1
    assert "esphome/tabbed.yaml" in messages[0] and re.search(r"line 3, column \d+", messages[0]), messages
    assert "secret-ish" not in messages[0]


def test_round_trip_yaml_is_a_fresh_instance_each_time() -> None:
    """Callers set their own options (preserve_quotes, widths); one must not leak into another."""
    first, second = round_trip_yaml(), round_trip_yaml()
    first.preserve_quotes = True
    assert first is not second
    assert isinstance(first, YAML)
    stream = StringIO()
    second.dump(second.load("- <<: !include a.yaml\n"), stream)
    assert stream.getvalue() == "- <<: !include a.yaml\n"
