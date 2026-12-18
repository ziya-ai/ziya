"""
Session-level dataset store: tabular data held outside the prompt.

See design/dataset-store.md.  A dataset is registered once (from a file,
a list of records, or CSV text), stored under ``~/.ziya/datasets/<id>/``
as JSON-lines plus a ``meta.json`` describing its schema, and thereafter
referenced by handle: the model reads a compact ``describe`` and Vega-Lite
specs point at ``ziya://dataset/<id>`` instead of inlining rows.

Storage: data is written as JSON-lines (no pickle -- untrusted
deserialisation risk).  When the optional analytics engine is installed
(``ziya[data]``), each dataset is converted to ``data.parquet`` with DuckDB's
own writer (pyarrow is not needed), verified, and only then is the JSONL
removed (design/local-analytics.md, Storage format).  Readers take whichever
file exists, preferring Parquet.  Datetime columns are recorded in
``meta.json`` and restored on load.  ``meta.json`` also carries the data
file's ``sha256`` and, for derived datasets, their ``lineage``.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.utils.logging_utils import logger
from app.utils.paths import get_ziya_home

DATASET_ID_RE = re.compile(r"^ds_[0-9a-f]{16}$")
DATASET_URL_SCHEME = "ziya://dataset/"

# Built-in row limit per dataset.  ZIYA_DATASET_MAX_ROWS replaces it; read
# the limit in force with ingest_row_limit(), not this constant.
MAX_INGEST_ROWS = 1_000_000
MAX_INGEST_TEXT_BYTES = 50 * 1024 * 1024  # csv_text / records payload ceiling
DEFAULT_SERVE_ROWS = 50_000
MAX_SERVE_ROWS = 100_000
MAX_PREVIEW_ROWS = 200
DESCRIBE_HEAD_ROWS = 5
DESCRIBE_SAMPLE_VALUES = 6
ORDINAL_DISTINCT_HINT = 12

TABULAR_EXTENSIONS = {".csv", ".tsv", ".txt", ".xlsx", ".xls", ".json", ".jsonl", ".ndjson", ".parquet"}

# pandas' default NA token set includes the bare string "NA", which silently
# nulls out legitimate categorical values (North America, sodium, "not
# applicable" as a real category).  Keep the rest of the default set.
CSV_NA_VALUES = [
    "", "#N/A", "#N/A N/A", "#NA", "-1.#IND", "-1.#QNAN", "-NaN", "-nan",
    "1.#IND", "1.#QNAN", "<NA>", "N/A", "NULL", "NaN", "None", "n/a", "nan", "null",
]


class DatasetError(Exception):
    """User-facing dataset error (bad id, bad source, too large)."""


def ingest_row_limit() -> int:
    """Most rows one dataset may hold: ``ZIYA_DATASET_MAX_ROWS`` when it is
    a positive integer, else ``MAX_INGEST_ROWS``.  Read on every call.

    The ``analyze`` engine caps a result at the same number
    (``analytics.engine.result_row_limit``), since a result is stored as a
    dataset.
    """
    raw = (os.environ.get("ZIYA_DATASET_MAX_ROWS") or "").strip()
    if raw:
        try:
            if int(raw) > 0:
                return int(raw)
        except ValueError:
            pass
        logger.warning(f"ZIYA_DATASET_MAX_ROWS={raw!r} is not a positive integer - ignoring")
    return MAX_INGEST_ROWS


def _project_key(project_root: Any) -> Optional[str]:
    """The key that scopes a record to its project (design/dataset-reuse.md,
    section 5); None when it cannot be computed."""
    from app.utils import dataset_catalog
    return dataset_catalog.project_key_of(project_root)


def is_valid_dataset_id(dataset_id: Any) -> bool:
    return isinstance(dataset_id, str) and bool(DATASET_ID_RE.match(dataset_id))


def new_dataset_id() -> str:
    return "ds_" + secrets.token_hex(8)


def dataset_url(dataset_id: str) -> str:
    return f"{DATASET_URL_SCHEME}{dataset_id}"


def parse_dataset_url(url: Any) -> Optional[str]:
    """Return the dataset id if *url* is a ``ziya://dataset/<id>`` reference."""
    if not isinstance(url, str) or not url.startswith(DATASET_URL_SCHEME):
        return None
    candidate = url[len(DATASET_URL_SCHEME):]
    return candidate if is_valid_dataset_id(candidate) else None


def store_root() -> Path:
    root = get_ziya_home() / "datasets"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def _dataset_dir(dataset_id: str) -> Path:
    if not is_valid_dataset_id(dataset_id):
        raise DatasetError(f"Invalid dataset id: {dataset_id!r}")
    return store_root() / dataset_id


# --------------------------------------------------------------------------- #
# Type inference
# --------------------------------------------------------------------------- #

_MIXED_ZONES_MESSAGE = r".*mixed time zones.*"


def _to_datetime_mixed(values):
    """``pd.to_datetime(values, errors="coerce", format="mixed")`` that does not
    warn about, or (in a later pandas) fail on, mixed time zones.

    A single zone, or none, parses exactly as before: same values, same dtype.
    Values in several zones (or zoned mixed with unzoned) came back as an
    object column of datetimes with a FutureWarning saying a later pandas will
    raise; they are now converted to UTC (unzoned taken as UTC), which is what
    the DuckDB route does with a time that has a zone.  Raises TypeError or
    ValueError as ``pd.to_datetime`` does for anything else.
    """
    import warnings
    import pandas as pd
    try:
        with warnings.catch_warnings():
            # Scoped to this one message: other warnings are not touched.
            warnings.filterwarnings("error", message=_MIXED_ZONES_MESSAGE, category=FutureWarning)
            return pd.to_datetime(values, errors="coerce", format="mixed")
    except FutureWarning:
        pass
    except ValueError as e:
        # The later pandas raises instead of warning; anything else is the caller's.
        if "utc=True" not in str(e) and "time zone" not in str(e).lower():
            raise
    return pd.to_datetime(values, errors="coerce", format="mixed", utc=True)


def _vega_type_for(series) -> str:
    """Map a pandas Series to a Vega-Lite field type."""
    import pandas as pd
    from pandas.api import types as ptypes

    if ptypes.is_datetime64_any_dtype(series):
        return "temporal"
    if ptypes.is_bool_dtype(series):
        return "nominal"
    if ptypes.is_numeric_dtype(series):
        if ptypes.is_integer_dtype(series):
            distinct = series.dropna().nunique()
            if 0 < distinct <= ORDINAL_DISTINCT_HINT:
                vals = series.dropna().unique()
                # Small consecutive integer ranges read as ranks/levels.
                if len(vals) and (vals.max() - vals.min()) < ORDINAL_DISTINCT_HINT:
                    return "ordinal"
        return "quantitative"
    # Object column: attempt datetime parse on a sample; otherwise nominal.
    non_null = series.dropna()
    if len(non_null) and non_null.map(lambda v: isinstance(v, str)).all():
        sample = non_null.head(50)
        try:
            parsed = _to_datetime_mixed(sample)
        except (TypeError, ValueError):
            parsed = pd.to_datetime(sample, errors="coerce")
        if parsed.notna().mean() > 0.9 and sample.str.contains(r"\d{4}|\d{1,2}[/-]\d{1,2}", regex=True).mean() > 0.9:
            return "temporal"
    return "nominal"


