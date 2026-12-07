"""C-15 swept: every typed read and write route by every wiring layout (#189, D-25, D-27).

C-15 was written for the helper family and enforced per family, so the three
other typed families kept reading one file through the create path's resolver:
an automation directory merged with ``!include_dir_merge_list`` answered 404 for
every read, and an inline ``script:`` was listed — and edited — from a leftover
``scripts.yaml`` Home Assistant does not load.

So the routes under test are derived from ``ENDPOINT_META`` (every route tagged
with a typed family), not listed by hand, and each one is driven against every
layout Home Assistant accepts. A leftover conventional file sits beside every
layout that does not use it, holding an entry Home Assistant never loads: a read
that falls back to it lists ``c15_leftover``, which is the defect.

What each layout loads is not assumed here: ``tests/integration/test_c15_wirings.py``
asks Home Assistant, and this table encodes its answers.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from aiohttp.test_utils import TestClient
from ruamel.yaml import YAML

from companion.openapi import ENDPOINT_META
from companion.server import create_app
from tests.conftest import TEST_TOKEN

PROBE = "c15_probe"
LEFTOVER = "c15_leftover"
CHANGED = "C15 Changed"


def _dump(data: Any) -> str:
    yaml = YAML()
    yaml.indent(mapping=2, sequence=4, offset=2)
    stream = StringIO()
    yaml.dump(data, stream)
    return stream.getvalue()


@dataclass(frozen=True)
class Family:
    """How one typed family's entries look on disk and on the wire."""

    domain: str
    conventional: str
    shape: type  # list or dict: the domain's collection
    item: Callable[[str], Any]  # the probe entry as it sits in the collection
    put_body: str
    put_params: dict[str, str]

    def collection(self, *ids: str) -> Any:
        if self.shape is list:
            return [self.item(i) for i in ids]
        merged: dict[str, Any] = {}
        for i in ids:
            merged.update(self.item(i))
        return merged


FAMILIES: dict[str, Family] = {
    "automations": Family(
        domain="automation",
        conventional="automations.yaml",
        shape=list,
        item=lambda i: {"id": i, "alias": i.replace("_", " "), "trigger": [], "action": []},
        put_body=f"id: {PROBE}\nalias: {CHANGED}\ntrigger: []\naction: []\n",
        put_params={"dry_run": "false"},
    ),
    "scripts": Family(
        domain="script",
        conventional="scripts.yaml",
        shape=dict,
        item=lambda i: {i: {"alias": i.replace("_", " "), "sequence": []}},
        put_body=f"alias: {CHANGED}\nsequence: []\n",
        put_params={"dry_run": "false"},
    ),
    "templates": Family(
        domain="template",
        conventional="template.yaml",
        shape=list,
        item=lambda i: {"sensor": [{"unique_id": i, "name": i.replace("_", " "), "state": "1"}]},
        put_body=f"unique_id: {PROBE}\nname: {CHANGED}\nstate: '2'\n",
        put_params={"dry_run": "false"},
    ),
    "helpers": Family(
        domain="input_boolean",
        conventional="input_boolean.yaml",
        shape=dict,
        item=lambda i: {i: {"name": i.replace("_", " ")}},
        put_body=f"name: {CHANGED}\n",
        put_params={"domain": "input_boolean"},
    ),
}


# ---------------------------------------------------------------------------
# layouts: configuration.yaml + files, and the file the probe lives in
# ---------------------------------------------------------------------------


