"""One write at a time: the app-wide lock every file-writing request holds (C-22, D-18).

A validated write runs ``check_config`` after it has written, which takes
seconds on a real instance, and rolls the file back when the check found a new
problem. Without a lock another request could write the same file inside that
window, be answered 201, and then lose its write to the rollback (#187). So
every request that may write a file holds one lock for its whole handler: read,
plan, backup, write, ``check_config`` before and after, rollback, reload. Reads
never take it.

Which requests take it is derived, not listed: every PUT/POST/DELETE route
except the service routes named below, so a new mutating route is serialized
until someone decides it writes no file. ``tests/test_invariants.py`` proves
the derived set equals its ``FILE_WRITES`` table, and ``SERVICE_ROUTES`` its
``SERVICE_ENDPOINTS``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from aiohttp import web

# Mutating routes outside the validated-write pipeline (each one's reason is in
# tests/test_invariants.py::SERVICE_ENDPOINTS). They never take the lock. Note
# that ``POST /v1/wireguard/config`` does write a file — ``<config>/hactl/<tunnel>.conf``
# — but through ``atomic_write``, with no backup, validation or rollback, and in a
# directory no other route writes, so there is no window for the lock to close.
SERVICE_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/v1/ha/reload/{domain}"),
        ("POST", "/v1/ha/check-config"),
        ("POST", "/v1/wireguard/config"),
        ("POST", "/v1/wireguard/start"),
        ("POST", "/v1/wireguard/stop"),
    }
)

MUTATING_METHODS: frozenset[str] = frozenset({"PUT", "POST", "DELETE", "PATCH"})

# How long a write waits for the one in progress (D-20). Below hactl's default
# 30 s request timeout, so a caller hears "nothing was written" instead of
# timing out while its write still lands later.
WAIT_SECONDS = 20.0

# How long a file-writing request may take to deliver its body. The body is read
# BEFORE the lock is taken (aiohttp caches it, so the handler's text()/json() still
# work): a client that sends headers and then stalls — a tunnel dropping mid-PUT —
# would otherwise hold the lock until TCP keepalive gives up, and every other write
# would answer 503 for that long.
BODY_SECONDS = 20.0

# Seconds a refused caller is asked to wait before it tries again.
RETRY_AFTER = "5"

WRITE_LOCK = web.AppKey("write_lock", asyncio.Lock)


def writes_files(method: str, route: str | None) -> bool:
    """True when a request to ``route`` (its path template) with ``method`` must hold the write lock."""
    return route is not None and method in MUTATING_METHODS and (method, route) not in SERVICE_ROUTES


def _route_of(request: web.Request) -> str | None:
    """The matched route's path template (``/v1/config/file``), or None when nothing matched."""
    resource = request.match_info.route.resource
    return resource.canonical if resource is not None else None


@web.middleware
async def write_lock_middleware(
    request: web.Request,
    handler: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> web.StreamResponse:
    """Run a file-writing request under the app's write lock; any other request as it comes."""
    if not writes_files(request.method, _route_of(request)):
        return await handler(request)
    try:
        async with asyncio.timeout(BODY_SECONDS):
            await request.read()
    except TimeoutError:
        message = f"The request body did not arrive within {BODY_SECONDS:g} s; nothing was written."
        return web.json_response({"error": {"code": 408, "message": message}}, status=408)
    lock = request.app[WRITE_LOCK]
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            await lock.acquire()
    except TimeoutError:
        # Answered here in the C-8 envelope rather than raised: the envelope middleware rebuilds a raised
        # error's response and would drop Retry-After.
        message = (
            f"Another write is in progress and did not finish within {WAIT_SECONDS:g} s; nothing was written. "
            "Try again."
        )
        return web.json_response(
            {"error": {"code": 503, "message": message}}, status=503, headers={"Retry-After": RETRY_AFTER}
        )
    try:
        return await handler(request)
    finally:
        lock.release()


__all__ = ["BODY_SECONDS", "SERVICE_ROUTES", "WAIT_SECONDS", "WRITE_LOCK", "write_lock_middleware", "writes_files"]
