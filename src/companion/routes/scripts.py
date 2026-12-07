"""Script definition CRUD endpoints."""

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

SCRIPT_DOMAIN = "script"
SCRIPTS_FILE = "scripts.yaml"


@dataclass
class RouteDef:
    method: str
    path: str
    handler: object


def _load_everywhere(base: str) -> list[LoadedFile]:
    """Every file holding scripts, wherever Home Assistant reads them from (C-15, #189)."""
    return load_domain(base, SCRIPT_DOMAIN, SCRIPTS_FILE, dict, yaml)


def _rel(base: str, path: Path) -> str:
    return os.path.relpath(path.resolve(), Path(base).resolve())


def _locate(base: str, script_id: str) -> LoadedFile:
    """The file defining ``script_id``: 404 if none, 409 naming them if more than one does.

    A key defined in two files is not settled by an order here. HA's own answer
    depends on the wiring (a merge directory keeps the later file's value; two
    labelled keys are a duplicate HA reports), and a write must not pick one.
    """
    owners = [file for file in _load_everywhere(base) if script_id in file.entries]
    if not owners:
        raise web.HTTPNotFound(text=f"Script not found: {script_id}")
    if len(owners) > 1:
        listed = ", ".join(_rel(base, file.entry.path) for file in owners)
        raise web.HTTPConflict(
            text=f"Script '{script_id}' is defined in more than one file ({listed}); edit the one you mean directly."
        )
    return owners[0]


def _load_scripts_from(base: str, target: Path) -> tuple[dict[str, Any], Path, str]:
    """Load an explicit script file, returning (data_dict, path, source_text).

    The source text travels with the parsed data so a write can rewrite only the
    entry it was asked to change (see :mod:`companion.surgical`).
    """
    if not target.is_file():
        raise web.HTTPNotFound(text=f"File not found: {target.name}")
    source = read_source(base, target)
    location = config_location(base, target)
    data = parse_config(yaml, source, location)  # a YAML error is a 422 naming the file (D-23)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ConfigShapeError(location, "mapping")
    return data, target, source