def _layout(family: Family, name: str) -> tuple[dict[str, str], str]:
    """``(files, home)``: what to write for ``name``, and the file holding the probe."""
    domain = family.domain
    leftover = {family.conventional: _dump(family.collection(LEFTOVER))}
    if name == "include":
        return {"configuration.yaml": f"{domain}: !include c15.yaml\n", "c15.yaml": _dump(family.collection(PROBE))}, (
            "c15.yaml"
        )
    if name == "inline":
        return {"configuration.yaml": _dump({domain: family.collection(PROBE)}), **leftover}, "configuration.yaml"
    if name == "merge-dir":
        tag = "!include_dir_merge_list" if family.shape is list else "!include_dir_merge_named"
        return {
            "configuration.yaml": f"{domain}: {tag} c15dir\n",
            "c15dir/nested/member.yaml": _dump(family.collection(PROBE)),
            **leftover,
        }, "c15dir/nested/member.yaml"
    if name == "package":
        return {
            "configuration.yaml": "homeassistant:\n  packages: !include_dir_named c15pkg\n",
            "c15pkg/probe.yaml": _dump({domain: family.collection(PROBE)}),
            **leftover,
        }, "c15pkg/probe.yaml"
    # The other package forms (#194 review): under every one of them except
    # `!include_dir_named` the top-level keys are PACKAGE NAMES, and the
    # domain's config sits one level further down.
    if name == "package-include":
        return {
            "configuration.yaml": "homeassistant:\n  packages: !include c15pkgs.yaml\n",
            "c15pkgs.yaml": _dump({"c15": {domain: family.collection(PROBE)}}),
            **leftover,
        }, "c15pkgs.yaml"
    if name == "package-merge-named":
        return {
            "configuration.yaml": "homeassistant:\n  packages: !include_dir_merge_named c15pkg\n",
            "c15pkg/nested/probe.yaml": _dump({"c15": {domain: family.collection(PROBE)}}),
            **leftover,
        }, "c15pkg/nested/probe.yaml"
    if name == "package-inline":
        return {
            "configuration.yaml": _dump({"homeassistant": {"packages": {"c15": {domain: family.collection(PROBE)}}}}),
            **leftover,
        }, "configuration.yaml"
    if name == "package-per-include":
        # Home Assistant's documented first example: `packages: {pack_1: !include file}`.
        return {
            "configuration.yaml": "homeassistant:\n  packages:\n    c15: !include c15p.yaml\n",
            "c15p.yaml": _dump({domain: family.collection(PROBE)}),
            **leftover,
        }, "c15p.yaml"
    if name == "dir-list":
        return {
            "configuration.yaml": f"{domain}: !include_dir_list c15dir\n",
            "c15dir/probe.yaml": _dump(family.item(PROBE)),
            **leftover,
        }, "c15dir/probe.yaml"
    if name == "dir-named":
        body = family.item(PROBE)[PROBE] if family.shape is dict else family.item(PROBE)
        return {
            "configuration.yaml": f"{domain}: !include_dir_named c15dir\n",
            f"c15dir/{PROBE}.yaml": _dump(body),
            **leftover,
        }, f"c15dir/{PROBE}.yaml"
    raise AssertionError(name)


#: What each layout is, for the routes (D-25, D-27). `read`: listed and found.
#: `write`: PUT and DELETE splice the file holding the entry. `refuse`: the
#: entry is read, and every write is refused with 409 naming its file.
#: `unresolved`: every route refuses with 409 naming the include tag.
LAYOUTS: dict[str, str] = {
    "include": "write",
    "merge-dir": "write",
    "inline": "refuse",
    "package": "refuse",
    "package-include": "refuse",
    "package-merge-named": "refuse",
    "package-inline": "refuse",
    "package-per-include": "refuse",
    "dir-list": "refuse",
    "dir-named": "unresolved",
}

#: `!include_dir_list` makes one entry per file; for a mapping domain HA hands
#: the integration a list, which is no config for it. Not a layout of theirs.
NOT_A_LAYOUT = {(family, "dir-list") for family, f in FAMILIES.items() if f.shape is dict}

#: Departures from LAYOUTS, each with its reason. Asserted as they are, so a fix
#: has to retire its row here rather than pass unnoticed.
EXEMPT: dict[tuple[str, str], tuple[str, str]] = {
    ("helpers", "dir-named"): (
        "lenient",
        "D-27: the helper routes keep the conventional-file fallback for an unresolved include; "
        "GET /v1/config/helper searches all eight domains, and refusing would refuse every helper lookup",
    ),
}

#: A helper kept under a key is deleted through the block cut (D-14), not refused.
DELETE_FOLLOWS_UNDER_A_KEY = {"helpers"}


# ---------------------------------------------------------------------------
# routes, from ENDPOINT_META
# ---------------------------------------------------------------------------


