"""Automation definition CRUD endpoints."""

from __future__ import annotations

import os
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import Any

from aiohttp import web
from ruamel.yaml import YAML

from companion import core_api
from companion.config_errors import ConfigShapeError, config_location, parse_config
from companion.params import parse_bool_param
from companion.surgical import Edit, read_source, save_entry, write_fields
from companion.wiring import LoadedFile, load_domain, refuse_unwritable, require_wired_target

yaml = YAML()
yaml.preserve_quotes = True

AUTOMATION_DOMAIN = "automation"
AUTOMATIONS_FILE = "automations.yaml"


@dataclass
class RouteDef:
    method: str
    path: str
    handler: object


def _load_everywhere(base: str) -> list[LoadedFile]:
    """Every file holding automations, wherever Home Assistant reads them from (C-15, #189)."""
    return load_domain(base, AUTOMATION_DOMAIN, AUTOMATIONS_FILE, list, yaml)


def _load_automations_from(base: str, target: Path) -> tuple[list[Any], Path, str]:
    """Load an explicit automation file, returning (data_list, path, source_text).

    The create's view: the one file a new entry may be appended to (C-10). The
    source text travels with the parsed data because a write only rewrites the
    entry it was asked to change (see :mod:`companion.surgical`), and that needs
    the exact bytes the tree was parsed from — not a re-read, which would be a
    second, later view of the file.
    """
    if not target.is_file():
        raise web.HTTPNotFound(text=f"File not found: {target.name}")
    source = read_source(base, target)
    location = config_location(base, target)
    data = parse_config(yaml, source, location)  # a YAML error is a 422 naming the file (D-23)
    if data is None:
        data = []
    if not isinstance(data, list):
        raise ConfigShapeError(location, "list")
    return data, target, source


@dataclass(frozen=True)
class _Hit:
    """One automation entry: the file holding it and its index in that file's list."""

    file: LoadedFile
    index: int
    item: dict[str, Any]

    @property
    def config_id(self) -> str:
        """The config id as the answer carries it: ``""`` for an automation without one."""
        return str(self.item["id"]) if "id" in self.item else ""

    def describe(self, base: str) -> str:
        alias = self.item.get("alias", "")
        return f"id {self.config_id!r} (alias {alias!r}) in {_rel(base, self.file.entry.path)}"


def _hits(loaded: list[LoadedFile]) -> list[_Hit]:
    return [
        _Hit(file, index, item) for file in loaded for index, item in enumerate(file.entries) if isinstance(item, dict)
    ]


def _rel(base: str, path: Path) -> str:
    return os.path.relpath(path.resolve(), Path(base).resolve())


async def _resolve(base: str, reference: str) -> _Hit:
    """The one automation ``reference`` names, for GET, PUT and DELETE alike (D-26).

    Three forms, matched at once — never in a precedence order: the config
    ``id``, the ``alias``, and the live ``entity_id``. An entity_id reaches the
    config through ``/api/states``: HA sets ``attributes.id`` to the config id;
    an automation without an ``id:`` has none, and is matched by its
    ``friendly_name`` against the alias of the entries without an ``id:``.

    One match acts. Two or more are refused with 409 listing every candidate: a
    precedence order is what let the old DELETE fall through to an alias once
    the id it was sent had gone — a different automation, deleted without a
    word. None is 404, unless the reference is shaped like an entity_id and the
    states could not be read: then 503, because "not found" would be a
    confident answer about an instance this service could not see.
    """
    hits = _hits(_load_everywhere(base))
    matched: dict[tuple[Path, tuple[str, ...], int], _Hit] = {}

    def take(hit: _Hit) -> None:
        matched.setdefault((hit.file.entry.path, hit.file.entry.key_path, hit.index), hit)

    for hit in hits:
        # `id: 1700000000000` unquoted parses as an int; HA's schema makes it the
        # string "1700000000000", and so does every comparison here.
        if ("id" in hit.item and hit.config_id == reference) or hit.item.get("alias") == reference:
            take(hit)

    if reference.startswith(f"{AUTOMATION_DOMAIN}."):
        states = await core_api.get_states()
        if states is None:
            if not matched:
                raise web.HTTPServiceUnavailable(
                    text=(
                        f"'{reference}' looks like an entity_id, and Home Assistant's states could not be read to "
                        f"resolve it; retry, or name the automation by its config id."
                    )
                )
        else:
            for state in states:
                if not isinstance(state, dict) or state.get("entity_id") != reference:
                    continue
                attributes = state.get("attributes") or {}
                config_id = attributes.get("id")
                for hit in hits:
                    if config_id is not None:
                        if "id" in hit.item and str(hit.item["id"]) == str(config_id):
                            take(hit)
                    elif "id" not in hit.item and hit.item.get("alias") == attributes.get("friendly_name"):
                        take(hit)

    if not matched:
        raise web.HTTPNotFound(text=f"Automation not found: {reference}")
    if len(matched) > 1:
        listed = "; ".join(hit.describe(base) for hit in matched.values())
        raise web.HTTPConflict(
            text=(
                f"Automation reference '{reference}' is ambiguous: it names {len(matched)} automations by config id, "
                f"alias or entity_id — {listed}. Retry with a reference only one of them answers to."
            )
        )
    return next(iter(matched.values()))


