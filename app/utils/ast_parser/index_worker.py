"""AST indexing in a child process.

Indexing parses every changed file in pure Python (6.2 s for 690 files) and
holds the GIL the whole time, so in the server process it kept the event
loop waiting however it was paced (stall reports of 2026-12-06).  The child
runs ``ZiyaASTEnhancer.process_codebase``: it loads the disk cache, walks
the tree, parses what changed and saves the cache.  The server then loads
the changed entries from that cache (``ZiyaASTEnhancer.index_codebase``).

The child is started as ``python -m app.utils.ast_parser.index_worker
<spec.json>`` with the server's import path, in a scratch directory (so a
project's own ``app`` package cannot shadow ours), at a lower CPU priority:
what the user is looking at comes before indexing.  It reports progress in
``progress.json`` and its result in ``result.json``; its output goes to a
log file whose tail is quoted when it fails.

``ZIYA_AST_INDEX_IN_PROCESS=1`` indexes in the server process instead.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, Optional

IN_PROCESS_ENV = "ZIYA_AST_INDEX_IN_PROCESS"
_MODULE = "app.utils.ast_parser.index_worker"
POLL_S = 0.5
CHILD_NICE = 10


class IndexWorkerError(RuntimeError):
    """The child could not index (did not start, crashed, gave no result)."""


class IndexWorkerTimeout(IndexWorkerError):
    """The child ran past its time limit and was killed."""


def in_process_requested() -> bool:
    return (os.environ.get("ZIYA_AST_INDEX_IN_PROCESS") or "").strip().lower() in ("1", "true", "yes")


def default_timeout_s() -> float:
    try:
        walk = float(os.environ.get("ZIYA_AST_TIMEOUT") or 180)
    except ValueError:
        walk = 180.0
    return max(600.0, 4 * walk)


def _child_env() -> Dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in sys.path if p and os.path.isdir(p))
    return env


def _read_json(path: str) -> Optional[Dict[str, Any]]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _tail(path: str, chars: int = 2000) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - chars))
            return f.read().decode("utf-8", "replace").strip()
    except OSError:
        return ""


def run_index_subprocess(codebase_dir: str, max_depth: int, resolution: Optional[str],
                         on_progress: Optional[Callable[[int, int, int], None]] = None,
                         timeout_s: Optional[float] = None) -> Dict[str, Any]:
    """Index ``codebase_dir`` in a child process and return its result dict.
    Blocks (not on the event loop: the caller is the indexing thread).
    Raises IndexWorkerTimeout or IndexWorkerError."""
    timeout_s = default_timeout_s() if timeout_s is None else timeout_s
    with tempfile.TemporaryDirectory(prefix="ziya-ast-index-") as work:
        spec = {"codebase_dir": codebase_dir, "max_depth": int(max_depth),
                "resolution": resolution or "medium",
                "progress_path": os.path.join(work, "progress.json"),
                "result_path": os.path.join(work, "result.json")}
        spec_path = os.path.join(work, "spec.json")
        with open(spec_path, "w", encoding="utf-8") as f:
            json.dump(spec, f)
        log_path = os.path.join(work, "worker.log")
        try:
            with open(log_path, "wb") as log:
                proc = subprocess.Popen(
                    [sys.executable, "-m", _MODULE, spec_path], cwd=work, env=_child_env(),
                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    close_fds=True,
                    creationflags=(subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0))
        except OSError as e:
            raise IndexWorkerError(f"could not start the index worker: {e}") from e
        deadline = time.monotonic() + timeout_s
        last = None

        def report() -> None:
            nonlocal last
            p = _read_json(spec["progress_path"])
            if p and p != last and on_progress is not None:
                last = p
                try:
                    on_progress(int(p.get("processed", 0)), int(p.get("total", 0)),
                                int(p.get("percentage", 0)))
                except Exception:  # noqa: BLE001 -- progress is cosmetic
                    pass

        try:
            while True:
                try:
                    code = proc.wait(timeout=POLL_S)
                    break
                except subprocess.TimeoutExpired:
                    report()
                    if time.monotonic() > deadline:
                        raise IndexWorkerTimeout(
                            f"AST index worker ran past {timeout_s:.0f}s and was stopped")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        report()
        result = _read_json(spec["result_path"])
        if code != 0 or result is None:
            raise IndexWorkerError(f"AST index worker exited {code}: {_tail(log_path)[-500:]}")
        return result


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    with open(argv[0], "r", encoding="utf-8") as f:
        spec = json.load(f)
    if hasattr(os, "nice"):
        try:
            os.nice(CHILD_NICE)
        except OSError:
            pass
    from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer

    def on_progress(processed: int, total: int, percentage: int) -> None:
        tmp = spec["progress_path"] + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"processed": processed, "total": total, "percentage": percentage}, f)
        os.replace(tmp, spec["progress_path"])

    enhancer = ZiyaASTEnhancer(ast_resolution=spec.get("resolution") or "medium")
    result = enhancer.process_codebase(spec["codebase_dir"], None, int(spec["max_depth"]),
                                       on_progress=on_progress, build_context=False)
    out = {"files_processed": int(result.get("files_processed", 0)),
           "skipped": bool(result.get("skipped"))}
    with open(spec["result_path"], "w", encoding="utf-8") as f:
        json.dump(out, f)
    return 0


if __name__ == "__main__":
    sys.exit(main())