def _role(method: str, meta: dict[str, Any]) -> str:
    params = {p["name"] for p in meta.get("parameters", []) if isinstance(p, dict)}
    if method == "GET":
        return "get" if "id" in params else "list"
    return {"PUT": "put", "DELETE": "delete", "POST": "create"}[method]


def _typed_routes() -> dict[tuple[str, str], tuple[str, str]]:
    """``(method, path) -> (family, role)`` for every route tagged with a typed family."""
    routes: dict[tuple[str, str], tuple[str, str]] = {}
    for (method, path), meta in ENDPOINT_META.items():
        tags = meta.get("tags", [])
        family = next((tag for tag in tags if tag in FAMILIES), None) if isinstance(tags, list) else None
        if family is not None:
            routes[(method, path)] = (family, _role(method, meta))  # type: ignore[arg-type]
    return routes


TYPED = _typed_routes()

#: Creates are C-10's (one target, `require_wired_target`), swept in
#: tests/test_invariants.py::test_create_refuses_when_configuration_does_not_include_the_file.
SWEPT_ROLES = {"list", "get", "put", "delete"}


def test_every_typed_route_is_swept_or_has_a_stated_reason() -> None:
    """The canary: a typed route in ENDPOINT_META that this sweep would not drive fails here."""
    assert TYPED, "derived no typed routes from ENDPOINT_META — the tags changed"
    for family in FAMILIES:
        roles = sorted(role for fam, role in TYPED.values() if fam == family)
        assert roles == ["create", "delete", "get", "list", "put"], f"{family}: {roles}"
    for key, (_family, role) in TYPED.items():
        assert role in SWEPT_ROLES | {"create"}, f"{key} has role {role!r}, which this sweep does not drive"


def _cases() -> list[Any]:
    cases = []
    for (method, path), (family, role) in sorted(TYPED.items()):
        if role not in SWEPT_ROLES:
            continue
        for layout in LAYOUTS:
            if (family, layout) in NOT_A_LAYOUT:
                continue
            cases.append(pytest.param(method, path, family, role, layout, id=f"{method} {path} [{layout}]"))
    return cases


# ---------------------------------------------------------------------------
# the sweep
# ---------------------------------------------------------------------------


@pytest.fixture
async def layout_client(tmp_path: Path, aiohttp_client: Any) -> Callable[[dict[str, str]], Any]:
    async def make(files: dict[str, str]) -> TestClient:
        for rel, text in files.items():
            target = tmp_path / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        os.environ["SUPERVISOR_TOKEN"] = TEST_TOKEN
        client: TestClient = await aiohttp_client(create_app(config_base_path=str(tmp_path)))
        return client

    return make


def _snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file() and ".hactl_backups" not in p.parts
    }


def _id_field(path: str) -> tuple[str, str]:
    """The list route's response key and its items' identifier field, from the spec."""
    schema = ENDPOINT_META[("GET", path)]["response_schema"]
    assert isinstance(schema, dict)
    (key,) = schema["properties"].keys()
    props = schema["properties"][key]["items"]["properties"]
    return key, "unique_id" if "unique_id" in props else "id"


async def _send(client: TestClient, method: str, path: str, family: Family, role: str) -> Any:
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    if role == "list":
        return await client.get(path, headers=headers)
    if role == "get":
        return await client.get(path, params={"id": PROBE}, headers=headers)
    if role == "put":
        return await client.put(path, params={"id": PROBE, **family.put_params}, data=family.put_body, headers=headers)
    return await client.delete(path, params={"id": PROBE}, headers=headers)


