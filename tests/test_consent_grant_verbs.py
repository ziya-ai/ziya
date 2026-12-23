"""
A standing path grant can be kept for creating new files only
(design/scope-consent.md D5).

The defect: the approval panel for a ``file_write`` that CREATES a file
could only store "``file_write`` may write <rung>".  There was no way to say
"may create new files anywhere in this project" without also letting the
tool rewrite every existing file.  These tests pin the verb: offered only
when every path in the call is a create, defaulting to the narrow one, stored
on the grant, and enforced when a later call is matched against it.
"""

import json

import pytest

from app.utils import consent_gate as cg
from app.utils import consent_grants as gr
from app.utils import write_grants as wg


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "proj"
    (r / "src/pkg").mkdir(parents=True)
    (r / "src/pkg/old.py").write_text("x")
    return str(r)


OLD = "src/pkg/old.py"
NEW = "src/pkg/new.py"
NEW2 = "src/other/new2.py"


# ── ladder and sentences ──────────────────────────────────────────────────

def test_wide_rungs_offer_create_first_then_write_when_every_path_is_a_create(root):
    ladder = gr.ladder_with_rules(gr.scope_ladder(root, [NEW]), "file_write", ["create"])
    f, d, _, p = ladder
    assert "verbs" not in f, "an exact-file rule is always a plain write"
    for rung in (d, p):
        assert [v["id"] for v in rung["verbs"]] == ["create", "write"]
        assert rung["rules"] == rung["verbs"][0]["rules"], \
            "a client that knows nothing of verbs shows the rule that is stored for it"
    assert d["verbs"][0]["rules"]["conversation"] == (
        "`file_write` may create new files under `src/pkg/` for the rest of this "
        "conversation without asking; changing an existing file still asks.")
    assert p["verbs"][0]["rules"]["project"] == (
        "`file_write` may create new files anywhere in this project (never `.git` or the "
        "install directory) in every conversation of this project, until revoked without "
        "asking; changing an existing file still asks.")
    # The general verb is the sentence the rung stored before verbs existed.
    plain = gr.ladder_with_rules(gr.scope_ladder(root, [NEW]), "file_write")
    assert p["verbs"][1]["rules"] == plain[-1]["rules"]


@pytest.mark.parametrize("actions", [None, [], ["modify"], [None], ["create", "modify"]])
def test_no_verbs_unless_every_path_is_a_create(root, actions):
    paths = [NEW, OLD] if actions and len(actions) == 2 else [OLD]
    ladder = gr.ladder_with_rules(gr.scope_ladder(root, paths), "file_write", actions)
    assert all("verbs" not in r for r in ladder)
    assert ladder == gr.ladder_with_rules(gr.scope_ladder(root, paths), "file_write"), \
        "without a create the payload is what it was"


def test_verb_for_only_accepts_what_the_rung_offered(root):
    ladder = gr.ladder_with_rules(gr.scope_ladder(root, [NEW]), "file_write", ["create"])
    d = ladder[1]
    assert gr.verb_for(d, "write") == "write"
    assert gr.verb_for(d, "create") == "create"
    assert gr.verb_for(d, None) == "create", "an answer that names no verb gets the narrow one"
    assert gr.verb_for(d, "delete") == "create"
    assert gr.verb_for(ladder[0], "create") is None, "the file rung offers none"
    assert gr.verb_for(None, "create") is None
    assert gr.action_of("create") == gr.ACTION_CREATE
    assert gr.action_of("write") is None and gr.action_of(None) is None


# ── the store ─────────────────────────────────────────────────────────────

def test_a_create_grant_covers_creates_only(root):
    g = gr.GrantStore()
    (made,) = g.remember_paths("project", "w", "c", root, [NEW], rung="", action="create")
    assert made.action == "create"
    assert g.covers_paths("w", "c2", root, [NEW2], actions={NEW2: "create"})
    assert not g.covers_paths("w", "c2", root, [OLD], actions={OLD: "modify"})
    assert not g.covers_paths("w", "c2", root, [NEW2]), \
        "a call that does not say what it does is not a known create"
    assert not g.covers_paths("w", "c2", root, [NEW2, OLD], actions={NEW2: "create", OLD: "modify"})


