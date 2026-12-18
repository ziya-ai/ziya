"""By-reference datasets: a file read where it lies (design/dataset-reuse.md §4).

Identity is (project, real path): ``<store>/refs/<project_key>/<sha256(real
path)[:32]>`` is created exclusively and holds the dataset id, so registering
a path again updates the one record (``version`` rises, covers are replaced).

Facts recorded at registration: real path, size, ``mtime_ns``, SHA-256,
format, columns and their types (detected over the whole file), row count.
Every later read passes those types, so a value late in the file cannot
change a type or fail a query.  Nothing is copied; dropping the dataset
removes the record only.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app.utils import dataset_covers as dc
from app.utils.dataset_io import (DatasetIOError, check_path, column_stats, connect, detect_format,
                                  inspect_file, qident, relation_select, rows_as_dicts)
from app.utils.logging_utils import logger

MAX_CONVERSATIONS = 20
IDENTITY_WAIT_S = 1.0


class RefError(DatasetIOError):
    """A by-reference registration or read that was refused."""


def _store():
    from app.utils import dataset_store as ds
    return ds


def _identity_path(pk: str, real: str) -> Path:
    h = hashlib.sha256(real.encode("utf-8", "surrogatepass")).hexdigest()[:32]
    return _store().store_root() / "refs" / pk / h


def _claim_identity(ident: Path, did: str) -> Tuple[str, bool]:
    """Make ``ident`` hold ``did`` if no one holds it yet.  Returns the id it
    holds and whether this call wrote it.

    The id is written to a private file that is then hard-linked to
    ``ident``: the link fails if ``ident`` exists, and a reader never sees
    the file without its id.  (Created empty and then filled, a second
    registration of the path could read '' in between.)"""
    tmp = ident.with_name(f".{ident.name}.{os.getpid()}.{secrets.token_hex(4)}")
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(did)
        try:
            os.link(tmp, ident)
            return did, True
        except FileExistsError:
            pass
        except OSError:
            # No hard links on this filesystem: exclusive create, as before.
            try:
                fd2 = os.open(ident, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd2, "w", encoding="utf-8") as f:
                    f.write(did)
                return did, True
            except FileExistsError:
                pass
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    # Held by another registration.  One made without a hard link (above, or
    # an older server sharing the store) may not have written its id yet.
    deadline = time.monotonic() + IDENTITY_WAIT_S
    while True:
        held = ident.read_text(encoding="utf-8").strip()
        if held or time.monotonic() >= deadline:
            return held, False
        time.sleep(0.01)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_facts(real: Path, fmt: Optional[str] = None) -> Dict[str, Any]:
    """Format, columns with their types and statistics, row count, the first
    rows, size, mtime and hash of a file, in two passes over it (one DuckDB
    scan, one hash).

    Types are detected over the whole file (``dataset_io.inspect_file``).  A
    text file DuckDB refuses is retried once with ``strict_mode=false`` and
    ``comment='#'``, and that read is kept only if it found the file's real
    header; a file that still cannot be read is refused.
    """
    import duckdb
    f = detect_format(real, fmt)
    st = os.stat(real)
    if st.st_size == 0:
        raise RefError("unreadable_file", f"{real.name} is empty.")
    con = connect()
    try:
        info = inspect_file(con, real, f)
        if f == "json" and not info["columns"]:
            raise RefError("unreadable_file", f"{real.name} is not an array of objects.")
        try:
            stats = column_stats(con, relation_select(real, f, info["columns"], info["lenient"]),
                                 info["columns"])
        except duckdb.Error as e:
            raise RefError("unreadable_file", f"Could not parse {real.name} as {f}: "
                           f"{str(e).splitlines()[0]}.") from None
    except DatasetIOError as e:
        raise RefError(e.code, str(e)) from None
    finally:
        con.close()
    return {"format": f, "lenient": info["lenient"], "columns": info["columns"],
            "row_count": stats["row_count"], "head": stats["head"],
            "size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": _sha256(real)}


def source_sql(meta: Dict[str, Any], real: Path) -> str:
    """The ``SELECT`` that reads the file with its recorded types."""
    reader = meta.get("reader") or {}
    return relation_select(real, reader.get("format"), meta.get("columns") or [],
                           bool(reader.get("lenient")))


def _facts_fields(facts: Dict[str, Any], path: str) -> Dict[str, Any]:
    """The record's fields that come from reading the file."""
    return {"row_count": facts["row_count"], "columns": facts["columns"], "head": facts["head"],
            "reader": {"format": facts["format"], "lenient": facts["lenient"]},
            "file": {"path": path, "size": facts["size"], "mtime_ns": facts["mtime_ns"],
                     "sha256": facts["sha256"]},
            "sha256": facts["sha256"]}