@pytest.mark.parametrize(("method", "path", "family_name", "role", "layout"), _cases())
async def test_every_typed_route_answers_from_where_the_entry_is(
    tmp_path: Path,
    layout_client: Callable[[dict[str, str]], Any],
    method: str,
    path: str,
    family_name: str,
    role: str,
    layout: str,
) -> None:
    family = FAMILIES[family_name]
    files, home = _layout(family, layout)
    client = await layout_client(files)
    before = _snapshot(tmp_path)

    resp = await _send(client, method, path, family, role)
    text = await resp.text()
    stance = LAYOUTS[layout]
    exempt = EXEMPT.get((family_name, layout))

    if exempt is not None:
        assert exempt[0] == "lenient" and len(exempt[1]) > 40
        # Recorded debt, asserted as it is: the conventional file answers.
        if role == "list":
            assert resp.status == 200, text
            key, field = _id_field(path)
            listed = {item[field] for item in (await resp.json())[key]}
            assert LEFTOVER in listed and PROBE not in listed, listed
        return

    if stance == "unresolved":
        assert resp.status == 409, f"{resp.status}: {text}"
        assert "!include_dir_named" in text, text
        assert _snapshot(tmp_path) == before, "a refused route changed a file"
        return

    if role == "list":
        assert resp.status == 200, text
        key, field = _id_field(path)
        listed = {item[field] for item in (await resp.json())[key]}
        assert PROBE in listed, f"{layout}: Home Assistant loads {PROBE} and the route lists {sorted(listed)}"
        assert LEFTOVER not in listed, f"{layout}: listed {LEFTOVER} from a file Home Assistant does not load"
        return

    if role == "get":
        assert resp.status == 200, text
        assert PROBE.replace("_", " ") in (await resp.json())["content"], text
        return

    writes = stance == "write" or (
        role == "delete" and stance == "refuse" and layout != "dir-list" and family_name in DELETE_FOLLOWS_UNDER_A_KEY
    )
    if writes:
        assert resp.status == 200, f"{resp.status}: {text}"
        after = (tmp_path / home).read_text(encoding="utf-8")
        if role == "put":
            assert CHANGED in after, f"the update did not land in {home}:\n{after}"
        else:
            assert PROBE not in after, f"the delete did not remove the entry from {home}:\n{after}"
        if family.conventional in before:
            assert (tmp_path / family.conventional).read_bytes() == before[family.conventional], (
                "a write touched the leftover conventional file"
            )
        return

    assert resp.status == 409, f"{layout}: {role} answered {resp.status}: {text}"
    assert Path(home).name in text, f"the refusal does not name {home}: {text}"
    assert _snapshot(tmp_path) == before, "a refused write changed a file"


# ---------------------------------------------------------------------------
# what the read cannot follow, and what it cannot parse (#194 review)
# ---------------------------------------------------------------------------

STRICT_FAMILIES = ("automations", "scripts", "templates")
PACKAGE_LAYOUTS = ("package", "package-include", "package-merge-named", "package-inline", "package-per-include")


def _route(family_name: str, role: str) -> tuple[str, str]:
    (key,) = [key for key, (fam, r) in TYPED.items() if fam == family_name and r == role]
    return key


def _empty(family: Family) -> str:
    return "[]\n" if family.shape is list else "{}\n"


def _unresolvable(family: Family, case: str) -> tuple[dict[str, str], str]:
    """``(files, what the refusal must name)`` for an include the read may not follow."""
    domain = family.domain
    probe = _dump(family.collection(PROBE))
    if case == "outside":
        return {"configuration.yaml": f"{domain}: !include ../c15_outside.yaml\n"}, "../c15_outside.yaml"
    if case == "denied":
        return {"configuration.yaml": f"{domain}: !include secrets.yaml\n", "secrets.yaml": probe}, "secrets.yaml"
    if case == "outside-dir":
        tag = "!include_dir_merge_list" if family.shape is list else "!include_dir_merge_named"
        return {"configuration.yaml": f"{domain}: {tag} ../c15_outdir\n"}, "../c15_outdir"
    if case == "packages-outside":
        return {
            "configuration.yaml": f"homeassistant:\n  packages: !include ../c15_p.yaml\n{domain}: !include c15.yaml\n",
            "c15.yaml": probe,
        }, "../c15_p.yaml"
    if case == "package-member-outside":
        return {
            "configuration.yaml": (
                f"homeassistant:\n  packages:\n    c15: !include ../c15_p.yaml\n{domain}: !include c15.yaml\n"
            ),
            "c15.yaml": probe,
        }, "../c15_p.yaml"
    raise AssertionError(case)


