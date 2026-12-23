"""Context budget and spawn inheritance (app/utils/context_budget.py,
design/context-scopes.md steps 1 and 2).

The reported failure: multi-level spawned children ran out of context
window on files, most often on a second submission.  The pure plan is
tested directly; ``apply_for_turn`` runs against a real chat record.
"""
import inspect
import json

import pytest

from app.utils import chat_spawn
from app.utils import context_budget as cb
from app.utils.chat_context_files import (
    EXCLUDED_FIELD, describe_context_files, remove_from_context,
)

from tests.test_context_selection_tools import env, _record  # noqa: F401 -- env is a fixture


def _plan(system, tokens, touches=None, rank=None, *, turn=10, limit=1000, ratio=0.5,
          other=0, user=()):
    return cb.plan(list(system), tokens, touches or {}, rank or {}, turn=turn, limit=limit,
                   ratio=ratio, other_tokens=other, user_files=list(user))


# ── the plan ──────────────────────────────────────────────────────────────

def test_under_the_ratio_nothing_is_demoted():
    out = _plan(["a", "b"], {"a": 200, "b": 300})
    assert out.demote == [] and not out.everything and out.estimated == 500


def test_over_the_ratio_the_stalest_go_first_until_under_it_with_margin():
    tokens = {"old": 200, "mid": 200, "new": 200, "never": 200}
    out = _plan(tokens, tokens, touches={"old": 2, "mid": 5, "new": 8})
    # 800 held, budget 500, target 425: never-touched first, then oldest touch.
    assert out.demote == ["never", "old"]
    assert not out.everything


def test_untouched_files_follow_the_parents_order_then_size():
    tokens = {"p_recent": 100, "p_stale": 100, "no_rank_big": 300, "no_rank_small": 50}
    order = cb.demotion_order(list(tokens), {}, {"p_recent": 0, "p_stale": 4}, tokens)
    assert order == ["p_stale", "p_recent", "no_rank_big", "no_rank_small"]


def test_a_file_used_this_turn_or_the_last_is_skipped_by_the_ratio_pass():
    tokens = {"a": 300, "b": 300, "c": 300}
    out = _plan(tokens, tokens, touches={"a": 9, "b": 10, "c": 3}, turn=10)
    assert out.demote == ["c"]                       # a and b are over budget but in use
    # Control: the same files, not recently used, are demoted.
    assert _plan(tokens, tokens, touches={"a": 1, "b": 2, "c": 3}, turn=10).demote == ["a", "b"]


def test_never_used_is_not_recently_used_on_a_first_turn():
    """A handoff-style child's first turn is turn 1; 'no touch' must not
    read as 'touched at turn 0', which is within one turn of it."""
    tokens = {"a": 400, "b": 400}
    assert _plan(tokens, tokens, rank={"a": 1, "b": 0}, turn=1).demote == ["a"]
    assert _plan(tokens, tokens, touches={"a": 1}, rank={"b": 0}, turn=1).demote == ["b"]


def test_a_prompt_over_the_window_sets_every_system_file_aside_even_recent_ones():
    tokens = {"a": 100, "b": 100}
    out = _plan(tokens, tokens, touches={"a": 10, "b": 10}, other=900, user=[("u", 50)])
    assert out.everything and sorted(out.demote) == ["a", "b"]
    assert out.estimated == 950 and out.user_remainder == []


def test_when_user_files_alone_do_not_fit_they_are_named_and_kept():
    out = _plan(["a"], {"a": 100}, other=600, user=[("small", 100), ("big", 700)])
    assert out.demote == ["a"] and out.estimated == 1400
    assert out.user_remainder == [("big", 700), ("small", 100)]


def test_a_ratio_of_zero_or_an_unknown_limit_turns_it_off():
    tokens = {"a": 900}
    assert _plan(tokens, tokens, ratio=0).demote == []
    assert _plan(tokens, tokens, limit=0).demote == []
    assert _plan(tokens, tokens).demote == ["a"]     # control


# ── inheritance ───────────────────────────────────────────────────────────

