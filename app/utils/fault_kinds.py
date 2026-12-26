"""One vocabulary of outage kinds, and one schedule for probing an outage.

Two names were in use for the same fault.  The task system (the executor's
error chunks, ``app/utils/infra_gate.py``, the scheduler's resumable holds)
says ``throttling_error`` and ``connection_error``; the outage classifier
(``app/utils/infra_errors.infra_kind``) says ``throttling`` and ``timeout``.
A ``ServiceInfraError`` re-raised as a ``TaskInfraError`` carried the
classifier's name into the task system, where neither the fan-out gate nor
the scheduler knew it; and ``connection_error`` itself was missing from the
scheduler's resumable holds, so a scheduled run held on a dropped network
was never continued (7 of 7 such holds between 2026-12-05 and 12-26, while
31 of 31 held on an expired credential were).

``canonical_kind`` maps the classifier's names onto the task system's.  The
classifier keeps its own names: the spawn supervisor and memory pause key
their notices on them.

The probe schedule is the wait before the next real attempt after the
``n``-th consecutive failure: 5 minutes, doubling, at most an hour.  The
spawn supervisor and memory pause each had their own copy of it.
"""
from typing import Optional

AUTHENTICATION = "authentication_error"
CONNECTION = "connection_error"
THROTTLING = "throttling_error"
TRANSIENT = "transient_service_error"
SERVER_RESTART = "server_restart"

# Faults of the infrastructure, not of the work: a run held on one of them
# is continued when the infrastructure is back.
OUTAGE_KINDS = frozenset({AUTHENTICATION, CONNECTION, THROTTLING, TRANSIENT, SERVER_RESTART})

# infra_errors.infra_kind's names.  A timeout is a request that got no
# answer, which is what ``connection_error`` means to the fan-out gate (a
# property of one request until enough of the fan-out shares it).
_ALIASES = {
    "throttling": THROTTLING,
    "timeout": CONNECTION,
}

PROBE_BASE_S = 300
PROBE_MAX_S = 3600


def canonical_kind(kind: Optional[str]) -> str:
    """The task system's name for ``kind``; any other name unchanged."""
    k = (kind or "").strip()
    return _ALIASES.get(k, k)


def probe_wait_s(failures: int) -> int:
    """Seconds to wait before the next attempt after ``failures``
    consecutive failed ones."""
    return min(PROBE_BASE_S * (2 ** max(0, int(failures or 0))), PROBE_MAX_S)
