"""Worker pool for requests that put something on screen.

Realtime display comes before background computation.  ``asyncio.to_thread``
shares the loop's default executor with every background offload (folder
scans, ignore-pattern builds, memory maintenance), so a chart's data request
or the file tree could queue behind minutes of scan work; see
app/utils/turn_executor.py, which gave chat turns their own pool for the
same reason.  Display reads run here instead.

``json_response`` also builds the response body on this pool.  A route that
returns a dict has FastAPI's jsonable_encoder walk every value on the event
loop: 428 ms for a 50,000-row dataset, 259 ms for a 7,000-node file tree on
an idle machine, and seconds with many threads busy, which is where chart
renders and the file tree were timing out (2026-12-06).

Do not run work here that can wait on a lock for long (a cold ignore-pattern
build): the pool is small so that display requests are never queued behind
other display requests for long.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import json
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

from fastapi.responses import Response

T = TypeVar("T")

DISPLAY_EXECUTOR_WORKERS = 4

_display_executor = ThreadPoolExecutor(
    max_workers=DISPLAY_EXECUTOR_WORKERS, thread_name_prefix="ziya-display",
)


def display_executor() -> ThreadPoolExecutor:
    """The pool display work runs on (exposed for tests)."""
    return _display_executor


async def run_for_display(fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """``asyncio.to_thread`` on the display pool, with the request context."""
    from app.utils.responsiveness import timed
    ctx = contextvars.copy_context()
    call = timed("display", "ui", functools.partial(ctx.run, fn, *args, **kwargs))
    return await asyncio.get_running_loop().run_in_executor(_display_executor, call)


def encode_json(data: Any) -> bytes:
    """JSON body as JSONResponse would send it: no NaN, values FastAPI can
    encode but json cannot (dates, models) passed through jsonable_encoder."""
    from fastapi.encoders import jsonable_encoder
    return json.dumps(data, ensure_ascii=False, allow_nan=False,
                      separators=(",", ":"), default=jsonable_encoder).encode("utf-8")


async def json_response(data: Any, status_code: int = 200) -> Response:
    """A JSON response whose body is built on the display pool."""
    body = await run_for_display(encode_json, data)
    return Response(content=body, status_code=status_code, media_type="application/json")