PARENT = {
    "id": "par",
    "additionalFiles": ["u1.py", "m.py", "u2.py", "a.py", "i.py"],
    "_modelAddedFiles": ["m.py"], "_autoAddedFiles": ["a.py"], "_inheritedFiles": ["i.py"],
    "_fileTouches": {"u2.py": 7, "u1.py": 3, "sel.py": 5},
    "_contextHandles": {"h.py": {"reason": "budget", "tokens": 40}},
    "_autoTrackedFiles": {"big.md": {"tokens": 90000}},
    "_modelRemovedFiles": ["gone.py"],
}


def test_a_child_gets_user_files_as_content_and_system_files_as_handles():
    out = cb.inherit_for_child(PARENT, ["sel.py", "gone.py", "u1.py"], [], turn=4)
    assert out["additionalFiles"] == ["u1.py", "u2.py", "sel.py"] == out["_inheritedFiles"]
    # 0 = most recently used in the parent.
    assert out["_inheritedRank"] == {"u2.py": 0, "sel.py": 1, "u1.py": 2}
    assert set(out["_contextHandles"]) == {"m.py", "a.py", "i.py", "h.py", "big.md"}
    assert out["_contextHandles"]["big.md"]["tokens"] == 90000
    assert out["_fileTouches"] == {}                 # nothing used in the child yet


def test_apply_inheritance_drops_what_a_fork_copy_carried():
    child = json.loads(json.dumps(PARENT))
    cb.apply_inheritance(child, cb.inherit_for_child(PARENT, [], ["b.py"], turn=4))
    assert child["additionalFiles"] == ["b.py", "u1.py", "u2.py"]
    for stale in ("_modelAddedFiles", "_autoAddedFiles", "_autoTrackedFiles"):
        assert stale not in child
    assert child["_fileTouches"] == {"b.py": 4}


def test_the_set_does_not_grow_down_the_tree():
    """A grandchild holds as content what the parent's user chose, no more."""
    child = {"id": "c"}
    cb.apply_inheritance(child, cb.inherit_for_child(PARENT, [], [], turn=1))
    child["additionalFiles"] += ["w1.py", "w2.py"]              # the child wrote two files
    child["_autoAddedFiles"] = ["w1.py", "w2.py"]
    grand = cb.inherit_for_child(child, [], [], turn=1)
    assert grand["additionalFiles"] == []                       # nothing here is the user's
    assert {"u1.py", "u2.py", "w1.py", "w2.py", "m.py"} <= set(grand["_contextHandles"])


# ── apply_for_turn against a real record ──────────────────────────────────

def _set(env, **fields):
    rec = _record(env)
    rec.update(fields)
    env["chat_file"].write_text(json.dumps(rec))


SIZES = {"notes.txt": 100, "src/main.py": 400, "README.md": 300}
HISTORY = [{"type": "human", "content": "q"}] * 5         # the turn being answered is 6


def _apply(env, files, question="", **kw):
    kw.setdefault("limit", 1000)
    kw.setdefault("ratio", 0.5)
    kw.setdefault("other_tokens", 0)
    return cb.apply_for_turn(env["cid"], files, question, HISTORY,
                             token_of=lambda p: SIZES.get(p, 0), **kw)


def test_a_turn_over_the_ratio_moves_stale_files_to_handles_on_the_record(env):
    _set(env, additionalFiles=["notes.txt", "src/main.py", "README.md"],
         _inheritedFiles=["src/main.py", "README.md"],
         _inheritedRank={"src/main.py": 1, "README.md": 0})
    files, notice = _apply(env, ["notes.txt", "src/main.py", "README.md"])
    # 700 system tokens over a 500 budget: the stalest in the parent goes.
    assert files == ["notes.txt", "README.md"]
    rec = _record(env)
    assert rec["additionalFiles"] == ["notes.txt", "README.md"]
    assert rec["_inheritedFiles"] == ["README.md"]
    assert rec["_contextHandles"]["src/main.py"]["reason"] == "budget"
    assert rec["_contextHandles"]["src/main.py"]["turn"] == 6
    assert "Set aside this turn" in notice and "- src/main.py (~400 tokens" in notice
    # The next turn does not send it and says so again.
    files2, notice2 = _apply(env, cb._strs(_record(env)["additionalFiles"]))
    assert files2 == ["notes.txt", "README.md"]
    assert "src/main.py" in notice2 and "Set aside this turn" not in notice2


