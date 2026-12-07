"""GET / — status page shown when the add-on is opened via HA Ingress or sidebar."""

from __future__ import annotations

from aiohttp import web

from companion import __version__
from companion.routes import RouteDef


async def get_root(request: web.Request) -> web.Response:
    body = f"hactl-companion v{__version__}\nstatus: running\napi: /v1/health\n"
    return web.Response(text=body, content_type="text/plain")


routes: list[RouteDef] = [
    RouteDef("GET", "/", get_root),
]