def resolve_file(meta: Dict[str, Any]) -> Path:
    """The file, if it is still the regular file that was registered."""
    rec = (meta.get("file") or {}).get("path")
    if not rec:
        raise RefError("unreadable_file", f"Dataset {meta.get('id')} records no file.")
    real = os.path.realpath(rec)
    if real != rec:
        raise RefError("path_refused", f"{rec} now resolves to {real}; register it again.")
    if not os.path.isfile(real):
        raise RefError("unreadable_file", f"The file of dataset {meta.get('id')} is gone: {rec}.")
    return Path(real)


def register(project_root: Any, path: Any, *, name: Optional[str] = None,
             format: Optional[str] = None, label: Optional[str] = None,
             time_col: Optional[str] = None, entity_col: Optional[str] = None,
             covers: Any = None, description: Optional[str] = None,
             producer: Optional[Dict[str, Any]] = None, source: Optional[Dict[str, Any]] = None,
             conversation_id: Optional[str] = None, owner: Optional[Dict[str, Any]] = None,
             allowed_prefixes: Iterable[str] = (), now_us: Optional[int] = None,
             flags: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Register ``path`` by reference, or update its record.  Returns the record."""
    from app.utils import dataset_keyed as K
    from app.utils.entity_sets import project_key
    ds = _store()
    real = check_path(path, str(project_root) if project_root else None, allowed_prefixes)
    facts = read_facts(real, format)
    names = [c["name"] for c in facts["columns"]]
    for fname, col in (("time_col", time_col), ("entity_col", entity_col)):
        if col is not None and col not in names:
            raise RefError("bad_definition", f"{fname} {col!r} is not a column of {real.name} "
                                             f"(columns: {', '.join(names[:30])}).")
    texts = K._texts(label, description, producer)
    now_us = int(time.time() * 1_000_000) if now_us is None else int(now_us)
    try:
        cover_list = dc.normalize_covers(covers, now_us=now_us, has_time=bool(time_col),
                                         has_entities=bool(entity_col))
    except dc.CoverError as e:
        raise RefError(e.code, str(e)) from None
    pk = project_key(project_root)
    ident = _identity_path(pk, str(real))
    ident.parent.mkdir(parents=True, exist_ok=True)
    did, created = _claim_identity(ident, ds.new_dataset_id())
    if not created:
        created = not (ds.store_root() / did / "meta.json").is_file()
    ddir = ds.store_root() / did
    ddir.mkdir(parents=True, exist_ok=True)
    old: Dict[str, Any] = {}
    if not created:
        try:
            old = ds.load_meta(did)
        except ds.DatasetError:
            old = {}
    convs = [c for c in (old.get("conversations") or []) if c and c != conversation_id]
    if conversation_id:
        convs = [conversation_id] + convs
    now = time.time()
    meta: Dict[str, Any] = {
        "id": did, "name": name or old.get("name") or real.name, "storage": "ref",
        "source": dict(source or {"kind": "file"}, path=str(real)),
        "project_root": str(project_root) if project_root else None, "project_key": pk,
        "conversation_id": conversation_id or old.get("conversation_id"),
        "conversations": convs[:MAX_CONVERSATIONS], "owner": dict(owner or {}),
        "created_at": old.get("created_at") or now, "updated_at": now,
        "version": int(old.get("version") or 0) + 1, "state": "ok",
        **_facts_fields(facts, str(real)),
        "time_col": time_col, "entity_col": entity_col,
        "covers": [c.as_dict() for c in cover_list],
        **{k: old[k] for k in ("label", "description", "producer") if k in old}, **texts,
    }
    if facts["lenient"]:
        meta["read_note"] = ("read with strict_mode=false and comment='#': the file has lines "
                             "DuckDB's strict CSV reader refuses")
    if flags:
        meta.update(flags)
    if time_col:
        meta["row_time_range"] = _time_range(meta, real, time_col)
    ds._write_meta(did, meta)
    return meta


def _time_range(meta: Dict[str, Any], real: Path, col: str) -> Optional[List[str]]:
    con = connect()
    try:
        lo, hi = con.execute(f"SELECT min(TRY_CAST({qident(col)} AS TIMESTAMP)), "
                             f"max(TRY_CAST({qident(col)} AS TIMESTAMP)) FROM "
                             f"({source_sql(meta, real)})").fetchone()
    except Exception as e:  # noqa: BLE001 -- the range is a convenience
        logger.debug(f"dataset_refs: no time range for {real.name}: {e}")
        return None
    finally:
        con.close()
    if lo is None:
        return None
    return [lo.isoformat() + "Z", hi.isoformat() + "Z"]


def refresh(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Check the file; a changed size or mtime re-reads its facts and drops
    its covers (``state: changed``); a missing file is ``state: missing``."""
    ds = _store()
    rec = (meta.get("file") or {}).get("path")
    try:
        st = os.stat(rec) if rec else None
    except OSError:
        st = None
    if st is None:
        if meta.get("state") != "missing":
            meta = dict(meta, state="missing")
            ds._write_meta(meta["id"], meta)
        return meta
    f = meta.get("file") or {}
    if st.st_size == f.get("size") and st.st_mtime_ns == f.get("mtime_ns"):
        if meta.get("state") == "missing":
            meta = dict(meta, state="ok")
            ds._write_meta(meta["id"], meta)
        return meta
    facts = read_facts(Path(rec), (meta.get("reader") or {}).get("format"))
    meta = dict(meta, state="changed", version=int(meta.get("version") or 1) + 1,
                updated_at=time.time(), covers=[], **_facts_fields(facts, rec))
    ds._write_meta(meta["id"], meta)
    return meta


def coverage_of(meta: Dict[str, Any]) -> dc.Coverage:
    """The record's covers as coverage (declared by the writer; nothing is
    enforced against the file's rows)."""
    cov = dc.Coverage()
    for raw in meta.get("covers") or []:
        try:
            c = dc.normalize_cover({k: v for k, v in raw.items() if k in ("t0", "t1", "entities",
                                                                          "provisional")},
                                   now_us=None, has_time=bool(meta.get("time_col")),
                                   has_entities=bool(meta.get("entity_col")))
            cov.apply(c)
        except dc.CoverError:
            continue
    return cov


def view_sql(meta: Dict[str, Any]) -> Tuple[str, List[Path]]:
    meta = refresh(meta)
    real = resolve_file(meta)
    return source_sql(meta, real), [real]


def for_input(project_root: Any, path: Any, *, conversation_id: Optional[str] = None,
              format: Optional[str] = None) -> Dict[str, Any]:
    """The by-reference dataset of a file passed to ``analyze`` or
    ``dataset_register`` by path: the existing record when there is one (a
    stat, and a re-read only if the file changed), else a new one.  So a
    file used a thousand times is read once, not ingested a thousand times.
    The caller has already checked that ``path`` may be read."""
    meta = find_by_path(project_root, path)
    if meta is not None:
        meta = refresh(meta)
        if meta.get("state") != "missing":
            return meta
    real = os.path.realpath(os.fspath(path))
    return register(project_root, real, conversation_id=conversation_id, format=format,
                    allowed_prefixes=[real])


def read_rows(meta: Dict[str, Any], *, limit: int, offset: int = 0,
              columns: Optional[List[str]] = None) -> Tuple[List[str], List[Dict[str, Any]]]:
    have = [c["name"] for c in meta.get("columns") or []]
    if columns:
        bad = [c for c in columns if c not in have]
        if bad:
            raise RefError("bad_request", f"Unknown columns: {bad}. Available: {have}")
    sql, _files = view_sql(meta)
    sel = ", ".join(qident(c) for c in (columns or have))
    con = connect()
    try:
        cur = con.execute(f"SELECT {sel} FROM ({sql}) LIMIT {int(limit)} OFFSET {int(offset)}")
        return list(columns or have), rows_as_dicts(cur)
    finally:
        con.close()


def find_by_path(project_root: Any, path: Any) -> Optional[Dict[str, Any]]:
    """The by-reference dataset of this project for ``path``, if any."""
    from app.utils.entity_sets import project_key
    try:
        real = os.path.realpath(os.fspath(path))
        did = _identity_path(project_key(project_root), real).read_text(encoding="utf-8").strip()
        meta = _store().load_meta(did)
    except Exception:  # noqa: BLE001 -- unknown
        return None
    return meta if meta.get("storage") == "ref" else None


def drop(meta: Dict[str, Any]) -> None:
    """Remove the record and its identity; never the file."""
    try:
        ident = _identity_path(meta.get("project_key") or "", (meta.get("file") or {}).get("path") or "")
        if ident.is_file() and ident.read_text(encoding="utf-8").strip() == meta.get("id"):
            ident.unlink()
    except OSError:
        pass


def describe_extra(meta: Dict[str, Any]) -> Dict[str, Any]:
    out = {k: meta.get(k) for k in ("label", "time_col", "entity_col", "state", "version")
           if meta.get(k) is not None}
    if meta.get("covers"):
        out["covers"] = meta["covers"]
    if meta.get("row_time_range"):
        out["row_time_range"] = meta["row_time_range"]
    return out


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
