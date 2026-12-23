"""Single-flight claim for the token-baseline probe.

The streaming executor decides per stream whether the framework-overhead
baseline must be (re)measured, then runs a blocking provider call on the
event loop's default executor.  The decision reads shared calibrator state
that is only updated when a probe returns, so every turn that starts while
one probe is out makes the same decision.  Observed 2026-12-13: 22 turns
started together, 22 default-executor workers sat in
``BedrockProvider.measure_baseline_tokens`` waiting on the response, and
nothing else given to ``to_thread`` / ``run_in_executor(None, ...)`` could
start (stall watchdog: "default executor did not start a job for 3s").

A turn claims its model family before probing and releases it afterwards.
A turn that does not get the claim skips the probe: the baseline only
feeds estimates, and the claimant persists the result for everyone.

Thread-safe: streams may run on more than one event loop.
"""
import threading
from typing import Set

_lock = threading.Lock()
_inflight: Set[str] = set()


def try_claim(model_family: str) -> bool:
    """True when the caller may run the probe for ``model_family``.
    A True must be paired with :func:`release`."""
    with _lock:
        if model_family in _inflight:
            return False
        _inflight.add(model_family)
        return True


def release(model_family: str) -> None:
    """Give the claim back.  Releasing an unclaimed family is a no-op."""
    with _lock:
        _inflight.discard(model_family)


def in_flight() -> Set[str]:
    """Families with a probe out (a copy; for diagnostics and tests)."""
    with _lock:
        return set(_inflight)
