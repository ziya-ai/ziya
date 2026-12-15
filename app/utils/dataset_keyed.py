"""Keyed datasets: a table that grows by appends (design/dataset-reuse.md §5, §7, §8).

A keyed dataset has a project-unique ``name`` and a ``key``.  Each append
carries the rows of one fetch and, normally, covers: what the writer asked
its source for.  A write with a cover replaces the stored rows inside the
cover with the batch's rows; rows outside every cover are stored by key and
not covered.  Three guards refuse the destructive mistakes:

* ``cover_would_remove``: a cover holds an (entity, partition) with stored
  rows and the batch has no row there (``remove_absent`` naming that place,
  in the cover's shape, overrides);
* ``conflicts_with_cover``: a row outside this write's covers would add or
  change a row where coverage is final;
* ``similar_dataset``: creating a dataset beside one with the same key and
  columns that holds part of the same window (``new_dataset: true``).

Storage under ``<store>/<id>/``: ``parts/<partition>.<n>.parquet``,
``coverage.<n>.json`` and ``meta.json``; renaming ``meta.json`` commits rows,
file list and coverage together.  Writers hold ``.lock``; readers take no
lock.  The name is claimed by creating ``<store>/names/<project_key>/<name>``
exclusively.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from app.utils import dataset_covers as dc
from app.utils.dataset_io import (DatasetIOError, canonical_type, check_path, connect,
                                  decimal_scale, describe_columns, detect_format, is_ns_timestamp,
                                  inspect_file, is_out_of_space, is_wide_int, is_zoned_timestamp,
                                  json_value, qident, qlit, reader_sql, relation_select,
                                  rows_as_dicts, vega_type)
from app.utils.logging_utils import logger

NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
PARTITIONS = ("utc_day", "utc_month", "utc_year", "none")
_PART_FMT = {"utc_day": "%Y-%m-%d", "utc_month": "%Y-%m", "utc_year": "%Y"}
MAX_KEY_COLUMNS = 16
MAX_COLUMNS = 2000
MAX_COLUMN_NAME = 128
MAX_LABEL = 200
MAX_DESCRIPTION = 2000
MAX_PRODUCER_BYTES = 16 * 1024
MAX_EXAMPLES = 5
RETIRE_AFTER_S = 15 * 60
TRASH_KEEP_S = 7 * 86_400
CLAIM_STALE_S = 60.0
ACQUIRE_TIMEOUT_S = 60.0
MAX_PARTITIONS_LISTED = 1000
_TWO53 = 1 << 53
_RESERVED = {
    "all", "analyze", "and", "any", "as", "asc", "at", "between", "by", "case", "cast", "check",
    "collate", "column", "constraint", "create", "cross", "default", "desc", "distinct", "do",
    "else", "end", "except", "false", "fetch", "for", "foreign", "from", "full", "grant", "group",
    "having", "in", "inner", "intersect", "into", "is", "join", "lateral", "left", "like", "limit",
    "natural", "not", "null", "offset", "on", "only", "or", "order", "outer", "pivot", "primary",
    "qualify", "references", "returning", "right", "select", "semi", "anti", "table", "then",
    "to", "true", "union", "unique", "unpivot", "using", "values", "when", "where", "window",
    "with", "range", "generate_series", "unnest",
}
_DEVICE_NAMES = {"con", "prn", "aux", "nul"} | {f"com{i}" for i in range(1, 10)} | {
    f"lpt{i}" for i in range(1, 10)}

# HTTP status of each refusal (design/dataset-reuse.md §11).
STATUS = {
    "unknown_dataset": 404, "unknown_entity_set": 404, "path_refused": 403,
    "columns_differ": 409, "definition_differs": 409, "cover_would_remove": 409,
    "conflicts_with_cover": 409, "similar_dataset": 409, "too_large": 413,
}


class KeyedError(Exception):
    """A refused call; nothing changed.  ``code`` is §11's; ``status`` its HTTP status."""

    def __init__(self, code: str, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.code = code
        self.status = STATUS.get(code, 400)
        self.details = details or {}

    def as_dict(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {"code": self.code, "message": str(self)}
        out.update(self.details)
        return out


# --------------------------------------------------------------------------- #
# Names, paths, records
# --------------------------------------------------------------------------- #

def _store():
    from app.utils import dataset_store as ds
    return ds


def project_key(project_root: Any) -> str:
    from app.utils.entity_sets import project_key as pk
    return pk(project_root)


def check_name(name: Any) -> str:
    """A keyed dataset name usable bare after ``FROM``; else ``bad_name``."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        raise KeyedError("bad_name", f"name {name!r} must be lower-case letters, digits and _, "
                                     "start with a letter, at most 64 characters (orders_daily).")
    if re.match(r"^ds_[0-9a-f]{16}$", name):
        raise KeyedError("bad_name", f"name {name!r} has the shape of a dataset id; choose a "
                                     "name that says what the table holds.")
    if name in _RESERVED or name in _DEVICE_NAMES:
        raise KeyedError("bad_name", f"name {name!r} is an SQL keyword or a reserved name; it "
                                     f"could not be used after FROM. Try {name}_rows.")
    return name


def _usable_in_sql(name: str) -> bool:
    """Tried in DuckDB and in the analyze guard's parser."""
    try:
        con = connect()
        try:
            con.execute(f"CREATE TEMP VIEW {name} AS SELECT 1 AS x")
            con.execute(f"SELECT * FROM {name}").fetchall()
        finally:
            con.close()
        from app.utils.analytics.guard import check_sql
        check_sql(f"SELECT * FROM {name}", [name])
        return True
    except Exception:  # noqa: BLE001 -- any failure means the name is not usable bare
        return False


def _claim_path(pk: str, name: str) -> Path:
    return _store().store_root() / "names" / pk / name


def _read_claim(path: Path) -> Optional[str]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return text if _store().is_valid_dataset_id(text) else None


def _write_claim_exclusive(path: Path, dataset_id: str) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(dataset_id)
    return True


def _replace_claim(path: Path, dataset_id: str) -> None:
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}")
    tmp.write_text(dataset_id, encoding="utf-8")
    os.replace(tmp, path)


def _load_meta(ddir: Path) -> Optional[Dict[str, Any]]:
    try:
        meta = json.loads((ddir / "meta.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) and meta.get("storage") == "keyed" else None


def find(project_root: Any, name: str) -> Optional[Dict[str, Any]]:
    """The record of the keyed dataset ``name`` in this project, or None."""
    if not isinstance(name, str) or not NAME_RE.match(name):
        return None
    did = _read_claim(_claim_path(project_key(project_root), name))
    if not did:
        return None
    meta = _load_meta(_store().store_root() / did)
    return meta if meta and meta.get("name") == name else None


def names(project_root: Any) -> List[str]:
    """Names of this project's keyed datasets."""
    d = _store().store_root() / "names" / project_key(project_root)
    try:
        return sorted(p.name for p in d.iterdir() if NAME_RE.match(p.name))
    except OSError:
        return []


class _Lock:
    def __init__(self, ddir: Path):
        from app.utils.file_locking import lock_exclusive
        self.f = open(ddir / ".lock", "a+")
        lock_exclusive(self.f)

    def release(self) -> None:
        from app.utils.file_locking import unlock
        try:
            unlock(self.f)
        finally:
            self.f.close()


def _acquire(pk: str, name: str, may_create: bool) -> Tuple[Optional[str], Optional[_Lock], bool]:
    """``(id, lock, created)``.  ``(None, None, False)`` when the name is unknown
    and ``may_create`` is false.  The lock is held on return."""
    ds = _store()
    claim = _claim_path(pk, name)
    deadline = time.monotonic() + ACQUIRE_TIMEOUT_S
    while True:
        did = _read_claim(claim)
        if did is None:
            if not may_create:
                return None, None, False
            did = ds.new_dataset_id()
            if _write_claim_exclusive(claim, did):
                ddir = ds.store_root() / did
                ddir.mkdir(parents=True, exist_ok=False)
                return did, _Lock(ddir), True
            continue
        ddir = ds.store_root() / did
        if ddir.is_dir():
            lock = _Lock(ddir)
            if _load_meta(ddir) is not None:
                return did, lock, False
            lock.release()
        try:
            age = time.time() - claim.stat().st_mtime
        except OSError:
            age = 0.0
        if may_create and _read_claim(claim) == did and age > CLAIM_STALE_S:
            # Its creator died before the first commit: take the name over.
            new_id = ds.new_dataset_id()
            _replace_claim(claim, new_id)
            ndir = ds.store_root() / new_id
            ndir.mkdir(parents=True, exist_ok=False)
            lock = _Lock(ndir)
            if _read_claim(claim) == new_id:
                shutil.rmtree(ddir, ignore_errors=True)
                return new_id, lock, True
            lock.release()
            shutil.rmtree(ndir, ignore_errors=True)
            continue
        if time.monotonic() > deadline:
            raise KeyedError("bad_request", f"Dataset {name!r} is being created by another "
                                            "writer that has not finished; try again.")
        time.sleep(0.05)


# --------------------------------------------------------------------------- #
# Definition
# --------------------------------------------------------------------------- #

def _definition(key: Any, time_col: Any, entity_col: Any, partition: Any) -> Optional[Dict[str, Any]]:
    """The definition fields a call sent (None when it sent none)."""
    if key is None and time_col is None and entity_col is None and partition is None:
        return None
    out: Dict[str, Any] = {}
    if key is not None:
        if isinstance(key, str):
            key = [key]
        if (not isinstance(key, (list, tuple)) or not key or len(key) > MAX_KEY_COLUMNS
                or any(not isinstance(k, str) or not k for k in key) or len(set(key)) != len(key)):
            raise KeyedError("bad_definition", f"key must be a list of 1 to {MAX_KEY_COLUMNS} "
                                               "distinct column names that identify a row.")
        out["key"] = list(key)
    for fname, v in (("time_col", time_col), ("entity_col", entity_col)):
        if v is not None:
            if not isinstance(v, str) or not v:
                raise KeyedError("bad_definition", f"{fname} must be a column name.")
            out[fname] = v
    if partition is not None:
        if partition not in PARTITIONS:
            raise KeyedError("bad_definition", f"partition must be one of {', '.join(PARTITIONS)}.")
        out["partition"] = partition
    return out


def _complete_definition(d: Dict[str, Any]) -> Dict[str, Any]:
    key, t, e = d.get("key"), d.get("time_col"), d.get("entity_col")
    if not key:
        raise KeyedError("bad_definition", "A new keyed dataset needs key: the columns that "
                                           "identify a row.")
    if e and e not in key:
        raise KeyedError("bad_definition", f"entity_col {e!r} must be one of the key columns, so "
                                           f"a fetch for one entity never replaces another's row. "
                                           f"Send key {key + [e]!r}.")
    part = d.get("partition") or ("utc_day" if t and t in key else "none")
    if part != "none" and not t:
        raise KeyedError("bad_definition", "partition by time needs a time_col.")
    if part != "none" and t not in key:
        raise KeyedError("bad_definition", f"partition {part} needs time_col {t!r} in the key; "
                                           "a row would move between partitions when its time "
                                           "changes. Use partition none, or add it to the key.")
    return {"key": list(key), "time_col": t, "entity_col": e, "partition": part}


def _check_same(meta: Dict[str, Any], sent: Optional[Dict[str, Any]]) -> None:
    if not sent:
        return
    diffs = [f"{k}: stored {meta.get(k)!r}, sent {v!r}" for k, v in sent.items() if meta.get(k) != v]
    if diffs:
        raise KeyedError("definition_differs", f"Dataset {meta['name']!r} exists with another "
                         f"definition ({'; '.join(diffs)}). Send its definition, or none, or "
                         "choose another name.", {"definition": _def_of(meta)})


def _def_of(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {k: meta.get(k) for k in ("key", "time_col", "entity_col", "partition")}


def _texts(label: Any, description: Any, producer: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if label is not None:
        if not isinstance(label, str) or len(label) > MAX_LABEL:
            raise KeyedError("bad_request", f"label must be text of at most {MAX_LABEL} characters.")
        out["label"] = label
    if description is not None:
        if not isinstance(description, str) or len(description) > MAX_DESCRIPTION:
            raise KeyedError("bad_request", f"description must be text of at most "
                                            f"{MAX_DESCRIPTION} characters.")
        out["description"] = description
    if producer is not None:
        if not isinstance(producer, dict) or len(json.dumps(producer, default=str)) > MAX_PRODUCER_BYTES:
            raise KeyedError("bad_request", "producer must be an object of at most 16 KB.")
        out["producer"] = json.loads(json.dumps(producer, default=str))
    return out


# --------------------------------------------------------------------------- #
# Reading a batch
# --------------------------------------------------------------------------- #

def _read_batch(con, tmp: Path, *, path: Optional[Path], records: Any, fmt: Optional[str],
                force_text: Iterable[str], time_col: Optional[str] = None) -> Optional[List[List[str]]]:
    """Load the batch into temp table ``raw``; its ``[[name, type]]``, or None
    when the batch has no rows (whatever its shape).

    ``force_text`` columns are read as text, so ``007`` stays ``007``.  A
    ``time_col`` that is not a date is read as text too and converted here,
    under UTC, so an offset is applied and a value with no zone is known to
    have none (DuckDB's JSON reader applies offsets but says nothing).
    """
    import duckdb
    if records is not None:
        if not isinstance(records, list) or any(not isinstance(r, dict) for r in records):
            raise KeyedError("bad_request", "records must be a list of objects.")
        if not records:
            return None
        path = tmp / "records.jsonl"
        with open(path, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, default=str, ensure_ascii=False) + "\n")
        fmt = "jsonl"
    if path is None:
        return None
    try:
        fmt = detect_format(path, fmt)
    except DatasetIOError as e:
        raise KeyedError(e.code, str(e)) from None
    if path.stat().st_size == 0:
        return None
    # The store's one way to read a file (dataset_io.inspect_file): types over
    # the whole file, CSV null strings, JSON scalars as text, the lenient
    # retry only with the real header.  Then this batch's own overrides.
    try:
        info = inspect_file(con, path, fmt)
    except DatasetIOError as e:
        raise KeyedError(e.code, str(e)) from None
    except duckdb.Error as e:
        if is_out_of_space(e):
            raise KeyedError("too_large", "The batch does not fit the store's temporary "
                                          "space. Split the batch by partition.") from None
        raise KeyedError("unreadable_file", f"{path.name} could not be read as {fmt}: "
                         f"{str(e).splitlines()[0]}") from None
    want = set(force_text)
    if time_col:
        want |= {c["name"] for c in info["columns"] if c["name"] == time_col
                 and (c.get("read_type") or c["type"]).upper() != "DATE"}
    for c in info["columns"]:
        if c["name"] in want and (c.get("read_type") or c["type"]).upper() != "VARCHAR":
            c["type"] = c["read_type"] = "VARCHAR"
    try:
        con.execute("CREATE TEMP TABLE raw AS "
                    + relation_select(path, fmt, info["columns"], info["lenient"]))
    except duckdb.Error as e:
        if is_out_of_space(e):
            raise KeyedError("too_large", "The batch does not fit the store's temporary "
                                          "space. Split the batch by partition.") from None
        raise KeyedError("unreadable_file", f"{path.name} could not be read as {fmt}: "
                         f"{str(e).splitlines()[0]}") from None
    if "__index_level_0__" in [c for c, _ in describe_columns(con, "raw")]:
        con.execute('ALTER TABLE raw DROP COLUMN "__index_level_0__"')
    if con.execute("SELECT count(*) FROM raw").fetchone()[0] == 0:
        return None
    cols = describe_columns(con, "raw")
    if len(cols) > MAX_COLUMNS or any(len(c) > MAX_COLUMN_NAME for c, _ in cols):
        raise KeyedError("bad_request", f"A batch may have at most {MAX_COLUMNS} columns of at "
                                        f"most {MAX_COLUMN_NAME} characters each.")
    return cols


def _examples(con, sql: str) -> List[Dict[str, Any]]:
    return rows_as_dicts(con.execute(sql), MAX_EXAMPLES)


def _bad_count(con, sql: str) -> int:
    return int(con.execute(sql).fetchone()[0] or 0)


def _plan_columns(con, raw_cols: List[List[str]], stored: List[Dict[str, Any]], d: Dict[str, Any],
                  add_columns: bool) -> Tuple[List[Dict[str, Any]], Dict[str, str], Dict[str, Any]]:
    """``(columns to store, {name: SELECT expression over raw}, notes)``.

    The first batch with rows fixes the columns; a type is fixed at the
    column's first non-NULL value.  Refuses with ``columns_differ``.
    """
    t_col, e_col = d.get("time_col"), d.get("entity_col")
    incoming: Dict[str, Tuple[str, Optional[str]]] = {}
    exprs: Dict[str, str] = {}
    notes: Dict[str, Any] = {}
    for name, typ in raw_cols:
        q = qident(name)
        canon = canonical_type(typ)
        if name == e_col:
            canon, expr = "VARCHAR", f"CAST({q} AS VARCHAR)"
        elif name == t_col:
            if canon == "VARCHAR":
                bad = _bad_count(con, f"SELECT count(*) FROM raw WHERE {q} IS NOT NULL "
                                      f"AND TRY_CAST({q} AS TIMESTAMPTZ) IS NULL")
                if bad:
                    ex = _examples(con, f"SELECT {q} FROM raw WHERE {q} IS NOT NULL AND "
                                        f"TRY_CAST({q} AS TIMESTAMPTZ) IS NULL")
                    raise KeyedError("bad_time_value", f"{bad:,} values of time_col {name!r} are "
                                     "not times (ISO 8601, 2026-01-01T09:00:00Z).", {"examples": ex})
                canon, expr = "TIMESTAMP", f"CAST(CAST({q} AS TIMESTAMPTZ) AS TIMESTAMP)"
                notes["naive_times"] = _bad_count(
                    con, f"SELECT count(*) FROM raw WHERE {q} IS NOT NULL AND length({q}) > 10 "
                         f"AND NOT regexp_matches({q}, '([Zz]|[+-][0-9]{{2}}(:?[0-9]{{2}})?)$')") > 0
            elif canon in ("BIGINT", "DOUBLE") or (canon or "").startswith("DECIMAL"):
                raise KeyedError("bad_time_value", f"time_col {name!r} holds numbers. Convert them "
                                 "before sending: seconds since 1970 with to_timestamp(x), "
                                 "milliseconds with epoch_ms(x), or datetime.fromtimestamp(x, "
                                 "timezone.utc) in Python.")
            elif canon not in ("TIMESTAMP", "DATE"):
                raise KeyedError("bad_time_value", f"time_col {name!r} is {typ}; it must hold "
                                                   "timestamps or dates.")
            else:
                expr = f"CAST({q} AS {canon})"
                notes["naive_times"] = canon == "TIMESTAMP" and not is_zoned_timestamp(typ)
        else:
            expr = q if canon is None else f"CAST({q} AS {canon})"
        if canon == "TIMESTAMP" and is_ns_timestamp(typ):
            bad = _bad_count(con, f"SELECT count(*) FROM raw WHERE epoch_ns({q}) % 1000 <> 0")
            if bad:
                raise KeyedError("bad_time_value", f"{bad:,} values of {name!r} have nanoseconds; "
                                 "the store keeps microseconds. Round them first.")
        if canon == "TIMESTAMP":
            src = expr
            bad = _bad_count(con, f"SELECT count(*) FROM raw WHERE {src} IS NOT NULL AND "
                                  f"CASE WHEN isinf({src}) THEN true "
                                  f"ELSE year({src}) NOT BETWEEN 1 AND 9999 END")
            if bad:
                raise KeyedError("bad_time_value", f"{bad:,} values of {name!r} are infinite or "
                                                   "outside the years 0001 to 9999.")
        if canon == "BIGINT" and is_wide_int(typ):
            bad = _bad_count(con, f"SELECT count(*) FROM raw WHERE TRY_CAST({q} AS BIGINT) IS NULL "
                                  f"AND {q} IS NOT NULL")
            if bad:
                raise KeyedError("bad_request", f"{bad:,} values of {name!r} do not fit a 64-bit "
                                                "integer. Send them as text.")
        incoming[name] = (typ, canon)
        exprs[name] = expr

    if not stored:
        cols = [{"name": n, "type": c} for n, (_t, c) in incoming.items()]
        return cols, exprs, notes

    by_name = {c["name"]: c for c in stored}
    diffs: List[Dict[str, Any]] = []
    out: List[Dict[str, Any]] = []
    for col in stored:
        n, st = col["name"], col.get("type")
        if n not in incoming:
            diffs.append({"column": n, "stored": st, "sent": None,
                          "fix": f"add {n!r} to the batch (NULL where unknown)"})
            continue
        typ, canon = incoming[n]
        new_type = st
        if canon is None:
            exprs[n] = f"CAST({qident(n)} AS {st or 'VARCHAR'})"
        elif st is None:
            new_type = canon
        elif canon == st:
            pass
        elif st == "DOUBLE" and (canon == "BIGINT" or canon.startswith("DECIMAL")):
            if canon == "BIGINT" and _bad_count(
                    con, f"SELECT count(*) FROM raw WHERE abs(CAST({qident(n)} AS HUGEINT)) > {_TWO53}"):
                diffs.append({"column": n, "stored": st, "sent": typ, "fix": "integers beyond "
                              "2^53 change when stored as DOUBLE; send them in a new text column"})
                continue
            exprs[n] = f"CAST({qident(n)} AS DOUBLE)"
        elif st.startswith("DECIMAL") and canon.startswith("DECIMAL") and \
                (decimal_scale(canon) or 0) <= (decimal_scale(st) or 0):
            exprs[n] = f"CAST({qident(n)} AS {st})"
        else:
            fix = (f"CAST({n} AS BIGINT) if every value is whole" if st == "BIGINT"
                   and canon == "DOUBLE" else f"CAST({n} AS {st})")
            diffs.append({"column": n, "stored": st, "sent": typ, "fix": fix})
            continue
        out.append({"name": n, "type": new_type})
    extra = [n for n in incoming if n not in by_name]
    if extra and not add_columns:
        diffs += [{"column": n, "stored": None, "sent": incoming[n][0],
                   "fix": "repeat with add_columns: true, or drop it from the batch"} for n in extra]
    if diffs:
        lines = "; ".join(f"{x['column']}: stored {x['stored'] or 'absent'}, sent "
                          f"{x['sent'] or 'absent'} ({x['fix']})" for x in diffs[:20])
        msg = f"The batch's columns differ from the dataset's: {lines}."
        if extra and not add_columns:
            msg += (" To add the column (it will be NULL in the rows already stored), repeat the "
                    "call with add_columns: true. To leave it out, drop it from the batch.")
        raise KeyedError("columns_differ", msg, {"differences": diffs})
    out += [{"name": n, "type": incoming[n][1]} for n in extra]
    return out, exprs, notes


# --------------------------------------------------------------------------- #
# Parts and views
# --------------------------------------------------------------------------- #

def _part_select(ddir: Path, part: Dict[str, Any], columns: List[Dict[str, Any]]) -> str:
    have = {n for n, _t in part.get("schema") or []}
    sel = []
    for c in columns:
        t = c.get("type") or "VARCHAR"
        src = f"CAST({qident(c['name'])} AS {t})" if c["name"] in have else f"CAST(NULL AS {t})"
        sel.append(f"{src} AS {qident(c['name'])}")
    return f"SELECT {', '.join(sel)} FROM read_parquet({qlit(str(ddir / part['file']))})"


def view_sql(meta: Dict[str, Any]) -> Tuple[str, List[Path]]:
    """``(SELECT over the current partition files, the files)``, each column
    cast to its stored type; an empty SELECT for a dataset with no rows."""
    ds = _store()
    ddir = Path(os.path.realpath(ds.store_root() / meta["id"]))
    columns = meta.get("columns") or []
    parts = sorted((meta.get("parts") or {}).items())
    if not columns:
        raise KeyedError("unknown_dataset", f"Dataset {meta.get('name')!r} has had no batch with "
                                            "rows yet, so it has no columns.")
    if not parts:
        sel = ", ".join(f"CAST(NULL AS {c.get('type') or 'VARCHAR'}) AS {qident(c['name'])}"
                        for c in columns)
        return f"SELECT {sel} WHERE false", []
    sql = " UNION ALL ".join(_part_select(ddir, p, columns) for _k, p in parts)
    return sql, [ddir / p["file"] for _k, p in parts]


def _install_covers(con, covers: List[dc.Cover], table: str = "cv") -> None:
    """Covers as tables ``<table>`` and ``<table>e``: ``cv`` for the write's
    covers, ``rv`` for the places ``remove_absent`` names."""
    con.execute(f"CREATE TEMP TABLE {table} (ci INTEGER, t0 BIGINT, t1 BIGINT, all_e BOOLEAN)")
    con.execute(f"CREATE TEMP TABLE {table}e (ci INTEGER, e VARCHAR)")
    if covers:
        con.executemany(f"INSERT INTO {table} VALUES (?, ?, ?, ?)",
                        [(i, c.t0, c.t1, c.entities is None) for i, c in enumerate(covers)])
        ents = [(i, e) for i, c in enumerate(covers) for e in (c.entities or ())]
        if ents:
            con.executemany(f"INSERT INTO {table}e VALUES (?, ?)", ents)


_INSIDE = ("EXISTS (SELECT 1 FROM cv WHERE {x}.__t >= cv.t0 AND {x}.__t < cv.t1 AND (cv.all_e "
           "OR EXISTS (SELECT 1 FROM cve WHERE cve.ci = cv.ci AND cve.e = {x}.__e)))")
# The same test against the places remove_absent names (tables rv, rve).
_INSIDE_ABSENT = _INSIDE.replace("cve", "rve").replace("cv", "rv")
# Cells a cover_would_remove refusal turns into a remove_absent value to send.
MAX_ABSENT_SUGGESTION = 1000


def _absent_covers(raw: Any, **kwargs: Any) -> List[dc.Cover]:
    """``remove_absent`` as covers: the places the writer says its source
    returned nothing for.  Raises ``KeyedError``.

    It was a flag.  A model set it on every append (round 3: 4 of 4 scripts
    of one model), and with a cover wider than the fetch it then removed the
    rows of entities that were never fetched again.  Naming the place cannot
    be done out of habit, and a place the batch has rows for is refused.
    """
    if raw is None or raw is False:
        return []
    if raw is True:
        raise KeyedError(
            "bad_remove_absent", "remove_absent takes the places the source returned nothing for, "
            "in the cover's shape ({t0, t1, entities}, or a list of them), not true. Stored rows "
            "are removed only there, so a cover wider than the fetch cannot remove rows that were "
            "not fetched again. Nothing was stored.")
    try:
        return dc.normalize_covers(raw, **kwargs)
    except dc.CoverError as e:
        raise KeyedError("bad_remove_absent", "remove_absent has the shape of a cover. As a cover, "
                                              f"it is refused: {e}") from None


def _part_window(d: Dict[str, Any], pkey: str, covers: List[dc.Cover]) -> Tuple[int, int]:
    """[t0, t1) in microseconds of partition ``pkey``; for an unpartitioned
    dataset, the span of the write's covers."""
    import datetime as _dt
    part = d.get("partition")
    if part not in _PART_FMT:
        return min(c.t0 for c in covers), max(c.t1 for c in covers)
    y, m, day = (int(x) for x in (pkey.split("-") + ["1", "1"])[:3])
    start = _dt.datetime(y, m, day, tzinfo=_dt.timezone.utc)
    if part == "utc_day":
        end = start + _dt.timedelta(days=1)
    elif part == "utc_month":
        end = start.replace(year=y + (m == 12), month=m % 12 + 1)
    else:
        end = start.replace(year=y + 1)
    epoch = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)
    us = _dt.timedelta(microseconds=1)
    return (start - epoch) // us, (end - epoch) // us


def _absent_suggestion(d: Dict[str, Any], covers: List[dc.Cover],
                       cells: Dict[str, List[str]]) -> List[Dict[str, Any]]:
    """The ``remove_absent`` value that names exactly ``cells``."""
    out: List[Dict[str, Any]] = []
    for pkey in sorted(cells):
        item: Dict[str, Any] = {}
        if d.get("time_col"):
            t0, t1 = _part_window(d, pkey, covers)
            item.update(t0=dc.format_time(t0), t1=dc.format_time(t1))
        if d.get("entity_col"):
            item["entities"] = sorted(cells[pkey])
        out.append(item)
    return out


def _helpers(d: Dict[str, Any]) -> str:
    t, e, part = d.get("time_col"), d.get("entity_col"), d.get("partition")
    ts = f"CAST({qident(t)} AS TIMESTAMP)" if t else None
    p = f"strftime({ts}, {qlit(_PART_FMT[part])})" if part in _PART_FMT else "'all'"
    return (f"{p} AS __p, {('epoch_us(' + ts + ')') if ts else '0'} AS __t, "
            f"{qident(e) if e else chr(39) * 2} AS __e")


def _install_final(con, cov: dc.Coverage) -> None:
    con.execute("CREATE TEMP TABLE fin (e VARCHAR, t0 BIGINT, t1 BIGINT, star BOOLEAN)")
    con.execute("CREATE TEMP TABLE named (e VARCHAR)")
    rows = [(None, s, t, True) for s, t in cov.star]
    named = sorted(set(cov.final) | set(cov.prov))
    for e in named:
        rows += [(e, s, t, False) for s, t in cov.final_for(e)]
    if rows:
        con.executemany("INSERT INTO fin VALUES (?, ?, ?, ?)", rows)
    if named:
        con.executemany("INSERT INTO named VALUES (?)", [(e,) for e in named])


# --------------------------------------------------------------------------- #
# Append
# --------------------------------------------------------------------------- #

def _entity_resolver(project_root: Any, resolved: List[str]) -> Callable[[str], Sequence[Any]]:
    def resolve(ref: str) -> Sequence[Any]:
        from app.utils import entity_sets as es
        try:
            n, v = es.parse_name_or_ref(ref)
            rec = es.get(project_root, n, v)
        except es.EntitySetError as e:
            raise KeyedError("unknown_entity_set", str(e)) from None
        resolved.append(f"@{rec['name']}@v{rec['version']}")
        return rec["ids"]
    return resolve


def _unknown(name: str) -> KeyedError:
    return KeyedError("unknown_dataset", f"No keyed dataset named {name!r} in this project. If "
                      "the table should exist, find its name with dataset_search (by columns or by "
                      "words of its label) and append to that. Send key only to create a new table.")


def append(project_root: Any, name: str, *, path: Any = None, records: Any = None,
           format: Optional[str] = None, cover: Any = None, remove_absent: Any = None,
           add_columns: bool = False, new_dataset: bool = False, key: Any = None,
           time_col: Any = None, entity_col: Any = None, partition: Any = None,
           label: Any = None, description: Any = None, producer: Any = None,
           conversation_id: Optional[str] = None, owner: Optional[Dict[str, Any]] = None,
           allowed_prefixes: Iterable[str] = (), now_us: Optional[int] = None,
           via: str = "tool") -> Dict[str, Any]:
    """Add one batch (a file ``path`` or ``records``) to keyed dataset ``name``,
    creating it when the call sends a ``key``.  Raises ``KeyedError``."""
    name = check_name(name)
    if path is not None and records is not None:
        raise KeyedError("bad_request", "Send path or records, not both.")
    sent = _definition(key, time_col, entity_col, partition)
    texts = _texts(label, description, producer)
    batch_path = None
    if path is not None:
        try:
            batch_path = check_path(path, str(project_root) if project_root else None, allowed_prefixes)
        except DatasetIOError as e:
            raise KeyedError(e.code, str(e)) from None
    now_us = int(time.time() * 1_000_000) if now_us is None else int(now_us)
    pk = project_key(project_root)
    may_create = bool(sent and sent.get("key"))
    if may_create:
        _complete_definition(sent)          # refuse a bad definition before claiming the name
    did, lock, created = _acquire(pk, name, may_create)
    if did is None:
        raise _unknown(name)
    ds = _store()
    ddir = ds.store_root() / did
    try:
        if created and not _usable_in_sql(name):
            raise KeyedError("bad_name", f"name {name!r} cannot be used bare after FROM in "
                                         f"analyze; try {name}_rows.")
        meta = _load_meta(ddir)
        if meta is None:
            d = _complete_definition(sent)
            meta = {"id": did, "name": name, "storage": "keyed", "source": {"kind": "keyed"},
                    "keyed_version": 1, "project_root": str(project_root), "project_key": pk,
                    "conversation_id": conversation_id, "owner": dict(owner or {}),
                    "created_at": time.time(), "row_count": 0, "columns": [], **d,
                    "commit": 0, "coverage_file": None, "parts": {}, "retired": []}
        else:
            _check_same(meta, sent)
        reply = _write(meta, ddir, created=created, batch_path=batch_path, records=records,
                       fmt=format, cover=cover, remove_absent=remove_absent,
                       add_columns=bool(add_columns), new_dataset=bool(new_dataset), texts=texts,
                       project_root=project_root, conversation_id=conversation_id,
                       owner=owner, now_us=now_us, via=via)
    except BaseException:
        if created:
            if _read_claim(_claim_path(pk, name)) == did:
                _claim_path(pk, name).unlink(missing_ok=True)
            shutil.rmtree(ddir, ignore_errors=True)
        raise
    finally:
        lock.release()
    return reply


def _write(meta: Dict[str, Any], ddir: Path, *, created: bool, batch_path: Optional[Path],
           records: Any, fmt: Optional[str], cover: Any, remove_absent: Any, add_columns: bool,
           new_dataset: bool, texts: Dict[str, Any], project_root: Any,
           conversation_id: Optional[str], owner: Optional[Dict[str, Any]], now_us: int,
           via: str) -> Dict[str, Any]:
    import duckdb
    d = _def_of(meta)
    keys = d["key"]
    resolved_sets: List[str] = []
    try:
        covers = dc.normalize_covers(cover, now_us=now_us, has_time=bool(d["time_col"]),
                                     has_entities=bool(d["entity_col"]),
                                     resolve_set=_entity_resolver(project_root, resolved_sets))
    except dc.CoverError as e:
        raise KeyedError(e.code, str(e)) from None
    absent = _absent_covers(remove_absent, now_us=now_us, has_time=bool(d["time_col"]),
                            has_entities=bool(d["entity_col"]),
                            resolve_set=_entity_resolver(project_root, resolved_sets))
    cov_before = _coverage(ddir, meta)
    cov_after = dc.Coverage.from_json(cov_before.to_json())
    try:
        for c in covers:
            cov_after.apply(c)
    except dc.CoverError as e:
        raise KeyedError(e.code, str(e)) from None

    tmp = _store().store_root() / ".tmp" / uuid.uuid4().hex
    tmp.mkdir(parents=True, exist_ok=True)
    con = connect(tmp)
    try:
        stored_cols = list(meta.get("columns") or [])
        force_text = {d["entity_col"]} | {c["name"] for c in stored_cols if c.get("type") == "VARCHAR"}
        raw_cols = _read_batch(con, tmp, path=batch_path, records=records, fmt=fmt,
                               force_text={x for x in force_text if x}, time_col=d["time_col"])
        new_cols, notes = stored_cols, {}
        if raw_cols is not None:
            new_cols, exprs, notes = _plan_columns(con, raw_cols, stored_cols, d, add_columns)
            _check_definition_columns(d, new_cols)
            sel = ", ".join(f"{exprs.get(c['name'], 'NULL')} AS {qident(c['name'])}" for c in new_cols)
            con.execute(f"CREATE TEMP TABLE b0 AS SELECT {sel} FROM raw")
            con.execute(f"CREATE TEMP TABLE b AS SELECT *, {_helpers(d)} FROM b0")
            _row_rules(con, d, notes)
        else:
            empty = ", ".join(f"CAST(NULL AS {c.get('type') or 'VARCHAR'}) AS {qident(c['name'])}"
                              for c in stored_cols) or "NULL AS __none"
            con.execute(f"CREATE TEMP TABLE b0 AS SELECT {empty} WHERE false")
            if stored_cols:
                con.execute(f"CREATE TEMP TABLE b AS SELECT *, {_helpers(d)} FROM b0")
            else:
                con.execute("CREATE TEMP TABLE b AS SELECT ''::VARCHAR AS __p, 0::BIGINT AS __t, "
                            "''::VARCHAR AS __e WHERE false")
        _install_covers(con, covers)
        con.execute(f"ALTER TABLE b ADD COLUMN __in BOOLEAN")
        con.execute(f"UPDATE b SET __in = {_INSIDE.format(x='b')}")
        _install_covers(con, absent, "rv")
        if absent:
            n = con.execute(
                f"SELECT count(*) FROM b WHERE {_INSIDE_ABSENT.format(x='b')}").fetchone()[0]
            if n:
                raise KeyedError(
                    "bad_remove_absent", f"remove_absent names a place this batch has {int(n):,} "
                    "row(s) for. It is only for the parts of a cover the source returned nothing "
                    "for: leave out every place the batch has rows for. Nothing was stored.")
        if created and not new_dataset:
            _check_similar(con, meta, new_cols, covers, cov_after)
        result = _merge(con, ddir, meta, d, new_cols, covers, cov_before, bool(absent), now_us)
    except duckdb.Error as e:
        if is_out_of_space(e):
            raise KeyedError("too_large", "The batch does not fit the store's temporary space. "
                                          "Split the batch by partition.") from None
        raise
    finally:
        con.close()
        shutil.rmtree(tmp, ignore_errors=True)

    cov_changed = cov_after.to_json() != cov_before.to_json()
    text_changed = any(meta.get(k) != v for k, v in texts.items())
    cols_changed = [(c["name"], c.get("type")) for c in new_cols] != \
        [(c["name"], c.get("type")) for c in stored_cols]
    changed = created or bool(result["rows_changed"]) or cov_changed or text_changed or cols_changed
    if changed:
        _commit(meta, ddir, result, new_cols, cov_after if cov_changed or created else None,
                texts, conversation_id, owner, via, covers)
    reply = {
        "id": meta["id"], "name": meta["name"], "created": created, "changed": changed,
        "rows_in": result["rows_in"], "rows_added": result["rows_added"],
        "rows_replaced": result["rows_replaced"], "rows_unchanged": result["rows_unchanged"],
        "rows_removed": result["rows_removed"], "rows_outside_cover": result["rows_outside_cover"],
        "row_count": meta["row_count"], "covers": [c.as_dict() for c in covers],
        "commit": meta["commit"], "read_with": meta["name"],
    }
    if resolved_sets:
        reply["entity_sets"] = resolved_sets
    if result["rows_outside_cover"] and covers:
        reply["note"] = (f"{result['rows_outside_cover']:,} rows lie outside every cover: stored by "
                         "key, not covered (a window is [t0, t1), so a row at t1 is outside).")
    return reply


def _check_definition_columns(d: Dict[str, Any], cols: List[Dict[str, Any]]) -> None:
    types = {c["name"]: c.get("type") for c in cols}
    for k in d["key"]:
        if k not in types:
            raise KeyedError("bad_definition", f"key column {k!r} is not in the batch "
                                               f"(columns: {', '.join(list(types)[:30])}).")
        if types[k] == "DOUBLE":
            raise KeyedError("bad_definition", f"key column {k!r} is a float, which compares "
                             "unequal after rounding; use an integer or text column.")
    for fname in ("time_col", "entity_col"):
        c = d.get(fname)
        if c and c not in types:
            raise KeyedError("bad_definition", f"{fname} {c!r} is not in the batch.")


def _row_rules(con, d: Dict[str, Any], notes: Dict[str, Any]) -> None:
    must = list(dict.fromkeys(d["key"] + [x for x in (d["time_col"], d["entity_col"]) if x]))
    cond = " OR ".join(f"{qident(c)} IS NULL" for c in must)
    n = _bad_count(con, f"SELECT count(*) FROM b0 WHERE {cond}")
    if n:
        raise KeyedError("null_key", f"{n:,} rows have NULL in {', '.join(must)}; every row needs "
                         "its key, time and entity.", {"examples": _examples(con, f"SELECT * FROM b0 WHERE {cond}")})
    kl = ", ".join(qident(k) for k in d["key"])
    dup = con.execute(
        f"SELECT count(*), count(*) FILTER (WHERE n_distinct > 1) FROM (SELECT {kl}, count(*) AS n, "
        f"count(DISTINCT b0) AS n_distinct FROM b0 GROUP BY {kl} HAVING count(*) > 1)").fetchone()
    if dup and dup[0]:
        repeated, differ = int(dup[0]), int(dup[1])
        msg = (f"{repeated:,} keys occur more than once in the batch: {repeated - differ:,} are "
               f"identical repeats and {differ:,} differ in other columns. Identical repeats can be "
               "dropped. Rows that differ need a decision: do not keep one of them at random.")
        if notes.get("naive_times"):
            msg += (" The times have no zone: if they are local times, the hour at the end of "
                    "daylight saving repeats; convert them to UTC.")
        ex = _examples(con, f"SELECT b0.* FROM b0 JOIN (SELECT {kl} FROM b0 GROUP BY {kl} HAVING "
                            f"count(DISTINCT b0) > 1) USING ({kl}) ORDER BY {kl}")
        raise KeyedError("duplicate_key", msg, {"examples": ex})


def _check_similar(con, meta: Dict[str, Any], cols: List[Dict[str, Any]], covers: List[dc.Cover],
                   cov_after: dc.Coverage) -> None:
    """Refuse a second dataset beside one with the same key and columns that
    holds part of the same window.  Entities are not compared: a table that
    holds the window for other entities is where these entities' rows belong."""
    if not cols:
        return
    from app.utils import dataset_catalog
    pk = meta["project_key"]
    want_cols = sorted(c["name"] for c in cols)
    if covers:
        mine = dc.union((), tuple(sorted((c.t0, c.t1) for c in covers)))
    elif meta.get("time_col"):
        lo, hi = con.execute("SELECT min(__t), max(__t) FROM b").fetchone()
        mine = ((int(lo), int(hi) + 1),) if lo is not None else ()
    else:
        mine = (dc.EVER,)
    try:
        hits = dataset_catalog.query(project_key=pk, kind="keyed", columns=want_cols, limit=None)
    except Exception as e:  # noqa: BLE001 -- the index never blocks a write
        logger.debug(f"dataset_keyed: similar check skipped: {e}")
        return
    for h in hits.get("datasets") or []:
        if h.get("id") == meta["id"]:
            continue
        other = _load_meta(_store().store_root() / h["id"])
        if not other or _def_of(other)["key"] != meta["key"] or \
                other.get("time_col") != meta.get("time_col") or \
                other.get("entity_col") != meta.get("entity_col") or \
                sorted(c["name"] for c in other.get("columns") or []) != want_cols:
            continue
        oc = _coverage(_store().store_root() / other["id"], other)
        held: dc.Intervals = dc.union(oc.star, oc.prov_star)
        for iv in set(oc.final.values()) | set(oc.prov.values()):
            held = dc.union(held, iv)
        for p in (other.get("parts") or {}).values():
            if p.get("t_min_us") is not None:
                held = dc.union(held, ((p["t_min_us"], p["t_max_us"] + 1),))
            elif p.get("row_count"):
                held = dc.union(held, (dc.EVER,))
        if dc.intersect(mine, held):
            raise KeyedError("similar_dataset", f"Dataset {other['name']!r} ({other['id']}) has the "
                             "same key and columns and already holds part of this window. Append to "
                             f"{other['name']!r}, or repeat with new_dataset: true if this is a "
                             "different table.", {"dataset": {"id": other["id"], "name": other["name"]}})


def _touched(con, meta: Dict[str, Any], covers: List[dc.Cover]) -> List[str]:
    parts = set(r[0] for r in con.execute("SELECT DISTINCT __p FROM b").fetchall())
    for pkey, p in (meta.get("parts") or {}).items():
        if pkey in parts or not covers:
            continue
        lo, hi = p.get("t_min_us"), p.get("t_max_us")
        if lo is None or any(c.t0 <= hi and lo < c.t1 for c in covers):
            parts.add(pkey)
    return sorted(parts)


def _merge(con, ddir: Path, meta: Dict[str, Any], d: Dict[str, Any], cols: List[Dict[str, Any]],
           covers: List[dc.Cover], cov_before: dc.Coverage, has_absent: bool,
           now_us: int) -> Dict[str, Any]:
    """Counts and guards over every touched partition, then the new partition
    contents in temp tables ``np_<i>``.  Writes no file.

    ``has_absent``: the write named places with ``remove_absent`` (tables
    ``rv`` / ``rve``); stored rows there are not counted by the
    ``cover_would_remove`` guard."""
    keys = d["key"]
    on = " AND ".join(f"bp.{qident(k)} = sp.{qident(k)}" for k in keys)
    others = [c["name"] for c in cols if c["name"] not in keys]
    same = " AND ".join(f"bp.{qident(c)} IS NOT DISTINCT FROM sp.{qident(c)}" for c in others) or "true"
    names_ = ", ".join(qident(c["name"]) for c in cols)
    tot = {k: 0 for k in ("rows_in", "rows_added", "rows_replaced", "rows_unchanged",
                          "rows_removed", "rows_outside_cover")}
    plans: List[Tuple[str, str]] = []
    removals: List[Dict[str, Any]] = []
    removal_total = 0
    removal_cells: Dict[str, List[str]] = {}
    removal_cell_count = 0
    conflicts = 0
    conflict_ex: List[Dict[str, Any]] = []
    final_ready = False
    for i, pkey in enumerate(_touched(con, meta, covers)):
        con.execute(f"CREATE OR REPLACE TEMP VIEW bp AS SELECT * FROM b WHERE __p = {qlit(pkey)}")
        part = (meta.get("parts") or {}).get(pkey)
        if part and cols:
            con.execute(f"CREATE OR REPLACE TEMP TABLE sp AS SELECT *, {_helpers(d)}, false AS __in, "
                        f"false AS __ra FROM ({_part_select(ddir, part, cols)})")
            con.execute(f"UPDATE sp SET __in = {_INSIDE.format(x='sp')}")
            if has_absent:
                con.execute(f"UPDATE sp SET __ra = {_INSIDE_ABSENT.format(x='sp')}")
        else:
            src = f"SELECT {names_} FROM b0 WHERE false" if cols else "SELECT NULL AS __none WHERE false"
            con.execute(f"CREATE OR REPLACE TEMP TABLE sp AS SELECT *, '' AS __p, 0::BIGINT AS __t, "
                        f"'' AS __e, false AS __in, false AS __ra FROM ({src})")
        if not cols:
            continue
        r = con.execute(
            f"SELECT (SELECT count(*) FROM bp), (SELECT count(*) FROM bp JOIN sp ON {on}), "
            f"(SELECT count(*) FROM bp JOIN sp ON {on} WHERE {same}), "
            f"(SELECT count(*) FROM sp WHERE __in AND NOT EXISTS (SELECT 1 FROM bp WHERE {on})), "
            f"(SELECT count(*) FROM bp WHERE NOT __in)").fetchone()
        n_in, matched, unchanged, removed, outside = (int(x) for x in r)
        tot["rows_in"] += n_in
        tot["rows_added"] += n_in - matched
        tot["rows_replaced"] += matched - unchanged
        tot["rows_unchanged"] += unchanged
        tot["rows_removed"] += removed
        tot["rows_outside_cover"] += outside
        if covers:
            # Stored rows the cover holds, of an entity the batch has no row
            # for in this partition, outside every place remove_absent names.
            cells = con.execute(
                "SELECT sp.__e, count(*) FROM sp WHERE __in AND NOT __ra AND NOT EXISTS (SELECT 1 "
                "FROM bp WHERE bp.__e = sp.__e) GROUP BY sp.__e ORDER BY sp.__e").fetchall()
            for e, n in cells:
                removal_total += int(n)
                removal_cell_count += 1
                if removal_cell_count <= MAX_ABSENT_SUGGESTION:
                    removal_cells.setdefault(pkey, []).append(e)
                if len(removals) < MAX_EXAMPLES:
                    cell = {"partition": pkey, "stored_rows": int(n)}
                    if d["entity_col"]:
                        cell["entity"] = e
                    removals.append(cell)
        if outside and not cov_before.is_empty():
            if not final_ready:
                _install_final(con, cov_before)
                final_ready = True
            cond = (f"NOT bp.__in AND (sp.{qident(keys[0])} IS NULL OR NOT ({same})) AND EXISTS "
                    "(SELECT 1 FROM fin WHERE ((NOT fin.star AND fin.e = bp.__e) OR (fin.star AND NOT "
                    "EXISTS (SELECT 1 FROM named WHERE named.e = bp.__e))) AND bp.__t >= fin.t0 "
                    "AND bp.__t < fin.t1)")
            n = _bad_count(con, f"SELECT count(*) FROM bp LEFT JOIN sp ON {on} WHERE {cond}")
            if n:
                conflicts += n
                if len(conflict_ex) < MAX_EXAMPLES:
                    conflict_ex += _examples(con, f"SELECT {', '.join('bp.' + qident(c['name']) for c in cols)} "
                                                  f"FROM bp LEFT JOIN sp ON {on} WHERE {cond}")
        if n_in - unchanged or removed:
            plans.append((pkey, f"np_{i}"))
            con.execute(
                f"CREATE TEMP TABLE np_{i} AS SELECT {names_}, __t, __e FROM sp WHERE NOT __in AND NOT "
                f"EXISTS (SELECT 1 FROM bp WHERE {on}) UNION ALL SELECT {names_}, __t, __e FROM bp")
    if removals:
        details: Dict[str, Any] = {"cells": removals}
        if removal_cell_count <= MAX_ABSENT_SUGGESTION:
            details["remove_absent"] = _absent_suggestion(d, covers, removal_cells)
            how = ("repeat the call with remove_absent set to those places (the remove_absent "
                   "field of this reply names them, in the cover's shape)")
        else:
            how = ("repeat the call with remove_absent naming those places in the cover's shape: "
                   "[{t0, t1, entities}]")
        raise KeyedError("cover_would_remove", f"A cover holds {removal_total:,} stored rows in "
                         "places where this batch has no row, and the write would remove them. "
                         "Narrow the cover to what this request fetched, one cover per request; or, "
                         f"if the source really returned nothing there, {how}.", details)
    if conflicts:
        raise KeyedError("conflicts_with_cover", f"{conflicts:,} rows lie outside this write's "
                         "covers and would add or change rows where the dataset's coverage is "
                         "final. Send a cover for what you fetched, so the window is replaced as a "
                         "whole.", {"examples": conflict_ex[:MAX_EXAMPLES]})
    tot["rows_changed"] = tot["rows_added"] + tot["rows_replaced"] + tot["rows_removed"]
    _write_parts(con, ddir, meta, d, cols, plans, tot)
    return tot


def _write_parts(con, ddir: Path, meta: Dict[str, Any], d: Dict[str, Any],
                 cols: List[Dict[str, Any]], plans: List[Tuple[str, str]], tot: Dict[str, Any]) -> None:
    """Write each changed partition under the next commit's file name.  The
    files are unreferenced until ``_commit`` renames ``meta.json``."""
    n = int(meta.get("commit") or 0) + 1
    (ddir / "parts").mkdir(exist_ok=True)
    names_ = ", ".join(qident(c["name"]) for c in cols)
    order = ", ".join(qident(k) for k in d["key"])
    new_parts: Dict[str, Optional[Dict[str, Any]]] = {}
    for pkey, table in plans:
        count, tmin, tmax, n_ent = con.execute(
            f"SELECT count(*), min(__t), max(__t), count(DISTINCT __e) FROM {table}").fetchone()
        if not count:
            new_parts[pkey] = None
            continue
        rel = f"parts/{pkey}.{n}.parquet"
        con.execute(f"COPY (SELECT {names_} FROM {table} ORDER BY {order}) TO "
                    f"{qlit(str(ddir / rel))} (FORMAT parquet, COMPRESSION zstd)")
        info: Dict[str, Any] = {"file": rel, "row_count": int(count),
                                "schema": [[c["name"], c.get("type") or "VARCHAR"] for c in cols],
                                "sha256": _sha256(ddir / rel)}
        if d.get("time_col"):
            info.update(t_min_us=int(tmin), t_max_us=int(tmax), t_min=dc.format_time(int(tmin)),
                        t_max=dc.format_time(int(tmax)))
        if d.get("entity_col"):
            info["n_entities"] = int(n_ent)
        new_parts[pkey] = info
    tot["new_parts"] = new_parts


def _sha256(path: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _coverage(ddir: Path, meta: Dict[str, Any]) -> dc.Coverage:
    f = meta.get("coverage_file")
    if not f:
        return dc.Coverage()
    try:
        return dc.Coverage.from_json(json.loads((ddir / f).read_text(encoding="utf-8")))
    except (OSError, ValueError, dc.CoverError) as e:
        raise KeyedError("bad_request", f"Dataset {meta.get('name')!r}: its coverage file cannot be "
                                        f"read ({e}).") from None


def _commit(meta: Dict[str, Any], ddir: Path, result: Dict[str, Any], cols: List[Dict[str, Any]],
            cov: Optional[dc.Coverage], texts: Dict[str, Any], conversation_id: Optional[str],
            owner: Optional[Dict[str, Any]], via: str, covers: List[dc.Cover]) -> None:
    """Rename ``meta.json``: rows, file list and coverage change together."""
    now = time.time()
    n = int(meta.get("commit") or 0) + 1
    parts = dict(meta.get("parts") or {})
    retired = [r for r in meta.get("retired") or [] if now - float(r.get("at") or 0) < RETIRE_AFTER_S]
    for pkey, info in (result.get("new_parts") or {}).items():
        old = parts.get(pkey)
        if old:
            retired.append({"file": old["file"], "at": now})
        if info is None:
            parts.pop(pkey, None)
        else:
            parts[pkey] = info
    if cov is not None:
        rel = f"coverage.{n}.json"
        (ddir / rel).write_text(json.dumps(cov.to_json(), separators=(",", ":")), encoding="utf-8")
        if meta.get("coverage_file"):
            retired.append({"file": meta["coverage_file"], "at": now})
        meta["coverage_file"] = rel
    meta.update(texts)
    meta.update(commit=n, parts=parts, retired=retired, updated_at=now,
                row_count=sum(int(p["row_count"]) for p in parts.values()),
                columns=[{"name": c["name"], "type": c.get("type"), "vega_type": vega_type(c.get("type"))}
                         for c in cols],
                last_write={"at": now, "conversation_id": conversation_id, "via": via,
                            **{k: v for k, v in (owner or {}).items() if v}})
    _store()._write_meta(meta["id"], meta)
    _sweep(ddir, meta, now)
    line = {"commit": n, "at": now, "via": via, "conversation_id": conversation_id,
            **{k: v for k, v in (owner or {}).items() if v},
            **{k: result[k] for k in ("rows_in", "rows_added", "rows_replaced", "rows_unchanged",
                                      "rows_removed", "rows_outside_cover")},
            "covers": [{**({"t0": dc.format_time(c.t0), "t1": dc.format_time(c.t1)} if not c.timeless else {}),
                        "n_entities": None if c.entities is None else len(c.entities),
                        "entities": "all" if c.entities is None else list(c.entities[:64]),
                        "provisional": c.provisional} for c in covers]}
    try:
        with open(ddir / "commits.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")
    except OSError as e:  # advisory: the commit already happened
        logger.debug(f"dataset_keyed: commit log line not written: {e}")


def _sweep(ddir: Path, meta: Dict[str, Any], now: float) -> None:
    """Delete retired files past their grace and files no record names."""
    keep = {p["file"] for p in (meta.get("parts") or {}).values()}
    if meta.get("coverage_file"):
        keep.add(meta["coverage_file"])
    keep |= {r["file"] for r in meta.get("retired") or []}
    for rel in [f"parts/{p.name}" for p in (ddir / "parts").glob("*.parquet")] + \
            [p.name for p in ddir.glob("coverage.*.json")]:
        if rel not in keep:
            (ddir / rel).unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# Questions
# --------------------------------------------------------------------------- #

def missing(project_root: Any, name: str, t0: Any = None, t1: Any = None,
            entities: Any = None) -> Dict[str, Any]:
    """What dataset ``name`` lacks of a request; ``known: false`` and the whole
    request as missing when there is no such dataset."""
    meta = find(project_root, check_name(name))
    resolved: List[str] = []
    resolver = _entity_resolver(project_root, resolved)
    has_time = bool(meta.get("time_col")) if meta else (t0 is not None or t1 is not None)
    has_ent = bool(meta.get("entity_col")) if meta else entities is not None
    if has_time and (t0 is None or t1 is None):
        raise KeyedError("bad_window", f"Dataset {name!r} has a time column: send t0 and t1, the "
                                       "window you are about to fetch, half-open [t0, t1).")
    try:
        lo, hi = dc.parse_window(t0, t1) if has_time else dc.EVER
        ents = dc.normalize_entities(entities, resolve_set=resolver) if has_ent and \
            entities is not None else None
    except dc.CoverError as e:
        raise KeyedError(e.code, str(e)) from None
    if meta is None:
        group: Dict[str, Any] = {"entities": "all" if ents is None else list(ents)}
        if has_time:
            group["windows"] = [[dc.format_time(lo), dc.format_time(hi)]]
        return {"known": False, "name": name, "missing": [group], "covered": [],
                "provisional": [], "covered_fraction": 0.0}
    ddir = _store().store_root() / meta["id"]
    out = dc.answer(_coverage(ddir, meta), lo, hi, ents, timeless=not has_time)
    out.update(known=True, id=meta["id"], name=meta["name"])
    if resolved:
        out["entity_sets"] = resolved
    return out


def coverage(project_root: Any, name: str) -> Dict[str, Any]:
    meta = find(project_root, check_name(name))
    if meta is None:
        raise _unknown(name)
    return coverage_of(meta)


def coverage_of(meta: Dict[str, Any]) -> Dict[str, Any]:
    ddir = _store().store_root() / meta["id"]
    desc = dc.describe(_coverage(ddir, meta), timeless=not meta.get("time_col"))
    parts = sorted((meta.get("parts") or {}).items())
    listed = [{"partition": k, "row_count": p["row_count"], "t_min": p.get("t_min"),
               "t_max": p.get("t_max"), "n_entities": p.get("n_entities")}
              for k, p in parts[:MAX_PARTITIONS_LISTED]]
    out = {"id": meta["id"], "name": meta["name"], "row_count": meta.get("row_count"),
           "key": meta.get("key"), "time_col": meta.get("time_col"),
           "entity_col": meta.get("entity_col"), "partition": meta.get("partition"),
           "commit": meta.get("commit"), **desc, "partitions": listed}
    if len(parts) > MAX_PARTITIONS_LISTED:
        out["partitions_total"] = len(parts)
    return out


def read_rows(meta: Dict[str, Any], *, limit: int, offset: int = 0,
              columns: Optional[List[str]] = None) -> Tuple[List[str], List[Dict[str, Any]]]:
    have = [c["name"] for c in meta.get("columns") or []]
    if columns:
        bad = [c for c in columns if c not in have]
        if bad:
            raise KeyedError("bad_request", f"Unknown columns: {bad}. Available: {have}")
    sql, _files = view_sql(meta)
    sel = ", ".join(qident(c) for c in (columns or have))
    order = ", ".join(qident(k) for k in meta.get("key") or [])
    con = connect()
    try:
        cur = con.execute(f"SELECT {sel} FROM ({sql}) ORDER BY {order} LIMIT {int(limit)} "
                          f"OFFSET {int(offset)}")
        return list(columns or have), rows_as_dicts(cur)
    finally:
        con.close()


def drop(dataset_id: str) -> bool:
    """Move a keyed dataset to the trash for 7 days and free its name."""
    ds = _store()
    ddir = ds.store_root() / dataset_id
    meta = _load_meta(ddir)
    if meta is None:
        return False
    trash = ds.store_root() / ".trash"
    trash.mkdir(exist_ok=True)
    lock = _Lock(ddir)
    try:
        claim = _claim_path(meta.get("project_key") or project_key(meta.get("project_root")), meta["name"])
        if _read_claim(claim) == dataset_id:
            claim.unlink(missing_ok=True)
        os.replace(ddir, trash / f"{dataset_id}.{int(time.time())}")
    finally:
        lock.release()
    from app.utils import dataset_catalog
    dataset_catalog.remove(dataset_id)
    _purge_trash(trash)
    return True


def _purge_trash(trash: Path) -> None:
    now = time.time()
    try:
        for p in trash.iterdir():
            try:
                if now - p.stat().st_mtime > TRASH_KEEP_S:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                continue
    except OSError:
        pass

