"""Research-mode selectors (design/research-modes.md): resolution and the
text each value puts in the assembled prompt.

The requirement that matters most: at the default selectors the prompt is
the prompt that existed before the selectors.  That is asserted on the
assembled messages, not on the helper functions.
"""
import copy
import re
from types import SimpleNamespace

import pytest

from app.utils import research_mode as rm

_MIN_REAL_SYSTEM_PROMPT = 2000   # the silent-fallback stub is far shorter


def _build(mode=None, **kw):
    from app.utils.precision_prompt_system import precision_system
    extra = {} if mode == "omit" else {"research_mode": mode}
    return precision_system.build_messages(
        request_path="/streaming_tools",
        model_info={"endpoint": "bedrock", "model_id": "x", "model_name": "sonnet5.5",
                    "model_family": "claude"},
        files=[], question="why did the deploy fail", chat_history=[],
        system_prompt_addition="", conv_start_ts=None,
        conversation_id="test-research-mode", **extra, **kw)


_CLOCK = re.compile(r'<CurrentDateTime value="[^"]*" />')


def _content(msg):
    """Message text with the wall-clock tag fixed: two builds a second apart
    are otherwise different prompts."""
    text = msg["content"] if isinstance(msg, dict) else getattr(msg, "content", "")
    return _CLOCK.sub('<CurrentDateTime value="T" />', text) if isinstance(text, str) else text


def _system(mode=None):
    return _content(_build(mode)[0])


def _last_user(mode=None):
    msgs = _build(mode)
    users = [m for m in msgs if (m.get("role") if isinstance(m, dict) else None) == "user"]
    return _content(users[-1])


# ── defaults change nothing ───────────────────────────────────────────────

def test_default_mode_assembles_the_same_prompt_as_no_mode():
    baseline = _build("omit")
    assert len(_content(baseline[0])) > _MIN_REAL_SYSTEM_PROMPT   # the real path ran
    for mode in (None, rm.DEFAULT_MODE, rm.resolve({"rigor": "standard"})):
        built = _build(mode)
        assert len(built) == len(baseline)
        assert [_content(m) for m in built] == [_content(m) for m in baseline]


def test_a_request_at_the_defaults_is_no_mode_at_all():
    assert rm.from_request(None) is None
    assert rm.from_request({}) is None
    assert rm.from_request(dict(rm.DEFAULTS)) is None
    assert rm.from_request({"rigor": "nonsense", "evidence": 3}) is None
    assert rm.from_request({"rigor": "deep"}) == rm.ResearchMode(rigor="deep")


# ── each value reaches the assembled prompt ───────────────────────────────

@pytest.mark.parametrize("selector,value,marker", [
    ("rigor", "quick", "RESEARCH RIGOR: QUICK."),
    ("rigor", "deep", "RESEARCH RIGOR: DEEP."),
    ("rigor", "exhaustive", "RIGOR FOR THIS QUESTION: EXHAUSTIVE."),
    ("evidence", "cited", "EVIDENCE: CITED."),
    ("evidence", "strict", "EVIDENCE: STRICT."),
    ("posture", "educational", "ACTION POSTURE: EDUCATIONAL."),
    ("posture", "investigate", "ACTION POSTURE: INVESTIGATE."),
    ("posture", "propose", "ACTION POSTURE: PROPOSE."),
    ("output", "brief", "OUTPUT FORM: BRIEF."),
    ("output", "report", "OUTPUT FORM: REPORT."),
])
def test_selector_value_is_in_the_assembled_system_prompt(selector, value, marker):
    baseline = _system(None)
    assert marker not in baseline
    system = _system(rm.resolve({selector: value}))
    assert marker in system
    # Only a prefix was added: everything that was there is still there, after it.
    assert system.endswith(baseline)


def test_every_non_default_value_has_text():
    for selector, values in rm.SELECTORS.items():
        for value in values:
            prefix = rm.system_prefix(rm.resolve({selector: value}))
            assert bool(prefix) == (value != rm.DEFAULTS[selector]), (selector, value)