def _coerce_temporal_columns(df):
    """Convert text columns that look like dates into datetime64.

    pandas 3 reads text into its own ``str`` dtype rather than ``object``,
    so a check for ``object`` alone left every date column a string there.
    """
    import pandas as pd
    from pandas.api import types as ptypes
    for col in df.columns:
        text = ptypes.is_object_dtype(df[col]) or ptypes.is_string_dtype(df[col])
        if text and _vega_type_for(df[col]) == "temporal":
            try:
                df[col] = _to_datetime_mixed(df[col])
            except (TypeError, ValueError):
                try:
                    df[col] = pd.to_datetime(df[col], errors="coerce")
                except (TypeError, ValueError):
                    pass
    return df


def _json_safe(value: Any) -> Any:
    import math
    try:
        import numpy as np
    except ImportError:  # pragma: no cover
        np = None
    if value is None:
        return None
    if np is not None and isinstance(value, np.generic):
        value = value.item()
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except (TypeError, ValueError):
            return str(value)
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def describe_dataframe(df) -> Dict[str, Any]:
    """Compact schema summary the model can act on without seeing rows."""
    from pandas.api import types as ptypes

    columns: List[Dict[str, Any]] = []
    for col in df.columns:
        s = df[col]
        vt = _vega_type_for(s)
        info: Dict[str, Any] = {
            "name": str(col),
            "dtype": str(s.dtype),
            "vega_type": vt,
            "nulls": int(s.isna().sum()),
        }
        non_null = s.dropna()
        if vt in ("quantitative", "temporal", "ordinal") and len(non_null):
            try:
                info["min"] = _json_safe(non_null.min())
                info["max"] = _json_safe(non_null.max())
            except (TypeError, ValueError):
                pass
        if vt in ("nominal", "ordinal"):
            try:
                distinct = int(non_null.nunique())
                info["distinct"] = distinct
                if distinct <= 50:
                    info["sample"] = [_json_safe(v) for v in non_null.unique()[:DESCRIBE_SAMPLE_VALUES]]
            except TypeError:
                # Unhashable cell values (lists/dicts from JSON ingest).
                info["distinct"] = None
        elif ptypes.is_numeric_dtype(s) and len(non_null):
            info["mean"] = _json_safe(round(float(non_null.mean()), 4))
        columns.append(info)

    head_records = [
        {str(k): _json_safe(v) for k, v in row.items()}
        for row in df.head(DESCRIBE_HEAD_ROWS).to_dict(orient="records")
    ]
    return {"row_count": int(len(df)), "columns": columns, "head": head_records}


# --------------------------------------------------------------------------- #
# Ingest
# --------------------------------------------------------------------------- #

KEY_COLUMN = "_key"  # added when a JSON object of objects is read as rows


def _is_record_list(value: Any) -> bool:
    return isinstance(value, list) and bool(value) and all(isinstance(r, dict) for r in value)


def _records_from_json_object(obj: Any, record_path: Optional[str], label: str):
    """Turn a parsed JSON document into (rows, selected_path).

    Models write JSON in three shapes, only one of which pandas accepts:

    * a top-level array of objects -> rows as-is;
    * an object of objects (``{"D-001": {...}, "D-002": {...}}``) -> one row
      per member with the member name in ``_key``;
    * an object with one array-of-objects member plus scalars
      (``{"schema": 2, "defects": [...]}``) -> that member, its name
      returned so the caller can record it.

    ``record_path`` (dotted keys) picks the member explicitly.  When it is
    absent and several members qualify, the error names them so the caller
    can pass one; guessing silently would analyse the wrong table.
    """
    selected: Optional[str] = None
    if record_path:
        node = obj
        for part in record_path.split("."):
            if not isinstance(node, dict) or part not in node:
                raise DatasetError(
                    f"{label}: record_path {record_path!r} not found "
                    f"(available at that level: {sorted(node)[:20] if isinstance(node, dict) else 'not an object'})"
                )
            node = node[part]
        obj, selected = node, record_path

    if _is_record_list(obj) or (isinstance(obj, list) and not obj):
        return obj, selected
    if not isinstance(obj, dict):
        raise DatasetError(f"{label}: expected an array of objects or an object, got {type(obj).__name__}")
    if obj and all(isinstance(v, dict) for v in obj.values()):
        return [{KEY_COLUMN: k, **v} for k, v in obj.items()], selected
    candidates = [k for k, v in obj.items() if _is_record_list(v)]
    if len(candidates) == 1:
        inner = candidates[0]
        return obj[inner], (f"{selected}.{inner}" if selected else inner)
    if not candidates:
        raise DatasetError(
            f"{label}: JSON object has no array-of-objects member to read as rows "
            f"(keys: {sorted(obj)[:20]}); pass record_path=<key> or reshape the file"
        )
    raise DatasetError(
        f"{label}: JSON object has several array-of-objects members {candidates}; "
        f"pass record_path=<one of them>"
    )


_SNIFF_LINE_MAX = 1 << 20
_SNIFF_HEAD_BYTES = 4096


