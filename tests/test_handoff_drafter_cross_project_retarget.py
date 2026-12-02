"""handoff_write(target_conversation_id=...) from a drafter must land on the
copy of the source the drafter was created for, not on whatever copy the
sending WINDOW's project holds.

A conversation can exist in more than one project directory with messages
in each: on the development machine, 63 chat ids were found in two or more
projects (2026-12-01; copies of hundreds of KB, not the ~500-byte empty
shadows resolve_chat_home anticipates).  A drafter is created in the
source's HOME (app/api/handoff.py create_drafter -> _resolve_source), but
its turn is sent by a window whose project may be another one, and
``_retarget`` (app/mcp/tools/handoff_tools.py) resolves the target from the
REQUEST's project.  resolve_chat_home rule 1 then uses the window project's
copy as soon as it has any messages, so the draft is written there while
the drawer reads the home copy (GET .../projects/<source.projectId>/...)
and shows nothing.

FAILS against _retarget anchored on ctx["project_id"]; passes once it is
anchored on the drafter record's own projectId.
"""
import asyncio
import json
import os
import time

import pytest

from app.utils.handoff_prelude import DRAFT_FOR_FIELD

NOW_MS = int(time.time() * 1000)


def run(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _record(cid, n_messages, **extra):
    return {"id": cid, "title": cid, "groupId": None, "contextIds": [], "skillIds": [],
            "additionalFiles": [], "additionalPrompt": None,
            "messages": [{"id": f"{cid}-m{i}", "role": "human" if i % 2 == 0 else "assistant",
                          "content": f"{cid} {i}", "timestamp": NOW_MS}
                         for i in range(n_messages)],
            "createdAt": NOW_MS, "lastActiveAt": NOW_MS, "_version": NOW_MS, **extra}


@pytest.fixture
def two_projects(tmp_path, monkeypatch):
    """Project A is the window's; project B is the source's (and drafter's) home."""
    from app.storage.chats import ChatStorage
    ziya_home = tmp_path / "ziya_home"
    roots, pids, storages = {}, {}, {}
    index = {}
    for name in ("A", "B"):
        root = tmp_path / f"root_{name}"
        root.mkdir()
        pid = f"p_{name}_" + os.urandom(3).hex()
        pdir = ziya_home / "projects" / pid
        (pdir / "chats").mkdir(parents=True)
        (pdir / "project.json").write_text(json.dumps({
            "id": pid, "name": name, "path": str(root.resolve()),
            "createdAt": NOW_MS, "lastAccessedAt": NOW_MS,
            "settings": {"defaultContextIds": [], "defaultSkillIds": []}}))
        index[str(root.resolve())] = pid
        roots[name], pids[name], storages[name] = root, pid, ChatStorage(pdir)
    (ziya_home / "projects" / "_path_index.json").write_text(json.dumps(index))
    monkeypatch.setattr("app.utils.paths.get_ziya_home", lambda: ziya_home)
    from app.storage import chat_index
    chat_index.invalidate()

    from app import context as _ctx
    tokens = []

    def as_request(cid, project_name):
        tokens.append(_ctx._request_conversation_id.set(cid))
        tokens.append(_ctx._request_project_root.set(str(roots[project_name].resolve())))

    def write(project_name, rec):
        s = storages[project_name]
        s._write_json(s._chat_file(rec["id"]), rec)

    def read(project_name, cid):
        s = storages[project_name]
        return s._read_json(s._chat_file(cid))

    yield {"pids": pids, "write": write, "read": read, "as": as_request}
    for t in reversed(tokens):
        t.var.reset(t)


def test_drafter_write_lands_on_the_home_copy_not_the_windows_copy(two_projects):
    from app.mcp.tools.handoff_tools import HandoffWriteTool
    from app.utils.handoff_drafter import new_drafter_record
    env = two_projects
    home = env["read"]
    # The real source (60-message home copy in B) and a stale copy with
    # messages in A, the project the window has open.
    env["write"]("B", _record("src", 6, projectId=env["pids"]["B"], isGlobal=True))
    env["write"]("A", _record("src", 2, projectId=env["pids"]["B"], isGlobal=True))
    # The drafter, created in the source's home as create_drafter does.
    drafter = new_drafter_record(home("B", "src"), "src", env["pids"]["B"], NOW_MS, drafter_id="drf")
    env["write"]("B", drafter)

    # The drafter's turn is sent from the window on A.
    env["as"]("drf", "A")
    r = run(HandoffWriteTool().execute(
        target_conversation_id="src", mode="merge", sections={"objective": "find the flap"}))
    assert r.get("ok"), r

    # The copy the drawer reads (GET .../projects/<source.projectId>/...).
    assert "find the flap" in (home("B", "src").get("handoffDraft") or {}).get("document", ""), \
        "draft did not land on the source's home copy"
    # Control: nothing was written onto the window project's stale copy.
    assert "handoffDraft" not in home("A", "src")
    # The drafter itself still carries no draft.
    assert "handoffDraft" not in home("B", "drf")


def test_same_project_path_is_unchanged(two_projects):
    """Positive control: window and home the same project -- the ordinary case."""
    from app.mcp.tools.handoff_tools import HandoffWriteTool
    from app.utils.handoff_drafter import new_drafter_record
    env = two_projects
    env["write"]("B", _record("src", 4, projectId=env["pids"]["B"]))
    env["write"]("B", new_drafter_record(env["read"]("B", "src"), "src", env["pids"]["B"], NOW_MS, drafter_id="drf"))
    env["as"]("drf", "B")
    r = run(HandoffWriteTool().execute(target_conversation_id="src", sections={"state": "read 0-40"}))
    assert r.get("ok"), r
    assert "read 0-40" in env["read"]("B", "src")["handoffDraft"]["document"]
