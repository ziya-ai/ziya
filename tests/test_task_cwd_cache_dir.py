"""Inside a Task block with ``scope.cwd`` the run has ONE cache, under the card root.

The tools' workspace in such a block is ``<card>/<cwd>``, so
``$ZIYA_CACHE_DIR`` used to land in ``<card>/<cwd>/.ziya/cache`` while the
ledger and datasets keyed on the card root (``ledger_root``), and blocks of
one run with different cwds each got their own cache.  The cache now keys on
the card root too, and task_executor grants it to the block's shell write
policy: with a cwd it is outside the workspace the base policy covers.

Driven through the real ``execute_task_block`` with a fake model stream that
asks, from inside the block, what the shell would be given
(``build_envelope``, the call the MCP manager makes for every shell
dispatch) and whether the real shell write checker (``app.jobs.policy.check``,
the same ShellServer code the shell tool runs) admits a write there.
"""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.agents import task_executor
from app.models.task_card import Block, TaskScope

RUN = "run-cwd-cache"
DONE = 'ok\n<self_assessment objective_met="true" rationale="r" />'


@pytest.fixture
def card(tmp_path, monkeypatch):
    root = tmp_path / "card"
    (root / "sub").mkdir(parents=True)
    (tmp_path / "other").mkdir()
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOME", str(tmp_path / "userhome"))
    (tmp_path / "userhome").mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    import app.jobs.policy as pol
    pol._POLICY = pol._ShellPolicy()
    return root


def _fake_executor(seen):
    class _Fake:
        def __init__(self, *a, **k):
            pass

        async def stream_with_tools(self, messages, tools=None, **kwargs):
            from app.jobs import policy
            from app.mcp.manager import build_task_scope_envelope
            from app.utils.evidence.scope import build_envelope
            workspace = kwargs["project_root"]
            env = build_task_scope_envelope()
            cache = (build_envelope(workspace) or {}).get("cache_dir")
            seen["workspace"] = workspace
            seen["cache_dir"] = cache

            def admitted(target):
                d, _ = policy.check(f"echo hi > {target}", project_root=workspace,
                                    outputs=[], task_scope=env)
                return d.allowed, d.reason
            seen["cache_write"] = admitted(os.path.join(cache, "blob.txt"))
            seen["outside_write"] = admitted(
                os.path.join(os.path.dirname(os.path.dirname(workspace)), "other", "x.txt"))
            yield {"type": "text", "content": DONE}
            yield {"type": "stream_end"}
    return _Fake


def _run(block, root, seen):
    async def _push(run_id, event):
        pass

    tools = [SimpleNamespace(name="emit_artifact", description="", input_schema={})]
    with patch("app.streaming_tool_executor.StreamingToolExecutor", _fake_executor(seen)), \
         patch("app.agents.models.ModelManager.get_state",
               return_value={"aws_region": "us-east-1", "aws_profile": "x"}), \
         patch("app.mcp.enhanced_tools.create_secure_mcp_tools", return_value=tools), \
         patch("app.agents.task_run_stream_relay.safe_push", _push):
        return asyncio.run(task_executor.execute_task_block(
            block, project_root=str(root), run_id=RUN))


def test_run_cache_is_under_the_card_root_and_writable(card):
    seen = {}
    art = _run(Block(block_type="task", id="t1", name="T", instructions="go",
                     scope=TaskScope(cwd="sub")), card, seen)
    assert not art.failed, art.decisions
    real = os.path.realpath(str(card))
    assert seen["workspace"] == os.path.join(real, "sub")        # the cwd took effect
    assert seen["cache_dir"] == os.path.join(real, ".ziya", "cache", "run", RUN)
    assert "/sub/" not in seen["cache_dir"]
    ok, why = seen["cache_write"]
    assert ok, why
    # The checker is not simply permissive: a path nobody granted is refused.
    assert seen["outside_write"][0] is False


def test_cache_status_reports_the_card_root_inside_the_block(card):
    from app.context import reset_ledger_root, set_ledger_root
    from app.utils import cache_hygiene
    tok = set_ledger_root(str(card))
    try:
        assert cache_hygiene.cache_root(str(card / "sub")) == \
            __import__("pathlib").Path(os.path.realpath(str(card))) / ".ziya" / "cache"
    finally:
        reset_ledger_root(tok)
    # Outside a task the caller's root is used, as before.
    assert cache_hygiene.cache_root(str(card / "sub")).parent.parent == \
        __import__("pathlib").Path(os.path.realpath(str(card / "sub")))