def sniff_format(path: Path) -> tuple:
    """``(format, what it looks like)`` from a file's first 4 KB.

    ``format`` is the ``dataset_register`` format that reads it, or None when
    the head is not recognisably tabular.  Used to word the refusal of an
    unknown extension, never to read the file.
    """
    try:
        with open(path, "rb") as f:
            raw = f.read(_SNIFF_HEAD_BYTES)
    except OSError:
        return None, "could not be read"
    if raw.startswith(b"PAR1"):
        return "parquet", "a Parquet file"
    if b"\x00" in raw:
        return None, "binary, not text"
    head = raw.decode("utf-8", errors="replace").lstrip("\ufeff \t\r\n")
    if not head:
        return None, "empty"
    after = head[1:].lstrip()[:1]
    # ``[stderr]`` and a Python dict repr ``{'a': 1}`` start like JSON and are not.
    json_start = (head[0] == "[" and (not after or after in '{["-]tfn0123456789')) or (
        head[0] == "{" and (not after or after in '"}'))
    tail = _file_tail(path, len(raw))
    if json_start and tail and tail[-1:] not in ("]", "}"):
        # The rows and something else (a row count, ``time`` output) in one file.
        return None, ("JSON followed by other text at the end (" + repr(tail[-60:]) + "), "
                      "so it is not one JSON value. Write the rows to a file of their own "
                      "and the rest to stderr or another file")
    if head[0] in "[{" and not json_start:
        return None, "text that is not CSV, TSV or JSON (log or report output?)"
    if head[0] == "[":
        return "json", "a JSON array"
    lines = [ln for ln in head.splitlines() if ln.strip()]
    if head[0] == "{":
        try:
            first = json.loads(lines[0])
            nested = isinstance(first, dict) and any(
                isinstance(v, (list, dict)) and v and isinstance(
                    (v[0] if isinstance(v, list) else next(iter(v.values()))), dict)
                for v in first.values())
            if len(lines) == 1 and nested:
                return "json", "a JSON document (an object; name its array member with record_path)"
            return "jsonl", "JSON lines (one object per line)"
        except ValueError:
            return "json", "a JSON document (an object; name its array member with record_path)"
    # Drop a possibly cut last line; a delimiter count constant over the rest.
    rows = lines[:-1] if len(lines) > 1 and not raw.endswith(b"\n") else lines
    rows = rows[:5]
    for sep, fmt, label in (("\t", "tsv", "tab-separated"), (",", "csv", "comma-separated")):
        counts = {ln.count(sep) for ln in rows}
        if len(rows) >= 2 and len(counts) == 1 and counts.pop() > 0:
            return fmt, f"{label} text with {rows[0].count(sep) + 1} columns"
    return None, "text that is not CSV, TSV or JSON (log or report output?)"


def _file_tail(path: Path, head_len: int) -> str:
    """The file's last 4 KB (or what follows the head), stripped; "" when the
    head was the whole file or the file cannot be read."""
    try:
        size = path.stat().st_size
        if size <= head_len:
            with open(path, "rb") as f:
                data = f.read()
        else:
            with open(path, "rb") as f:
                f.seek(max(0, size - _SNIFF_HEAD_BYTES))
                data = f.read()
    except OSError:
        return ""
    return data.decode("utf-8", errors="replace").rstrip()


def unsupported_type_message(path: Path, ext: str) -> str:
    """The refusal of a file whose extension is not read by name: what the file
    looks like, and the call that reads it when it is tabular."""
    fmt, looks = sniff_format(path)
    msg = (f"Unsupported dataset file type {ext!r}: the extension does not say how "
           f"to read {path.name}. It looks like {looks}.")
    if fmt:
        msg += (f" Read it with dataset_register(path='{path}', format='{fmt}') and use "
                "the ds_ id it returns (FROM ds_..., or as an analyze input). In analyze, one "
                f'call does it: write the input as {{"path": "{path}", "format": "{fmt}"}}.')
    else:
        msg += (" If it holds rows, convert or rename it to one of the extensions "
                "below, or pass dataset_register its format (csv, tsv, json, jsonl or "
                "parquet).")
    return msg + " Extensions read by name: " + ", ".join(sorted(TABULAR_EXTENSIONS)) + "."


def _sniff_csv_sep(path: Path) -> Optional[str]:
    """The delimiter pandas' python engine would sniff (csv.Sniffer on the
    first line; only the delimiter is used), so the C engine can read the
    file.  None when it cannot tell, and the python engine decides as before.
    The python engine is pure Python and held the GIL for over 16 s on one
    analyze input (stall report of 2026-12-07); the C engine is about 8x
    faster."""
    import csv
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace", newline="") as f:
            line = f.readline(_SNIFF_LINE_MAX)
        return csv.Sniffer().sniff(line).delimiter if line.strip() else None
    except (OSError, csv.Error):
        return None


def _read_path(path: Path, sheet: Optional[str] = None,
               record_path: Optional[str] = None, format: Optional[str] = None) -> Any:
    """Load a tabular file into a DataFrame.  Raises DatasetError.

    Returns ``(df, sheet, record_path)``: the sheet actually read (Excel)
    and the member actually read (JSON object), each ``None`` otherwise.
    """
    import pandas as pd

    if format is not None and format not in ("csv", "tsv", "json", "jsonl", "parquet"):
        raise DatasetError(f"Unsupported explicit dataset format: {format!r}")
    ext = "." + format if format is not None else path.suffix.lower()
    if ext not in TABULAR_EXTENSIONS:
        raise DatasetError(unsupported_type_message(path, ext))
    try:
        if ext == ".parquet":
            return pd.read_parquet(path), None, None
        if ext in (".xlsx", ".xls"):
            xl = pd.ExcelFile(path)
            if sheet is None:
                if len(xl.sheet_names) > 1:
                    raise DatasetError(
                        "Workbook has multiple sheets; pass sheet=<name>. "
                        f"Available: {xl.sheet_names}"
                    )
                sheet = xl.sheet_names[0]
            if sheet not in xl.sheet_names:
                raise DatasetError(f"Sheet {sheet!r} not found. Available: {xl.sheet_names}")
            return xl.parse(sheet_name=sheet), sheet, None
        if ext in (".json", ".jsonl", ".ndjson"):
            lines = ext != ".json"
            if not lines:
                text = path.read_text(encoding="utf-8", errors="replace").lstrip()
                lines = bool(text) and text[0] not in "[{"
            if lines:
                return pd.read_json(path, lines=True), None, None
            if text and text[0] == "[" and not record_path:
                # The shape pandas was built for; keep its type inference.
                return pd.read_json(path, orient="records"), None, None
            rows, selected = _records_from_json_object(json.loads(text), record_path, path.name)
            return pd.DataFrame.from_records(rows), None, selected
        sep = "\t" if ext == ".tsv" else _sniff_csv_sep(path)  # None -> python engine sniffs
        return pd.read_csv(
            path, sep=sep, engine="python" if sep is None else "c",
            keep_default_na=False, na_values=CSV_NA_VALUES,
        ), None, None
    except DatasetError:
        raise
    except Exception as e:  # pandas raises a wide variety of parser errors
        raise DatasetError(f"Could not parse {path.name}: {e}") from e


def _read_records(records: Any) -> Any:
    import pandas as pd
    if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
        raise DatasetError("records must be a list of objects (one per row)")
    if len(json.dumps(records)) > MAX_INGEST_TEXT_BYTES:
        raise DatasetError("records payload too large")
    return pd.DataFrame.from_records(records)


def _read_csv_text(text: Any) -> Any:
    import pandas as pd
    if not isinstance(text, str) or not text.strip():
        raise DatasetError("csv_text must be a non-empty string")
    if len(text.encode("utf-8")) > MAX_INGEST_TEXT_BYTES:
        raise DatasetError("csv_text payload too large")
    try:
        return pd.read_csv(
            io.StringIO(text), sep=None, engine="python",
            keep_default_na=False, na_values=CSV_NA_VALUES,
        )
    except Exception as e:
        raise DatasetError(f"Could not parse csv_text: {e}") from e