def test_deep_constitution_is_the_first_text_of_the_system_prompt():
    assert _system(rm.resolve({"rigor": "deep"})).startswith("RESEARCH RIGOR: DEEP.")
    assert _system(rm.resolve({"rigor": "exhaustive"})).startswith("RESEARCH RIGOR: DEEP.")


def test_deep_and_exhaustive_add_a_per_turn_reminder_and_the_others_do_not():
    plain = _last_user(None)
    assert _last_user(rm.resolve({"rigor": "quick"})) == plain
    assert _last_user(rm.resolve({"evidence": "strict", "posture": "investigate"})) == plain
    deep = _last_user(rm.resolve({"rigor": "deep"}))
    assert deep.startswith(plain) and deep != plain
    assert "[Rigor: deep." in deep[len(plain):]
    assert "[Rigor: exhaustive" in _last_user(rm.resolve({"rigor": "exhaustive"}))


def test_deep_text_states_the_failure_and_the_only_exits():
    text = " ".join(rm.system_prefix(rm.resolve({"rigor": "deep"})).split())
    assert "names an avenue it did not pursue, is a FAILED answer" in text
    assert "Do not list avenues you did not pursue. Pursue them." in text
    assert "Only BLOCKED items may remain open" in text
    assert "It does not widen what you may change." in text


# ── resolution ────────────────────────────────────────────────────────────

def test_request_wins_then_most_specific_record_layer_per_selector():
    mode = rm.resolve({"evidence": "strict"},
                      {"rigor": "deep"},                         # conversation
                      {"rigor": "quick", "posture": "propose"},  # folder
                      {"output": "report", "posture": "act"})    # project
    assert mode == rm.ResearchMode(rigor="deep", evidence="strict",
                                   posture="propose", output="report")


def test_exhaustive_is_accepted_from_the_request_and_never_from_a_record():
    assert rm.resolve({"rigor": "exhaustive"}).rigor == "exhaustive"
    assert rm.resolve(None, {"rigor": "exhaustive"}).rigor == "standard"
    # The next layer decides when a record names it.
    assert rm.resolve(None, {"rigor": "exhaustive"}, {"rigor": "deep"}).rigor == "deep"
    assert rm.coerce({"rigor": "exhaustive", "evidence": "cited"}, saved=True) == {"evidence": "cited"}


def test_unknown_keys_and_values_are_dropped():
    assert rm.coerce({"rigor": "deeper", "tone": "stern", "output": "brief"}) == {"output": "brief"}
    assert rm.coerce("deep") == {} and rm.coerce(None) == {}


def test_presets_use_known_values_and_none_selects_exhaustive():
    assert rm.PRESETS["Default"] == rm.DEFAULTS
    for name, preset in rm.PRESETS.items():
        assert set(preset) == set(rm.SELECTORS), name
        assert rm.coerce(preset, saved=True) == preset, name


# ── server-started turns and spawned children read the records ────────────

def test_mode_for_record_layers_conversation_over_project():
    project = SimpleNamespace(settings=SimpleNamespace(
        researchPreference={"rigor": "deep", "evidence": "cited"}))
    assert rm.mode_for_record({"id": "c"}, project, "p") == rm.ResearchMode(
        rigor="deep", evidence="cited")
    raw = {"id": "c", "researchPreference": {"rigor": "quick"}}
    assert rm.mode_for_record(raw, project, "p") == rm.ResearchMode(rigor="quick", evidence="cited")
    assert rm.mode_for_record({"id": "c"}, SimpleNamespace(settings=None), "p") == rm.DEFAULT_MODE


