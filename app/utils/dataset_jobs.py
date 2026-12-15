"""A job's declared outputs become datasets when it exits (design/dataset-reuse.md §9).

``register_outputs(job_meta, ...)`` works from the job's own record
(``job.json``) and nothing else, so the thread that reaps the job can call
it: no waiter and no request context are needed.  ``output_hint`` names
tabular files the job wrote and declared nowhere (v3-C7).
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

from app.utils.logging_utils import logger

TABULAR = {".parquet", ".csv", ".tsv", ".jsonl", ".ndjson", ".json"}
MAX_DIR_FILES = 50
MAX_SKIPPED_NAMES = 20
MAX_SIDECAR_BYTES = 1 << 20
HINT_PATHS = 5
HINT_MAX_S = 0.5
HINT_MAX_DIRS = 5000
_SKIP_DIRS = {".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
              ".tox", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".cache", ".ipynb_checkpoints"}
_ZIYA_STATE = {"jobs", "cache", "ledger", "outputs", "task-runs", "datasets"}
_SIDECAR_FIELDS = ("label", "time_col", "entity_col", "covers", "description", "producer")


def _appends_file(job_id: str) -> Path:
    from app.utils.dataset_store import store_root
    d = store_root() / ".job_appends"
    d.mkdir(exist_ok=True)
    return d / f"{job_id}.jsonl"


def record_append(job_id: Optional[str], path: str, dataset_name: str) -> None:
    """A job appended ``path`` to a keyed dataset over HTTP: its exit must not
    register the same rows a second time."""
    if not job_id:
        return
    try:
        with open(_appends_file(job_id), "a", encoding="utf-8") as f:
            f.write(json.dumps({"path": os.path.realpath(path), "dataset": dataset_name}) + "\n")
    except OSError as e:
        logger.debug(f"dataset_jobs: append of {path} by {job_id} not recorded: {e}")


def appended_paths(job_id: Optional[str]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not job_id:
        return out
    try:
        for line in _appends_file(job_id).read_text(encoding="utf-8").splitlines():
            try:
                rec = json.loads(line)
                out[rec["path"]] = rec["dataset"]
            except (ValueError, KeyError, TypeError):
                continue
    except OSError:
        pass
    return out


def _sidecar(path: Path, started_at: float) -> tuple:
    """``(fields, note)``: the sidecar's metadata, or why it was not used."""
    side = Path(str(path) + ".meta.json")
    if not os.path.lexists(side):
        return {}, None
    try:
        st = os.lstat(side)
    except OSError:
        return {}, None
    import stat as _stat
    if not _stat.S_ISREG(st.st_mode):
        return {}, f"{side.name}: not a regular file; ignored"
    if st.st_size > MAX_SIDECAR_BYTES:
        return {}, f"{side.name}: larger than 1 MB; ignored"
    if st.st_mtime < started_at:
        return {}, f"{side.name}: written before the job started; ignored"
    try:
        data = json.loads(side.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return {}, f"{side.name}: not JSON ({e}); ignored"
    if not isinstance(data, dict):
        return {}, f"{side.name}: not a JSON object; ignored"
    unknown = sorted(set(data) - set(_SIDECAR_FIELDS))
    note = (f"{side.name}: fields {unknown} ignored (a sidecar holds metadata only: "
            f"{', '.join(_SIDECAR_FIELDS)})") if unknown else None
    return {k: data[k] for k in _SIDECAR_FIELDS if k in data}, note


def _candidates(out: Path, skipped: List[Dict[str, Any]]) -> List[Path]:
    if out.is_file():
        return [out]
    if not out.is_dir():
        return []
    files = sorted(p for p in out.iterdir() if p.is_file() and not p.name.endswith(".meta.json"))
    tab = [p for p in files if p.suffix.lower() in TABULAR]
    rest = [p for p in files if p.suffix.lower() not in TABULAR]
    if rest:
        skipped.append({"path": str(out), "reason": f"{len(rest)} files in the directory are not a "
                        "tabular type", "names": [p.name for p in rest[:MAX_SKIPPED_NAMES]]})
    if len(tab) > MAX_DIR_FILES:
        skipped.append({"path": str(out), "reason": f"{len(tab) - MAX_DIR_FILES} tabular files beyond "
                        f"the first {MAX_DIR_FILES} were not registered",
                        "names": [p.name for p in tab[MAX_DIR_FILES:MAX_DIR_FILES + MAX_SKIPPED_NAMES]]})
    return tab[:MAX_DIR_FILES]


def register_outputs(job_meta: Dict[str, Any], *, exit_code: Any = None,
                     lost: bool = False) -> Dict[str, Any]:
    """Register each declared tabular output by reference.  Never raises."""
    from app.utils import dataset_refs as R
    datasets: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []
    notes: List[str] = []
    try:
        root = job_meta.get("dataset_root") or job_meta.get("project_root")
        started = float(job_meta.get("started_at") or 0)
        appended = appended_paths(job_meta.get("job_id"))
        owner = {k: v for k, v in (job_meta.get("owner") or {}).items() if v}
        for declared in job_meta.get("outputs") or []:
            out = Path(declared)
            for f in _candidates(out, skipped):
                real = os.path.realpath(f)
                if real in appended:
                    skipped.append({"path": str(f), "reason": f"appended to keyed dataset "
                                    f"{appended[real]!r} by the job; not registered again",
                                    "dataset": appended[real]})
                    continue
                if f.suffix.lower() not in TABULAR:
                    skipped.append({"path": str(f), "reason": "not a tabular file type; to read it, "
                                    "call dataset_register(path, format=...)"})
                    continue
                meta_fields, note = _sidecar(f, started)
                if note:
                    notes.append(note)
                try:
                    st = f.stat()
                    flags = {"written_before_job": True} if st.st_mtime < started else None
                    source = {"kind": "job", "job_id": job_meta.get("job_id"),
                              "command": job_meta.get("command"), "cwd": job_meta.get("cwd"),
                              "exit_code": "lost" if lost else exit_code}
                    rec = R.register(root, str(f), source=source,
                                     conversation_id=job_meta.get("conversation_id"), owner=owner,
                                     allowed_prefixes=[str(out)], flags=flags, **meta_fields)
                except Exception as e:  # noqa: BLE001 -- one output never stops the others
                    skipped.append({"path": str(f), "reason": f"{e}; to read it, call "
                                    "dataset_register(path, format=...)"})
                    continue
                datasets.append({"id": rec["id"], "name": rec["name"], "path": str(f),
                                 "row_count": rec["row_count"],
                                 "columns": [c["name"] for c in rec["columns"]][:12],
                                 **({"written_before_job": True} if flags else {})})
        out_rec: Dict[str, Any] = {"datasets": datasets, "outputs_skipped": skipped,
                                   "registration": "done"}
    except Exception as e:  # noqa: BLE001 -- the exit record must be written whatever happens
        logger.warning(f"dataset_jobs: registration of {job_meta.get('job_id')} failed: {e}")
        out_rec = {"datasets": datasets, "outputs_skipped": skipped, "registration": "failed",
                   "registration_error": str(e)}
    if notes:
        out_rec["sidecar_notes"] = notes
    return out_rec


def _other_job_outputs(job_meta: Dict[str, Any]) -> Set[str]:
    """Outputs declared by jobs of this project recent enough to matter."""
    out: Set[str] = set()
    root = job_meta.get("project_root")
    if not root:
        return out
    jobs = Path(root) / ".ziya" / "jobs"
    since = float(job_meta.get("started_at") or 0) - 86_400
    try:
        entries = sorted(jobs.iterdir(), key=lambda p: p.name)[-2000:]
    except OSError:
        return out
    for d in entries:
        try:
            if d.stat().st_mtime < since:
                continue
            meta = json.loads((d / "job.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        out.update(os.path.realpath(p) for p in meta.get("outputs") or [])
    return out


def _is_declared(real: str, declared: Iterable[str]) -> bool:
    return any(real == d or real.startswith(d.rstrip(os.sep) + os.sep) for d in declared)


HINT_COLUMNS_MAX_BYTES = 32 * 1024 * 1024


def _hint_columns(paths: List[str], root: str) -> Dict[str, List[str]]:
    """``{relpath: ["name TYPE", ...]}`` for hinted files up to 32 MB.

    Without the columns a model registered the file only to learn them
    (round-3 usability probe, .ziya/data-reuse/round3/usability.md: 2 of 2
    sonnet answers, "used dataset_register to read its schema").  Best
    effort: a file that cannot be read is left out.
    """
    out: Dict[str, List[str]] = {}
    try:
        from app.utils.dataset_io import connect, detect_format, inspect_file
    except Exception:  # noqa: BLE001 -- the hint stands without columns
        return out
    for p in paths:
        try:
            if os.path.getsize(p) == 0 or os.path.getsize(p) > HINT_COLUMNS_MAX_BYTES:
                continue
            con = connect()
            try:
                info = inspect_file(con, Path(p), detect_format(Path(p)))
            finally:
                con.close()
            cols = [f"{c['name']} {c['type']}" for c in info.get("columns") or []]
            if cols:
                out[os.path.relpath(p, root)] = cols
        except Exception as e:  # noqa: BLE001
            logger.debug(f"output_hint: no columns for {p}: {e}")
    return out


def output_hint(job_meta: Dict[str, Any], *, max_s: float = HINT_MAX_S,
                max_dirs: int = HINT_MAX_DIRS) -> Optional[Dict[str, Any]]:
    """Tabular files newer than the job's start under its working directory
    that no job declared: ``{paths, more, message}``, or None."""
    cwd = job_meta.get("cwd") or job_meta.get("project_root")
    if not cwd:
        return None
    started = float(job_meta.get("started_at") or 0)
    root = job_meta.get("project_root") or cwd
    declared = {os.path.realpath(p) for p in job_meta.get("outputs") or []} | _other_job_outputs(job_meta)
    deadline = time.monotonic() + max_s
    found: List[tuple] = []
    stack, seen_dirs, early = [cwd], 0, False
    while stack:
        if seen_dirs >= max_dirs or time.monotonic() > deadline:
            early = True
            break
        d = stack.pop()
        seen_dirs += 1
        try:
            with os.scandir(d) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name in _SKIP_DIRS or (os.path.basename(d) == ".ziya"
                                                        and e.name in _ZIYA_STATE):
                                continue
                            stack.append(e.path)
                        elif e.is_file(follow_symlinks=False) and \
                                os.path.splitext(e.name)[1].lower() in TABULAR and \
                                not e.name.endswith(".meta.json"):
                            mt = e.stat(follow_symlinks=False).st_mtime
                            if mt >= started and not _is_declared(os.path.realpath(e.path), declared):
                                found.append((mt, e.path))
                    except OSError:
                        continue
        except OSError:
            continue
    if not found:
        return None
    found.sort(reverse=True)
    paths = [os.path.relpath(p, root) for _m, p in found[:HINT_PATHS]]
    hint = {"paths": paths, "more": max(0, len(found) - HINT_PATHS),
            "message": "These tabular files were written by the job and declared nowhere. To make "
                       "them datasets, declare them in outputs next time; to read one now, pass "
                       "its path to analyze: analyze(sql=..., inputs={'t': '<path>'}). Their "
                       "columns are listed under columns."}
    columns = _hint_columns([p for _m, p in found[:HINT_PATHS]], root)
    if columns:
        hint["columns"] = columns
    if early:
        hint["stopped_early"] = True
    return hint