def _refuse_taken_id(base: str, new_item: dict[str, Any], *, besides: _Hit | None) -> None:
    """409 if ``new_item``'s id is held by an automation other than ``besides``, anywhere HA reads them (D-25).

    The create's duplicate check, and the update's: a PUT that renamed an entry
    onto an id another file holds left two automations HA cannot tell apart.
    """
    if "id" not in new_item:
        return
    wanted = str(new_item["id"])
    for hit in _hits(_load_everywhere(base)):
        if besides is not None and (hit.file.entry, hit.index) == (besides.file.entry, besides.index):
            continue
        if "id" in hit.item and hit.config_id == wanted:
            raise web.HTTPConflict(text=f"Automation already exists: {wanted} (in {_rel(base, hit.file.entry.path)})")


def _require_writable(base: str, hit: _Hit, reference: str) -> None:
    refuse_unwritable(hit.file.entry, base, f"Automation '{reference}'", AUTOMATION_DOMAIN, AUTOMATIONS_FILE)


async def _poll_automation_entity_id(config_id: str, attempts: int = 5, delay: float = 0.4) -> str | None:
    """Poll /api/states for the entity whose attributes.id matches config_id."""
    import asyncio

    for attempt in range(attempts):
        if attempt:
            await asyncio.sleep(delay)
        states = await core_api.get_states()
        if states is None:
            continue
        for state in states:
            if isinstance(state, dict) and state.get("attributes", {}).get("id") == config_id:
                entity_id: str | None = state.get("entity_id")
                return entity_id
    return None


async def get_automations(request: web.Request) -> web.Response:
    """GET /v1/config/automations — list all automation definitions."""
    base = request.app["config_base_path"]

    result: list[dict[str, Any]] = []
    for hit in _hits(_load_everywhere(base)):
        item = hit.item
        result.append(
            {
                "id": hit.config_id,
                "alias": item.get("alias", ""),
                "mode": item.get("mode", "single"),
                "description": item.get("description", ""),
            }
        )

    return web.json_response({"automations": result})


async def get_automation(request: web.Request) -> web.Response:
    """GET /v1/config/automation?id=<id> — get single automation definition."""
    base = request.app["config_base_path"]
    automation_id = request.query.get("id", "")
    if not automation_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    hit = await _resolve(base, automation_id)
    stream = StringIO()
    yaml.dump(hit.item, stream)
    return web.json_response({"id": hit.config_id, "content": stream.getvalue()})