def test_server_started_turn_body_carries_the_resolved_mode():
    from app.utils import server_turn as st
    raw = {"id": "c1", "messages": [{"role": "human", "content": "why", "timestamp": 1}]}
    assert st.body_from_record(raw, "/p")["config"]["researchMode"] == {}
    body = st.body_from_record(raw, "/p", None, {"rigor": "deep"})
    assert body["config"]["researchMode"] == {"rigor": "deep"}
    # ... and what stream_chunks makes of each:
    assert rm.from_request(st.body_from_record(raw, "/p")["config"]["researchMode"]) is None
    assert rm.from_request(body["config"]["researchMode"]).rigor == "deep"


def test_handoff_style_child_inherits_the_parents_saved_preference():
    from app.utils import chat_spawn
    parent = {"id": "par", "messages": [], "researchPreference": {"rigor": "deep"},
              "modelPreference": "opus5.5"}
    item = {"title": "t", "instruction": "look at X"}
    child = chat_spawn.build_handoff_child(copy.deepcopy(parent), "p", item, [], "doc", 1)
    assert child["researchPreference"] == {"rigor": "deep"}
    assert child["modelPreference"] == "opus5.5"          # control: the existing copy
    bare = chat_spawn.build_handoff_child({"id": "par", "messages": []}, "p", item, [], "doc", 1)
    assert "researchPreference" not in bare


def test_look_only_allows_working_material_but_not_changes_to_the_project():
    # 2026-12-04: "look only" may still make scratch files or load a DB for
    # analysis.  It is a request about the project, not a write lock.
    for posture in ("investigate", "educational"):
        text = " ".join(rm.system_prefix(rm.resolve({"posture": posture})).split())
        assert text.startswith(f"ACTION POSTURE: {posture.upper()}.")   # control: the block is there
        assert "no file writes" not in text
        assert ".ziya/" in text and "/tmp" in text
        assert "project file" in text and "commits" in text


def test_deep_and_exhaustive_say_ownership_does_not_limit_the_investigation():
    for rigor in ("deep", "exhaustive"):
        mode = rm.resolve({"rigor": rigor})
        text = " ".join(rm.system_prefix(mode).split())
        assert "Ownership is not a boundary on what you investigate." in text
        assert "someone else's responsibility" in text
        assert "say what you tried" in text
        assert "never limits what you look into" in rm.turn_reminder(mode)
        # ... and what may be CHANGED is not widened by it.
        assert "It does not widen what you may change." in text
    for other in ({"rigor": "quick"}, {"evidence": "strict"}, {}):
        assert "Ownership is not a boundary" not in rm.system_prefix(rm.resolve(other))


def test_deep_and_exhaustive_name_each_way_to_delegate_and_no_other_level_does():
    for rigor in ("deep", "exhaustive"):
        text = rm.system_prefix(rm.resolve({"rigor": rigor}))
        assert "HOW TO DO THE WORK." in text
        for tool in ("task_card_stage", "task_card_launch", "task_run_read",
                     "chat_spawn", "job_start", "job_wait"):
            assert tool in text, (rigor, tool)
        flat = " ".join(text.split())
        # Children report by posting into the parent; cards are for structure.
        assert "pass report=true" in flat
        assert "You are resumed here when all the children have finished" in flat
        assert "read any child that did not report (chat_read)" in flat
        assert 'mode "submit"' not in flat
        assert "is for work with a fixed structure" in flat
        assert "do not come back" not in flat
        assert flat.index("chat_spawn") < flat.index("task_card_stage")
    for other in ({"rigor": "quick"}, {"posture": "investigate"}, {}):
        assert "HOW TO DO THE WORK." not in rm.system_prefix(rm.resolve(other))


def test_the_delegation_tools_named_in_the_prompt_exist():
    from pathlib import Path
    tools = Path(__file__).resolve().parent.parent / "app" / "mcp" / "tools"
    src = "".join(p.read_text() for p in tools.glob("*.py"))
    for tool in ("task_card_stage", "task_card_launch", "task_run_read",
                 "chat_spawn", "chat_post", "chat_read", "job_start", "job_wait"):
        assert f'"{tool}"' in src, tool