def _extract_fields(script: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract fields metadata from a script definition."""
    fields_raw = script.get("fields")
    if not isinstance(fields_raw, dict):
        return []
    result: list[dict[str, Any]] = []
    for name, spec in fields_raw.items():
        if not isinstance(spec, dict):
            continue
        result.append(
            {
                "name": name,
                "description": spec.get("description", ""),
                "required": spec.get("required", False),
                "selector": spec.get("selector"),
            }
        )
    return result


def _is_script_definition_key(key: str) -> bool:
    return key in {
        "alias",
        "description",
        "sequence",
        "mode",
        "fields",
        "variables",
        "icon",
        "max",
        "max_exceeded",
        "trace",
    }


def _normalize_script_body(script_id: str, new_data: dict[str, Any]) -> dict[str, Any]:
    """Accept UI-style script YAML or scripts.yaml wrapper form."""
    if len(new_data) == 1:
        key = next(iter(new_data))
        value = new_data[key]
        if key == script_id:
            if not isinstance(value, dict):
                raise web.HTTPBadRequest(text=f"Script {key} must be a YAML mapping")
            return value
        if not _is_script_definition_key(key):
            raise web.HTTPBadRequest(text=f"Script wrapper id {key} does not match target {script_id}")
    return new_data


async def get_scripts(request: web.Request) -> web.Response:
    """GET /v1/config/scripts — list all script definitions."""
    base = request.app["config_base_path"]

    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for file in _load_everywhere(base):
        for script_id, script in file.entries.items():
            if not isinstance(script, dict) or script_id in seen:
                continue
            seen.add(script_id)
            result.append(
                {
                    "id": script_id,
                    "alias": script.get("alias", ""),
                    "mode": script.get("mode", "single"),
                    "fields": _extract_fields(script),
                }
            )

    return web.json_response({"scripts": result})


async def get_script(request: web.Request) -> web.Response:
    """GET /v1/config/script?id=<script_id> — get single script definition."""
    base = request.app["config_base_path"]
    script_id = request.query.get("id", "")
    if not script_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    file = _locate(base, script_id)

    stream = StringIO()
    yaml.dump({script_id: file.entries[script_id]}, stream)
    return web.json_response({"id": script_id, "content": stream.getvalue()})


async def put_script(request: web.Request) -> web.Response:
    """PUT /v1/config/script?id=<script_id>&dry_run=true — update script definition."""
    base = request.app["config_base_path"]
    script_id = request.query.get("id", "")
    dry_run = parse_bool_param(request, "dry_run", default=True)

    if not script_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    body = await request.text()
    if not body.strip():
        raise web.HTTPBadRequest(text="Request body must not be empty")

    try:
        new_data = yaml.load(StringIO(body))
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid YAML: {exc}") from exc

    if not isinstance(new_data, dict):
        raise web.HTTPBadRequest(text="Script must be a YAML mapping")
    script_body = _normalize_script_body(script_id, new_data)

    file = _locate(base, script_id)
    refuse_unwritable(file.entry, base, f"Script '{script_id}'", SCRIPT_DOMAIN, SCRIPTS_FILE)
    data = file.document

    if dry_run:
        import difflib

        old_stream = StringIO()
        yaml.dump({script_id: data[script_id]}, old_stream)
        new_stream = StringIO()
        yaml.dump({script_id: script_body}, new_stream)
        diff = "".join(
            difflib.unified_diff(
                old_stream.getvalue().splitlines(keepends=True),
                new_stream.getvalue().splitlines(keepends=True),
                fromfile=f"a/{script_id}",
                tofile=f"b/{script_id}",
            )
        )
        return web.json_response({"status": "dry_run", "diff": diff})

    data[script_id] = script_body
    surgical = save_entry(base, file.entry.path, data, file.source, Edit("replace", script_id), yaml)
    reload = await core_api.reload_domain("script")
    return web.json_response({"status": "applied", **write_fields(surgical), **core_api.reload_fields(reload)})


async def post_script(request: web.Request) -> web.Response:
    """POST /v1/config/script — create new script."""
    base = request.app["config_base_path"]
    body = await request.text()
    if not body.strip():
        raise web.HTTPBadRequest(text="Request body must not be empty")

    try:
        new_data = yaml.load(StringIO(body))
    except Exception as exc:
        raise web.HTTPBadRequest(text=f"Invalid YAML: {exc}") from exc

    if not isinstance(new_data, dict) or len(new_data) != 1:
        raise web.HTTPBadRequest(text="Body must be a YAML mapping with exactly one top-level key (the script id)")

    script_id = next(iter(new_data))
    script_body = new_data[script_id]

    # C-10: prove HA reads this file before claiming the script was created.
    data, target, source = _load_scripts_from(base, require_wired_target(base, SCRIPT_DOMAIN, SCRIPTS_FILE))
    # A duplicate anywhere HA reads scripts from is a conflict (D-25).
    for file in _load_everywhere(base):
        if script_id in file.entries:
            raise web.HTTPConflict(text=f"Script already exists: {script_id} (in {_rel(base, file.entry.path)})")

    data[script_id] = script_body
    surgical = save_entry(base, target, data, source, Edit("append", script_id), yaml)
    reload = await core_api.reload_domain("script")
    # `scripts.yaml` is a mapping keyed by the script's own id, so — unlike
    # template — the entity_id HA assigns is knowable in advance: HA never
    # derives it from `alias`. A reload answering success only means HA
    # accepted the YAML; HA validates each entry independently and silently
    # drops one that fails schema validation without failing the reload, so
    # this is the check that can see that failure (`core_api.poll_for_entity`
    # — `helper create` and `automation create` already have the equivalent
    # check; `script create` and `template create` did not, the gap this
    # class fix closes).
    entity_id = f"{SCRIPT_DOMAIN}.{script_id}"
    entity_created = await core_api.poll_for_entity(entity_id) if reload.ok else False
    return web.json_response(
        {
            "status": "created",
            "id": script_id,
            "entity_id": entity_id,
            **write_fields(surgical),
            **core_api.reload_fields(reload),
            "entity_created": entity_created,
        },
        status=201,
    )


async def delete_script(request: web.Request) -> web.Response:
    """DELETE /v1/config/script?id=<script_id> — delete script."""
    base = request.app["config_base_path"]
    script_id = request.query.get("id", "")
    if not script_id:
        raise web.HTTPBadRequest(text="Missing id parameter")

    file = _locate(base, script_id)
    refuse_unwritable(file.entry, base, f"Script '{script_id}'", SCRIPT_DOMAIN, SCRIPTS_FILE)
    data = file.document
    del data[script_id]
    surgical = save_entry(base, file.entry.path, data, file.source, Edit("delete", script_id), yaml)
    reload = await core_api.reload_domain("script")
    return web.json_response({"status": "deleted", **write_fields(surgical), **core_api.reload_fields(reload)})


routes: list[RouteDef] = [
    RouteDef("GET", "/v1/config/scripts", get_scripts),
    RouteDef("GET", "/v1/config/script", get_script),
    RouteDef("PUT", "/v1/config/script", put_script),
    RouteDef("POST", "/v1/config/script", post_script),
    RouteDef("DELETE", "/v1/config/script", delete_script),
]