async def put_automation(request: web.Request) -> web.Response:
    """PUT /v1/config/automation?id=<id>&dry_run=true — update automation definition."""
    base = request.app["config_base_path"]
    automation_id = request.query.get("id", "")
    dry_run = parse_bool_param(request, "dry_run", default=True)

    if not automation_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    body = await request.text()
    if not body.strip():
        raise web.HTTPBadRequest(text="Request body must not be empty")

    try:
        new_item = yaml.load(StringIO(body))
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid YAML: {exc}") from exc

    if not isinstance(new_item, dict):
        raise web.HTTPBadRequest(text="Automation must be a YAML mapping")

    hit = await _resolve(base, automation_id)
    _require_writable(base, hit, automation_id)
    _refuse_taken_id(base, new_item, besides=hit)

    if dry_run:
        import difflib

        old_stream = StringIO()
        yaml.dump(hit.item, old_stream)
        new_stream = StringIO()
        yaml.dump(new_item, new_stream)
        diff = "".join(
            difflib.unified_diff(
                old_stream.getvalue().splitlines(keepends=True),
                new_stream.getvalue().splitlines(keepends=True),
                fromfile=f"a/{automation_id}",
                tofile=f"b/{automation_id}",
            )
        )
        return web.json_response({"status": "dry_run", "diff": diff})

    data = hit.file.document
    data[hit.index] = new_item
    surgical = save_entry(base, hit.file.entry.path, data, hit.file.source, Edit("replace", hit.index), yaml)
    reload = await core_api.reload_domain("automation")
    return web.json_response({"status": "applied", **write_fields(surgical), **core_api.reload_fields(reload)})


async def post_automation(request: web.Request) -> web.Response:
    """POST /v1/config/automation — create new automation."""
    base = request.app["config_base_path"]
    body = await request.text()
    if not body.strip():
        raise web.HTTPBadRequest(text="Request body must not be empty")

    try:
        new_item = yaml.load(StringIO(body))
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid YAML: {exc}") from exc

    if not isinstance(new_item, dict):
        raise web.HTTPBadRequest(text="Automation must be a YAML mapping")

    if "id" not in new_item:
        raise web.HTTPBadRequest(text="Automation must have an id field")

    # C-10: prove HA reads this file before claiming the automation was created.
    data, target, source = _load_automations_from(base, require_wired_target(base, AUTOMATION_DOMAIN, AUTOMATIONS_FILE))

    # A duplicate anywhere Home Assistant reads automations from is a conflict,
    # not a second entry (D-25): the create's target is one file, its question
    # "does this id exist?" is a read.
    _refuse_taken_id(base, new_item, besides=None)

    data.append(new_item)
    surgical = save_entry(base, target, data, source, Edit("append"), yaml)
    reload = await core_api.reload_domain("automation")
    entity_id = await _poll_automation_entity_id(str(new_item["id"])) if reload.ok else None
    return web.json_response(
        {
            "status": "created",
            "id": str(new_item["id"]),
            "entity_id": entity_id,
            **write_fields(surgical),
            **core_api.reload_fields(reload),
        },
        status=201,
    )


async def delete_automation(request: web.Request) -> web.Response:
    """DELETE /v1/config/automation?id=<id> — delete automation.

    ``id`` is resolved exactly as the GET resolves it (D-26): the config id, the
    alias, or the live entity_id, matched at once; a reference that names more
    than one automation is refused with 409, never settled by an order.
    """
    base = request.app["config_base_path"]
    automation_id = request.query.get("id", "")
    if not automation_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    hit = await _resolve(base, automation_id)
    _require_writable(base, hit, automation_id)
    data = hit.file.document
    data.pop(hit.index)
    surgical = save_entry(base, hit.file.entry.path, data, hit.file.source, Edit("delete", hit.index), yaml)
    reload = await core_api.reload_domain("automation")
    return web.json_response({"status": "deleted", **write_fields(surgical), **core_api.reload_fields(reload)})


routes: list[RouteDef] = [
    RouteDef("GET", "/v1/config/automations", get_automations),
    RouteDef("GET", "/v1/config/automation", get_automation),
    RouteDef("PUT", "/v1/config/automation", put_automation),
    RouteDef("POST", "/v1/config/automation", post_automation),
    RouteDef("DELETE", "/v1/config/automation", delete_automation),
]
