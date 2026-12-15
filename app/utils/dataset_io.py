"""File reading shared by by-reference and keyed datasets (design/dataset-reuse.md §4, §8, §16).

* ``connect`` opens the one kind of DuckDB connection the store uses: UTC,
  bounded memory, a temporary directory with a cap.
* ``check_path`` is the one path check: a regular file whose real path lies
  inside the project root or under a prefix the caller's policy allows.
  Stricter than ``file_read`` on purpose (an in-project symlink to
  ``~/.aws/credentials`` must not be registered as CSV).
* ``reader_sql`` and ``canonical_type`` read a tabular file and name the type
  a value is stored as.  Nothing here loads a file into pandas.
"""
from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

FORMATS = ("parquet", "csv", "tsv", "jsonl", "json")
_EXT_FORMATS = {".parquet": "parquet", ".csv": "csv", ".tsv": "tsv", ".jsonl": "jsonl",
                ".ndjson": "jsonl", ".json": "json"}
DEFAULT_MEMORY_LIMIT = "2GB"
DEFAULT_TEMP_MAX = "20GB"

PATH_REFUSED_HINT = (
    "Nothing was read. Do not copy the file somewhere else to get around this: tell the "
    "user, who can add the directory to the paths this project may read.")

_INT_TYPES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "UTINYINT", "USMALLINT", "UINTEGER",
              "INT1", "INT2", "INT4", "INT8", "INT", "SHORT", "LONG"}
_WIDE_INT_TYPES = {"UBIGINT", "HUGEINT", "UHUGEINT"}
_DECIMAL_RE = re.compile(r"^(?:DECIMAL|NUMERIC)\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)$", re.I)


class DatasetIOError(Exception):
    """``code`` is one of the HTTP error codes of design/dataset-reuse.md §11."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def qident(name: str) -> str:
    return '"' + str(name).replace('"', '""') + '"'


def qlit(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def temp_max() -> str:
    """The cap on a store connection's temporary directory; a batch beyond it
    is refused ``too_large`` (design/dataset-reuse.md §8)."""
    return DEFAULT_TEMP_MAX


def connect(temp_dir: Optional[Path] = None, *, memory_limit: str = DEFAULT_MEMORY_LIMIT):
    """A DuckDB connection in UTC with a bounded temporary directory."""
    import duckdb
    con = duckdb.connect(":memory:")
    con.execute("SET TimeZone='UTC'")
    con.execute(f"SET memory_limit={qlit(memory_limit)}")
    con.execute("SET preserve_insertion_order=false")
    if temp_dir is not None:
        Path(temp_dir).mkdir(parents=True, exist_ok=True)
        con.execute(f"SET temp_directory={qlit(str(temp_dir))}")
        con.execute(f"SET max_temp_directory_size={qlit(temp_max())}")
    return con


def is_out_of_space(exc: BaseException) -> bool:
    """A DuckDB error that means the batch did not fit the store's temporary space."""
    text = str(exc).lower()
    return ("out of memory" in text or "max_temp_directory_size" in text
            or "no space left" in text or "temporary directory" in text)


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #

def _under(path: str, prefix: str) -> bool:
    prefix = prefix.rstrip(os.sep) or os.sep
    return path == prefix or path.startswith(prefix + os.sep)


def check_path(path: Any, project_root: Optional[str],
               allowed_prefixes: Iterable[str] = ()) -> Path:
    """The real path of ``path`` if it may be read; else ``DatasetIOError``.

    ``path`` must be absolute.  Its real path must be a regular file inside
    ``project_root`` or under one of ``allowed_prefixes`` (real paths too).
    """
    if not isinstance(path, (str, os.PathLike)) or not str(path).strip():
        raise DatasetIOError("bad_request", "path must be a file path.")
    raw = os.fspath(path)
    if not os.path.isabs(raw):
        raise DatasetIOError(
            "path_not_absolute", f"path {raw!r} is relative. Send the absolute path "
            "(os.path.abspath): resolved against the project root it names another file.")
    real = os.path.realpath(raw)
    try:
        st = os.stat(real)
    except OSError:
        raise DatasetIOError("unreadable_file", f"No file at {raw}.") from None
    if not stat.S_ISREG(st.st_mode):
        raise DatasetIOError("path_refused", f"{raw} is not a regular file. {PATH_REFUSED_HINT}")
    roots = [os.path.realpath(p) for p in ([project_root] if project_root else [])]
    roots += [os.path.realpath(p) for p in allowed_prefixes if p]
    if not any(_under(real, r) for r in roots):
        where = f" (it resolves to {real})" if real != os.path.abspath(raw) else ""
        raise DatasetIOError(
            "path_refused", f"{raw}{where} is outside the project and the paths it may read. "
            f"{PATH_REFUSED_HINT}")
    return Path(real)