@pytest.mark.parametrize("role", sorted(SWEPT_ROLES))
@pytest.mark.parametrize("case", ["outside", "denied", "outside-dir", "packages-outside", "package-member-outside"])
@pytest.mark.parametrize("family_name", STRICT_FAMILIES)
async def test_an_include_the_read_may_not_follow_is_refused_naming_it(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any], family_name: str, case: str, role: str
) -> None:
    """An include outside the config directory, or of a denied file, is a 409 naming it — never a 500, never skipped.

    Skipping it would report a partial view as the whole (D-27), and a 5xx is
    retried three times by hactl for a config that does not change in between.
    """
    family = FAMILIES[family_name]
    files, named = _unresolvable(family, case)
    client = await layout_client(files)
    before = _snapshot(tmp_path)
    method, path = _route(family_name, role)
    resp = await _send(client, method, path, family, role)
    text = await resp.text()
    assert resp.status == 409, f"{case}: {role} answered {resp.status}: {text}"
    assert named in text, f"the refusal does not name {named}: {text}"
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("layout", PACKAGE_LAYOUTS)
@pytest.mark.parametrize("family_name", list(FAMILIES))
async def test_a_package_file_that_is_not_yaml_is_422_naming_it(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any], family_name: str, layout: str
) -> None:
    """A broken package is not an empty one: a listing of 200 [] would let a duplicate create through (D-23)."""
    family = FAMILIES[family_name]
    files, home = _layout(family, layout)
    if home == "configuration.yaml":
        pytest.skip("a broken configuration.yaml is the next test's")
    files[home] = files[home] + "  - : : bad: [\n"
    client = await layout_client(files)
    method, path = _route(family_name, "list")
    resp = await _send(client, method, path, family, "list")
    text = await resp.text()
    assert resp.status == 422, f"{resp.status}: {text}"
    assert Path(home).name in text, text


BROKEN_CONFIGURATION = {
    # Home Assistant loads this one (last key wins, with a warning; asked of a
    # live instance by tests/integration/test_c15_config_oracles.py); ruamel
    # refuses it, and a read that then fell back to the conventional file
    # listed — and DELETE edited — a file nothing proves Home Assistant reads.
    "duplicate-key": lambda d: f"{d}: !include c15.yaml\n{d}: !include c15.yaml\n",
    "not-yaml": lambda d: f"{d}: !include c15.yaml\nbad: [\n",
}


@pytest.mark.parametrize("role", sorted(SWEPT_ROLES))
@pytest.mark.parametrize("broken", list(BROKEN_CONFIGURATION))
@pytest.mark.parametrize("family_name", list(FAMILIES))
async def test_an_unparseable_configuration_is_422_not_the_conventional_file(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any], family_name: str, broken: str, role: str
) -> None:
    family = FAMILIES[family_name]
    files = {
        "configuration.yaml": BROKEN_CONFIGURATION[broken](family.domain),
        "c15.yaml": _dump(family.collection(PROBE)),
        family.conventional: _dump(family.collection(PROBE)),
    }
    client = await layout_client(files)
    before = _snapshot(tmp_path)
    method, path = _route(family_name, role)
    resp = await _send(client, method, path, family, role)
    text = await resp.text()
    assert resp.status == 422, f"{broken}: {role} answered {resp.status}: {text}"
    assert "configuration.yaml" in text, text
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("role", sorted(SWEPT_ROLES))
@pytest.mark.parametrize("family_name", list(FAMILIES))
async def test_a_configuration_that_is_not_utf8_is_422_not_500(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any], family_name: str, role: str
) -> None:
    """Review of #194: a Latin-1 byte in configuration.yaml was an unhandled UnicodeDecodeError, a 500 hactl retries."""
    family = FAMILIES[family_name]
    files = {
        "configuration.yaml": f"{family.domain}: !include c15.yaml\n",
        "c15.yaml": _dump(family.collection(PROBE)),
        family.conventional: _dump(family.collection(PROBE)),
    }
    client = await layout_client(files)
    (tmp_path / "configuration.yaml").write_bytes(f"# K\xfcche\n{family.domain}: !include c15.yaml\n".encode("latin-1"))
    before = _snapshot(tmp_path)
    method, path = _route(family_name, role)
    resp = await _send(client, method, path, family, role)
    text = await resp.text()
    assert resp.status == 422, f"{role} answered {resp.status}: {text}"
    assert "configuration.yaml" in text and "UTF-8" in text, text
    assert _snapshot(tmp_path) == before


