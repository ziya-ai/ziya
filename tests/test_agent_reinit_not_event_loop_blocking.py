"""Coroutines in app/agents/agent.py must not reinitialise the model inline.

``ModelManager.initialize_model(force_reinit=True)`` builds a boto3 session
and, for models with a required retention mode, makes two signed HTTP round
trips before constructing the provider.  Called directly inside a coroutine
it runs on the event loop: that is the stall the watchdog caught in
``POST /api/model-settings`` on 2026-12-03.  ``RetryingChatBedrock.astream``
made the same call in its token-throttling retry.

Static, because that retry cannot be driven: the ``except ClientError``
clause it sits in follows an ``except Exception`` on the same ``try``, so it
is never entered.  The call is offloaded anyway so that it is already
correct if the handlers are ever put in a reachable order.
"""
import ast
from pathlib import Path

AGENT_PY = Path(__file__).resolve().parent.parent / "app" / "agents" / "agent.py"


def _own_nodes(fn):
    stack = list(fn.body)
    while stack:
        node = stack.pop()
        yield node
        stack.extend(
            child for child in ast.iter_child_nodes(node)
            if not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
        )


def _inline_reinit_calls(source: str):
    """``[(coroutine, lineno)]`` where ``<x>.initialize_model(...)`` is called
    directly in an ``async def`` (passing it to ``asyncio.to_thread`` is a
    reference, not a call, and is not reported)."""
    out = []
    coroutines = 0
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.AsyncFunctionDef):
            continue
        coroutines += 1
        out.extend(
            (fn.name, node.lineno) for node in _own_nodes(fn)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "initialize_model"
        )
    return coroutines, sorted(out)


def test_no_coroutine_in_agent_reinitialises_the_model_inline():
    coroutines, calls = _inline_reinit_calls(AGENT_PY.read_text(encoding="utf-8"))
    assert coroutines >= 5, f"only {coroutines} coroutines found in agent.py; the scan is blind"
    assert calls == [], (
        "ModelManager.initialize_model is called on the event loop in: "
        + ", ".join(f"{name} (line {ln})" for name, ln in calls)
        + ". Use 'await asyncio.to_thread(ModelManager.initialize_model, ...)'."
    )


def test_detector_flags_an_inline_call_and_passes_an_offloaded_one():
    inline = (
        "async def astream(self):\n"
        "    self.model = ModelManager.initialize_model(force_reinit=True)\n"
    )
    offloaded = (
        "import asyncio\n"
        "async def astream(self):\n"
        "    self.model = await asyncio.to_thread(\n"
        "        ModelManager.initialize_model, force_reinit=True)\n"
        "def get_model(self):\n"
        "    return ModelManager.initialize_model(force_reinit=True)\n"
    )
    assert _inline_reinit_calls(inline) == (1, [("astream", 2)])
    assert _inline_reinit_calls(offloaded) == (1, [])