def test_exhaustive_clauses_continue_the_deep_numbering():
    import re
    text = rm.system_prefix(rm.resolve({"rigor": "exhaustive"}))
    assert [int(n) for n in re.findall(r"^(\d+)\. ", text, flags=re.M)] == list(range(1, 14))


# ── children of a deep or exhaustive investigation ────────────────────────

def test_a_deep_parents_child_runs_standard_with_the_deep_context():
    raw = {"id": "c", rm.CHILD_FIELD: {"parentRigor": "deep"},
           "researchPreference": {"rigor": "deep", "evidence": "cited"}}   # as a fork copies it
    mode = rm.mode_for_record(raw, None, None)
    assert (mode.rigor, mode.child_of, mode.evidence) == ("standard", "deep", "cited")
    assert not mode.is_default and mode.to_dict()["childOf"] == "deep"
    text = rm.system_prefix(mode)
    assert text.startswith("YOU ARE ONE AVENUE OF A DEEP INVESTIGATION.")
    flat = " ".join(text.split())
    assert "RECOMMENDED FURTHER AVENUES" in flat and "You cannot start child conversations." in flat
    assert "EVIDENCE: CITED." in text
    # Not the parent's block: no invitation to spawn.
    assert "HOW TO DO THE WORK." not in text and "RESEARCH RIGOR: DEEP." not in text
    assert "one avenue of a deep investigation" in rm.turn_reminder(mode)
    # The dict survives the trip through the turn config.
    assert rm.from_request(mode.to_dict()) == mode


def test_an_exhaustive_parents_child_runs_exhaustive_though_no_record_saves_it():
    raw = {"id": "c", rm.CHILD_FIELD: {"parentRigor": "exhaustive"}}
    mode = rm.mode_for_record(raw, None, None)
    assert (mode.rigor, mode.child_of) == ("exhaustive", "exhaustive")
    text = rm.system_prefix(mode)
    assert "RIGOR FOR THIS QUESTION: EXHAUSTIVE." in text
    assert "YOU ARE ONE AVENUE OF AN EXHAUSTIVE INVESTIGATION." in text
    # Control: the saved preference still cannot say exhaustive.
    assert rm.mode_for_record({"researchPreference": {"rigor": "exhaustive"}}, None, None).rigor == "standard"


def test_child_context_exists_only_at_deep_and_exhaustive():
    assert rm.child_context({"rigor": "deep"}) == {"parentRigor": "deep"}
    assert rm.child_context({"rigor": "exhaustive"}) == {"parentRigor": "exhaustive"}
    for other in (None, {}, {"rigor": "standard"}, {"rigor": "quick"}):
        assert rm.child_context(other) is None


def test_deep_and_exhaustive_state_their_child_limits_and_no_placeholder_leaks():
    deep = " ".join(rm.system_prefix(rm.resolve({"rigor": "deep"})).split())
    exh = " ".join(rm.system_prefix(rm.resolve({"rigor": "exhaustive"})).split())
    assert "up to 6 reporting children per round and up to 2 rounds" in deep
    assert "Your children cannot start children of their own" in deep
    assert "no limit on reporting children per round and no limit on rounds" in exh
    assert "Your children may start children of their own: up to 5 levels" in exh
    assert "chat_spawn with report=true" in exh and "whether going a level deeper has real value" in exh
    for selector, values in rm.SELECTORS.items():
        for value in values:
            assert "{CHILD" not in rm.system_prefix(rm.resolve({selector: value}))


# ── limits on child conversations (2026-12-07) ────────────────────────────

