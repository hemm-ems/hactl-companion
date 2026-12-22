"""App factory, middleware, auth, and plugin registry."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Awaitable, Callable
from typing import Any

from aiohttp import web
from ruamel.yaml.error import MarkedYAMLError
from ruamel.yaml.reader import ReaderError

from companion import __version__
from companion.auth import bearer_token_valid, is_trusted_ingress
from companion.config_errors import ConfigShapeError
from companion.openapi import ENDPOINT_META
from companion.routes import (
    automations,
    config,
    ha,
    health,
    helpers,
    logs,
    refgrep,
    refscan,
    related,
    root,
    scripts,
    status,
    templates,
    wireguard,
    wiring,
)
from companion.writelock import WRITE_LOCK, write_lock_middleware
from companion.yaml_resolver import CircularIncludeError, ConfigYamlError, UnknownIncludeTagError

logger = logging.getLogger("companion.access")
error_logger = logging.getLogger("companion.server")

# Paths that do not require authentication
AUTH_EXEMPT_PATHS: set[str] = {"/v1/health", "/v1/status"}


@web.middleware
async def access_log_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Log every request with method, path, status, duration, and auth mode."""
    start = time.monotonic()
    # Seed status so an unexpected (non-HTTP) exception from the handler doesn't
    # leave `status` unbound in `finally` — that UnboundLocalError would mask the
    # real traceback and turn every unhandled bug into the same opaque error.
    status = 500
    if request.path in AUTH_EXEMPT_PATHS:
        auth_mode = "none"
    elif is_trusted_ingress(request):
        auth_mode = "ingress"
    else:
        auth_mode = "bearer"

    try:
        response = await handler(request)
        status = response.status
    except web.HTTPException as exc:
        status = exc.status
        raise
    finally:
        duration_ms = int((time.monotonic() - start) * 1000)
        level = logging.WARNING if status == 401 else logging.INFO
        logger.log(
            level,
            "%s %s status=%d duration=%dms auth=%s",
            request.method,
            request.path,
            status,
            duration_ms,
            auth_mode,
        )

    return response


@web.middleware
async def error_envelope_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Normalize error bodies to a JSON envelope: ``{"error": {"code", "message"}}``.

    Handlers raise ``HTTPException(text=...)`` with plain-text bodies while success
    responses are JSON — leaving consumers unable to distinguish error kinds
    programmatically. This wraps any >=400 HTTPException that carries a non-JSON
    body into one uniform JSON shape, preserving the status code, and turns any
    other exception into a 500 in the same shape (D-23). Sits inside the
    access-log middleware, so the returned response is still logged normally.
    """
    try:
        return await handler(request)
    except web.HTTPException as exc:
        if exc.status < 400 or (exc.content_type or "").startswith("application/json"):
            raise
        return web.json_response(
            {"error": {"code": exc.status, "message": exc.text or exc.reason or ""}},
            status=exc.status,
        )
    except Exception as exc:
        # Anything a handler let escape (C-8, D-23): still the envelope, never aiohttp's
        # text/plain 500. The message names the class only: the text of an arbitrary
        # exception can carry a path, a token or a line of a config file (and CodeQL
        # reads it as stack-trace exposure). The traceback goes to the log.
        error_logger.exception("%s %s: unhandled %s", request.method, request.path, type(exc).__name__)
        return web.json_response(
            {
                "error": {
                    "code": 500,
                    "message": f"Internal server error ({type(exc).__name__}); the traceback is in the companion log",
                }
            },
            status=500,
        )


@web.middleware
async def config_error_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Answer a config the companion cannot read as config, on every route at once.

    A file that is not valid YAML, includes that form a cycle, or a fixed-shape
    file of the wrong top-level type is a **422** (D-13, D-23): the request is
    well-formed and the server's data is the problem, and a 5xx would be retried
    by hactl for a file that does not parse differently the second time (the
    retry arithmetic is below). The message is built from the error's fields,
    never ``str()`` of ruamel's error, which quotes the offending source line.

    An unsupported include directive is a 400 instead, also on every route at once.
    An include-family tag this build does not implement (:mod:`companion.yaml_resolver`)
    is a deliberate hard failure: whatever the tag names would be silently absent
    from the resolved config, and a partial answer presented as a whole one is the
    class of bug this service exists to stop reporting. Handled here rather than in
    each route so a *new* route that touches the config graph inherits the correct
    status without anyone remembering to catch it — the same reason the auth and
    error-envelope rules live at this level.

    400 rather than 5xx: hactl retries idempotent requests on any 5xx
    (``internal/companion/client.go``: ``shouldRetry`` returns ``idempotent``
    for ``status >= 500``; ``isIdempotentMethod`` covers GET/HEAD/PUT/DELETE/
    OPTIONS, and the caller uses ``backoffs = [500ms, 1s]`` for three attempts
    total). Every route that resolves the config graph is a GET, so a 5xx here
    would buy three round trips and 1.5 s of backoff for a config that cannot
    parse differently the second time. A 4xx is delivered once, with the
    message.

    The status is a compromise and worth naming as one: the *request* is
    well-formed, so 400 is not literally accurate — the server's data is what
    this build cannot handle. It is chosen over a semantically tidier 5xx
    because it is the only status in that family that reaches the user once
    instead of three times, and it matches the precedent already set by the
    helper routes, which answer 400 for "your configuration.yaml is not set up
    for this".
    """
    try:
        return await handler(request)
    except UnknownIncludeTagError as exc:
        raise web.HTTPBadRequest(text=exc.reason) from exc
    except ConfigShapeError as exc:
        # Built from the error's fields, not str(exc) (CodeQL py/stack-trace-exposure).
        raise web.HTTPUnprocessableEntity(text=f"{exc.location} must be a top-level {exc.shape}") from exc
    except (ConfigYamlError, MarkedYAMLError, ReaderError) as exc:
        # A loader that knows its file raises ConfigYamlError naming it; one that
        # does not still answers 422, with the position and without the source line.
        # Only LOAD-side errors are the user's file: a dump-side error
        # (RepresenterError, EmitterError, SerializerError) is a companion bug and
        # falls through to the 500 envelope rather than blaming the config.
        err = exc if isinstance(exc, ConfigYamlError) else ConfigYamlError.from_error("a config file", exc)
        error_logger.warning("%s %s: YAML error", request.method, request.path, exc_info=exc)
        raise web.HTTPUnprocessableEntity(text=err.describe()) from exc
    except CircularIncludeError as exc:
        raise web.HTTPUnprocessableEntity(
            text=f"Circular include detected: {exc.location} is included again through its own includes"
        ) from exc


