"""Route modules for hactl-companion.

Each module exports ``routes: list[RouteDef]``; :mod:`companion.server`
registers them. :class:`RouteDef` is defined here once (D-29): a route module
imports it from the package, never from a sibling, so route modules stay
independent of each other (``.importlinter``).
"""

from dataclasses import dataclass


@dataclass
class RouteDef:
    """One route: HTTP method, path pattern, and the aiohttp handler."""

    method: str
    path: str
    handler: object