def test_limits_travel_with_the_selectors_and_out_of_range_values_are_dropped():
    assert rm.coerce({"rigor": "deep", "levels": 2, "perRound": "4", "rounds": "0"}) == {
        "rigor": "deep", "levels": "2", "perRound": "4", "rounds": "0"}
    assert rm.coerce({"levels": 0, "perRound": 17, "rounds": True, "levels ": 2}) == {}
    mode = rm.resolve({"levels": "3"}, {"rigor": "deep", "levels": "2", "rounds": "1"})
    assert (mode.levels, mode.rounds, mode.per_round) == (3, 1, None)
    assert mode.limits() == {"levels": 3, "perRound": 6, "rounds": 1}
    assert rm.from_request(mode.to_dict()) == mode
    # Deep never goes past its own ceiling; exhaustive defaults to the cap.
    assert rm.resolve({"rigor": "deep", "levels": "5"}).limits()["levels"] == rm.DEEP_MAX_LEVELS
    assert rm.resolve({"rigor": "exhaustive"}).limits() == {"levels": 5, "perRound": 0, "rounds": 0}
    # Limits alone are not a mode: the turn is still "today".
    assert rm.from_request({"levels": "2"}) is None


def test_the_chosen_limits_are_in_the_prompt_as_up_to():
    plain = " ".join(rm.system_prefix(rm.resolve({"rigor": "deep"})).split())
    assert "Your children may start children of their own" not in plain      # control
    text = " ".join(rm.system_prefix(rm.resolve(
        {"rigor": "deep", "levels": "2", "perRound": "3", "rounds": "1"})).split())
    assert "up to 3 reporting children per round and up to 1 round," in text
    assert "Your children may start children of their own: up to 2 levels" in text
    exh = " ".join(rm.system_prefix(rm.resolve(
        {"rigor": "exhaustive", "levels": "1", "perRound": "8"})).split())
    assert "up to 8 reporting children per round and no limit on rounds" in exh
    assert "Your children cannot start children of their own" in exh


def test_a_child_with_levels_left_is_told_it_may_spawn_and_the_last_level_is_not():
    may = rm.mode_for_record({rm.CHILD_FIELD: {"parentRigor": "deep", "levelsLeft": 2, "perRound": "4"}},
                             None, None)
    assert (may.rigor, may.child_of, may.levels_left, may.per_round) == ("standard", "deep", 2, 4)
    text = " ".join(rm.system_prefix(may).split())
    assert "chat_spawn with report=true, up to 4 reporting children per round" in text
    assert "Up to 2 levels of children may run below you." in text
    assert "You cannot start child conversations." not in text and "{CHILD" not in text
    assert rm.from_request(may.to_dict()) == may
    last = rm.mode_for_record({rm.CHILD_FIELD: {"parentRigor": "deep", "levelsLeft": 0}}, None, None)
    assert "4. You cannot start child conversations." in rm.system_prefix(last)
    spent = rm.mode_for_record({rm.CHILD_FIELD: {"parentRigor": "exhaustive", "levelsLeft": 0}}, None, None)
    assert "You cannot start child conversations from here" in rm.system_prefix(spent)


def test_spawn_plan_counts_levels_down_and_keeps_the_guard():
    deep2 = {"rigor": "deep", "levels": "2"}
    assert rm.spawn_plan({}, deep2, True) == (2, {"parentRigor": "deep", "levelsLeft": 1})
    assert rm.spawn_plan({"parentRigor": "deep", "levelsLeft": 1}, None, True) == (
        1, {"parentRigor": "deep", "levelsLeft": 0})
    assert rm.spawn_plan({"parentRigor": "deep", "levelsLeft": 0}, deep2, True) == (0, None)
    # Inside an investigation a child started without report carries the count.
    assert rm.spawn_plan({"parentRigor": "deep", "levelsLeft": 1}, None, False) == (1, {"levelsLeft": 0})
    assert rm.spawn_plan({"levelsLeft": 0}, {"rigor": "exhaustive"}, True) == (0, None)
    # Records written before levels were a setting.
    assert rm.spawn_plan({"parentRigor": "deep"}, None, True) == (0, None)
    assert rm.spawn_plan({"parentRigor": "exhaustive"}, None, True) == (None, {"parentRigor": "exhaustive"})
    # Outside deep and exhaustive nothing is limited or written.
    assert rm.spawn_plan({}, {"rigor": "standard"}, True) == (None, None)
    assert rm.spawn_plan({}, None, False) == (None, None)
    assert rm.spawn_plan({}, {"rigor": "deep"}, False) == (1, None)


