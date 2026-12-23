"""
Header update chip: is a newer Ziya installed, and restart into it.

State lives in app/utils/update_watch.py.  The handlers are plain ``def``,
so Starlette runs them in its threadpool: ``status`` reads package metadata
from disk on every poll while no update is waiting, and the prefs handler
writes a file.  ``update_watch`` hands its wake-up to the event loop itself.
"""
from fastapi import APIRouter
from pydantic import BaseModel

from app.utils import update_watch

router = APIRouter(tags=["update"])


class RestartRequest(BaseModel):
    cancel: bool = False
    #: Restart as soon as the new version is ready, without waiting for
    #: what is running (it is stopped as Ctrl-C stops it).
    force: bool = False


class UpdatePrefs(BaseModel):
    auto_restart: bool


@router.get("/api/update/status")
def get_update_status():
    return update_watch.status()


@router.post("/api/update/restart")
def post_update_restart(req: RestartRequest):
    """Restart into the installed version as soon as nothing is running
    (immediately when nothing is; with ``force``, without waiting), or
    cancel a queued restart."""
    if req.cancel:
        update_watch.cancel_restart()
    else:
        update_watch.request_restart(force=req.force)
    return update_watch.status()


@router.put("/api/update/prefs")
def put_update_prefs(prefs: UpdatePrefs):
    update_watch.set_prefs(prefs.auto_restart)
    return update_watch.status()
