"""The baseline probe runs once at a time per model family.

Reported 2026-12-13 (stall watchdog): 22 turns started together and each
ran ``measure_baseline_tokens`` on the default executor, so every worker was
blocked on a Bedrock response and no other ``to_thread`` job could start.

Unit half: ``baseline_single_flight``.
Seam half: the executor claims before it hands the probe to the executor and
releases in a ``finally`` (source assertions; the block runs inside a live
stream).
"""
import threading
from pathlib import Path

from app.utils import baseline_single_flight as bsf

ROOT = Path(__file__).resolve().parents[1]


def setup_function(_fn):
    for fam in bsf.in_flight():
        bsf.release(fam)


def test_only_one_of_many_concurrent_turns_gets_the_claim():
    n = 22
    start = threading.Barrier(n)
    got = []

    def turn():
        start.wait()
        got.append(bsf.try_claim("claude"))

    threads = [threading.Thread(target=turn) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    # Positive control: every turn asked.
    assert len(got) == n
    assert got.count(True) == 1
    assert bsf.in_flight() == {"claude"}


def test_release_lets_the_next_turn_probe_and_families_are_independent():
    assert bsf.try_claim("claude") is True
    assert bsf.try_claim("claude") is False
    assert bsf.try_claim("nova") is True      # another family is not held up
    bsf.release("claude")
    assert bsf.try_claim("claude") is True    # e.g. after a failed probe
    bsf.release("never-claimed")              # no-op, no raise
    assert bsf.in_flight() == {"claude", "nova"}


def test_executor_claims_before_the_probe_and_releases_in_finally():
    src = (ROOT / "app" / "streaming_tool_executor.py").read_text()
    start = src.index("if should_establish_baseline:")
    end = src.index("iterations_remaining = max_iterations - iteration", start)
    block = src[start:end]
    # The probe is still there (the path this guards exists).
    probe = block.index("_measure(baseline_system_text, _baseline_tools)")
    claim = block.index("_bsf.try_claim(model_family)")
    assert claim < probe
    # The measuring part runs only for the claimant.
    assert block.index("if _baseline_claimed:") < probe
    # Released on every exit, cancellation included.
    tail = block[probe:]
    assert "finally:" in tail
    assert tail.index("finally:") < tail.index("_bsf.release(model_family)")
