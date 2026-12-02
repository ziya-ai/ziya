"""Seams between the research-mode helpers and the code that must call them.

``tests/test_research_mode.py`` and ``tests/test_research_gate.py`` cover
the helpers.  A correct helper nobody calls changes nothing, so each hop a
selector crosses from the request to the model is asserted here:

  /api/chat body -> stream_chunks config -> build_messages_for_streaming
  -> precision_system.build_messages (prompt), and -> the executor
  -> research_gate.at_turn_end (turn end).

Static where the code needs a running server to exercise.
"""
import inspect
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _src(rel: str) -> str:
    return (ROOT / rel).read_text()


def _between(src: str, start: str, end: str) -> str:
    s = src.index(start)
    return src[s:src.index(end, s + len(start))]


# ── request -> prompt ─────────────────────────────────────────────────────

def test_chat_endpoint_forwards_the_request_field_into_the_turn_config():
    server = _src("app/server.py")
    config = _between(server, "formatted_body = {", "logger.info(\"[CHAT_ENDPOINT] Using StreamingToolExecutor")
    assert "'modelSelection': model_selection," in config          # control
    assert "'researchMode': body.get('researchMode')" in config


def test_stream_chunks_resolves_the_mode_and_not_for_a_background_turn():
    server = _src("app/server.py")
    assert re.search(
        r"research_mode = \(\s*None if _background\s+else research_mode_from_request\("
        r"body\.get\(\"config\", \{\}\)\.get\(\"researchMode\"\)\)\)", server)


def test_the_mode_reaches_the_prompt_builder_and_the_executor():
    server = _src("app/server.py")
    call = _between(server, "messages = await run_on_turn_executor(\n                    build_messages_for_streaming",
                    "logger.debug(f\"🔍 DIRECT_STREAMING_PATH")
    assert "model_override=pinned_model," in call                   # control
    assert "research_mode=research_mode," in call
    after = _between(server, "executor = await run_on_turn_executor(\n                    StreamingToolExecutor",
                     "# Send initial heartbeat")
    assert "executor.research_mode = research_mode" in after


def test_build_messages_for_streaming_passes_it_to_the_precision_system():
    from app import server
    assert "research_mode" in inspect.signature(server.build_messages_for_streaming).parameters
    src = inspect.getsource(server.build_messages_for_streaming)
    call = _between(src, "messages = precision_system.build_messages(", "logger.debug(f\"🎯 PRECISION_SYSTEM")
    assert "research_mode=research_mode," in call


def test_precision_system_accepts_it():
    from app.utils.precision_prompt_system import PrecisionPromptSystem
    assert "research_mode" in inspect.signature(PrecisionPromptSystem.build_messages).parameters


# ── turn end ──────────────────────────────────────────────────────────────

def test_the_executor_asks_the_gate_where_a_turn_ends_with_text():
    src = _src("app/streaming_tool_executor.py")
    # One GateState per turn, made before the iteration loop.
    assert src.index("_research_gate_state = GateState()") < src.index("for iteration in range(max_iterations):")
    end = _between(src, "# _verdict == 'end'", "yield {'type': 'stream_end'}")
    assert "research_gate_at_turn_end(" in end
    assert "getattr(self, 'research_mode', None)" in end
    # Before the per-reason handling, so every clean end reason passes it.
    assert end.index("research_gate_at_turn_end(") < end.index("if _reason == 'repetition_stopped':")
    assert "reason=_reason" in end and "answer=assistant_text" in end
    # A 'continue' injects the note as a user turn and loops.
    cont = _between(end, "if _gate.action == 'continue':", "if _reason == 'repetition_stopped':")
    assert '"role": "user", "content": _gate.note' in cont
    assert re.search(r"\n\s+continue\n", cont)
    # The notice is shown on either action.
    assert "track_yield({'type': 'text', 'content': _gate.notice})" in end


def test_the_gate_block_serves_both_the_prefill_and_non_prefill_branch():
    """Both reach the same 'end' block; the older offer backstop does not."""
    from app.streaming_tool_executor import StreamingToolExecutor
    decider = inspect.getsource(StreamingToolExecutor._decide_no_tool_outcome)
    assert "('end', 'no_prefill_end'" in decider       # non-prefill
    assert "('end', 'complete_response'" in decider    # prefill
    from app.utils.research_gate import GATE_END_REASONS
    assert {"no_prefill_end", "complete_response"} <= GATE_END_REASONS


def test_the_judge_category_resolves_to_a_tier_not_the_lite_default():
    from app.config.models_config import SERVICE_MODEL_TIERS, _TIER_ORDER
    from app.utils.research_gate import JUDGE_CATEGORY
    tier = SERVICE_MODEL_TIERS.get(JUDGE_CATEGORY)
    assert tier in _TIER_ORDER
    assert _TIER_ORDER.index(tier) >= _TIER_ORDER.index("medium")


# ── the records can hold a preference ─────────────────────────────────────

def test_conversation_folder_and_project_records_declare_the_field():
    from app.models.chat import Chat
    from app.models.group import ChatGroup, ChatGroupUpdate
    from app.models.project import ProjectSettings
    from app.utils.research_mode import PREFERENCE_FIELD
    for model in (Chat, ChatGroup, ChatGroupUpdate, ProjectSettings):
        assert PREFERENCE_FIELD in model.model_fields, model.__name__
    # ProjectSettings drops undeclared fields; the round trip is the point.
    kept = ProjectSettings(researchPreference={"rigor": "deep"}).model_dump()
    assert kept["researchPreference"] == {"rigor": "deep"}
