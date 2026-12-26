"""Every route path an app serves, nested routers included.

FastAPI 0.142+ keeps an included router as one ``_IncludedRouter`` entry in
``app.routes`` (no ``.path``; its routes sit on ``original_router`` under the
``include_context.prefix``).  Earlier versions flatten them.  This handles
both, so a test can ask "is this path mounted" on either.
"""
from typing import Any, Set


def route_paths(app_or_routes: Any) -> Set[str]:
    routes = getattr(app_or_routes, "routes", app_or_routes)
    out: Set[str] = set()

    def walk(rs, prefix: str) -> None:
        for r in rs:
            path = getattr(r, "path", None)
            if isinstance(path, str):
                out.add(prefix + path)
            orig = getattr(r, "original_router", None)
            if orig is not None:
                ctx = getattr(r, "include_context", None)
                walk(orig.routes, prefix + (getattr(ctx, "prefix", "") or ""))

    walk(routes, "")
    return out
