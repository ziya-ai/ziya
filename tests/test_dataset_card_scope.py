"""Inside a Task Card block (v3 T3) and at the store's limits (design/dataset-reuse.md §5, §8, §11).

A block with ``scope.cwd`` works in a subdirectory of the card.  The shell
tool's and a job's environment, the scope token and the datasets a script
writes must all name the card's root, so the tool, the job and its script
see one dataset.  Asserted across the seams: the token the environment
carries, verified, then used to write.
"""
import os
from pathlib import Path

import pytest

pytest.importorskip("duckdb")

from app.context import (reset_ledger_root, reset_usage_attribution, set_ledger_root,  # noqa: E402
                         set_usage_attribution)
from app.utils import dataset_api, dataset_keyed as K  # noqa: E402
from app.utils.evidence import scope  # noqa: E402

DEF = dict(key=["e", "ts"], time_col="ts", entity_col="e")


@pytest.fixture
def card(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "card"
    sub = root / "lane"
    sub.mkdir(parents=True)
    t1 = set_usage_attribution({"source": "task", "run_id": "run-1", "block_id": "blk-1"})
    t2 = set_ledger_root(str(root))
    yield root, sub
    reset_ledger_root(t2)
    reset_usage_attribution(t1)


def test_the_shell_tools_environment_in_a_block_names_the_card(card):
    root, sub = card
    env = scope.build_envelope(str(sub), "conv-1")
    assert env["dataset_url"].endswith("/api/datasets/v1")
    payload = scope.verify(env["token"])
    assert payload["project_root"] == str(root)
    assert payload["run_id"] == "run-1" and payload["block_id"] == "blk-1"
    from app.mcp_servers import shell_server
    tok = shell_server._LEDGER_SCOPE.set(env)
    try:
        child = shell_server._clean_child_env()
    finally:
        shell_server._LEDGER_SCOPE.reset(tok)
    assert child["ZIYA_DATASET_URL"] == env["dataset_url"]
    assert dataset_api.client_dir() in child["PYTHONPATH"].split(os.pathsep)


def test_a_jobs_environment_in_a_block_names_the_card_and_the_job(card):
    root, sub = card
    from app.jobs import policy
    env = policy.child_env({}, project_root=str(sub), cwd=str(sub), job_id="job_x",
                           conversation_id="conv-1", max_runtime_s=60)
    assert env["ZIYA_DATASET_URL"].endswith("/api/datasets/v1")
    assert dataset_api.client_dir() in env["PYTHONPATH"].split(os.pathsep)
    payload = scope.verify(env["ZIYA_LEDGER_SCOPE"])
    assert payload["project_root"] == str(root) and payload["job_id"] == "job_x"
    assert payload["run_id"] == "run-1"


def test_a_write_with_the_blocks_token_lands_in_the_cards_project(card):
    root, sub = card
    payload = scope.verify(scope.build_envelope(str(sub), "conv-1")["token"])
    status, reply = dataset_api.handle(
        "append", {"name": "t", "records": [{"e": "a", "ts": "2026-01-01T00:00:00Z"}], **DEF},
        payload)
    assert status == 200, reply
    assert K.find(str(root), "t")["id"] == reply["id"]
    assert K.find(str(sub), "t") is None                    # not keyed on the lane's directory
    owner = K.find(str(root), "t").get("owner") or {}
    assert owner.get("run_id") == "run-1" and owner.get("block_id") == "blk-1"


def test_the_append_tool_in_a_block_sees_the_scripts_dataset(card):
    """The model's tool and the script's HTTP call meet on one dataset."""
    import asyncio
    root, sub = card
    payload = scope.verify(scope.build_envelope(str(sub), "conv-1")["token"])
    dataset_api.handle("append", {"name": "t", "records": [{"e": "a", "ts": "2026-01-01T00:00:00Z"}],
                                  **DEF}, payload)
    from app.mcp.tools.dataset_reuse_tools import DatasetAppendTool
    out = asyncio.new_event_loop().run_until_complete(DatasetAppendTool().execute(
        name="t", records=[{"e": "b", "ts": "2026-01-01T00:00:00Z"}], _workspace_path=str(sub)))
    assert not out.get("error"), out
    assert out["created"] is False and out["row_count"] == 2


def test_a_batch_beyond_the_stores_temporary_space_is_too_large_and_changes_nothing(
        tmp_path, monkeypatch):
    pd = pytest.importorskip("pandas")
    pytest.importorskip("pyarrow")
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    K.append(str(root), "t", records=[{"e": "a", "ts": "2026-01-01T00:00:00Z", "v": "x"}], **DEF)
    big = root / "big.parquet"
    n = 400_000
    pd.DataFrame({"e": [f"e{i % 997}" for i in range(n)],
                  "ts": pd.date_range("2026-01-01", periods=n, freq="s"),
                  "v": [f"value-{i}-" * 4 for i in range(n)]}).to_parquet(big, index=False)
    real = K.connect
    monkeypatch.setattr(K, "connect", lambda tmp=None, **kw: real(tmp, memory_limit="8MB"))
    from app.utils import dataset_io
    monkeypatch.setattr(dataset_io, "temp_max", lambda: "1MB")
    before = K.find(str(root), "t")
    with pytest.raises(K.KeyedError) as e:
        K.append(str(root), "t", path=str(big), allowed_prefixes=[str(root)])
    assert e.value.code == "too_large" and e.value.status == 413, str(e.value)
    after = K.find(str(root), "t")
    assert after["commit"] == before["commit"] and after["row_count"] == 1
