"""Siblings of a Parallel block must each run under their own scope.

``execute_block`` pushes ``block.scope`` onto ``ctx.scope_stack`` and awaits
(the block-status emit, the task bindings) before ``ctx.effective_scope()``
merges the stack for the leaf.  ``_execute_parallel`` ran every child on the
ONE shared context, so a sibling that pushed later was merged into an
earlier sibling's scope: seen in run 71a4fded, where one probe task had both
siblings' context files preloaded, and ``model_tier`` (last layer wins) could
be the other sibling's.  Parallel Repeat iterations already had a private
stack (``_IterationScope``); Parallel children did not.
"""
import asyncio

import pytest

from app.agents import block_executor as bx
from app.agents.block_executor import ExecutionContext, execute_block
from app.models.task_card import Artifact, Block, ScopeEntry, TaskScope


@pytest.fixture
def recorded(monkeypatch):
    seen = {}

    async def _fake(block, **kwargs):
        await asyncio.sleep(0)
        seen[block.id] = block.scope
        await asyncio.sleep(0)
        return Artifact(summary=f"ran {block.id}", created_at=0.0)

    async def _yielding_emit(ctx, event):
        await asyncio.sleep(0)

    monkeypatch.setattr(bx, "execute_task_block", _fake)
    monkeypatch.setattr(bx, "_emit", _yielding_emit)
    return seen


def _task(bid, path, tier):
    return Block(block_type="task", id=bid, name=bid, instructions=f"do {bid}",
                 scope=TaskScope(paths=[ScopeEntry(path=path, context=True)],
                                 model_tier=tier))


def _context_files(scope):
    return sorted(e.path for e in (scope.paths or []) if e.context)


def _parallel(*children):
    return Block(block_type="parallel", id="par", name="par", body=list(children))


def test_each_parallel_sibling_sees_only_its_own_scope(recorded):
    par = _parallel(_task("a", "docs/tools_v1.md", "small"),
                    _task("b", "docs/tools_v2.md", "large"))
    art = asyncio.run(execute_block(par, ExecutionContext(run_id="")))
    assert set(recorded) == {"a", "b"}, recorded           # both leaves ran
    assert not art.failed
    assert _context_files(recorded["a"]) == ["docs/tools_v1.md"]
    assert _context_files(recorded["b"]) == ["docs/tools_v2.md"]
    assert recorded["a"].model_tier == "small"
    assert recorded["b"].model_tier == "large"


def test_the_parallel_blocks_own_scope_still_reaches_every_child(recorded):
    par = _parallel(_task("a", "docs/a.md", "small"), _task("b", "docs/b.md", "large"))
    par.scope = TaskScope(paths=[ScopeEntry(path="docs/shared.md", context=True)])
    asyncio.run(execute_block(par, ExecutionContext(run_id="")))
    assert _context_files(recorded["a"]) == ["docs/a.md", "docs/shared.md"]
    assert _context_files(recorded["b"]) == ["docs/b.md", "docs/shared.md"]


def test_children_artifacts_still_reach_the_shared_registry(recorded):
    # artifact_registry is deliberately shared: gather checks and later
    # {{sibling("id")}} lookups read the children's artifacts from it.
    ctx = ExecutionContext(run_id="")
    asyncio.run(execute_block(_parallel(_task("a", "x.md", "small"),
                                        _task("b", "y.md", "large")), ctx))
    assert ctx.artifact_registry["a"].summary == "ran a"
    assert ctx.artifact_registry["b"].summary == "ran b"
    assert ctx.scope_stack == []                            # nothing left pushed