def _declared_query_params(meta: dict[str, Any]) -> frozenset[str]:
    return frozenset(p["name"] for p in meta.get("parameters", []) if p.get("in") == "query")


#: Each route's declared query parameters, read from the table that generates the spec (D-19).
DECLARED_QUERY_PARAMS: dict[tuple[str, str], frozenset[str]] = {
    key: _declared_query_params(meta) for key, meta in ENDPOINT_META.items()
}


@web.middleware
async def query_param_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Refuse a query parameter the route does not declare, with a 400 (C-7, D-19).

    A route that ignored an unknown parameter gave the caller its default action
    instead of the one asked for: an older companion answered
    ``DELETE /v1/config/helper?preview=true`` by deleting. Decided here, from
    ``ENDPOINT_META``, so a new route inherits it and there is no second list.
    Runs after auth, so a caller without a token learns nothing about the route.
    Routes outside the table (``/``, aiohttp's own 404 and 405) are not checked.
    """
    resource = request.match_info.route.resource
    if resource is not None:
        route = f"{request.method} {resource.canonical}"
        accepted = DECLARED_QUERY_PARAMS.get((request.method, resource.canonical))
        if accepted is not None:
            unknown = sorted(set(request.query) - accepted)
            if unknown:
                raise web.HTTPBadRequest(
                    text=(
                        f"Unknown query parameter(s) for {route}: {', '.join(unknown)}. "
                        f"This route accepts: {', '.join(sorted(accepted)) or 'none'}."
                    )
                )
    return await handler(request)


@web.middleware
async def auth_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Validate Bearer token for non-exempt paths."""
    if request.path in AUTH_EXEMPT_PATHS:
        return await handler(request)

    # When accessed via HA Ingress, the Supervisor proxy already authenticated the
    # user. Trust that only when the request provably comes from the proxy — the
    # X-Ingress-Path header alone is client-controlled (see companion.auth).
    if is_trusted_ingress(request):
        return await handler(request)

    expected_token = os.environ.get("SUPERVISOR_TOKEN", "")
    if not expected_token:
        # No token configured — there is nothing to authenticate against. Fail
        # closed (an empty expected token must never be satisfied by an empty
        # or any other credential).
        raise web.HTTPServiceUnavailable(text="Server authentication is not configured (SUPERVISOR_TOKEN unset)")

    auth_header = request.headers.get("Authorization", "")
    if not bearer_token_valid(auth_header, expected_token):
        raise web.HTTPUnauthorized(text="Invalid or missing authentication token")

    return await handler(request)


def register_routes(app: web.Application, module: Any) -> None:
    """Register all routes from a route module."""
    for route_def in module.routes:
        app.router.add_route(route_def.method, route_def.path, route_def.handler)


def create_app(config_base_path: str = "/config") -> web.Application:
    """Create and configure the aiohttp application."""
    app = web.Application(
        middlewares=[
            web.normalize_path_middleware(merge_slashes=True, append_slash=False),
            access_log_middleware,
            error_envelope_middleware,
            config_error_middleware,
            auth_middleware,
            query_param_middleware,
            # Innermost: only an authenticated request with declared params may queue for the write lock (C-22, D-18).
            write_lock_middleware,
        ]
    )
    app[WRITE_LOCK] = asyncio.Lock()

    # Store shared config
    app["version"] = __version__
    app["config_base_path"] = config_base_path

    # Register route modules
    register_routes(app, root)
    register_routes(app, health)
    register_routes(app, status)
    register_routes(app, config)
    register_routes(app, templates)
    register_routes(app, scripts)
    register_routes(app, automations)
    register_routes(app, helpers)
    register_routes(app, ha)
    register_routes(app, wireguard)
    register_routes(app, logs)
    register_routes(app, related)
    register_routes(app, refscan)
    register_routes(app, refgrep)
    register_routes(app, wiring)

    return app