def _finalize(df):
    limit = ingest_row_limit()
    if len(df) > limit:
        raise DatasetError(
            f"Dataset has {len(df):,} rows; the ingest limit is {limit:,}. "
            f"Pre-aggregate or filter the source first, or raise ZIYA_DATASET_MAX_ROWS "
            "in the server's environment."
        )
    df.columns = [str(c) for c in df.columns]
    return _coerce_temporal_columns(df)


# Formats DuckDB reads where they lie (design/dataset-reuse.md §4, decision 2).
_IN_PLACE_FORMATS = {".parquet": "parquet", ".csv": "csv", ".tsv": "tsv", ".txt": "csv",
                     ".jsonl": "jsonl", ".ndjson": "jsonl", ".json": "json"}


def _duckdb_ready() -> bool:
    try:
        from app.utils.analytics import available
        return bool(available())
    except Exception:  # noqa: BLE001 -- without the engine everything is a pandas copy
        return False


def in_place_format(path: Any, format: Optional[str] = None, sheet: Optional[str] = None,
                    record_path: Optional[str] = None) -> Optional[str]:
    """The format a file is read in place with, or None when it is copied: a
    workbook, a JSON document that is not an array, or a member of one."""
    if sheet or record_path:
        return None
    fmt = (format or _IN_PLACE_FORMATS.get(Path(path).suffix.lower()) or "").lower()
    if fmt == "ndjson":
        fmt = "jsonl"
    if fmt == "json":
        try:
            with open(path, "rb") as f:
                head = f.read(4096).lstrip(b"\xef\xbb\xbf \t\r\n")
        except OSError:
            return None
        return "json" if head.startswith(b"[") else None
    return fmt if fmt in ("parquet", "csv", "tsv", "jsonl") else None


def _register_in_place(path: Path, fmt: str, *, project_root: str, name: Optional[str],
                       conversation_id: Optional[str], explicit_format: Optional[str] = None,
                       **fields: Any) -> Dict[str, Any]:
    from app.utils import dataset_refs as R
    from app.utils.dataset_io import DatasetIOError
    real = os.path.realpath(str(path))
    source: Dict[str, Any] = {"kind": "file"}
    if explicit_format:
        source["format"] = explicit_format
    try:
        meta = R.register(project_root, real, name=name, format=fmt, source=source,
                          conversation_id=conversation_id, allowed_prefixes=[real],
                          **{k: v for k, v in fields.items() if v is not None})
    except DatasetIOError as e:
        raise DatasetError(str(e)) from None
    return public_describe(meta)


def _copy_tmp_dir() -> Path:
    d = store_root() / ".tmp" / f"copy-{secrets.token_hex(6)}"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _store_copy_of_file(file: Path, fmt: str, **kw: Any) -> Dict[str, Any]:
    """A copy dataset of a file DuckDB reads (inline rows, CSV text, a JSON
    document's rows), read the way a file in place is read."""
    from app.utils import dataset_io as io_
    con = io_.connect()
    try:
        try:
            info = io_.inspect_file(con, file, fmt)
        except io_.DatasetIOError as e:
            raise DatasetError(f"Could not parse {kw.get('name') or file.name}: {e}") from None
        rel = "(" + io_.relation_select(file, fmt, info["columns"], info["lenient"]) + ")"
        return _store_relation(con, rel, **kw)
    finally:
        con.close()