# --------------------------------------------------------------------------- #
# Formats and readers
# --------------------------------------------------------------------------- #

def detect_format(path: Path, fmt: Optional[str] = None) -> str:
    if fmt:
        f = str(fmt).lower()
        if f == "ndjson":
            f = "jsonl"
        if f not in FORMATS:
            raise DatasetIOError("bad_request", f"format {fmt!r} is not one of {', '.join(FORMATS)}.")
        return f
    f = _EXT_FORMATS.get(Path(path).suffix.lower())
    if f is None:
        raise DatasetIOError(
            "unreadable_file", f"{Path(path).name}: the file type is not one the store reads "
            f"({', '.join(sorted(_EXT_FORMATS))}). Pass format if it holds one of them.")
    return f


def _null_strings() -> List[str]:
    """The text values a CSV cell is NULL for: the store's list, the same one
    the pandas reader used, so ``None`` and ``NULL`` stay missing values."""
    from app.utils.dataset_store import CSV_NA_VALUES
    return list(CSV_NA_VALUES)


def reader_sql(path: Path, fmt: str, *, types: Optional[Dict[str, str]] = None,
               lenient: bool = False) -> str:
    """A DuckDB table expression that reads ``path``.

    Text formats are read with types detected over the whole file, so a
    value late in the file cannot change a type after registration.
    ``types`` gives every column's type (CSV, TSV and JSON; the types
    recorded at registration).  ``lenient`` is the one retry for text files
    DuckDB refuses (mixed line endings after a comment line).
    """
    p = qlit(str(path))
    if fmt == "parquet":
        return f"read_parquet({p})"
    spec = ("{" + ", ".join(f"{qlit(k)}: {qlit(v)}" for k, v in types.items()) + "}"
            if types else None)
    if fmt in ("csv", "tsv"):
        args = [p, "sample_size=-1",
                "nullstr=[" + ", ".join(qlit(v) for v in _null_strings()) + "]"]
        if fmt == "tsv":
            args.append("delim='\\t'")
        if spec:
            args.append(f"types={spec}")
        if lenient:
            args += ["strict_mode=false", "comment='#'"]
        return f"read_csv({', '.join(args)})"
    shape = "newline_delimited" if fmt == "jsonl" else "array"
    cols = f", columns={spec}" if spec else ""
    return (f"read_json({p}, format='{shape}', sample_size=-1, "
            f"map_inference_threshold=-1{cols})")


# --------------------------------------------------------------------------- #
# Reading a file the way the store reads it (design/dataset-reuse.md §4, §13)
# --------------------------------------------------------------------------- #

def _first_header_line(path: Path) -> Optional[str]:
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as fh:
            for _ in range(10_000):
                line = fh.readline(1 << 20)
                if not line:
                    return None
                text = line.rstrip("\r\n")
                if text.strip() and not text.lstrip().startswith("#"):
                    return text
    except OSError:
        return None
    return None


def _check_lenient_header(con, path: Path, fmt: str, names: List[str]) -> None:
    """The lenient retry is accepted only if the header it found is the
    file's first line that is not a comment, split on the delimiter it found.
    Otherwise it is refused: a mangled table is worse than an error."""
    import csv
    line = _first_header_line(path)
    delim = "\t"
    if fmt == "csv":
        try:
            row = con.execute(f"SELECT Delimiter FROM sniff_csv({qlit(str(path))}, "
                              "strict_mode=false, comment='#')").fetchone()
            delim = (row[0] if row else ",") or ","
        except Exception:  # noqa: BLE001 -- the comparison below then fails
            delim = ","
    header = [h.strip() for h in next(csv.reader([line], delimiter=delim))] if line else []
    if header != [n.strip() for n in names]:
        raise DatasetIOError(
            "unreadable_file",
            f"{path.name} mixes line endings (one ends in LF, the others in CRLF), which DuckDB's "
            f"CSV reader refuses, and the lenient read found the header {names[:8]} where the "
            f"file's first line is {header[:8]}. Make its line endings uniform and register it "
            "again.")