def test_a_user_file_is_never_set_aside(env):
    _set(env, additionalFiles=["notes.txt", "src/main.py", "README.md"],
         _inheritedFiles=["README.md"])
    files, notice = _apply(env, ["notes.txt", "src/main.py", "README.md"],
                           limit=350, other_tokens=0)
    assert files == ["notes.txt", "src/main.py"]            # README.md was the only system file
    assert "after every system-added file was set aside" in notice
    assert "src/main.py (~400)" in notice
    assert _record(env)["additionalFiles"] == ["notes.txt", "src/main.py"]


def test_within_budget_the_record_is_not_written(env):
    _set(env, additionalFiles=["notes.txt", "README.md"], _inheritedFiles=["README.md"],
         _fileTouches={"README.md": 1})
    before = env["chat_file"].read_text()
    files, notice = _apply(env, ["notes.txt", "README.md"])
    assert files == ["notes.txt", "README.md"] and notice == ""
    assert env["chat_file"].read_text() == before


def test_a_file_named_in_the_question_is_in_use(env):
    _set(env, additionalFiles=["src/main.py", "README.md"],
         _inheritedFiles=["src/main.py", "README.md"],
         _inheritedRank={"src/main.py": 1, "README.md": 0})
    files, _ = _apply(env, ["src/main.py", "README.md"], question="look at main.py again")
    assert files == ["src/main.py"]                         # README.md went instead
    assert _record(env)["_fileTouches"] == {"src/main.py": 6}


def test_a_file_the_model_added_counts_as_used_when_first_seen(env):
    _set(env, additionalFiles=["src/main.py", "README.md"],
         _modelAddedFiles=["src/main.py"], _inheritedFiles=["README.md"])
    files, _ = _apply(env, ["src/main.py", "README.md"])
    assert files == ["src/main.py"]
    assert _record(env)["_fileTouches"]["src/main.py"] == 6


def test_a_set_aside_file_the_window_has_checked_stays_out_next_turn(env):
    """The second submission: the window sends the files the child inherited."""
    _set(env, additionalFiles=["src/main.py", "README.md"],
         _inheritedFiles=["src/main.py", "README.md"],
         _inheritedRank={"src/main.py": 1, "README.md": 0})
    chat_spawn.note_turn_files(env["cid"], ["src/main.py", "README.md"])
    files, _ = _apply(env, ["src/main.py", "README.md"])
    assert files == ["README.md"]
    assert _record(env)[EXCLUDED_FIELD] == ["src/main.py"]
    # What the prompt builder merges for the same window next turn.
    from app.utils.chat_context_files import files_for_turn
    merged, _from_record, dropped = files_for_turn(env["cid"], ["src/main.py", "README.md"])
    assert merged == ["README.md"] and dropped == ["src/main.py"]


def test_adding_a_handle_back_makes_it_a_file_again(env):
    _set(env, additionalFiles=["README.md"], _modelAddedFiles=["README.md"],
         _contextHandles={"README.md": {"reason": "budget", "turn": 2}})
    files, notice = _apply(env, ["README.md"])
    assert files == ["README.md"] and notice == ""
    assert _record(env)["_contextHandles"] == {}


def test_a_stale_push_cannot_turn_a_set_aside_file_into_a_user_file(env):
    """Bulk-sync can restore an older additionalFiles; the owner tag is gone."""
    _set(env, additionalFiles=["notes.txt", "README.md"],
         _contextHandles={"README.md": {"reason": "budget", "turn": 2, "tokens": 300}})
    files, notice = _apply(env, ["notes.txt", "README.md"])
    assert files == ["notes.txt"] and "README.md" in notice
    rec = _record(env)
    assert rec["additionalFiles"] == ["notes.txt"] and "README.md" in rec["_contextHandles"]


def test_no_record_or_a_failure_leaves_the_files_alone(env, monkeypatch):
    assert cb.apply_for_turn("no-such-chat", ["a.py"]) == (["a.py"], "")
    assert cb.apply_for_turn(None, ["a.py"]) == (["a.py"], "")
    _set(env, additionalFiles=["README.md"], _inheritedFiles=["README.md"])

    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(cb, "plan", boom)
    assert _apply(env, ["README.md"], limit=10) == (["README.md"], "")


