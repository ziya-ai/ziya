"""Every route a FastAPI app serves, whatever the FastAPI version.

FastAPI 0.165 stopped copying an included router's routes into
``app.routes``: ``include_router`` appends one ``_IncludedRouter`` that
resolves them lazily, so a path check over ``app.routes`` misses every route
that arrives through ``include_router``.  The routes are served either way.
Tests that assert a route is mounted on the real app read it through here.
"""
from __future__ import annotations

from typing import List, Set, Tuple


def mounted_routes(app) -> List[Tuple[str, Set[str]]]:
    """``(path, methods)`` for every route *app* serves (methods empty for
    routes without them, such as mounts and websockets)."""
    out: List[Tuple[str, Set[str]]] = []
    for route in app.routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if callable(contexts):  # FastAPI 0.165+: an included router
            out.extend((c.path, set(c.methods or ())) for c in contexts())
        else:
            out.append((getattr(route, "path", "") or "", set(getattr(route, "methods", None) or ())))
    return out


def mounted_paths(app) -> Set[str]:
    return {path for path, _ in mounted_routes(app)}