def inspect_file(con, path: Path, fmt: str) -> Dict[str, Any]:
    """How the store reads ``path``: ``{format, lenient, columns}``.

    ``columns`` is ``[{name, type, read_type?}]``: ``type`` is what a query
    sees, ``read_type`` (when different) what the file is parsed as.  Two
    rules on top of DuckDB's detection, both measured on real files
    (``.ziya/data-reuse/round2/integration.md`` F2): a JSON column is JSON
    only when every value is an object or array, and otherwise text (as
    JSON, ``LIKE '2026-1%'`` matched nothing because the value carries its
    quotes), and a timestamp with a
    zone is a UTC ``TIMESTAMP``, so every dataset gives times one type and
    the join macros see one type family.
    """
    import duckdb
    lenient = False
    raw: List[List[str]] = []
    src = ""
    for attempt in (0, 1):
        try:
            src = reader_sql(path, fmt, lenient=lenient)
            raw = describe_columns(con, src)
            break
        except duckdb.Error as e:
            if attempt == 0 and fmt in ("csv", "tsv"):
                lenient = True
                continue
            raise DatasetIOError(
                "unreadable_file", f"Could not parse {path.name} as {fmt}: "
                f"{str(e).splitlines()[0]}. Pass format if it is another kind of file.") from None
    if lenient:
        _check_lenient_header(con, path, fmt, [n for n, _t in raw])
    json_cols = [n for n, t in raw if t.upper() == "JSON"]
    nested: set = set()
    if json_cols:
        # JSON only when every value is an object or array.  A column that
        # mixes them with plain values is text: as JSON each string kept its
        # quotes, so LIKE, substr and length gave a different answer with no
        # error (reader validation 2026-12-15: 31 such columns in 4 of 128
        # real files).  As text an object is its JSON text, which ``->>``
        # still reads where ``json_valid`` holds.
        q = ", ".join(
            f"count(*) FILTER (WHERE json_type({qident(n)}) IN ('OBJECT', 'ARRAY')), "
            f"count(*) FILTER (WHERE json_type({qident(n)}) NOT IN ('OBJECT', 'ARRAY', 'NULL'))"
            for n in json_cols)
        counts = con.execute(f"SELECT {q} FROM {src}").fetchone()
        nested = {n for i, n in enumerate(json_cols)
                  if counts[2 * i] and not counts[2 * i + 1]}
    cols: List[Dict[str, str]] = []
    for n, t in raw:
        if t.upper() == "JSON" and n not in nested:
            cols.append({"name": n, "type": "VARCHAR", "read_type": "VARCHAR"})
        elif is_zoned_timestamp(t):
            cols.append({"name": n, "type": "TIMESTAMP", "read_type": t})
        elif fmt in ("jsonl", "json") and t.upper() == "TIMESTAMP":
            # DuckDB's JSON detection applies an offset ('05:00+02:00' is
            # 03:00), but a column given as TIMESTAMP drops it (05:00).  Parse
            # as TIMESTAMPTZ (a value with no zone is UTC on the store's
            # connections) and present UTC.
            cols.append({"name": n, "type": "TIMESTAMP", "read_type": "TIMESTAMP WITH TIME ZONE"})
        else:
            cols.append({"name": n, "type": t})
    return {"format": fmt, "lenient": lenient, "columns": cols}


def relation_select(path: Path, fmt: str, columns: Sequence[Dict[str, Any]],
                    lenient: bool = False) -> str:
    """``SELECT ... FROM <reader>`` with the recorded types: what every read
    of a file the store knows goes through."""
    types = None
    if fmt != "parquet" and columns:
        types = {c["name"]: c.get("read_type") or c["type"] for c in columns}
    src = reader_sql(path, fmt, types=types, lenient=lenient)
    casts = [c["name"] for c in columns if is_zoned_timestamp(c.get("read_type"))]
    if not casts:
        return f"SELECT * FROM {src}"
    rep = ", ".join(f"CAST({qident(n)} AS TIMESTAMP) AS {qident(n)}" for n in casts)
    return f"SELECT * REPLACE ({rep}) FROM {src}"


