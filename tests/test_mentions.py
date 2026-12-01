"""`skipped[].mentions`: whether a file the walk skipped could name the ids asked about (D-16, hactl #247).

A skipped file makes every reference check partial, also when it cannot hold
the id. On the real house one ESPHome node with a prose line missing its `#`
made every `ent delete`, `stats clear` and `ref replace` refuse. With `ids`, the
answer says per skipped file whether its raw text contains one of them.

What is pinned, in the order of the risk:

* a false `false` is the dangerous error, so the match is broader than every
  parsed search (substring, any case, several readings of the bytes);
* nothing C-3 denies is ever read to answer (`secrets.yaml`, `.storage`), and a
  path outside the config directory is never read either: those stay unknown;
* a `config` file that names an include stays unknown, because the files behind
  it went unread too; an ESPHome node does not, because that walk follows none;
* without `ids` the answer is the one sent before the parameter existed.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient

from companion.mentions import check_ids, text_mentions, text_views
from companion.refscan import SKIP_MISSING, SKIP_UNPARSEABLE, SKIP_UNREADABLE
from companion.yaml_resolver import YamlResolver

ID = "sensor.gone"


def _write(base: Path, rel: str, text: str) -> Path:
    path = base / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _node(base: Path, name: str, text: str) -> None:
    """An ESPHome node that does not parse: a prose line without its `#`, as on the real house."""
    _write(base, f"esphome/{name}", f"esphome:\n  name: n\nthis note lost its hash\n{text}\nx: [\n")


async def _scan(client: TestClient, headers: dict[str, str], **params: str) -> dict[str, Any]:
    resp = await client.get("/v1/ref/scan", params={"target": ID, **params}, headers=headers)
    assert resp.status == 200, await resp.text()
    body: dict[str, Any] = await resp.json()
    return body


async def _grep(client: TestClient, headers: dict[str, str], **params: str) -> dict[str, Any]:
    resp = await client.get("/v1/ref/grep", params={"term": ID, **params}, headers=headers)
    assert resp.status == 200, await resp.text()
    body: dict[str, Any] = await resp.json()
    return body


async def _replace(client: TestClient, headers: dict[str, str], **extra: str) -> dict[str, Any]:
    payload = {"old": ID, "new": "sensor.new", "dry_run": True, **extra}
    resp = await client.post("/v1/ref/replace", json=payload, headers=headers)
    assert resp.status == 200, await resp.text()
    body: dict[str, Any] = await resp.json()
    return body


# ---------------------------------------------------------------------------
# Parsing `ids`
# ---------------------------------------------------------------------------


def test_check_ids_parses_and_folds_duplicates() -> None:
    assert check_ids(None) == (None, None)
    assert check_ids("sensor.a, sensor.b,sensor.a") == (("sensor.a", "sensor.b"), None)


@pytest.mark.parametrize("raw", ["", " ", "sensor.a,", ",sensor.a", "sensor.a,,sensor.b"])
def test_check_ids_refuses_an_empty_item(raw: str) -> None:
    ids, problem = check_ids(raw)
    assert ids is None
    assert problem is not None and "ids" in problem


@pytest.mark.parametrize("raw", ["", "sensor.a,"])
async def test_an_empty_id_is_400_on_every_route(client: TestClient, auth_headers: dict[str, str], raw: str) -> None:
    for resp in (
        await client.get("/v1/ref/scan", params={"target": ID, "ids": raw}, headers=auth_headers),
        await client.get("/v1/ref/grep", params={"term": ID, "ids": raw}, headers=auth_headers),
        await client.post("/v1/ref/replace", json={"old": ID, "new": "sensor.new", "ids": raw}, headers=auth_headers),
    ):
        assert resp.status == 400, await resp.text()
        assert "ids" in await resp.text()


async def test_replace_refuses_ids_that_are_not_a_string(client: TestClient, auth_headers: dict[str, str]) -> None:
    resp = await client.post(
        "/v1/ref/replace", json={"old": ID, "new": "sensor.new", "ids": [ID]}, headers=auth_headers
    )
    assert resp.status == 400
    assert "'ids' must be a comma-separated string" in await resp.text()


# ---------------------------------------------------------------------------
# The match: broader than any parsed search
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "label"),
    [
        (b"entity_id: sensor.gone\n", "the id itself"),
        (b"x: Sensor.GONE\n", "any case (HA lowercases an entity_id it reads)"),
        (b"x: sensor.gone_too\n", "no token boundary"),
        (b"sensor.gone:\n  friendly_name: x\n", "a mapping key"),
        (b"x: \"{{ states('sensor.gone') }}\"\n", "inside a template"),
        (b'x: "sensor\\x2egone"\n', "a \\x escape"),
        (b'x: "\\u0073ensor.gone"\n', "a \\u escape"),
        (b'x: "\\U00000073ensor.gone"\n', "a \\U escape"),
        (b'x: "sensor.\\\n    gone"\n', "an escaped line break"),
        (b"x: sensor.gone \xff\xfe broken\n", "invalid UTF-8 around it"),
        ("x: sensor.gone\n".encode("utf-16"), "UTF-16 with a byte-order mark"),
        ("x: sensor.gone\n".encode("utf-16-le"), "UTF-16 without one"),
        ("x: sensor.gone\n".encode("utf-32"), "UTF-32 with a byte-order mark"),
        ("x: sensor.gone\n".encode("utf-32-be"), "UTF-32 without one"),
    ],
)
def test_every_reading_a_parse_could_produce_is_searched(data: bytes, label: str) -> None:
    assert text_mentions(text_views(data), [ID]), label


@pytest.mark.parametrize(
    ("data", "label"),
    [
        (b"entity_id: sensor.kitchen\n", "another id"),
        (b"id: gone\nname: gone\n", "the bare object id (not matched, D-16)"),
        (b"x: \"{{ states('sensor.' ~ name) }}\"\n", "an id built at run time (invisible to a parse too)"),
        (b"x: sensor. gone\n", "split by a space"),
    ],
)
def test_text_without_the_id_does_not_mention_it(data: bytes, label: str) -> None:
    assert not text_mentions(text_views(data), [ID]), label


def test_any_of_several_ids_is_a_mention() -> None:
    views = text_views(b"x: light.kitchen\n")
    assert text_mentions(views, ["sensor.gone", "light.kitchen"])
    assert not text_mentions(views, ["sensor.gone", "light.hall"])


# ---------------------------------------------------------------------------
# On the wire
# ---------------------------------------------------------------------------


async def test_without_ids_no_entry_carries_mentions(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _node(config_dir, "bad.yaml", "")

    for body in (
        await _scan(client, auth_headers, sources="esphome"),
        await _grep(client, auth_headers, sources="esphome"),
        await _replace(client, auth_headers, sources="esphome"),
    ):
        assert body["skipped"] == [{"location": "esphome/bad.yaml", "reason": SKIP_UNPARSEABLE}]


async def test_a_node_says_whether_it_mentions_the_ids_on_every_route(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """The real-house case: the node that cannot name the id stops counting against it."""
    _node(config_dir, "bad.yaml", "  - platform: homeassistant\n    entity_id: sensor.outdoor\n")
    _node(config_dir, "names_it.yaml", f"  - platform: homeassistant\n    entity_id: {ID}\n")

    want = [
        {"location": "esphome/bad.yaml", "reason": SKIP_UNPARSEABLE, "mentions": False},
        {"location": "esphome/names_it.yaml", "reason": SKIP_UNPARSEABLE, "mentions": True},
    ]
    assert (await _scan(client, auth_headers, sources="config,esphome", ids=ID))["skipped"] == want
    assert (await _grep(client, auth_headers, sources="config,esphome", ids=ID))["skipped"] == want
    assert (await _replace(client, auth_headers, sources="config,esphome", ids=ID))["skipped"] == want


async def test_mentions_changes_nothing_else_in_the_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _node(config_dir, "bad.yaml", "")

    plain = await _scan(client, auth_headers, sources="config,esphome")
    asked = await _scan(client, auth_headers, sources="config,esphome", ids=ID)

    for row in asked["skipped"]:
        row.pop("mentions")
    assert asked == plain


async def test_an_esphome_include_does_not_make_a_node_unknown(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """The real node carried `- <<: !include ...` items; this walk reads every node file on its own."""
    _node(config_dir, "bad.yaml", "packages:\n  - <<: !include common/wifi.yaml\n")

    body = await _scan(client, auth_headers, sources="esphome", ids=ID)

    assert body["skipped"] == [{"location": "esphome/bad.yaml", "reason": SKIP_UNPARSEABLE, "mentions": False}]


async def test_a_config_file_that_names_an_include_is_unknown(
    client: TestClient,
    auth_headers: dict[str, str],
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """What it includes was never walked, so its own text cannot speak for the files behind it."""
    _write(config_dir, "configuration.yaml", "a: !include a.yaml\nb: !include b.yaml\n")
    _write(config_dir, "a.yaml", "x: !include_dir_merge_list more/\n")
    _write(config_dir, "b.yaml", "x: sensor.kitchen\n")
    real_load = YamlResolver.load

    def failing_load(self: YamlResolver, rel_path: str, *, resolve: bool = True) -> Any:
        if rel_path in ("a.yaml", "b.yaml"):
            raise ValueError("cannot be read as a tree")
        return real_load(self, rel_path, resolve=resolve)

    monkeypatch.setattr(YamlResolver, "load", failing_load)

    # grep, because scan's own prefilter drops b.yaml unparsed: its text cannot hold the target.
    body = await _grep(client, auth_headers, ids=ID)

    assert body["skipped"] == [
        {"location": "a.yaml", "reason": SKIP_UNPARSEABLE},
        {"location": "b.yaml", "reason": SKIP_UNPARSEABLE, "mentions": False},
    ]


async def test_a_missing_include_has_no_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _write(config_dir, "configuration.yaml", "a: !include gone.yaml\nb: !include_dir_merge_list nodir/\n")

    body = await _scan(client, auth_headers, ids=ID)

    assert body["skipped"] == [
        {"location": "gone.yaml", "reason": SKIP_MISSING},
        {"location": "nodir", "reason": SKIP_MISSING},
    ]


async def test_secrets_yaml_is_never_read_to_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """C-3: an answer about secrets.yaml's text would make the ids parameter an oracle on it."""
    _write(config_dir, "configuration.yaml", "x: !include secrets.yaml\n")
    _write(config_dir, "secrets.yaml", f"pw: {ID}\n")

    for body in (
        await _scan(client, auth_headers, ids=ID),
        await _grep(client, auth_headers, ids=ID),
        await _replace(client, auth_headers, ids=ID),
    ):
        assert body["skipped"] == [{"location": "secrets.yaml", "reason": SKIP_UNREADABLE}]