def test_the_handle_list_is_capped(env):
    handles = {f"f{n}.py": {"reason": "inherited"} for n in range(cb.MAX_HANDLE_LINES + 7)}
    notice = cb.format_notice(handles, [], None, 0.5)
    assert notice.count("\n- ") == cb.MAX_HANDLE_LINES == 50
    assert "... and 7 more (context_list_files lists all)" in notice


# ── the other writers of staleness ────────────────────────────────────────

def test_a_finished_turn_touches_files_a_tool_read_or_the_reply_names(env):
    from app.utils import conversation_references as cr
    _set(env, additionalFiles=["notes.txt", "src/main.py", "README.md"])
    out = cr.record_turn(env["cid"], env["root"], [], "The fix is in src/main.py.", 4)
    assert out is not None
    assert _record(env)["_fileTouches"] == {"src/main.py": 4}
    cr.record_turn(env["cid"], env["root"],
                   [{"kind": "file", "locator": "README.md", "tool": "file_read"}], "", 5)
    assert _record(env)["_fileTouches"] == {"src/main.py": 4, "README.md": 5}


def test_a_finished_turn_touches_the_files_the_user_selected(env):
    # The selection (_selectedFiles) is kept apart from additionalFiles, so a
    # file the user checked was never touched and the overflow card offered
    # it as "never referenced" however often it was read.
    from app.utils import conversation_references as cr
    _set(env, additionalFiles=["notes.txt"], _selectedFiles=["src/main.py", "README.md"])
    cr.record_turn(env["cid"], env["root"],
                   [{"kind": "file", "locator": "README.md", "tool": "file_read"}],
                   "The fix is in src/main.py and notes.txt.", 3)
    assert _record(env)["_fileTouches"] == {"notes.txt": 3, "src/main.py": 3, "README.md": 3}


def test_a_write_touches_the_file(env):
    from app.utils.auto_context import record_conversation_write
    path = f"{env['root']}/notes.txt"
    out = record_conversation_write(env["cid"], env["root"], path, "old", "file_write")
    assert out["tier"] == "already_in_context"
    _set(env, additionalFiles=[])
    out = record_conversation_write(env["cid"], env["root"], path, "old", "file_write")
    assert out["tier"] == "included"
    assert _record(env)["_fileTouches"] == {"notes.txt": 1}


# ── the context tools see handles ─────────────────────────────────────────

def test_handles_are_listed_and_removable():
    chat = {"additionalFiles": ["u.py"],
            "_contextHandles": {"h.py": {"reason": "inherited", "tokens": 12}},
            "_inheritedRank": {"h.py": 0}}
    view = describe_context_files(chat, [], None)
    assert view["handles"] == [{"path": "h.py", "tokens": 12, "reason": "inherited"}]
    assert [f["path"] for f in view["files"]] == ["u.py"]
    out = remove_from_context(chat, [], ["h.py"])
    assert out["handle"] is True and out["on_record"] is False
    assert chat["_contextHandles"] == {} and chat["_inheritedRank"] == {}
    assert remove_from_context(chat, [], ["h.py"]) is None


# ── a server-started turn keeps the window's selection ────────────────────

def test_a_server_started_turn_does_not_replace_the_noted_selection():
    chat_spawn._reset_for_tests()
    chat_spawn.note_turn_files("c1", ["a.py"], server_started=False)     # a window's turn
    chat_spawn.note_turn_files("c1", [], server_started=True)            # the join resumes it
    chat_spawn.note_turn_files("c1", [])                                 # the prompt builder
    assert chat_spawn.turn_files("c1") == ["a.py"]
    # A window turn with nothing checked does replace it.
    chat_spawn.note_turn_files("c1", [], server_started=False)
    chat_spawn.note_turn_files("c1", [])
    assert chat_spawn.turn_files("c1") == []
    # A caller with no flag and no server turn (the CLI) records as before.
    chat_spawn.note_turn_files("c2", ["b.py"])
    assert chat_spawn.turn_files("c2") == ["b.py"]
    chat_spawn._reset_for_tests()


# ── seams in files changed by diff ────────────────────────────────────────

def test_the_prompt_builder_applies_the_budget_after_the_merge():
    import app.server as server
    src = inspect.getsource(server.build_messages_for_streaming)
    call = src.index("apply_for_turn(")
    assert src.index("merge_context_files(files") < call < src.index("precision_system.build_messages(")
    assert "files, _budget_notice = apply_for_turn(" in src


