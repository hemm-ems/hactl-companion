"""``GET /v1/ref/grep`` — read-only substring/regex search across the config file graph.

Its own route module rather than a fourth handler in ``routes/refscan.py``: the
``ref`` family's write route lives there, and hactl D-48 keeps the substring
matcher out of its reach. Everything a config-walking read route owes its caller
applies here unchanged — the auth middleware (C-1), the path guard inside the
resolver the walk reads through (C-3: ``secrets.yaml`` and ``.storage`` are
never opened, and say so in ``skipped``), the unsupported-include 400 (C-11) and
the error envelope (C-8) all come from the app, not from this handler.
"""

from __future__ import annotations

from dataclasses import dataclass

from aiohttp import web

from companion.mentions import check_ids
from companion.params import parse_bool_param
from companion.refgrep import GrepHit, GrepRequestError, grep_config
from companion.refscan import SkipLog, skipped_fields
from companion.refsources import SearchedLog, check_sources


@dataclass
class RouteDef:
    method: str
    path: str
    handler: object


async def get_ref_grep(request: web.Request) -> web.Response:
    """GET /v1/ref/grep?term=...[&regex=true][&case_sensitive=true][&sources=...][&ids=...] — where a term appears.

    ``truncated`` and ``total`` are always present: a capped answer is stated,
    never implied. ``skipped`` (present only when non-empty) names the config
    files the walk could not read. ``searched`` names every source covered.
    ``ids`` adds ``mentions`` to each skipped file (D-16): a term can be a
    pattern, so the ids it stands for are the caller's to name.
    """
    term = request.query.get("term", "")
    regex = parse_bool_param(request, "regex", default=False)
    case_sensitive = parse_bool_param(request, "case_sensitive", default=False)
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
    try:
        result = await grep_config(
            base,
            term,
            regex=regex,
            case_sensitive=case_sensitive,
            skipped=skipped,
            sources=sources,
            searched=searched,
        )
    except GrepRequestError as exc:
        raise web.HTTPBadRequest(text=str(exc)) from exc
    return web.json_response(
        {
            "term": term,
            "regex": regex,
            "case_sensitive": case_sensitive,
            "hits": [
                {
                    "location": hit.location,
                    "path": hit.path,
                    "key": hit.key,
                    "kind": hit.kind,
                    "matched_value": hit.matched_value,
                    **_source_fields(hit, asked),
                }
                for hit in result.hits
            ],
            "total": result.total,
            "truncated": result.truncated,
            "sources": [
                {
                    "location": s.location,
                    **({"source": s.source} if asked else {}),
                    "key_hits": s.key_hits,
                    "value_hits": s.value_hits,
                }
                for s in result.sources
            ],
            **searched.fields(asked=asked),
            **skipped_fields(skipped, ids=ids, base=base),
        }
    )


def _source_fields(hit: GrepHit, asked: bool) -> dict[str, str]:
    """``source`` (and the entry's identity) on a hit, when the request named ``sources``."""
    if not asked:
        return {}
    fields = {"source": hit.source}
    if hit.entry is not None:
        fields.update(entry_id=hit.entry.entry_id, domain=hit.entry.domain, title=hit.entry.title)
    return fields


routes: list[RouteDef] = [
    RouteDef("GET", "/v1/ref/grep", get_ref_grep),
]