CREATES: dict[str, tuple[dict[str, str], str]] = {
    "automations": ({}, f"id: {PROBE}\nalias: C15 New\ntrigger: []\naction: []\n"),
    "scripts": ({}, f"{PROBE}:\n  sequence: []\n"),
    "templates": ({"domain": "sensor"}, f"unique_id: {PROBE}\nname: C15 New\nstate: '1'\n"),
    "helpers": ({"domain": "input_boolean"}, f"{PROBE}:\n  name: C15 New\n"),
}


@pytest.mark.parametrize("layout", PACKAGE_LAYOUTS)
@pytest.mark.parametrize("family_name", list(FAMILIES))
async def test_a_create_of_an_id_a_package_holds_is_a_conflict(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any], family_name: str, layout: str
) -> None:
    """The create's target is one file; its "does this exist?" is a read of every file (D-25)."""
    family = FAMILIES[family_name]
    files, _home = _layout(family, layout)
    files["configuration.yaml"] = (
        files["configuration.yaml"].rstrip("\n") + f"\n{family.domain}: !include c15new.yaml\n"
    )
    files["c15new.yaml"] = _empty(family)
    client = await layout_client(files)
    before = _snapshot(tmp_path)
    _method, path = _route(family_name, "create")
    params, body = CREATES[family_name]
    resp = await client.post(path, params=params, data=body, headers={"Authorization": f"Bearer {TEST_TOKEN}"})
    text = await resp.text()
    assert resp.status == 409, f"{layout}: create answered {resp.status}: {text}"
    assert _snapshot(tmp_path) == before


# ---------------------------------------------------------------------------
# automation ids are strings (#194 review)
# ---------------------------------------------------------------------------

NUMERIC = "1700000000000"


async def test_an_unquoted_numeric_automation_id_is_one_id(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any]
) -> None:
    """Home Assistant reads `id: 1700000000000` as the string "1700000000000"; so does every route."""
    client = await layout_client(
        {
            "configuration.yaml": "automation: !include automations.yaml\n",
            "automations.yaml": f"- id: {NUMERIC}\n  alias: Num\n  trigger: []\n  action: []\n",
        }
    )
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    listed = await client.get("/v1/config/automations", headers=headers)
    assert (await listed.json())["automations"][0]["id"] == NUMERIC
    got = await client.get("/v1/config/automation", params={"id": NUMERIC}, headers=headers)
    assert got.status == 200, await got.text()
    assert (await got.json())["id"] == NUMERIC
    before = _snapshot(tmp_path)
    created = await client.post(
        "/v1/config/automation", data=f"id: '{NUMERIC}'\nalias: X\ntrigger: []\naction: []\n", headers=headers
    )
    assert created.status == 409, await created.text()
    assert _snapshot(tmp_path) == before


async def test_an_update_may_not_take_an_id_another_automation_holds(
    tmp_path: Path, layout_client: Callable[[dict[str, str]], Any]
) -> None:
    """PUT renaming onto an id another file holds would leave two automations HA cannot tell apart."""
    client = await layout_client(
        {
            "configuration.yaml": (
                "automation: !include automations.yaml\nautomation more: !include_dir_merge_list more\n"
            ),
            "automations.yaml": "- id: first\n  alias: First\n  trigger: []\n  action: []\n",
            "more/m.yaml": "- id: second\n  alias: Second\n  trigger: []\n  action: []\n",
        }
    )
    headers = {"Authorization": f"Bearer {TEST_TOKEN}"}
    before = _snapshot(tmp_path)
    resp = await client.put(
        "/v1/config/automation",
        params={"id": "first", "dry_run": "false"},
        data="id: second\nalias: First\ntrigger: []\naction: []\n",
        headers=headers,
    )
    text = await resp.text()
    assert resp.status == 409, text
    assert "more/m.yaml" in text, text
    assert _snapshot(tmp_path) == before
    assert (tmp_path / "more/m.yaml").read_bytes() == before["more/m.yaml"]
    ok = await client.put(
        "/v1/config/automation",
        params={"id": "first", "dry_run": "false"},
        data="id: first\nalias: First renamed\ntrigger: []\naction: []\n",
        headers=headers,
    )
    assert ok.status == 200, await ok.text()
