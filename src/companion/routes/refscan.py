"""Cross-file literal reference scan/replace endpoints.

Exposes :mod:`companion.refscan` over HTTP so a caller can find every place a
literal value (typically a renamed/stale entity_id) is still referenced across
the ``!include`` graph, and rewrite it in the file it actually lives in. The
``{location, path, ...}`` shape matches the Go ``jsonwalk`` output, so a client
can merge these YAML hits with dashboard hits into one uniform result set.

Every route here walks the config graph, and every one of them can be handed a
config it cannot read whole — a renamed ``!include`` target, a ``secrets.yaml``
the path guard refuses. The walk steps over such a file on purpose (aborting on
``secrets.yaml`` would make the endpoints useless on healthy instances), so each
response carries the optional ``skipped`` list saying which files the answer
does *not* cover. Without it a caller sees ``200 OK`` and a complete-looking
result, and a client whose job is to certify the config — "no dangling
references", "renamed everywhere" — certifies over a half it never saw.
"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from companion.loadgraph import GraphUnreadableError
from companion.mentions import check_ids
from companion.refscan import (
    EntityRef,
    ReplaceWriteError,
    ScanHit,
    SkipLog,
    replace_yaml_literal,
    scan_yaml_for_entities,
    scan_yaml_for_literal,
    skipped_fields,
)
from companion.refsources import (
    SOURCE_CONFIG,
    SearchedLog,
    SearchedSource,
    check_sources,
    config_counter,
    scan_extra_sources,
    scan_extra_sources_for_entities,
    unwritable_fields,
    unwritable_records,
)
from companion.routes import RouteDef


async def get_ref_scan(request: web.Request) -> web.Response:
    """GET /v1/ref/scan?target=...[&sources=...][&ids=...] — every literal reference to ``target``.

    ``skipped`` (present only when non-empty) names the config files the walk
    could not read: an empty ``hits`` list over such a config means "not found
    in what I read", not "not referenced anywhere". ``searched`` names the
    sources the answer covers; without ``sources`` that is ``config`` alone.
    With ``ids``, each skipped file says whether its raw text names one (D-16).
    """
    target = request.query.get("target", "")
    if not target:
        raise web.HTTPBadRequest(text="Missing target parameter")
    asked = "sources" in request.query
    sources, problem = check_sources(request.query.get("sources"))
    if problem is not None:
        raise web.HTTPBadRequest(text=problem)
    ids, problem = check_ids(request.query.get("ids"))
    if problem is not None:
        raise web.HTTPBadRequest(text=problem)

    base = request.app["config_base_path"]
    skipped = SkipLog()
    searched = SearchedLog()
    hits: list[ScanHit] = []
    if SOURCE_CONFIG in sources:
        row = config_counter(base, searched)
        hits = scan_yaml_for_literal(base, target, skipped=skipped, on_read=lambda _loc: _bump(row))
    # One (location, path) order across every source, as grep answers. The config half arrives
    # sorted by exactly that key already, so the default answer's order is unchanged.
    hits = sorted([*hits, *scan_extra_sources(base, target, sources, skipped=skipped, searched=searched)], key=_order)
    return web.json_response(
        {
            "target": target,
            "hits": [hit.wire(with_source=asked) for hit in hits],
            **searched.fields(asked=asked),
            **skipped_fields(skipped, ids=ids, base=base),
        }
    )


def _bump(row: SearchedSource) -> None:
    row.count += 1


def _order(hit: ScanHit | EntityRef) -> tuple[str, str, str]:
    return (hit.location, hit.path, hit.source)


async def get_ref_entities(request: web.Request) -> web.Response:
    """GET /v1/ref/entities[?sources=...] — every entity_id-shaped leaf across config files.

    Bulk enumeration for reference validation: the caller diffs the returned
    values against the live entity set to find dangling references. Unfiltered
    by design (service names share the entity_id shape).

    That diff is a claim about the *whole* config, which is why ``skipped``
    matters most on this route: a file the walk never opened contributes no
    entities, so its references cannot be validated and its absence from
    ``entities`` is not evidence of anything. A caller running the diff with
    ``--exit-code`` must treat a non-empty ``skipped`` as "cannot certify".

    ``sources`` adds ESPHome node configs and helper config-entry options
    (C-19, D-10), and with it ``searched``, the scope a "no dangling
    reference" verdict covers. Without it the answer is byte for byte the one
    this route sent before the parameter existed.
    """
    asked = "sources" in request.query
    sources, problem = check_sources(request.query.get("sources"))
    if problem is not None:
        raise web.HTTPBadRequest(text=problem)

    base = request.app["config_base_path"]
    skipped = SkipLog()
    searched = SearchedLog()
    entities: list[EntityRef] = []
    if SOURCE_CONFIG in sources:
        row = config_counter(base, searched)
        entities = scan_yaml_for_entities(base, skipped=skipped, on_read=lambda _loc: _bump(row))
    # One (location, path) order across every source; a stable sort, so tokens in one leaf keep their order
    # and the config half, already in this order, answers exactly as before.
    extra = scan_extra_sources_for_entities(base, sources, skipped=skipped, searched=searched)
    entities = sorted([*entities, *extra], key=_order)
    return web.json_response(
        {
            "entities": [ref.wire(with_source=asked) for ref in entities],
            **searched.fields(asked=asked),
            **skipped_fields(skipped),
        }
    )


async def post_ref_replace(request: web.Request) -> web.Response:
    """POST /v1/ref/replace {old,new,dry_run,sources} — rewrite a literal across config files.

    ``dry_run`` defaults to true (report only). With ``dry_run=false`` the literal
    is rewritten in every owning file. Both modes return the same ``changes`` list.

    ``skipped`` (present only when non-empty) is what makes a *partial* rename
    visible: a file the walk could not read is never rewritten, so it keeps the
    old value while ``status: applied`` and a non-empty ``changes`` list say the
    rename went through. The change list alone cannot express that.

    ``sources`` widens what is *searched*, never what is written (C-19): a hit in
    ``esphome`` or ``entries`` is reported in ``unwritable`` and left alone, so a
    caller can refuse a rename that would leave it behind. ``ids`` adds
    ``mentions`` to each skipped file, as on ``ref scan`` (D-16).
    """
    try:
        body = await request.json()
    except ValueError as exc:
        raise web.HTTPBadRequest(text="Request body must be valid JSON") from exc
    if not isinstance(body, dict):
        raise web.HTTPBadRequest(text="Request body must be a JSON object")

    old = body.get("old")
    new = body.get("new")
    if not isinstance(old, str) or not old:
        raise web.HTTPBadRequest(text="Missing 'old' string")
    if not isinstance(new, str) or not new:
        raise web.HTTPBadRequest(text="Missing 'new' string")
    dry_run = bool(body.get("dry_run", True))
    raw_sources = body.get("sources")
    if raw_sources is not None and not isinstance(raw_sources, str):
        raise web.HTTPBadRequest(text="'sources' must be a comma-separated string, e.g. \"config,esphome\"")
    sources, problem = check_sources(raw_sources)
    if problem is not None:
        raise web.HTTPBadRequest(text=problem)
    raw_ids = body.get("ids")
    if raw_ids is not None and not isinstance(raw_ids, str):
        raise web.HTTPBadRequest(text="'ids' must be a comma-separated string, e.g. \"sensor.a,sensor.b\"")
    ids, problem = check_ids(raw_ids)
    if problem is not None:
        raise web.HTTPBadRequest(text=problem)

    base = request.app["config_base_path"]
    skipped = SkipLog()
    searched = SearchedLog()
    changes: list[dict[str, Any]] = []
    if SOURCE_CONFIG in sources:
        row = config_counter(base, searched)
        try:
            changes = replace_yaml_literal(
                base, old, new, dry_run=dry_run, skipped=skipped, on_read=lambda _loc: _bump(row)
            )
        except ReplaceWriteError as exc:
            raise web.HTTPInternalServerError(text=exc.reason) from exc
        except GraphUnreadableError as exc:
            raise web.HTTPConflict(text=exc.reason) from exc
    unwritable = unwritable_records(scan_extra_sources(base, old, sources, skipped=skipped, searched=searched), new)
    return web.json_response(
        {
            "status": "dry_run" if dry_run else "applied",
            "changes": changes,
            **searched.fields(asked=raw_sources is not None),
            **unwritable_fields(unwritable),
            **skipped_fields(skipped, ids=ids, base=base),
        }
    )


routes: list[RouteDef] = [
    RouteDef("GET", "/v1/ref/scan", get_ref_scan),
    RouteDef("GET", "/v1/ref/entities", get_ref_entities),
    RouteDef("POST", "/v1/ref/replace", post_ref_replace),
]
