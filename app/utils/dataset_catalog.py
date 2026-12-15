"""SQLite index of the dataset store (design/dataset-reuse.md §6).

The per-dataset ``meta.json`` files stay the record.  This index is derived
from them and exists so that listing and searching do not read every one:
with 16,198 datasets a listing took 5 to 13 s and returned 10.7 MB; the same
filters here take milliseconds and return one page.

* ``index_meta`` / ``remove`` are called by ``dataset_store`` on every
  ``meta.json`` write and every drop.
* ``reconcile`` compares the store's directories with the index (one
  ``scandir`` and one ``stat`` per dataset), so records written by another
  process or an older Ziya appear, and deleted ones go, without any hook.
* The file can be deleted at any time: it is rebuilt on the next use.  The
  schema version is in the file name, so two Ziya versions sharing a store
  each keep their own.

Nothing here raises into a dataset write: a failed index update is logged
and repaired by the next reconcile.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.utils.logging_utils import logger

CATALOG_DIR = ".catalog"
CATALOG_FILE = "catalog.v1.sqlite"
RECONCILE_MIN_S = 5.0
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
COLUMNS_HEAD = 12
MAX_NAME_CHARS = 200          # what a listing shows of a name or label
KINDS = ("file", "job", "records", "analyze", "keyed")

_WORD_RE = re.compile(r"[a-z0-9]+")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS datasets (
  id TEXT PRIMARY KEY, project_key TEXT, project_root TEXT, name TEXT, label TEXT,
  label_text TEXT, kind TEXT, storage TEXT, keyed INTEGER, conversation_id TEXT, run_id TEXT,
  created_at REAL, updated_at REAL, row_count INTEGER, n_columns INTEGER, columns_head TEXT,
  path TEXT, key TEXT, time_col TEXT, entity_col TEXT, state TEXT,
  meta_mtime_ns INTEGER, meta_size INTEGER);
CREATE INDEX IF NOT EXISTS datasets_project ON datasets (project_key, created_at);
CREATE INDEX IF NOT EXISTS datasets_conversation ON datasets (conversation_id);
CREATE TABLE IF NOT EXISTS dataset_columns (
  id TEXT NOT NULL, name TEXT NOT NULL, PRIMARY KEY (id, name)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS dataset_columns_name ON dataset_columns (name);
"""

_COLS = ("id", "project_key", "project_root", "name", "label", "label_text", "kind", "storage",
         "keyed", "conversation_id", "run_id", "created_at", "updated_at", "row_count",
         "n_columns", "columns_head", "path", "key", "time_col", "entity_col", "state",
         "meta_mtime_ns", "meta_size")

_guard = threading.RLock()
# catalogue path -> (monotonic time, store-root mtime_ns) of the last reconcile
_reconciled: Dict[str, Tuple[float, int]] = {}
_project_keys: Dict[str, Optional[str]] = {}


class CatalogError(Exception):
    """The index could not be read even after a rebuild."""


# --------------------------------------------------------------------------- #
# Paths and connections
# --------------------------------------------------------------------------- #