async def test_the_config_entry_store_is_never_read_to_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    """C-3: the store's `data` holds credentials; its text is never searched for an id."""
    _write(config_dir, ".storage/core.config_entries", f'{{"data": {{"entries": "{ID}"}}}}')

    body = await _scan(client, auth_headers, sources="entries", ids=ID)

    assert body["skipped"] == [{"location": ".storage/core.config_entries", "reason": SKIP_UNPARSEABLE}]


async def test_an_include_through_a_symlink_out_of_the_config_dir_has_no_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """The record's location falls back to the bare name, and a same-named file inside is a different file."""
    outside = tmp_path_factory.mktemp("outside")
    _write(outside, "real.yaml", f"x: {ID}\n")
    (config_dir / "link.yaml").symlink_to(outside / "real.yaml")
    _write(config_dir, "real.yaml", "x: sensor.kitchen\n")
    _write(config_dir, "configuration.yaml", "x: !include link.yaml\n")

    body = await _scan(client, auth_headers, ids=ID)

    assert body["skipped"] == [{"location": "real.yaml", "reason": SKIP_UNREADABLE}]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a file whatever its mode")
async def test_a_file_the_os_refuses_has_no_answer(
    client: TestClient, auth_headers: dict[str, str], config_dir: Path
) -> None:
    _write(config_dir, "esphome/locked.yaml", "x: sensor.kitchen\n").chmod(0)
    try:
        body = await _scan(client, auth_headers, sources="esphome", ids=ID)
    finally:
        (config_dir / "esphome" / "locked.yaml").chmod(0o644)

    assert body["skipped"] == [{"location": "esphome/locked.yaml", "reason": SKIP_UNREADABLE}]