# ── the mode a turn ran at is saved on its answer (2026-12-07) ────────────
# Reported: after a one-question Exhaustive in a Quick conversation, nothing
# in the transcript said which answer ran at which depth.

def test_turn_stamp_is_the_selectors_defaults_included():
    assert rm.turn_stamp(None) == rm.DEFAULTS                 # written even at the defaults
    assert rm.turn_stamp(rm.resolve({"rigor": "exhaustive", "levels": "2"})) == {
        **rm.DEFAULTS, "rigor": "exhaustive"}                 # limits are not part of it
    child = rm.mode_for_record({rm.CHILD_FIELD: {"parentRigor": "deep"}}, None, None)
    assert rm.turn_stamp(child) == {**rm.DEFAULTS, "childOf": "deep"}


def _chat_on_disk(tmp_path, monkeypatch):
    import json
    home = tmp_path / ".ziya"
    chats = home / "projects" / "p1" / "chats"
    chats.mkdir(parents=True)
    (chats / "c1.json").write_text(json.dumps({
        "id": "c1", "title": "t", "createdAt": 1, "lastActiveAt": 1,
        "messages": [{"id": "h1", "role": "human", "content": "why", "timestamp": 1}]}))
    monkeypatch.setenv("ZIYA_HOME", str(home))
    return chats / "c1.json"


def test_a_server_started_turn_saves_its_mode_on_every_message_of_it(tmp_path, monkeypatch):
    import json
    from app.utils import server_turn as st
    path = _chat_on_disk(tmp_path, monkeypatch)
    stamp = rm.turn_stamp(rm.resolve({"rigor": "deep"}))
    w = st.ServerTurnWriter("p1", "c1", turn_mode=stamp)
    w._persist(1, "first part", "streaming", None)
    w._persist(2, "first part, finished", "complete", None)
    saved = json.loads(path.read_text())["messages"]
    assert [m["content"] for m in saved] == ["why", "first part, finished"]
    assert saved[1]["turnMode"] == {**rm.DEFAULTS, "rigor": "deep"}
    assert "turnMode" not in saved[0]
    # Control: a writer given no mode writes none.
    bare = st.ServerTurnWriter("p1", "c1")
    bare._persist(1, "another", "complete", None)
    assert "turnMode" not in json.loads(path.read_text())["messages"][2]


def test_start_server_turn_hands_the_resolved_mode_to_the_writer():
    import inspect
    from app.utils import server_turn as st
    src = inspect.getsource(st.start_server_turn)
    assert "turn_mode=turn_stamp(mode)" in src
    assert src.index("mode = mode_for_record(") < src.index("ServerTurnWriter(")


def test_a_stale_browser_copy_cannot_erase_the_stamp():
    from app.utils.chat_message_ops import merge_messages
    stamp = {**rm.DEFAULTS, "rigor": "exhaustive", "oneShot": True}
    existing = [{"id": "a1", "role": "assistant", "content": "x", "timestamp": 1,
                 "turnMode": stamp, "muted": False}]
    stale = [{"id": "a1", "role": "assistant", "content": "x", "timestamp": 1, "muted": True}]
    merged, _ = merge_messages(existing, stale)
    assert merged[0]["turnMode"] == stamp
    assert merged[0]["muted"] is True                         # control: metadata still follows the client


# ── a change of mode is stated on the turn after it (2026-12-14) ──────────
# Reported: after a turn (or a few) at Investigate, the model kept refusing
# to change anything once the posture was back at Act.  At the defaults the
# prompt said nothing, so the only signal left was the earlier refusals.

_INVESTIGATE = {**rm.DEFAULTS, "posture": "investigate"}