def catalog_path() -> Path:
    from app.utils.dataset_store import store_root
    d = store_root() / CATALOG_DIR
    d.mkdir(mode=0o700, exist_ok=True)
    return d / CATALOG_FILE


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(str(path), timeout=5.0)
    con.execute("PRAGMA busy_timeout=5000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(_SCHEMA)
    return con


def _discard(path: Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(str(path) + suffix)
        except OSError:
            pass
    with _guard:
        _reconciled.pop(str(path), None)


# --------------------------------------------------------------------------- #
# Rows
# --------------------------------------------------------------------------- #

def words(text: Any) -> List[str]:
    """Lower-case words of a label or name, punctuation ignored."""
    return _WORD_RE.findall(str(text or "").lower())


def kind_of(meta: Dict[str, Any]) -> str:
    """One of ``KINDS``.  A keyed dataset is ``keyed`` whatever made it."""
    if meta.get("storage") == "keyed":
        return "keyed"
    kind = (meta.get("source") or {}).get("kind")
    if kind == "csv_text":
        return "records"
    return kind if kind in KINDS else "file"


def project_key_of(project_root: Any) -> Optional[str]:
    """The project key of a record's ``project_root`` (cached per process)."""
    if not project_root:
        return None
    root = str(project_root)
    with _guard:
        if root in _project_keys:
            return _project_keys[root]
    try:
        from app.utils.entity_sets import project_key
        key: Optional[str] = project_key(root)
    except Exception:  # noqa: BLE001 -- a record with an odd root is still listed
        key = None
    with _guard:
        if len(_project_keys) > 4096:
            _project_keys.clear()
        _project_keys[root] = key
    return key


def _row(meta: Dict[str, Any], mtime_ns: int, size: int) -> Tuple[Tuple[Any, ...], List[str]]:
    cols = [str(c.get("name")) for c in (meta.get("columns") or [])
            if isinstance(c, dict) and c.get("name") is not None]
    source = meta.get("source") if isinstance(meta.get("source"), dict) else {}
    name, label = meta.get("name"), meta.get("label")
    key = meta.get("key")
    values = {
        "id": meta["id"],
        "project_key": meta.get("project_key") or project_key_of(meta.get("project_root")),
        "project_root": meta.get("project_root"),
        "name": None if name is None else str(name),
        "label": None if label is None else str(label),
        "label_text": " " + " ".join(words(label) + words(name)) + " ",
        "kind": kind_of(meta),
        "storage": meta.get("storage"),
        "keyed": 1 if meta.get("storage") == "keyed" else 0,
        "conversation_id": meta.get("conversation_id"),
        "run_id": (meta.get("owner") or {}).get("run_id") if isinstance(meta.get("owner"), dict) else None,
        "created_at": meta.get("created_at"),
        "updated_at": meta.get("updated_at") or meta.get("created_at"),
        "row_count": meta.get("row_count"),
        "n_columns": len(cols),
        "columns_head": json.dumps(cols[:COLUMNS_HEAD], ensure_ascii=False),
        "path": source.get("path"),
        "key": json.dumps(key, ensure_ascii=False) if isinstance(key, list) else None,
        "time_col": meta.get("time_col"),
        "entity_col": meta.get("entity_col"),
        "state": meta.get("state"),
        "meta_mtime_ns": int(mtime_ns),
        "meta_size": int(size),
    }
    return tuple(values[c] for c in _COLS), sorted({c.lower() for c in cols})


def _upsert(con: sqlite3.Connection, meta: Dict[str, Any], mtime_ns: int, size: int) -> None:
    row, cols = _row(meta, mtime_ns, size)
    con.execute(f"INSERT OR REPLACE INTO datasets ({', '.join(_COLS)}) "
                f"VALUES ({', '.join('?' * len(_COLS))})", row)
    con.execute("DELETE FROM dataset_columns WHERE id = ?", (meta["id"],))
    con.executemany("INSERT OR IGNORE INTO dataset_columns (id, name) VALUES (?, ?)",
                    [(meta["id"], c) for c in cols])


def _own_change(path: Path) -> None:
    """This process just added or removed a dataset directory and indexed
    the change itself: do not let the store root's new mtime send the next
    listing through a full reconcile (0.6 s at 16,000 datasets)."""
    try:
        from app.utils.dataset_store import store_root
        root_mtime = os.stat(store_root()).st_mtime_ns
    except OSError:
        return
    with _guard:
        last = _reconciled.get(str(path))
        if last is not None:
            _reconciled[str(path)] = (last[0], root_mtime)


def index_meta(meta: Dict[str, Any]) -> None:
    """Index one record that was just written.  Never raises."""
    try:
        from app.utils.dataset_store import store_root
        st = os.stat(store_root() / meta["id"] / "meta.json")
        path = catalog_path()
        con = _connect(path)
        try:
            with con:
                _upsert(con, meta, st.st_mtime_ns, st.st_size)
        finally:
            con.close()
        _own_change(path)
    except Exception as e:  # noqa: BLE001 -- the next reconcile repairs it
        logger.debug(f"dataset_catalog: index of {meta.get('id')} skipped: {e}")


def remove(dataset_id: str) -> None:
    """Drop one record from the index.  Never raises."""
    try:
        path = catalog_path()
        con = _connect(path)
        try:
            with con:
                con.execute("DELETE FROM datasets WHERE id = ?", (dataset_id,))
                con.execute("DELETE FROM dataset_columns WHERE id = ?", (dataset_id,))
        finally:
            con.close()
        _own_change(path)
    except Exception as e:  # noqa: BLE001
        logger.debug(f"dataset_catalog: removal of {dataset_id} skipped: {e}")


# --------------------------------------------------------------------------- #
# Reconcile
# --------------------------------------------------------------------------- #

def reconcile(force: bool = False) -> Dict[str, int]:
    """Bring the index in line with the store's directories.

    Skipped when the last pass was under ``RECONCILE_MIN_S`` ago and no
    dataset directory was added or removed since (the store root's mtime).
    A record rewritten in place by another process is seen at the next
    unskipped pass.
    """
    from app.utils.dataset_store import is_valid_dataset_id, store_root
    root = store_root()
    path = catalog_path()
    root_mtime = os.stat(root).st_mtime_ns
    now = time.monotonic()
    with _guard:
        last = _reconciled.get(str(path))
    if (not force and last is not None and path.is_file()
            and now - last[0] < RECONCILE_MIN_S and last[1] == root_mtime):
        return {"indexed": 0, "removed": 0, "skipped": 1}
    con = _connect(path)
    try:
        known = {r[0]: (r[1], r[2]) for r in
                 con.execute("SELECT id, meta_mtime_ns, meta_size FROM datasets")}
        seen = set()
        changed: List[Tuple[str, os.stat_result]] = []
        with os.scandir(root) as it:
            for entry in it:
                if not is_valid_dataset_id(entry.name):
                    continue
                try:
                    st = os.stat(os.path.join(entry.path, "meta.json"))
                except OSError:
                    continue
                seen.add(entry.name)
                if known.get(entry.name) != (st.st_mtime_ns, st.st_size):
                    changed.append((entry.name, st))
        indexed = 0
        with con:
            for dataset_id, st in changed:
                try:
                    meta = json.loads((root / dataset_id / "meta.json").read_text(encoding="utf-8"))
                    if not isinstance(meta, dict) or meta.get("id") != dataset_id:
                        raise ValueError("not a dataset record")
                    _upsert(con, meta, st.st_mtime_ns, st.st_size)
                    indexed += 1
                except (OSError, ValueError, TypeError, KeyError) as e:
                    # Unreadable: listed by nobody, as before this index.
                    seen.discard(dataset_id)
                    logger.debug(f"dataset_catalog: {dataset_id} not indexed: {e}")
            gone = [d for d in known if d not in seen]
            con.executemany("DELETE FROM datasets WHERE id = ?", [(d,) for d in gone])
            con.executemany("DELETE FROM dataset_columns WHERE id = ?", [(d,) for d in gone])
    finally:
        con.close()
    with _guard:
        _reconciled[str(path)] = (now, root_mtime)
    return {"indexed": indexed, "removed": len(gone), "skipped": 0}


def _with_rebuild(fn):
    """Run ``fn(con)``; on a damaged or vanished index rebuild once and retry."""
    path = catalog_path()
    for attempt in (0, 1):
        try:
            reconcile()
            con = _connect(path)
            try:
                return fn(con)
            finally:
                con.close()
        except sqlite3.DatabaseError as e:
            if attempt:
                raise CatalogError(f"dataset catalogue unreadable: {e}") from e
            logger.warning(f"dataset_catalog: rebuilding the index ({e})")
            _discard(path)


# --------------------------------------------------------------------------- #
# Queries
# --------------------------------------------------------------------------- #

def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _where(*, project_key: Optional[str], name_contains: Optional[str], label: Optional[str],
           columns: Optional[Sequence[str]], path_prefix: Optional[str], kind: Optional[str],
           conversation_id: Optional[str], include_unscoped: bool,
           since: Optional[float], kinds: Optional[Sequence[str]]) -> Tuple[str, List[Any]]:
    clauses: List[str] = []
    args: List[Any] = []
    if project_key:
        clauses.append("project_key = ?")
        args.append(project_key)
    if name_contains:
        clauses.append("lower(name) LIKE ? ESCAPE '\\'")
        args.append("%" + _like(str(name_contains).lower()) + "%")
    if label:
        ws = words(label)
        if ws:
            clauses.append("(" + " OR ".join("label_text LIKE ?" for _ in ws) + ")")
            args.extend(f"% {w} %" for w in ws)
        else:
            clauses.append("0")
    if columns:
        want = sorted({str(c).lower() for c in columns})
        clauses.append(
            "id IN (SELECT id FROM dataset_columns WHERE name IN ("
            + ", ".join("?" * len(want)) + ") GROUP BY id HAVING count(*) = ?)")
        args.extend(want)
        args.append(len(want))
    if path_prefix:
        clauses.append("path LIKE ? ESCAPE '\\'")
        args.append(_like(str(path_prefix)) + "%")
    if kind:
        clauses.append("kind = ?")
        args.append(kind)
    if kinds:
        clauses.append("kind IN (" + ", ".join("?" * len(kinds)) + ")")
        args.extend(kinds)
    if conversation_id:
        clauses.append("(conversation_id = ? OR conversation_id IS NULL)" if include_unscoped
                       else "conversation_id = ?")
        args.append(conversation_id)
    if since is not None:
        clauses.append("created_at >= ?")
        args.append(float(since))
    return (" WHERE " + " AND ".join(clauses)) if clauses else "", args


def _entry(r: sqlite3.Row) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "id": r["id"],
        "name": None if r["name"] is None else r["name"][:MAX_NAME_CHARS],
        "kind": r["kind"],
        "row_count": r["row_count"],
        "columns": json.loads(r["columns_head"] or "[]"),
        "n_columns": r["n_columns"],
        "created_at": r["created_at"],
        "conversation_id": r["conversation_id"],
    }
    if r["label"]:
        out["label"] = r["label"][:MAX_NAME_CHARS]
    if r["key"]:
        out["key"] = json.loads(r["key"])
    if r["state"]:
        out["state"] = r["state"]
    return out


def query(*, project_key: Optional[str] = None, name_contains: Optional[str] = None,
          label: Optional[str] = None, columns: Optional[Sequence[str]] = None,
          path_prefix: Optional[str] = None, kind: Optional[str] = None,
          conversation_id: Optional[str] = None, include_unscoped: bool = False,
          since: Optional[float] = None, kinds: Optional[Sequence[str]] = None,
          limit: Optional[int] = DEFAULT_LIMIT, offset: int = 0) -> Dict[str, Any]:
    """One page of datasets, newest first: ``{total, datasets}``.

    ``project_key`` None means every project.  ``label`` matches a dataset
    whose label or name shares a word with it.  ``columns`` must all be
    present.  ``since`` is an epoch time.  ``limit`` None means no limit
    (callers that page do not pass it).
    """
    if limit is not None:
        limit = max(0, min(int(limit), MAX_LIMIT))
    offset = max(0, int(offset or 0))
    where, args = _where(project_key=project_key, name_contains=name_contains, label=label,
                         columns=columns, path_prefix=path_prefix, kind=kind,
                         conversation_id=conversation_id, include_unscoped=include_unscoped,
                         since=since, kinds=kinds)

    def run(con: sqlite3.Connection) -> Dict[str, Any]:
        con.row_factory = sqlite3.Row
        total = con.execute("SELECT count(*) FROM datasets" + where, args).fetchone()[0]
        sql = "SELECT * FROM datasets" + where + " ORDER BY created_at DESC, id"
        page_args = list(args)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            page_args += [limit, offset]
        elif offset:
            sql += " LIMIT -1 OFFSET ?"
            page_args.append(offset)
        return {"total": total, "datasets": [_entry(r) for r in con.execute(sql, page_args)]}
    return _with_rebuild(run)


def ids(*, conversation_id: Optional[str] = None, include_unscoped: bool = True,
        project_key: Optional[str] = None) -> List[str]:
    """Every dataset id (optionally of one conversation), newest first."""
    where, args = _where(project_key=project_key, name_contains=None, label=None, columns=None,
                         path_prefix=None, kind=None, conversation_id=conversation_id,
                         include_unscoped=include_unscoped, since=None, kinds=None)
    return _with_rebuild(lambda con: [r[0] for r in con.execute(
        "SELECT id FROM datasets" + where + " ORDER BY created_at DESC, id", args)])


def _reset_for_tests() -> None:
    with _guard:
        _reconciled.clear()
        _project_keys.clear()