def test_a_write_grant_covers_any_action(root):
    g = gr.GrantStore()
    (made,) = g.remember_paths("project", "w", "c", root, [NEW], rung="src")
    assert made.action is None
    assert g.covers_paths("w", "c", root, [NEW], actions={NEW: "create"})
    assert g.covers_paths("w", "c", root, [OLD], actions={OLD: "modify"})
    assert g.covers_paths("w", "c", root, [OLD])


def test_an_exact_file_grant_is_never_create_only(root):
    g = gr.GrantStore()
    (made,) = g.remember_paths("conversation", "w", "c", root, [NEW], rung=None, action="create")
    assert made.action is None
    assert g.covers_paths("w", "c", root, [NEW], actions={NEW: "modify"}), \
        "the file just created can be edited again in this conversation"


def test_an_unknown_action_is_stored_as_any_write(root):
    g = gr.GrantStore()
    (made,) = g.remember_paths("project", "w", "c", root, [NEW], rung="src", action="delete")
    assert made.action is None


def test_the_action_persists_and_an_older_row_reads_as_any_write(root):
    g = gr.GrantStore()
    g.remember_paths("project", "w", "c", root, [NEW], rung="src", action="create")
    fresh = gr.GrantStore()
    assert fresh.covers_paths("w", "x", root, [NEW], actions={NEW: "create"})
    assert not fresh.covers_paths("w", "x", root, [OLD], actions={OLD: "modify"})
    assert fresh.list("x", root)[0]["action"] == "create"

    # A grants file written before the field existed.
    f = gr.GrantStore._file(wg._real_root(root))
    data = json.loads(f.read_text())
    for row in data["grants"]:
        row.pop("action")
    f.write_text(json.dumps(data))
    older = gr.GrantStore()
    assert older.covers_paths("w", "x", root, [OLD], actions={OLD: "modify"})


def test_outside_entries_keep_the_action():
    rows = wg.outside_entries([
        {"path": "a", "reason": "r", "action": "Create"},
        {"path": "b", "reason": "r"},
        {"path": "c", "action": 3},
    ])
    assert rows == [{"path": "a", "reason": "r", "action": "create"},
                    {"path": "b", "reason": "r"},
                    {"path": "c", "reason": ""}]


# ── the gate seam ─────────────────────────────────────────────────────────

class _Writer:
    name = "writer"
    scope_preflight = True

    def __init__(self, entries):
        self._entries = entries

    def preflight(self, **args):
        return {"op": "write", "outside_policy": [
            {"path": p, "reason": "x", **({"action": a} if a else {})} for p, a in self._entries]}


@pytest.fixture
def gate(tmp_path):
    cg.reset_for_tests(tmp_path / "consents")
    yield
    cg.reset_for_tests()


async def _run(entries, tid, root, conv="c", answer=None):
    gen = cg.consent_gate(tool_name="writer", tool_id=tid, args={}, conversation_id=conv,
                          tool=_Writer(entries), project_root=root)
    first = await gen.__anext__()
    if first["type"] != "consent_opened" or not answer:
        await gen.aclose()
        return first, None
    cg.ledger().record_answer(first["request_id"], "approve", **answer)
    rest = [e async for e in gen]
    return first, next(e for e in rest if e["type"] == "consent_answered")


def _silent(first):
    return first["type"] == cg.DECISION_EVENT and first["approved"] and not first["asked"]


@pytest.mark.asyncio
async def test_a_create_approval_for_the_project_lets_new_files_through_and_still_asks_for_edits(
        gate, root):
    opened, answered = await _run([(NEW, "create")], "t1", root,
                                  answer={"scope": "project", "path_scope": ""})
    project = opened["payload"]["scope_ladder"][-1]
    assert [v["id"] for v in project["verbs"]] == ["create", "write"]
    assert opened["payload"]["outside_policy"][0]["action"] == "create"
    # No verb in the answer: the narrow one is what is stored and echoed.
    assert answered["verb"] == "create"
    assert answered["rule"] == project["verbs"][0]["rules"]["project"]
    assert "create new files" in answered["rule"]

    first, _ = await _run([(NEW2, "create")], "t2", root, conv="another")
    assert _silent(first), "a new file anywhere in the project, in any conversation"
    assert first["write_grant"]["paths"] == [NEW2]

    first, _ = await _run([(OLD, "modify")], "t3", root)
    assert first["type"] == "consent_opened", "changing an existing file was never approved"
    assert all("verbs" not in r for r in first["payload"]["scope_ladder"])


