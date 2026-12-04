"""Authoring-time cost lint for Task Cards.

A Task's prompt starts with the tool definitions it is offered and the full
text of every skill in its scope, sent again with each model call.  An empty
``scope.tools`` means every tool (measured: 92k tokens of a 143k first call),
and one card carried a 40k-token skill on every call.  Staging, writing or
validating a card now says so, with the figures, while it costs nothing to
change.  The bare validator (launch, import) is unchanged: it cannot price
anything, so it reports nothing.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from app.models.task_card import Block, TaskScope
from app.utils import task_card_costs
from app.utils.task_card_validation import validate_card_tree


def _task(name, **scope):
    return Block(block_type="task", id=name, name=name, instructions="do it",
                 scope=TaskScope(**scope) if scope else None)


class Prices:
    """Stand-in for LiveCardCosts with fixed figures."""

    def __init__(self, tools=(198, 91207), floor=(7, 3732), skills=None):
        self._all, self._floor, self._skills = tools, floor, skills or {}
        self.asked = []

    def tools(self, names=None):
        self.asked.append(tuple(names or ()))
        return self._floor if names else self._all

    def skill(self, ref):
        return self._skills.get(ref)


def _cost_warnings(res):
    return [w.message for w in res.warnings if w.path == "(card)"]


def _card():
    """Three tasks: one names tools, one is under a container that does, one names none."""
    return Block(block_type="group", id="root", name="Root", body=[
        _task("named", tools=["file_read"]),
        Block(block_type="group", id="g", name="Lane", scope=TaskScope(tools=["run_shell_command"]),
              body=[_task("inherits")]),
        _task("bare"),
    ])


# ── tools ─────────────────────────────────────────────────────────────────

def test_tasks_that_name_no_tools_are_reported_once_with_the_cost():
    res = validate_card_tree(_card(), costs=Prices())
    assert res.ok                                        # advisory: launch is not blocked
    [msg] = _cost_warnings(res)
    assert "1 of 3 task(s) name no tools" in msg and "'bare'" in msg
    assert "'named'" not in msg and "'inherits'" not in msg
    assert "all 198 tool definitions" in msg and "about 91,200 tokens" in msg
    assert "the 7 always-available ones (about 3,700 tokens)" in msg


def test_the_bare_validator_prices_nothing_and_says_nothing():
    # Positive control is the test above: same card, with prices, warns.
    assert _cost_warnings(validate_card_tree(_card())) == []


@pytest.mark.parametrize("outer", [
    (TaskScope(tools=["file_read"]), None),              # the project's deck scope
    (None, TaskScope(tools=["file_read"])),              # the card's own scope
])
def test_a_scope_above_the_tree_covers_every_task(outer):
    assert _cost_warnings(validate_card_tree(_card(), outer_scopes=outer, costs=Prices())) == []


def test_no_figure_means_no_finding():
    assert _cost_warnings(validate_card_tree(_card(), costs=Prices(tools=None))) == []

    class Broken:
        def tools(self, names=None):
            raise RuntimeError("registry unavailable")

        def skill(self, ref):
            raise RuntimeError("store unavailable")

    card = Block(block_type="group", id="root", body=[_task("bare", skills=["big"])])
    res = validate_card_tree(card, costs=Broken())
    assert res.ok and _cost_warnings(res) == []


def test_many_unscoped_tasks_are_summarised():
    card = Block(block_type="group", id="root", body=[_task(f"t{i}") for i in range(9)])
    [msg] = _cost_warnings(validate_card_tree(card, costs=Prices()))
    assert "9 of 9 task(s)" in msg and "'t5'" in msg and "'t6'" not in msg and "+3 more" in msg


# ── skills ────────────────────────────────────────────────────────────────

def test_a_large_skill_is_reported_once_with_the_tasks_that_carry_it():
    card = Block(block_type="group", id="root", scope=TaskScope(tools=["file_read"]), body=[
        Block(block_type="group", id="g", scope=TaskScope(skills=["telemetry"]),
              body=[_task("a"), _task("b")]),
        _task("c", skills=["small", "missing"]),
    ])
    prices = Prices(skills={"telemetry": ("kuiper-telemetry", 84686), "small": ("Small", 12000)})
    res = validate_card_tree(card, costs=prices)
    [msg] = _cost_warnings(res)
    assert ("skill 'kuiper-telemetry' is 84,700 characters, roughly 27,300 to 40,300 tokens"
            in msg)
    assert "scope.skills of 2 task(s) ('a', 'b')" in msg and "get_skill_details" in msg
    assert res.ok


def test_a_skill_on_the_card_scope_counts_for_every_task():
    card = Block(block_type="group", id="root", scope=TaskScope(tools=["file_read"]),
                 body=[_task("a"), _task("b")])
    res = validate_card_tree(card, outer_scopes=(None, TaskScope(skills=["big"])),
                             costs=Prices(skills={"big": ("Big", 40000)}))
    [msg] = _cost_warnings(res)
    assert "2 task(s)" in msg


# ── the live figures ──────────────────────────────────────────────────────

class _Tool:
    def __init__(self, name, schema=None):
        self.name = name
        self.description = f"does {name}"
        self.metadata = {"input_schema": schema or {"type": "object", "properties": {}}}


@pytest.fixture
def registry(monkeypatch, tmp_path):
    tools = [_Tool("file_read", {"type": "object", "properties": {"path": {"type": "string"}}}),
             _Tool("mcp_run_shell_command"), _Tool("emit_artifact"), _Tool("something_else")]
    calls = []
    manager = SimpleNamespace(is_initialized=True)
    monkeypatch.setattr("app.mcp.manager.get_mcp_manager", lambda: manager)
    monkeypatch.setattr("app.mcp.enhanced_tools.create_secure_mcp_tools",
                        lambda: calls.append(1) or list(tools))
    monkeypatch.setattr("app.utils.optional_features.playwright_status", lambda: None)
    return SimpleNamespace(tools=tools, calls=calls, manager=manager, root=str(tmp_path))


def test_live_tool_figures_follow_the_scope(registry):
    costs = task_card_costs.LiveCardCosts(None, registry.root)
    every = costs.tools()
    assert every == (4, task_card_costs.definition_tokens(registry.tools))
    named = costs.tools(["file_read"])
    assert named[0] == 2 and named[1] < every[1]         # file_read plus the floor's emit_artifact
    assert costs.tools(["run_shell_command"])[0] == 2    # the unprefixed name matches
    costs.tools()
    assert len(registry.calls) == 3                      # each scope priced once


def test_a_process_without_the_tool_set_gives_no_figure(registry):
    registry.manager.is_initialized = False
    assert task_card_costs.LiveCardCosts(None, registry.root).tools() is None
    assert registry.calls == []                          # and starts nothing to find out


def test_definition_tokens_counts_the_definition_as_sent():
    tool = _Tool("t", {"type": "object", "properties": {"q": {"type": "string"}}})
    sent = {"name": "t", "description": "does t", "input_schema": tool.metadata["input_schema"]}
    assert task_card_costs.definition_tokens([tool]) == int(len(json.dumps(sent)) / 2.66)
    assert task_card_costs.definition_tokens([]) == 0


def test_live_skill_figure_is_the_text_the_task_is_sent(monkeypatch, tmp_path):
    skill = SimpleNamespace(id="s1", name="Telemetry", prompt="BODY " * 10, skillPath=None)

    class Storage:
        def __init__(self, *a, **k):
            pass

        def get(self, ref):
            return skill if ref == "s1" else None

        def list(self):
            return [skill]

    monkeypatch.setattr("app.storage.skills.SkillStorage", Storage)
    monkeypatch.setattr("app.utils.paths.get_project_dir", lambda pid: tmp_path)
    sent = "[Active Skill: Telemetry]\n" + skill.prompt        # what the executor puts in the prompt
    costs = task_card_costs.LiveCardCosts("p", str(tmp_path))
    assert costs.skill("s1") == ("Telemetry", len(sent))
    assert costs.skill("telemetry") == ("Telemetry", len(sent))    # by name, as the executor resolves it
    assert costs.skill("nope") is None
    assert task_card_costs.LiveCardCosts(None, str(tmp_path)).skill("s1") is None


# ── the seam: the tools a model authors a card with ───────────────────────

def test_task_card_validate_returns_the_cost_findings(monkeypatch):
    from app.mcp.tools import task_card_tools as tct
    built = []

    def live(project_id, project_root):
        built.append((project_id, project_root))
        return Prices(skills={"big": ("Big", 50000)})

    monkeypatch.setattr(task_card_costs, "LiveCardCosts", live)
    monkeypatch.setattr(tct, "_resolve_card_storage", lambda: {"ok": False, "error": "no project"})
    root = Block(block_type="group", id="root", name="Root",
                 body=[_task("bare", skills=["big"])]).model_dump()
    out = asyncio.run(tct.TaskCardValidateTool().execute(root=root))
    assert out["success"] and out["launchable"] and out["errors"] == []
    messages = [w["message"] for w in out["warnings"]]
    assert any("name no tools" in m and "91,200" in m for m in messages)
    assert any("skill 'Big'" in m for m in messages)
    assert "2 warning(s) to review" in out["message"]
    assert len(built) == 1


def test_outer_scopes_are_the_deck_scope_and_the_cards_own():
    from app.mcp.tools.task_card_tools import _outer_scopes
    deck, own = TaskScope(tools=["a"]), TaskScope(tools=["b"])
    res = {"ok": True, "project": SimpleNamespace(settings=SimpleNamespace(taskScope=deck))}
    assert _outer_scopes(res, SimpleNamespace(scope=own)) == (deck, own)
    assert _outer_scopes(res) == (deck, None)
    assert _outer_scopes({"ok": False, "error": "x"}) == (None, None)
