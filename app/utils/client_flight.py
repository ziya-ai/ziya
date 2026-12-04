"""
Server-side sink for browser "flight recorder" death reports.

The page cannot log its own death: a renderer that runs out of heap, is
discarded, or is killed executes no more JavaScript, so the error boundary
and the window error handlers (which feed ``getCrashLog()``) never run.
frontend/src/utils/flightRecorder.ts therefore keeps a small rolling trail
in localStorage and, on the NEXT page load, reports any session that
stopped without a clean ``pagehide``.  The report is also posted here so
it lands in a file tools and people can read without the browser console:

    ~/.ziya/state/client_crashes.jsonl   (one JSON object per line)

The same file takes the two reports a living page makes: ``UI_FREEZE``
(freezeWatch.ts) and ``APPLY_SLOW`` (applyTiming.ts, an Apply request that
took seconds, with where it waited).
"""
import json
import time
from pathlib import Path
from typing import Any, Dict, List

from app.utils.logging_utils import logger
from app.utils.paths import get_ziya_home

FILE_NAME = "client_crashes.jsonl"
MAX_REPORT_BYTES = 96 * 1024
MAX_FILE_BYTES = 2 * 1024 * 1024
KEEP_LINES_ON_TRIM = 200

_SCALAR_KEYS = (
    "tabId", "started", "lastBeat", "detectedAt", "sameTab", "discarded",
    "navType", "kind", "verdict", "heapMB", "limitMB", "heapPct",
    "growthMBPerMin", "path", "userAgent", "build",
    # kind "APPLY_SLOW", from frontend/src/utils/applyTiming.ts: the file and
    # where the request spent its time, in milliseconds.
    "file", "totalMs", "queuedMs", "serverMs", "handlerMs", "applyMs", "recordMs",
)
_LIST_KEYS = ("fine", "slow")


def enabled() -> bool:
    """The ZIYA_FLIGHT_RECORDER gate (default on).

    Served to the page as ``flightRecorder`` in /api/config, where it stops
    the recorder from sampling or reporting at all, and checked again by the
    report route so a page loaded before the setting changed is not stored.
    """
    from app.config.env_registry import ziya_env
    return bool(ziya_env("ZIYA_FLIGHT_RECORDER"))


def crash_file() -> Path:
    d = get_ziya_home() / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d / FILE_NAME


def _clean(report: Dict[str, Any]) -> Dict[str, Any]:
    """Keep the known fields only, and bound the stored size."""
    out: Dict[str, Any] = {}
    for k in _SCALAR_KEYS:
        v = report.get(k)
        if isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = v[:2000] if isinstance(v, str) else v
    for k in _LIST_KEYS:
        v = report.get(k)
        out[k] = v if isinstance(v, list) else []
    # Drop the oldest samples until the record fits; the newest samples
    # (closest to the death) are the ones worth keeping.
    while len(json.dumps(out, default=str)) > MAX_REPORT_BYTES:
        longest = max(_LIST_KEYS, key=lambda k: len(out[k]))
        if not out[longest]:
            break
        out[longest] = out[longest][max(1, len(out[longest]) // 4):]
    return out


def _trim(path: Path) -> None:
    try:
        if path.stat().st_size <= MAX_FILE_BYTES:
            return
        lines = path.read_text(encoding="utf-8").splitlines()
        path.write_text("\n".join(lines[-KEEP_LINES_ON_TRIM:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def record_client_death(report: Dict[str, Any]) -> Dict[str, Any]:
    """Append one death report.  Returns the stored record."""
    if not isinstance(report, dict):
        raise ValueError("report must be an object")
    rec = _clean(report)
    rec["serverTs"] = time.time()
    path = crash_file()
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, default=str) + "\n")
    _trim(path)
    if rec.get("kind") == "APPLY_SLOW":
        logger.warning("⏱️  SLOW_APPLY: %s (tab %s) -> %s",
                       rec.get("verdict"), rec.get("tabId"), path)
    else:
        logger.warning(
            "🧨 CLIENT_DEATH: tab %s %s (heap %s/%s MB) -> %s",
            rec.get("tabId"), rec.get("verdict"), rec.get("heapMB"),
            rec.get("limitMB"), path,
        )
    return rec


def read_client_deaths(limit: int = 20) -> List[Dict[str, Any]]:
    """Most recent reports, newest last."""
    path = crash_file()
    if not path.exists():
        return []
    out: List[Dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines()[-max(1, limit):]:
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out