def _store_rows(rows: List[Dict[str, Any]], **kw: Any) -> Dict[str, Any]:
    """Rows as JSON lines, written with ``json.dumps`` (every float as
    written, every digit of an integer), read by DuckDB's JSON reader."""
    tmp = _copy_tmp_dir()
    try:
        f = tmp / "rows.jsonl"
        with open(f, "w", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
        return _store_copy_of_file(f, "jsonl", **kw)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _store_frame(df, **kw: Any) -> Dict[str, Any]:
    """A DataFrame (a workbook sheet) written to Parquet by DuckDB from the
    frame itself: no JSON hop, so nothing is rounded."""
    from app.utils import dataset_io as io_
    df.columns = [str(c) for c in df.columns]
    con = io_.connect()
    try:
        con.register("__src", df)
        return _store_relation(con, "__src", **kw)
    finally:
        con.close()


def _store_relation(con, relation: str, *, name: str, source: Dict[str, Any],
                    project_root: Optional[str] = None, conversation_id: Optional[str] = None,
                    lineage: Optional[Dict[str, Any]] = None,
                    texts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    from app.utils import dataset_io as io_
    n = int(con.execute(f"SELECT count(*) FROM {relation}").fetchone()[0])
    limit = ingest_row_limit()
    if n > limit:
        raise DatasetError(
            f"Dataset has {n:,} rows; the ingest limit is {limit:,}. Pre-aggregate or filter "
            f"the source first, write the rows to a file and register the file (read in place, "
            f"with no row limit), or raise ZIYA_DATASET_MAX_ROWS in the server's environment.")
    dataset_id = new_dataset_id()
    ddir = _dataset_dir(dataset_id)
    ddir.mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(ddir, 0o700)
    except OSError:
        pass
    tmp = ddir / "data.parquet.tmp"
    con.execute(f"COPY ({io_.parquet_safe_select(con, relation)}) TO {io_.qlit(str(tmp))} "
                "(FORMAT parquet)")
    os.replace(tmp, ddir / "data.parquet")
    return _finish_parquet_copy(dataset_id, name=name, source=source, project_root=project_root,
                                conversation_id=conversation_id, lineage=lineage, texts=texts)


def _finish_parquet_copy(dataset_id: str, *, name: str, source: Dict[str, Any],
                         project_root: Optional[str], conversation_id: Optional[str],
                         lineage: Optional[Dict[str, Any]],
                         texts: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The record of a copy whose ``data.parquet`` is in place.  The describe
    is computed from the stored file, so it shows what a query will see."""
    import duckdb
    pq = _dataset_dir(dataset_id) / "data.parquet"
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone='UTC'")
        df = con.execute(f"SELECT * FROM read_parquet('{str(pq)}')").df()
        types = {r[0]: str(r[1]) for r in
                 con.execute(f"DESCRIBE SELECT * FROM read_parquet('{str(pq)}')").fetchall()}
    finally:
        con.close()
    describe = describe_dataframe(df)
    for c in describe["columns"]:
        c["type"] = types.get(c["name"])
    meta = {
        "id": dataset_id, "name": name, "created_at": time.time(), "source": source,
        "project_root": project_root,
        **({"project_key": _project_key(project_root)} if project_root else {}),
        "conversation_id": conversation_id, "storage": "parquet", "sha256": _file_sha256(pq),
        **({"lineage": lineage} if lineage else {}), **(texts or {}), **describe,
    }
    _write_meta(dataset_id, meta)
    logger.info(f"dataset_store: registered {dataset_id} ({name}, {meta['row_count']} rows)")
    return public_describe(meta)


def register_parquet_result(path: Path, *, name: str, source: Dict[str, Any],
                            project_root: Optional[str] = None,
                            conversation_id: Optional[str] = None,
                            lineage: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Store a Parquet file DuckDB wrote (an ``analyze`` result) as a copy
    dataset, moving it into the store.  Its values are what the query
    returned: no pandas or JSON hop (``SELECT 1.5e-11`` stays 1.5e-11)."""
    dataset_id = new_dataset_id()
    ddir = _dataset_dir(dataset_id)
    ddir.mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(ddir, 0o700)
    except OSError:
        pass
    shutil.move(str(path), str(ddir / "data.parquet"))
    return _finish_parquet_copy(dataset_id, name=name, source=source, project_root=project_root,
                                conversation_id=conversation_id, lineage=lineage)


def _json_document_rows(path: Path, record_path: Optional[str]):
    """``(rows, selected member)`` of a JSON document (design/dataset-store.md)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace").lstrip()
        doc = json.loads(text)
    except (OSError, ValueError) as e:
        raise DatasetError(f"Could not parse {path.name}: {e}") from None
    if isinstance(doc, list) and not record_path:
        if doc and not _is_record_list(doc):
            raise DatasetError(f"{path.name}: expected an array of objects")
        return doc, None
    return _records_from_json_object(doc, record_path, path.name)


def _register_copy(*, path: Any, records: Any, csv_text: Any, name: Optional[str],
                   sheet: Optional[str], record_path: Optional[str], format: Optional[str],
                   project_root: Optional[str], conversation_id: Optional[str],
                   texts: Dict[str, Any]) -> Dict[str, Any]:
    """A copy dataset, written by DuckDB (see ``register_dataset``)."""
    kw = dict(project_root=project_root, conversation_id=conversation_id, texts=texts)
    if records is not None:
        if not isinstance(records, list) or not all(isinstance(r, dict) for r in records):
            raise DatasetError("records must be a list of objects (one per row)")
        if not records:
            raise DatasetError("records is empty: there is no row to register.")
        if len(json.dumps(records, default=str)) > MAX_INGEST_TEXT_BYTES:
            raise DatasetError("records payload too large")
        return _store_rows(records, name=name or "records", source={"kind": "records"}, **kw)
    if csv_text is not None:
        if not isinstance(csv_text, str) or not csv_text.strip():
            raise DatasetError("csv_text must be a non-empty string")
        if len(csv_text.encode("utf-8")) > MAX_INGEST_TEXT_BYTES:
            raise DatasetError("csv_text payload too large")
        tmp = _copy_tmp_dir()
        try:
            f = tmp / "text.csv"
            f.write_text(csv_text, encoding="utf-8")
            return _store_copy_of_file(f, "csv", name=name or "csv_text",
                                       source={"kind": "csv_text"}, **kw)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    path = Path(path)
    ext = "." + format if format is not None else path.suffix.lower()
    if format is not None and format not in ("csv", "tsv", "json", "jsonl", "parquet"):
        raise DatasetError(f"Unsupported explicit dataset format: {format!r}")
    if ext not in TABULAR_EXTENSIONS:
        _read_path(path, sheet, record_path, format)      # raises the usual message
    source: Dict[str, Any] = {"kind": "file", "path": str(path)}
    if format is not None:
        source["format"] = format
    if ext == ".json":
        rows, selected = _json_document_rows(path, record_path)
        if selected is not None:
            source["record_path"] = selected
        if not rows:
            raise DatasetError(f"{path.name}: the rows to read are an empty list.")
        return _store_rows(rows, name=name or path.name + (f"#{selected}" if selected else ""),
                           source=source, **kw)
    if record_path:
        raise DatasetError("record_path selects a member of a JSON document (.json).")
    if ext in (".xlsx", ".xls"):
        df, used_sheet, _member = _read_path(path, sheet, None, format)
        source["sheet"] = used_sheet
        return _store_frame(df, name=name or f"{path.name}:{used_sheet}", source=source, **kw)
    # A file DuckDB reads, copied because there is no project to key it to.
    fmt = {".txt": "csv", ".ndjson": "jsonl"}.get(ext, ext.lstrip("."))
    return _store_copy_of_file(path, fmt, name=name or path.name, source=source, **kw)


def register_dataset(
    *,
    path: Optional[Path] = None,
    records: Optional[List[Dict[str, Any]]] = None,
    csv_text: Optional[str] = None,
    name: Optional[str] = None,
    sheet: Optional[str] = None,
    record_path: Optional[str] = None,
    format: Optional[str] = None,
    project_root: Optional[str] = None,
    conversation_id: Optional[str] = None,
    label: Optional[str] = None,
    description: Optional[str] = None,
    producer: Optional[Dict[str, Any]] = None,
    time_col: Optional[str] = None,
    entity_col: Optional[str] = None,
    covers: Any = None,
) -> Dict[str, Any]:
    """Register one source; return the describe block with id.

    With DuckDB installed (``ziya[data]``):

    * A CSV, TSV, JSONL, JSON-array or Parquet file is read where it lies
      (a by-reference dataset, ``app/utils/dataset_refs.py``): no copy, no
      row limit, types detected over the whole file.  Registering the same
      path again updates its one record.
    * Inline rows, CSV text, a JSON document (or a member of one) and a
      workbook sheet are copied, written to Parquet by DuckDB with the same
      reader, so no value is rounded on the way.

    Without it, everything is a pandas copy, as before.  ``time_col``,
    ``entity_col`` and ``covers`` describe a file read in place.
    ``record_path`` names the member of a JSON object to read as rows
    (dotted keys); see ``_records_from_json_object``.
    """
    sources = [s for s in (path, records, csv_text) if s is not None]
    if len(sources) != 1:
        raise DatasetError("Provide exactly one of path, records, csv_text")
    if format is not None and path is None:
        raise DatasetError("format requires a file path")
    duck = _duckdb_ready()
    fmt = in_place_format(path, format, sheet, record_path) if path is not None else None
    if duck and fmt and project_root:
        return _register_in_place(Path(path), fmt, project_root=project_root, name=name,
                                  conversation_id=conversation_id, explicit_format=format,
                                  label=label,
                                  description=description, producer=producer,
                                  time_col=time_col, entity_col=entity_col, covers=covers)
    given = [k for k, v in (("time_col", time_col), ("entity_col", entity_col),
                            ("covers", covers)) if v is not None]
    if given:
        raise DatasetError(f"{', '.join(given)} describe a file read in place (CSV, TSV, JSONL, "
                           "a JSON array or Parquet, registered by path); this source is copied.")
    texts = {k: v for k, v in (("label", label), ("description", description),
                               ("producer", producer)) if v}
    if duck:
        return _register_copy(path=path, records=records, csv_text=csv_text, name=name,
                              sheet=sheet, record_path=record_path, format=format,
                              project_root=project_root, conversation_id=conversation_id,
                              texts=texts)

    source: Dict[str, Any]
    if path is not None:
        path = Path(path)  # accept str or Path from any caller
        df, used_sheet, used_member = _read_path(path, sheet, record_path, format)
        source = {"kind": "file", "path": str(path)}
        if format is not None:
            source["format"] = format
        if used_sheet is not None:
            source["sheet"] = used_sheet
        if used_member is not None:
            source["record_path"] = used_member
        default_name = path.name + (
            f":{used_sheet}" if used_sheet else f"#{used_member}" if used_member else ""
        )
    elif records is not None:
        df = _read_records(records)
        source = {"kind": "records"}
        default_name = "records"
    else:
        df = _read_csv_text(csv_text)
        source = {"kind": "csv_text"}
        default_name = "csv_text"

    return register_dataframe(
        df, name=name or default_name, source=source,
        project_root=project_root, conversation_id=conversation_id,
    )


# Rows per ``to_json`` call when a dataset is written.
JSONL_WRITE_CHUNK_ROWS = 20_000


def _write_jsonl(df, path: Path) -> None:
    """Write ``df`` as JSON lines, a slice of rows at a time.

    pandas holds the GIL for the whole of one ``to_json`` call.  Writing a
    329,000-row frame in one call stopped the server's event loop for up to
    0.8 s although it ran on a worker thread; in 20,000-row slices the
    longest stop was 70 ms and the file is byte-for-byte the same.
    """
    if len(df) <= JSONL_WRITE_CHUNK_ROWS:
        # One slice, an empty frame included: exactly the call it always was.
        df.to_json(path, orient="records", lines=True, date_format="iso", force_ascii=False)
        return
    with open(path, "w", encoding="utf-8") as fh:
        for start in range(0, len(df), JSONL_WRITE_CHUNK_ROWS):
            df.iloc[start:start + JSONL_WRITE_CHUNK_ROWS].to_json(
                fh, orient="records", lines=True, date_format="iso", force_ascii=False)


def register_dataframe(
    df,
    *,
    name: str,
    source: Dict[str, Any],
    project_root: Optional[str] = None,
    conversation_id: Optional[str] = None,
    lineage: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Store an in-memory DataFrame as a new dataset; return its describe.

    With DuckDB installed the frame is written to Parquet by DuckDB itself;
    without it, as JSON lines (the pandas fallback, which rounds floats to
    10 decimal places).
    """
    if _duckdb_ready():
        df.columns = [str(c) for c in df.columns]
        return _store_frame(df, name=name, source=source, project_root=project_root,
                            conversation_id=conversation_id, lineage=lineage)
    df = _finalize(df)
    dataset_id = new_dataset_id()
    ddir = _dataset_dir(dataset_id)
    ddir.mkdir(parents=True, exist_ok=False)
    try:
        os.chmod(ddir, 0o700)
    except OSError:
        pass

    datetime_cols = [c for c in df.columns if str(df[c].dtype).startswith("datetime64")]
    data_path = ddir / "data.jsonl"
    _write_jsonl(df, data_path)

    describe = describe_dataframe(df)
    meta = {
        "id": dataset_id,
        "name": name,
        "created_at": time.time(),
        "source": source,
        "project_root": project_root,
        **({"project_key": _project_key(project_root)} if project_root else {}),
        "conversation_id": conversation_id,
        "datetime_columns": datetime_cols,
        "dtypes": {c: str(df[c].dtype) for c in df.columns},
        "storage": "jsonl",
        "sha256": _file_sha256(data_path),
        **({"lineage": lineage} if lineage else {}),
        **describe,
    }
    _write_meta(dataset_id, meta)
    logger.info(f"dataset_store: registered {dataset_id} ({meta['name']}, {meta['row_count']} rows)")
    try:
        from app.utils.analytics import available
        if available():
            ensure_parquet(dataset_id)
            meta = load_meta(dataset_id)
    except Exception as e:  # noqa: BLE001 -- the JSONL copy is complete on its own
        logger.warning(f"dataset_store: parquet conversion of {dataset_id} skipped: {e}")
    return public_describe(meta)


# --------------------------------------------------------------------------- #
# Storage files
# --------------------------------------------------------------------------- #

_migrate_locks: Dict[str, threading.Lock] = {}
_migrate_locks_guard = threading.Lock()


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _write_meta(dataset_id: str, meta: Dict[str, Any]) -> None:
    path = _dataset_dir(dataset_id) / "meta.json"
    # A temporary file per writer.  Two registrations of one path (jobs that
    # declare the same output and exit together) write this record at once;
    # with one shared name their bytes interleaved and the slower rename
    # found the file already moved.
    tmp = path.with_name(f".meta.json.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    # Keep the listing index in step (design/dataset-reuse.md, section 6).
    # It is derived: a failure here is repaired by the next reconcile.
    from app.utils import dataset_catalog
    dataset_catalog.index_meta(meta)


def data_file(dataset_id: str) -> Path:
    """The dataset's current data file: Parquet if present, else JSONL."""
    ddir = _dataset_dir(dataset_id)
    for fname in ("data.parquet", "data.jsonl"):
        p = ddir / fname
        if p.is_file():
            return p
    raise DatasetError(f"Dataset {dataset_id} has no data file")


def _parquet_matches(path: Path, row_count: int, columns: List[str]) -> bool:
    """Read the written Parquet back and compare row count and column order."""
    import duckdb
    con = duckdb.connect(":memory:")
    try:
        lit = "'" + str(path).replace("'", "''") + "'"
        n = con.execute(f"SELECT count(*) FROM read_parquet({lit})").fetchone()[0]
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM read_parquet({lit})").fetchall()]
    finally:
        con.close()
    return n == row_count and cols == list(columns)


def _has_nested(df) -> bool:
    """True when some column holds JSON objects or arrays (dicts / lists)."""
    for c in df.columns:
        if str(df[c].dtype) != "object":
            continue
        for v in df[c].head(50):
            if isinstance(v, (dict, list)):
                return True
    return False


def ensure_parquet(dataset_id: str) -> Path:
    """Convert a JSONL dataset to Parquet, verified; return the data file.

    The JSONL is removed only after the Parquet file reads back with the
    same row count and columns.  If verification fails, the Parquet file is
    discarded and the JSONL path is returned unchanged.  Without DuckDB this
    is a no-op.
    """
    ddir = _dataset_dir(dataset_id)
    pq, jl = ddir / "data.parquet", ddir / "data.jsonl"
    if pq.is_file():
        return pq
    from app.utils.analytics import available
    if not available():
        return data_file(dataset_id)
    with _migrate_locks_guard:
        lock = _migrate_locks.setdefault(dataset_id, threading.Lock())
    with lock:
        if pq.is_file():
            return pq
        import duckdb
        df, meta = load_dataframe(dataset_id)
        tmp = ddir / "data.parquet.tmp"
        con = duckdb.connect(":memory:")
        try:
            lit = "'" + str(tmp).replace("'", "''") + "'"
            src = "'" + str(jl).replace("'", "''") + "'"
            cols = ", ".join('"' + str(c).replace('"', '""') + '"' for c in df.columns)
            # Convert from the JSONL with DuckDB's reader, not from the
            # pandas frame: a nested JSON object is a Python dict in pandas
            # and registers as a string, so ``data.verdict`` on a stored
            # finding (app/utils/output_store.py) failed to bind.  read_json
            # keeps it a STRUCT.  Columns are selected in the frame's order
            # so the verification below still holds.
            # Only when a column actually holds objects: for flat data the
            # frame's types are the contract (a date-like string stays a
            # string; read_json would promote it to TIMESTAMP and change
            # what rows read back as).
            if _has_nested(df):
                try:
                    con.execute(
                        f"COPY (SELECT {cols} FROM read_json({src}, "
                        f"format='newline_delimited')) TO {lit} (FORMAT parquet)")
                except duckdb.Error as e:
                    logger.debug(f"dataset_store: read_json conversion fell back: {e}")
                    con.register("__src", df)
                    con.execute(f"COPY __src TO {lit} (FORMAT parquet)")
            else:
                con.register("__src", df)
                con.execute(f"COPY __src TO {lit} (FORMAT parquet)")
        finally:
            con.close()
        if not _parquet_matches(tmp, len(df), list(df.columns)):
            tmp.unlink(missing_ok=True)
            logger.warning(f"dataset_store: parquet verification failed for {dataset_id}; keeping JSONL")
            return jl
        os.replace(tmp, pq)
        meta["storage"] = "parquet"
        meta["sha256"] = _file_sha256(pq)
        _write_meta(dataset_id, meta)
        jl.unlink(missing_ok=True)
        logger.info(f"dataset_store: {dataset_id} converted to parquet")
        return pq


def public_describe(meta: Dict[str, Any]) -> Dict[str, Any]:
    """The subset of meta returned to the model / API."""
    return {
        "id": meta["id"],
        "name": meta.get("name"),
        "row_count": meta.get("row_count"),
        "columns": meta.get("columns", []),
        "head": meta.get("head", []),
        "source": meta.get("source"),
        "conversation_id": meta.get("conversation_id"),
        "sha256": meta.get("sha256"),
        **({"lineage": meta["lineage"]} if meta.get("lineage") else {}),
        "vega_data": {"url": dataset_url(meta["id"])},
        **_view_describe(meta),
    }


def _view_describe(meta: Dict[str, Any]) -> Dict[str, Any]:
    """What a keyed or by-reference dataset adds to its describe."""
    try:
        if meta.get("storage") == "keyed":
            from app.utils import dataset_keyed
            cov = dataset_keyed.coverage_of(meta)
            out = {k: meta.get(k) for k in ("label", "key", "time_col", "entity_col", "partition")
                   if meta.get(k) is not None}
            out.update(storage="keyed", read_with=meta.get("name"), covers=cov.get("covers"),
                       partitions=cov.get("partitions"))
            if cov.get("truncated"):
                out["covers_truncated"] = True
            if cov.get("partitions_total"):
                out["partitions_total"] = cov["partitions_total"]
            return out
        if meta.get("storage") == "ref":
            from app.utils import dataset_refs
            return {"storage": "ref", **dataset_refs.describe_extra(meta)}
    except Exception as e:  # noqa: BLE001 -- a describe never fails for its extras
        logger.debug(f"dataset_store: describe extras for {meta.get('id')}: {e}")
    return {}


# --------------------------------------------------------------------------- #
# Read
# --------------------------------------------------------------------------- #

def load_meta(dataset_id: str) -> Dict[str, Any]:
    ddir = _dataset_dir(dataset_id)
    meta_path = ddir / "meta.json"
    if not meta_path.is_file():
        raise DatasetError(f"Unknown dataset: {dataset_id}")
    return json.loads(meta_path.read_text(encoding="utf-8"))


def _view_rows(meta: Dict[str, Any], *, limit: int, offset: int = 0,
               columns: Optional[List[str]] = None):
    """Rows of a keyed or by-reference dataset, read with DuckDB and LIMIT."""
    from app.utils import dataset_keyed as K
    from app.utils import dataset_refs as R
    from app.utils.dataset_io import DatasetIOError
    try:
        if meta.get("storage") == "keyed":
            return K.read_rows(meta, limit=limit, offset=offset, columns=columns)
        return R.read_rows(meta, limit=limit, offset=offset, columns=columns)
    except (K.KeyedError, DatasetIOError) as e:
        raise DatasetError(str(e)) from None


def distinct_values(dataset_id: str, column: str, limit: int = 1_000_000) -> List[Any]:
    """Distinct non-NULL values of one column, read with DuckDB whatever the
    dataset's kind (a by-reference file of 10 M rows is not loaded).
    Raises ``DatasetError``."""
    from app.utils import dataset_io as io_
    meta = load_meta(dataset_id)
    have = [c.get("name") for c in meta.get("columns") or []]
    if column not in have:
        raise DatasetError(f"Dataset {dataset_id} has no column {column!r}; columns: {have}")
    if is_view_dataset(meta):
        from app.utils import dataset_keyed as K
        from app.utils import dataset_refs as R
        try:
            sql, _files = (K.view_sql(meta) if meta.get("storage") == "keyed" else R.view_sql(meta))
        except (K.KeyedError, io_.DatasetIOError) as e:
            raise DatasetError(str(e)) from None
    else:
        pq = ensure_parquet(dataset_id)
        if pq.suffix != ".parquet":
            df, _ = load_dataframe(dataset_id)
            return df[column].dropna().unique().tolist()[:limit]
        sql = f"SELECT * FROM read_parquet({io_.qlit(str(pq))})"
    con = io_.connect()
    try:
        q = io_.qident(column)
        rows = con.execute(f"SELECT DISTINCT {q} FROM ({sql}) WHERE {q} IS NOT NULL "
                           f"LIMIT {int(limit)}").fetchall()
    finally:
        con.close()
    return [io_.json_value(r[0]) for r in rows]


def is_view_dataset(meta: Dict[str, Any]) -> bool:
    """Keyed and by-reference datasets have no data file of their own."""
    return meta.get("storage") in ("keyed", "ref")


def keyed_content_sha256(meta: Dict[str, Any]) -> str:
    """A keyed dataset's content: the hash of its sorted (partition, file hash) list."""
    parts = sorted((k, p.get("sha256")) for k, p in (meta.get("parts") or {}).items())
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def recorded_sha256(meta: Dict[str, Any]) -> Optional[str]:
    """The hash an observation of this dataset attests (design/dataset-reuse.md §15)."""
    if meta.get("storage") == "keyed":
        return keyed_content_sha256(meta)
    return meta.get("sha256")


def current_sha256(meta: Dict[str, Any]) -> str:
    """The content hash now: a copy's data file, a by-reference dataset's file
    re-hashed, a keyed dataset's partition list.  Raises ``DatasetError``."""
    if meta.get("storage") == "keyed":
        return keyed_content_sha256(meta)
    if meta.get("storage") == "ref":
        p = Path((meta.get("file") or {}).get("path") or "")
        if not p.is_file():
            raise DatasetError(f"Dataset {meta.get('id')}: its file {p} no longer exists")
        return _file_sha256(p)
    return _file_sha256(data_file(meta["id"]))


def load_dataframe(dataset_id: str):
    import pandas as pd
    meta = load_meta(dataset_id)
    if is_view_dataset(meta):
        cols, rows = _view_rows(meta, limit=ingest_row_limit())
        return pd.DataFrame.from_records(rows, columns=cols), meta
    data_path = data_file(dataset_id)
    if data_path.suffix == ".parquet":
        import duckdb
        con = duckdb.connect(":memory:")
        try:
            lit = "'" + str(data_path).replace("'", "''") + "'"
            df = con.execute(f"SELECT * FROM read_parquet({lit})").df()
        finally:
            con.close()
        return df, meta
    if data_path.stat().st_size == 0:
        return pd.DataFrame(columns=list(meta.get("dtypes", {}).keys())), meta
    df = pd.read_json(data_path, lines=True, dtype=False, convert_dates=False)
    for col in meta.get("datetime_columns", []):
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    return df, meta


def read_rows(
    dataset_id: str,
    *,
    limit: Optional[int] = None,
    offset: int = 0,
    columns: Optional[List[str]] = None,
    hard_max: int = MAX_SERVE_ROWS,
) -> Dict[str, Any]:
    """Return ``{rows, row_count, offset, limit, truncated, columns}``."""
    offset = max(0, int(offset or 0))
    if limit is None:
        limit = DEFAULT_SERVE_ROWS
    limit = max(0, min(int(limit), hard_max))
    meta = load_meta(dataset_id)
    if is_view_dataset(meta):
        # LIMIT/OFFSET in DuckDB: nothing loads the file into pandas.
        cols, rows = _view_rows(meta, limit=limit, offset=offset, columns=columns)
        total = int(meta.get("row_count") or 0)
        return {"id": dataset_id, "name": meta.get("name"), "row_count": total,
                "offset": offset, "limit": limit, "returned": len(rows),
                "truncated": offset + len(rows) < total, "columns": cols, "rows": rows}
    df, meta = load_dataframe(dataset_id)
    total = len(df)
    if columns:
        missing = [c for c in columns if c not in df.columns]
        if missing:
            raise DatasetError(f"Unknown columns: {missing}. Available: {list(df.columns)}")
        df = df[columns]
    window = df.iloc[offset: offset + limit]
    rows = [
        {k: _json_safe(v) for k, v in row.items()}
        for row in window.to_dict(orient="records")
    ]
    return {
        "id": dataset_id,
        "name": meta.get("name"),
        "row_count": total,
        "offset": offset,
        "limit": limit,
        "returned": len(rows),
        "truncated": offset + len(rows) < total,
        "columns": list(df.columns),
        "rows": rows,
    }


def rows_as_csv(dataset_id: str, *, limit: Optional[int] = None, columns: Optional[List[str]] = None) -> str:
    meta = load_meta(dataset_id)
    if is_view_dataset(meta):
        import pandas as pd
        n = MAX_SERVE_ROWS if limit is None else min(int(limit), MAX_SERVE_ROWS)
        have = [c["name"] for c in meta.get("columns") or []]
        cols, rows = _view_rows(meta, limit=n, columns=[c for c in (columns or []) if c in have] or None)
        return pd.DataFrame.from_records(rows, columns=cols).to_csv(index=False)
    df, _ = load_dataframe(dataset_id)
    if columns:
        df = df[[c for c in columns if c in df.columns]]
    if limit is not None:
        df = df.head(min(int(limit), MAX_SERVE_ROWS))
    return df.to_csv(index=False)


def _list_entry(meta: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": meta["id"],
        "name": meta.get("name"),
        "row_count": meta.get("row_count"),
        "columns": [c["name"] for c in meta.get("columns", [])],
        "source": meta.get("source"),
        "conversation_id": meta.get("conversation_id"),
        "created_at": meta.get("created_at"),
    }


def _scan_datasets(conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every dataset, by reading every ``meta.json``.  The listing before
    the catalogue existed; kept as the fallback when the catalogue fails."""
    out: List[Dict[str, Any]] = []
    root = store_root()
    for entry in sorted(root.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or not is_valid_dataset_id(entry.name):
            continue
        try:
            meta = json.loads((entry / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if conversation_id and meta.get("conversation_id") not in (None, conversation_id):
            continue
        out.append(_list_entry(meta))
    out.sort(key=lambda m: m.get("created_at") or 0, reverse=True)
    return out


def list_datasets(conversation_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """Every dataset (of one conversation, plus unscoped ones, when given),
    newest first, each with all its column names.

    The catalogue picks the ids, so a conversation's listing reads only its
    own records; without it every ``meta.json`` in the store was read
    (6.4 s for a conversation with 19 datasets in a store of 16,198).
    For a filtered, paged listing use ``dataset_catalog.query``.
    """
    try:
        from app.utils import dataset_catalog
        wanted = dataset_catalog.ids(conversation_id=conversation_id, include_unscoped=True)
    except Exception as e:  # noqa: BLE001 -- the index is an optimisation, never a dependency
        logger.warning(f"dataset_store: catalogue unavailable, scanning the store: {e}")
        return _scan_datasets(conversation_id)
    out: List[Dict[str, Any]] = []
    root = store_root()
    for dataset_id in wanted:
        try:
            meta = json.loads((root / dataset_id / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if conversation_id and meta.get("conversation_id") not in (None, conversation_id):
            continue
        out.append(_list_entry(meta))
    out.sort(key=lambda m: m.get("created_at") or 0, reverse=True)
    return out


def drop_dataset(dataset_id: str) -> bool:
    """Remove a dataset.  A keyed one goes to the trash for 7 days; a
    by-reference one loses its record, never its file."""
    ddir = _dataset_dir(dataset_id)
    if not ddir.is_dir():
        return False
    try:
        meta = load_meta(dataset_id)
    except (DatasetError, ValueError):
        meta = {}
    if meta.get("storage") == "keyed":
        from app.utils import dataset_keyed
        return dataset_keyed.drop(dataset_id)
    if meta.get("storage") == "ref":
        from app.utils import dataset_refs
        dataset_refs.drop(meta)
    shutil.rmtree(ddir, ignore_errors=True)
    from app.utils import dataset_catalog
    dataset_catalog.remove(dataset_id)
    return True