_STAT_TYPES = ("BIGINT", "DOUBLE", "INTEGER", "SMALLINT", "TINYINT", "HUGEINT", "UBIGINT",
               "UINTEGER", "USMALLINT", "UTINYINT", "FLOAT", "REAL", "DECIMAL", "TIMESTAMP",
               "DATE", "VARCHAR", "BOOLEAN", "TIME")
MAX_STAT_COLUMNS = 200


def _is_numeric(t: str) -> bool:
    u = (t or "").upper()
    return u in _INT_TYPES or u in _WIDE_INT_TYPES or u.startswith("DECIMAL") or \
        u in ("DOUBLE", "FLOAT", "REAL", "FLOAT4", "FLOAT8")


def column_stats(con, select_sql: str, columns: List[Dict[str, Any]],
                 head_rows: int = 5) -> Dict[str, Any]:
    """Row count, per-column NULL count, min, max, distinct (approximate) and
    mean, in one scan; plus the first rows.  Updates ``columns`` in place."""
    stat_cols = [c for c in columns[:MAX_STAT_COLUMNS]
                 if any((c.get("type") or "").upper().startswith(t) for t in _STAT_TYPES)]
    parts = ["count(*)"]
    for c in stat_cols:
        q = qident(c["name"])
        parts += [f"count({q})", f"min({q})", f"max({q})", f"approx_count_distinct({q})",
                  f"avg({q})" if _is_numeric(c["type"]) else "NULL"]
    row = con.execute(f"SELECT {', '.join(parts)} FROM ({select_sql})").fetchone()
    n = int(row[0] or 0)
    for i, c in enumerate(stat_cols):
        cnt, lo, hi, distinct, mean = row[1 + 5 * i: 6 + 5 * i]
        c["vega_type"] = vega_type(canonical_type(c["type"]))
        c["nulls"] = n - int(cnt or 0)
        if cnt:
            c["min"], c["max"] = json_value(lo), json_value(hi)
            c["distinct"] = int(distinct or 0)
            if mean is not None:
                c["mean"] = round(float(mean), 4)
    for c in stat_cols:
        # The copy route's rule (dataset_store._vega_type_for): a small
        # consecutive range of integers reads as ranks or levels.
        lo, hi = c.get("min"), c.get("max")
        if (canonical_type(c["type"]) == "BIGINT" and 0 < c.get("distinct", 0) <= ORDINAL_HINT
                and isinstance(lo, int) and isinstance(hi, int) and hi - lo < ORDINAL_HINT):
            c["vega_type"] = "ordinal"
    sampled = [c for c in stat_cols if c["vega_type"] in ("nominal", "ordinal")
               and 0 < c.get("distinct", 0) <= SAMPLE_DISTINCT_MAX][:MAX_SAMPLED_COLUMNS]
    for c in sampled:
        q = qident(c["name"])
        try:
            vals = con.execute(f"SELECT DISTINCT {q} FROM ({select_sql}) WHERE {q} IS NOT NULL "
                               f"LIMIT {SAMPLE_VALUES}").fetchall()
            c["sample"] = [json_value(v[0]) for v in vals]
        except Exception:  # noqa: BLE001 -- a sample is a convenience
            pass
    for c in columns:
        c.setdefault("vega_type", vega_type(canonical_type(c.get("type"))))
    cur = con.execute(f"SELECT * FROM ({select_sql}) LIMIT {int(head_rows)}")
    return {"row_count": n, "head": rows_as_dicts(cur)}


ORDINAL_HINT = 12
SAMPLE_DISTINCT_MAX = 50
SAMPLE_VALUES = 6
MAX_SAMPLED_COLUMNS = 30