@pytest.mark.asyncio
async def test_choosing_the_general_verb_stores_the_plain_write_rule(gate, root):
    opened, answered = await _run([(NEW, "create")], "t1", root,
                                  answer={"scope": "conversation", "path_scope": "src", "verb": "write"})
    src = next(r for r in opened["payload"]["scope_ladder"] if r.get("path") == "src")
    assert answered["verb"] == "write"
    assert answered["rule"] == src["verbs"][1]["rules"]["conversation"]
    assert "may write anything under `src/`" in answered["rule"]
    first, _ = await _run([(OLD, "modify")], "t2", root)
    assert _silent(first)


@pytest.mark.asyncio
async def test_a_verb_the_rung_did_not_offer_falls_back_to_the_narrow_one(gate, root):
    _, answered = await _run([(NEW, "create")], "t1", root,
                             answer={"scope": "conversation", "path_scope": "src", "verb": "everything"})
    assert answered["verb"] == "create"
    first, _ = await _run([(OLD, "modify")], "t2", root)
    assert first["type"] == "consent_opened"


@pytest.mark.asyncio
async def test_a_call_that_is_not_a_create_cannot_store_a_create_rule(gate, root):
    _, answered = await _run([(OLD, "modify")], "t1", root,
                             answer={"scope": "conversation", "path_scope": "src", "verb": "create"})
    assert answered["verb"] is None
    assert "may write anything under `src/`" in answered["rule"]
    first, _ = await _run([(NEW, "create")], "t2", root)
    assert _silent(first), "the plain write rule covers creates as well"


@pytest.mark.asyncio
async def test_a_once_approval_stores_nothing_whatever_the_verb(gate, root):
    _, answered = await _run([(NEW, "create")], "t1", root,
                             answer={"scope": "once", "path_scope": "", "verb": "write"})
    assert answered["rule"] == ""
    first, _ = await _run([(NEW2, "create")], "t2", root)
    assert first["type"] == "consent_opened"


# ── seams in files outside app/utils (the API and the file_write tool) ────

def test_the_verb_rides_the_approval_into_the_ledger_and_not_a_reject(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api import consent as api
    cg.reset_for_tests(tmp_path / "consents")
    try:
        app = FastAPI()
        app.include_router(api.router)
        c = TestClient(app)
        payload = {"kind": "tool_call", "tool": "file_write", "op": "*"}
        cg.ledger().open("conv:c1:t1", payload, owner_id="c1")
        r = c.post("/api/consent/conv:c1:t1", json={
            "decision": "approve", "scope": "project", "path_scope": "", "verb": "create"})
        assert r.status_code == 200
        assert r.json()["answer"]["verb"] == "create"
        cg.ledger().open("conv:c1:t2", payload, owner_id="c1")
        r = c.post("/api/consent/conv:c1:t2", json={"decision": "reject", "verb": "create"})
        assert "verb" not in r.json()["answer"]
    finally:
        cg.reset_for_tests()


@pytest.mark.asyncio
async def test_file_write_preflight_says_whether_it_creates(root, monkeypatch):
    from app.mcp.tools.fileio import FileWriteTool
    monkeypatch.setattr(wg, "classify", lambda *a, **k: ("blocked by policy", True))
    tool = FileWriteTool()
    new = await tool.preflight(path=NEW, content="y\n", _workspace_path=root)
    assert new["mode"] == "create"
    assert new["outside_policy"][0]["action"] == "create"
    old = await tool.preflight(path=OLD, content="y\n", _workspace_path=root)
    assert old["outside_policy"][0]["action"] == "modify"
    patched = await tool.preflight(path=OLD, patch="x", content="y", _workspace_path=root)
    assert patched["outside_policy"][0]["action"] == "modify"
