"""GET /folder-progress reports counters, never the scan's live tree.

The progress slot also holds ``partial_tree``, a reference to the tree the
scan thread is filling.  The route returned the slot as it was, so every
one-second poll carried the whole tree (1.5 MB for 60,000 entries) and failed
with "dictionary changed size during iteration" when the scan inserted while
the response was being serialized.  Reported 2026-12-04: on a 143,840-file
scan the headless /print page never saw the network go idle and every
document PDF export timed out.
"""
import os
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app.utils.directory_util as du
from app.routes.folder_routes import router


@pytest.fixture
def scanning(tmp_path):
    directory = os.path.abspath(str(tmp_path))
    slot = du._progress_slot(directory)
    saved = dict(slot)
    tree = {f"d{i}": {"token_count": 1,
                      "children": {f"f{j}.py": {"token_count": 1} for j in range(100)}}
            for i in range(100)}
    slot.update(active=True, estimated_total=0, partial_tree=tree,
                progress={"directories": 3, "files": 40, "elapsed": 2})
    app = FastAPI()
    app.include_router(router)
    yield TestClient(app, raise_server_exceptions=False), directory, tree
    slot.clear()
    slot.update(saved)


def test_progress_response_carries_counters_and_no_tree(scanning):
    client, directory, tree = scanning
    r = client.get("/folder-progress", params={"project_path": directory})
    assert r.status_code == 200
    body = r.json()
    assert body["active"] is True and body["progress"]["files"] == 40
    assert "partial_tree" not in body
    assert len(r.content) < 2000
    # /api/folders still gets the tree from the same slot.
    assert du.get_scan_progress(directory)["partial_tree"] is tree


def test_progress_survives_a_tree_being_filled(scanning):
    client, directory, tree = scanning
    stop = threading.Event()

    def fill():
        i = 0
        while not stop.is_set():
            i += 1
            tree[f"new{i}"] = {"token_count": 0, "children": {}}

    worker = threading.Thread(target=fill, daemon=True)
    worker.start()
    try:
        codes = {client.get("/folder-progress", params={"project_path": directory}).status_code
                 for _ in range(25)}
    finally:
        stop.set()
        worker.join(5)
    assert codes == {200}
