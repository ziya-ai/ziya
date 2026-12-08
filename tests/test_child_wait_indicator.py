"""Real HTTP route -> join -> report/transfer settlement for the composer."""
import httpx
import pytest
from fastapi import FastAPI

from app.api.chats import router
from app.utils import spawn_digest
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup


@pytest.mark.asyncio
async def test_composer_count_follows_reports_not_running_turns(monkeypatch):
    monkeypatch.setattr(sj, "_joins", {})
    monkeypatch.setattr(sj, "_aliases", {})
    monkeypatch.setattr(sj, "_turn_modes", {})
    monkeypatch.setattr(sup, "on_register", lambda *a, **k: None)
    monkeypatch.setattr(sup, "on_change", lambda *a, **k: None)
    monkeypatch.setattr(sup, "on_addendum", lambda *a, **k: None)
    monkeypatch.setattr(sup, "on_transfer", lambda *a, **k: None)
    monkeypatch.setattr(sj, "_default_active", lambda: ["one", "parent"])
    monkeypatch.setattr(spawn_digest, "_default_record_at", lambda cid: 0.0)
    app = FastAPI()
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        async def count(cid):
            response = await client.get(f"/api/v1/chats/{cid}/supervisor/wait")
            assert response.status_code == 200
            body = response.json()
            assert body["conversationId"] == cid
            return body["remaining"]

        assert await count("parent") == 0
        sj.register("parent", [
            {"conversationId": "one", "title": "Running"},
            {"conversationId": "two", "title": "Queued", "queued": True},
            {"conversationId": "three", "title": "Silent"},
        ], watch=False)
        # A user turn in the parent does not clear its outstanding reports.
        assert await count("parent") == 3
        assert await count("unrelated") == 0
        sj.note_report("one", "parent")
        assert await count("parent") == 2  # one is still running
        sj._joins["parent"].children["three"].failed = True
        assert await count("parent") == 1
        sj.transfer("parent", "continuation")
        assert await count("parent") == 0
        assert await count("continuation") == 1
        sj.note_report("two", "continuation")
        assert await count("continuation") == 0
        # The join may remain until the supervisor can start the parent.
        assert sj.pending("continuation")
        sj._joins.pop("continuation")
        assert await count("continuation") == 0
        # Reads neither create joins nor start work.
        assert not sj._joins
        assert await count("unknown") == 0
        assert not sj._joins
