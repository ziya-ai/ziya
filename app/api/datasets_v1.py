"""``/api/datasets/v1`` -- the dataset interface for processes Ziya spawned (design/dataset-reuse.md §11).

A script finds it at ``$ZIYA_DATASET_URL`` and authenticates with the
ledger's scope token (``X-Ziya-Ledger-Scope``); the token names the project,
the body never does.  Bodies are read here, not by the framework, so a
malformed body is a 400 in the interface's shape (``{"protocol": 1,
"error": {...}}``) and not FastAPI's 422.  Everything else is
``app/utils/dataset_api.handle``, run off the event loop.
"""
from __future__ import annotations

import asyncio
import json
from typing import Optional

from fastapi import APIRouter, Header, Request
from fastapi.responses import JSONResponse

# Included by app/routes/dataset_routes.py under its /api/datasets prefix,
# ahead of /{dataset_id}, so "v1" is never read as an id.
router = APIRouter(prefix="/v1", tags=["datasets"])


async def _run(call: str, body, token: Optional[str], method: str) -> JSONResponse:
    from app.utils import dataset_api
    from app.utils.evidence import scope
    payload = scope.verify(token)
    # The paths a call may read come from the token's project
    # (dataset_api.allowed_prefixes_for), not from the server's current one.
    status, reply = await asyncio.to_thread(dataset_api.handle, call, body, payload, method=method)
    return JSONResponse(status_code=status, content=reply)


@router.post("/{call:path}")
async def dataset_call(call: str, request: Request,
                       x_ziya_ledger_scope: Optional[str] = Header(None)):
    from app.utils import dataset_api
    raw = await request.body()
    if len(raw) > dataset_api.MAX_BODY_BYTES:
        status, reply = dataset_api.error("too_large", "The body is over 8 MB; send a file path "
                                                       "instead of inline records.")
        return JSONResponse(status_code=status, content=reply)
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        status, reply = dataset_api.error("bad_request", "The body is not JSON.")
        return JSONResponse(status_code=status, content=reply)
    return await _run(call, body, x_ziya_ledger_scope, "POST")


@router.get("/{call:path}")
async def dataset_read(call: str, request: Request,
                       x_ziya_ledger_scope: Optional[str] = Header(None)):
    return await _run(call, dict(request.query_params), x_ziya_ledger_scope, "GET")
