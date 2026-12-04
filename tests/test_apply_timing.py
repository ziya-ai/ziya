"""A slow Apply says where its time went.

Reported 2026-12-03: nine Apply clicks did nothing for six minutes, then all
landed within four seconds.  The server log was silent for the whole wait
and nothing recorded could tell a request queued in the browser from one
the server was holding.

``/api/apply-changes`` now answers with a ``Server-Timing`` header (the
handler in all, the diff pipeline, the bookkeeping after the write) and
logs a handler that took seconds.  The browser pairs the header with its
own timing of the request (frontend/src/utils/applyTiming.ts) and reports
the split; ``test_client_flight.py`` covers where that report is stored.

These drive the real route and the real diff pipeline against a file on
disk.  Each phase is slowed in turn, so a header that put the time in the
wrong phase, or always reported zero, fails.
"""
import re
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

DIFF = ("diff --git a/app/x.py b/app/x.py\n--- a/app/x.py\n+++ b/app/x.py\n"
        "@@ -1,3 +1,3 @@\n-alpha = 1\n+alpha = 2\n beta = 1\n gamma = 1\n")
SLOW = 0.5


@pytest.fixture
def root(tmp_path):
    from app.utils import apply_ledger
    code = tmp_path / "code"
    (code / "app").mkdir(parents=True)
    (code / "app" / "x.py").write_text("alpha = 1\nbeta = 1\ngamma = 1\n")
    yield code
    apply_ledger.reset_for_tests()


def _apply(root, conversation_id=None):
    from app.routes.diff_routes import router
    app = FastAPI()
    app.include_router(router)
    body = {"diff": DIFF, "filePath": "app/x.py", "requestId": "r-1", "projectRoot": str(root)}
    if conversation_id:
        body["conversation_id"] = conversation_id
    res = TestClient(app).post("/api/apply-changes", json=body)
    assert res.status_code == 200, res.text
    assert (root / "app" / "x.py").read_text().startswith("alpha = 2\n")   # it did apply
    return res


def _phases(res):
    header = res.headers.get("server-timing")
    assert header, "the Apply response carries no Server-Timing header"
    return {name: float(ms) for name, ms in re.findall(r"(\w+);dur=([0-9.]+)", header)}


def test_the_apply_response_names_three_phases(root):
    t = _phases(_apply(root))
    assert set(t) == {"handler", "apply", "record"}
    assert t["handler"] + 1 >= t["apply"] + t["record"]      # the parts are inside the whole
    assert t["handler"] < SLOW * 1000                        # and nothing here was slow


def test_a_slow_diff_pipeline_is_counted_as_apply(root, monkeypatch):
    from app.routes import diff_routes
    real = diff_routes.apply_diff_pipeline

    def slow(*args, **kwargs):
        time.sleep(SLOW)
        return real(*args, **kwargs)

    monkeypatch.setattr(diff_routes, "apply_diff_pipeline", slow)
    t = _phases(_apply(root))
    assert t["apply"] >= SLOW * 1000
    assert t["record"] < SLOW * 1000
    assert t["handler"] >= t["apply"]


def test_slow_bookkeeping_after_the_write_is_counted_as_record(root, monkeypatch):
    """The step that waits on the project's chat-record lock."""
    from app.utils import auto_context
    seen = []

    def slow(conversation_id, *args, **kwargs):
        seen.append(conversation_id)
        time.sleep(SLOW)
        return None

    monkeypatch.setattr(auto_context, "record_conversation_write", slow)
    t = _phases(_apply(root, conversation_id="conv-timing"))
    assert seen == ["conv-timing"]                           # the slowed step ran
    assert t["record"] >= SLOW * 1000
    assert t["apply"] < t["record"]
    assert t["handler"] >= t["record"]


def test_a_handler_that_took_seconds_is_named_in_the_server_log(root, monkeypatch):
    from app.routes import diff_routes
    lines = []
    monkeypatch.setattr(diff_routes.logger, "warning",
                        lambda msg, *args, **kw: lines.append(msg % args if args else str(msg)))

    _apply(root)
    assert [ln for ln in lines if "SLOW_APPLY" in ln] == []  # an ordinary Apply is not

    (root / "app" / "x.py").write_text("alpha = 1\nbeta = 1\ngamma = 1\n")
    monkeypatch.setattr(diff_routes, "SLOW_APPLY_LOG_SECONDS", 0.0)
    _apply(root)
    slow = [ln for ln in lines if "SLOW_APPLY" in ln]
    assert len(slow) == 1
    assert "app/x.py" in slow[0] and "applying the diff" in slow[0] and "recording the write" in slow[0]