def parquet_safe_select(con, relation: str) -> str:
    """``SELECT`` over ``relation`` that DuckDB's Parquet writer stores without
    loss: ``HUGEINT`` (what ``sum`` of integers returns) is written as
    ``DOUBLE`` by it, so such a column becomes ``BIGINT`` when its values fit
    and ``DECIMAL(38, 0)`` otherwise."""
    cols = [[r[0], str(r[1])] for r in con.execute(f"DESCRIBE SELECT * FROM {relation}").fetchall()]
    wide = [n for n, t in cols if is_wide_int(t)]
    if not wide:
        return f"SELECT * FROM {relation}"
    rng = con.execute("SELECT " + ", ".join(f"min({qident(n)}), max({qident(n)})" for n in wide)
                      + f" FROM {relation}").fetchone()
    rep = []
    for i, n in enumerate(wide):
        lo, hi = rng[2 * i], rng[2 * i + 1]
        fits = (lo is None or lo >= -(1 << 63)) and (hi is None or hi < (1 << 63))
        rep.append(f"CAST({qident(n)} AS {'BIGINT' if fits else 'DECIMAL(38, 0)'}) AS {qident(n)}")
    return f"SELECT * REPLACE ({', '.join(rep)}) FROM {relation}"


def canonical_type(duck_type: Any) -> Optional[str]:
    """The type a column is stored as; ``None`` for a column with no value yet.

    Integers are ``BIGINT``, floats ``DOUBLE``, decimals ``DECIMAL(38, s)``,
    every timestamp ``TIMESTAMP`` (microseconds, UTC).  Anything else keeps
    its own type.
    """
    t = str(duck_type or "").strip()
    u = t.upper()
    if u in ("", "NULL", '"NULL"'):
        return None
    if u in _INT_TYPES or u in _WIDE_INT_TYPES:
        return "BIGINT"
    if u in ("FLOAT", "REAL", "FLOAT4", "DOUBLE", "FLOAT8"):
        return "DOUBLE"
    m = _DECIMAL_RE.match(t)
    if m:
        return f"DECIMAL(38,{int(m.group(2))})"
    if u.startswith("TIMESTAMP") or u == "DATETIME":
        return "TIMESTAMP"
    if u == "DATE":
        return "DATE"
    if u in ("VARCHAR", "TEXT", "STRING"):
        return "VARCHAR"
    if u in ("BOOLEAN", "BOOL"):
        return "BOOLEAN"
    return t


def is_wide_int(duck_type: Any) -> bool:
    return str(duck_type or "").upper() in _WIDE_INT_TYPES


def is_ns_timestamp(duck_type: Any) -> bool:
    return str(duck_type or "").upper() == "TIMESTAMP_NS"


def is_zoned_timestamp(duck_type: Any) -> bool:
    return str(duck_type or "").upper() in ("TIMESTAMP WITH TIME ZONE", "TIMESTAMPTZ")


def decimal_scale(stored: str) -> Optional[int]:
    m = _DECIMAL_RE.match(stored or "")
    return int(m.group(2)) if m else None


def describe_columns(con, relation_sql: str) -> List[List[str]]:
    """``[[name, duckdb type], ...]`` of a table expression."""
    return [[r[0], str(r[1])] for r in con.execute(f"DESCRIBE SELECT * FROM {relation_sql}").fetchall()]


def vega_type(stored: Optional[str]) -> str:
    u = (stored or "").upper()
    if u in ("BIGINT", "DOUBLE") or u.startswith("DECIMAL"):
        return "quantitative"
    if u in ("TIMESTAMP", "DATE"):
        return "temporal"
    return "nominal"


def json_value(v: Any) -> Any:
    """A value DuckDB returned, as JSON can hold it."""
    import datetime as _dt
    import decimal
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if v == v and v not in (float("inf"), float("-inf")) else None
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, _dt.datetime):
        if v.tzinfo is not None:
            v = v.astimezone(_dt.timezone.utc).replace(tzinfo=None)
        return v.isoformat() + "Z"
    if isinstance(v, (_dt.date, _dt.time)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return v.hex()
    if isinstance(v, (list, tuple)):
        return [json_value(x) for x in v]
    if isinstance(v, dict):
        return {str(k): json_value(x) for k, x in v.items()}
    return str(v)


def rows_as_dicts(cur, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    cols = [d[0] for d in (cur.description or [])]
    rows = cur.fetchall() if limit is None else cur.fetchmany(limit)
    return [{c: json_value(v) for c, v in zip(cols, r)} for r in rows]


def select_list(columns: Sequence[str]) -> str:
    return ", ".join(qident(c) for c in columns)
