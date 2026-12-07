"""Display requests come before background computation
(app/utils/display_executor.py).

Chart data (/api/datasets/<id>/rows) and the file tree (/api/folders) were
encoded on the event loop by FastAPI (428 ms for 50,000 rows idle) and read
on the default executor that background scans fill (2026-12-06).
"""
import asyncio
import concurrent.futures
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.utils import display_executor as de


def test_a_display_request_completes_while_the_default_pool_is_full():
    async def main():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(concurrent.futures.ThreadPoolExecutor(max_workers=1))
        release = threading.Event()
        parked = loop.run_in_executor(None, release.wait, 10)   # a background scan
        try:
            queued = asyncio.ensure_future(asyncio.to_thread(lambda: "background"))
            await asyncio.sleep(0.1)
            assert not queued.done()                             # control: the pool is full
            got = await asyncio.wait_for(de.run_for_display(threading.current_thread), 2)
            assert got.name.startswith("ziya-display")
        finally:
            release.set()
            await parked
            await queued

    asyncio.run(main())


@pytest.fixture
def encoder_calls(monkeypatch):
    import fastapi.routing as routing
    from fastapi.encoders import jsonable_encoder
    calls = []
    monkeypatch.setattr(routing, "jsonable_encoder",
                        lambda v, *a, **k: (calls.append(v), jsonable_encoder(v, *a, **k))[1])
    return calls


def test_dataset_rows_are_read_and_encoded_on_the_display_pool(monkeypatch, encoder_calls):
    from app.routes import dataset_routes
    from app.utils import dataset_store as ds
    where = []
    rows = {"id": "ds_x", "row_count": 2, "returned": 2, "truncated": False,
            "rows": [{"a": 1, "b": "é"}, {"a": 2, "b": None}]}
    monkeypatch.setattr(ds, "is_valid_dataset_id", lambda i: True)
    monkeypatch.setattr(ds, "read_rows", lambda *a, **k: (
        where.append(threading.current_thread().name), rows)[1])
    app = FastAPI()
    app.include_router(dataset_routes.router)
    resp = TestClient(app).get("/api/datasets/ds_x/rows?limit=10")
    assert resp.status_code == 200 and resp.json() == rows
    assert resp.headers["content-type"] == "application/json"
    assert where and where[0].startswith("ziya-display")
    assert encoder_calls == []                               # nothing encoded on the loop


def test_the_file_tree_is_encoded_on_the_display_pool(tmp_path, monkeypatch, encoder_calls):
    from app.routes import folder_routes as fr
    tree = {"src": {"token_count": 10, "children": {"a.py": {"token_count": 10}}}}
    monkeypatch.setattr(fr, "get_cached_folder_structure", lambda *a, **k: dict(tree))
    monkeypatch.setattr(fr, "get_ignored_patterns", lambda *a, **k: [])
    monkeypatch.setattr(fr, "_restore_external_paths_for_project", lambda *a, **k: None)
    app = FastAPI()
    app.include_router(fr.router)
    resp = TestClient(app).get("/api/folders", params={"project_path": str(tmp_path)})
    assert resp.status_code == 200
    assert resp.json()["src"]["children"]["a.py"]["token_count"] == 10   # control: the tree
    assert resp.headers["content-type"] == "application/json"
    assert encoder_calls == []


def test_encoding_matches_what_jsonresponse_sent():
    import datetime
    import json
    body = de.encode_json({"t": datetime.date(2026, 12, 6), "x": [1, "é"]})
    assert json.loads(body) == {"t": "2026-12-06", "x": [1, "é"]}
    with pytest.raises(ValueError):
        de.encode_json({"bad": float("nan")})                # JSONResponse refuses NaN too