def test_stream_chunks_says_whether_the_turn_is_server_started():
    import app.server as server
    src = inspect.getsource(server.stream_chunks)
    assert "note_turn_files(conversation_id, files, server_started=" in src


def test_the_ratio_is_a_project_setting_defaulting_to_half():
    from app.models.project import ContextManagementSettings
    assert ContextManagementSettings().system_context_ratio == 0.5 == cb.DEFAULT_RATIO


def test_the_spawn_tool_accepts_files_and_bulk_sync_keeps_the_fields():
    from pathlib import Path
    from app.mcp.tools.chat_spawn_tool import ChatSpawnItem
    assert "files" in ChatSpawnItem.model_fields
    chats = (Path(__file__).resolve().parents[1] / "app" / "api" / "chats.py").read_text()
    for name in cb.SERVER_OWNED_FIELDS:
        assert f"'{name}'" in chats, name


# ── end to end: the assembled prompt ──────────────────────────────────────

def _prompt_text(messages):
    out = []
    for m in messages:
        content = m["content"] if isinstance(m, dict) else getattr(m, "content", "")
        if isinstance(content, list):
            content = "\n".join(b.get("text", "") for b in content if isinstance(b, dict))
        out.append(content or "")
    return out


def test_a_set_aside_file_is_absent_from_the_assembled_prompt(env, monkeypatch):
    import app.server as server
    from pathlib import Path
    root = Path(env["root"])
    (root / "stale.py").write_text("STALE_MARKER = 1\n" * 400)
    (root / "fresh.py").write_text("FRESH_MARKER = 1\n" * 400)
    _set(env, additionalFiles=["stale.py", "fresh.py"],
         _inheritedFiles=["stale.py", "fresh.py"],
         _inheritedRank={"stale.py": 1, "fresh.py": 0})
    sizes = {"stale.py": 400, "fresh.py": 400}
    monkeypatch.setattr(cb, "_file_tokens", lambda p, r: sizes.get(p, 10))
    monkeypatch.setattr(cb, "_other_tokens", lambda q, h: 0)

    # Control: with room for both, both are in the prompt.
    monkeypatch.setattr(cb, "resolve_limit", lambda override=None: 100_000)
    texts = _prompt_text(server.build_messages_for_streaming("why", [], [], env["cid"]))
    assert "STALE_MARKER" in texts[0] and "FRESH_MARKER" in texts[0]

    monkeypatch.setattr(cb, "resolve_limit", lambda override=None: 1000)
    texts = _prompt_text(server.build_messages_for_streaming("why", [], [], env["cid"]))
    assert "FRESH_MARKER" in texts[0] and "STALE_MARKER" not in texts[0]
    assert "- stale.py (~400 tokens" in texts[-1]
    assert "stale.py" in _record(env)["_contextHandles"]


# ── the over-limit notice names the real spender ──────────────────────────

def _over(other, files):
    return cb.plan([], {}, {}, {}, turn=5, limit=1000, ratio=0.5, other_tokens=other,
                   user_files=files)


def test_notice_blames_history_when_removing_every_file_would_still_be_over():
    """Reported 2026-11-30: a conversation 85% history / 5% files had its
    model telling the user to unselect eleven scripts."""
    out = _over(1700, [("a.py", 60), ("b.py", 40)])
    assert out.user_remainder and out.other_tokens == 1700 and out.user_total == 100
    text = cb.over_limit_notice(out)
    assert "history and prompt 94%" in text and "files the user selected 6%" in text
    assert "cannot make it fit" in text and "do not remove" in text
    assert "muting earlier turns" in text and "Hand off" in text
    assert "a.py" not in text and "context_remove_file" not in text


def test_notice_names_files_when_removing_them_would_fit():
    out = _over(300, [("big.py", 900), ("small.py", 100)])
    text = cb.over_limit_notice(out)
    assert "files the user selected 77%" in text
    assert "big.py (~900), small.py (~100)" in text and "context_remove_file" in text
    assert "cannot make it fit" not in text
    # The same text reaches the per-turn notice.
    assert cb.over_limit_notice(out) in cb.format_notice({}, [], out, 0.5)