def _tail(mode=None, previous=None):
    msgs = _build(mode, previous_turn_mode=previous)
    users = [m for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
    content = _content(users[-1])
    return content if isinstance(content, str) else " ".join(
        b.get("text", "") for b in content if isinstance(b, dict))


def test_lifting_a_posture_says_it_ended_in_the_assembled_prompt():
    tail = _tail(None, _INVESTIGATE)                         # back at the defaults
    assert "[Mode change." in tail
    assert "Action posture: was INVESTIGATE" in tail and "That has ENDED. Now ACT:" in tail
    assert "that reason no longer applies" in tail
    # Only the selector that changed is listed.
    assert "Rigor:" not in tail and "Evidence:" not in tail


def test_no_notice_without_a_change_or_without_a_stamp():
    assert "[Mode change." not in _tail(None, dict(rm.DEFAULTS))
    assert "[Mode change." not in _tail(rm.resolve({"posture": "investigate"}), _INVESTIGATE)
    # No stamp: the prompt is the prompt that existed before.
    baseline = _build("omit")
    assert [_content(m) for m in _build(None, previous_turn_mode=None)] == \
        [_content(m) for m in baseline]


def test_tightening_and_several_selectors_are_listed_with_what_applies_now():
    text = rm.transition_notice({**rm.DEFAULTS, "rigor": "deep", "oneShot": True},
                                rm.resolve({"posture": "propose"}))
    assert "(set for that question only)" in text
    assert "Rigor: was DEEP" in text and "Now STANDARD:" in text
    assert "Action posture: was ACT" in text and "Now PROPOSE: no direct writes" in text


def test_a_child_is_not_told_its_parents_rigor_ended():
    child = rm.mode_for_record({rm.CHILD_FIELD: {"parentRigor": "deep"}}, None, None)
    assert rm.transition_notice({**rm.DEFAULTS, "rigor": "deep"}, child) == ""
    # Control: a posture change still reaches it.
    assert "Action posture: was INVESTIGATE" in rm.transition_notice(
        {**_INVESTIGATE, "rigor": "deep"}, child)


def test_previous_stamp_is_the_last_unmuted_stamped_answer():
    msgs = [
        {"role": "assistant", "content": "a", "turnMode": _INVESTIGATE},
        {"role": "human", "content": "q"},
        {"role": "assistant", "content": "unstamped"},
        {"role": "assistant", "content": "muted", "muted": True,
         "turnMode": {**rm.DEFAULTS, "rigor": "deep"}},
    ]
    assert rm.previous_stamp(msgs) == _INVESTIGATE
    assert rm.previous_stamp([]) is None and rm.previous_stamp(None) is None


def test_a_server_started_turn_carries_the_previous_stamp():
    from app.utils import server_turn as st
    raw = {"id": "c1", "messages": [
        {"role": "assistant", "content": "earlier", "timestamp": 1, "turnMode": _INVESTIGATE},
        {"role": "human", "content": "now fix it", "timestamp": 2}]}
    assert st.body_from_record(raw, "/p")["config"]["previousTurnMode"] == _INVESTIGATE
    bare = {"id": "c1", "messages": [{"role": "human", "content": "why", "timestamp": 1}]}
    assert st.body_from_record(bare, "/p")["config"]["previousTurnMode"] is None


def test_stream_chunks_hands_the_previous_stamp_to_the_prompt_builder():
    """The seam in app/server.py: request config -> stream_chunks ->
    build_messages_for_streaming -> precision_system.build_messages."""
    import inspect
    import app.server as server
    chat = inspect.getsource(server)
    assert "'previousTurnMode': body.get('previousTurnMode')" in chat
    streaming = inspect.getsource(server.stream_chunks)
    assert 'get("previousTurnMode")' in streaming
    assert "previous_turn_mode=previous_turn_mode" in streaming
    builder = inspect.getsource(server.build_messages_for_streaming)
    assert "previous_turn_mode=previous_turn_mode" in builder
