"""Isolated DuckDB execution for ``analyze`` (design/local-analytics.md, Engine).

One connection per call; no state survives it.  Inputs are exposed as views
over their files, and only those files (plus the call's scratch directory)
are in ``allowed_paths``/``allowed_directories``.  External access is then
disabled and the configuration locked, so the SQL cannot read, write or
fetch anything else even if it gets past the guard.

Probed on DuckDB 1.5.6 (recorded in the spec's Decisions): a view over a
file survives the lock only when the file is in ``allowed_paths``; paths
must be ``realpath``ed (macOS ``/var`` is ``/private/var``).
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence

from .guard import GuardResult, SqlRejected, check_sql

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_MEMORY_LIMIT = "2GB"
DEFAULT_THREADS = 4

_ALIAS_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_READERS = {
    ".parquet": "read_parquet",
    ".csv": "read_csv",
    ".tsv": "read_csv",
    ".jsonl": "read_json",
    ".ndjson": "read_json",
    ".json": "read_json",
}


def result_row_limit() -> int:
    """Most rows a query may return when the caller passes no ``max_rows``.

    A result is stored as a dataset, so this is the dataset store's ingest
    limit (``ZIYA_DATASET_MAX_ROWS``, 1,000,000 unless set), read per call.
    """
    from app.utils.dataset_store import ingest_row_limit
    return ingest_row_limit()


class AnalyticsError(Exception):
    """A query that did not produce a result.

    ``kind`` is one of: rejected, input, binder, timeout, too_large, engine,
    duplicate_output_column.
    ``columns`` (binder errors only) maps each referenced input to
    ``{column: type}``, so the model can fix the query without a separate
    describe call.
    """

    def __init__(self, kind: str, message: str,
                 columns: Optional[Dict[str, Dict[str, str]]] = None):
        super().__init__(message)
        self.kind = kind
        self.columns = columns or {}


@dataclass
class QueryResult:
    columns: List[str]
    types: List[str]
    rows: List[tuple]
    elapsed_s: float
    engine_version: str
    referenced: GuardResult = field(default_factory=GuardResult)
    # Set when the result was written to ``result_path`` instead of fetched.
    count: Optional[int] = None

    @property
    def row_count(self) -> int:
        return len(self.rows) if self.count is None else self.count


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_str(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _reader_for(path: Path) -> str:
    reader = _READERS.get(path.suffix.lower())
    if reader is None:
        raise AnalyticsError(
            "input",
            f"Unsupported input format {path.suffix!r} for {path.name}; "
            f"supported: {', '.join(sorted(_READERS))}.",
        )
    return reader


def _view_sql(alias: str, path: Path) -> str:
    reader = _reader_for(path)
    args = _quote_str(str(path))
    if path.suffix.lower() == ".tsv":
        args += ", delim='\\t'"
    return f"CREATE VIEW {_quote_ident(alias)} AS SELECT * FROM {reader}({args})"


@dataclass
class ViewInput:
    """An input that is a SELECT over several files, with stored column types:
    a keyed dataset's partitions, or a file read with the types recorded at
    registration (design/dataset-reuse.md §13).  ``sql`` reads only ``files``,
    by their real paths; the engine puts them in ``allowed_paths``."""
    sql: str
    files: List[Path] = field(default_factory=list)


def run_query(
    sql: str,
    inputs: Mapping[str, Any],
    *,
    macros: Sequence[str] = (),
    macro_names: Iterable[str] = (),
    macro_table_args: Optional[Mapping[str, Sequence[int]]] = None,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_rows: Optional[int] = None,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    skip_guard: bool = False,
    result_path: Optional[Path] = None,
) -> QueryResult:
    """Run one guarded read-only query over ``inputs`` (alias -> file path).

    ``macros`` are CREATE MACRO statements installed by the server after the
    lock; ``macro_names`` are the table macros the guard should permit.
    ``skip_guard`` exists only so tests can prove the engine layer holds on
    its own; no production caller sets it.  ``max_rows`` unset means
    ``result_row_limit()``.

    ``result_path``: write the result to this Parquet file with DuckDB's own
    writer and fetch no rows (``rows`` is empty, ``count`` is the row
    count).  ``analyze`` stores results this way, so a value is what the
    query returned: fetched into Python and written out as JSON lines,
    ``1.5e-11`` came back as ``0.0`` and microseconds were dropped.
    """
    import duckdb

    if max_rows is None:
        max_rows = result_row_limit()

    resolved: Dict[str, Path] = {}
    views: Dict[str, ViewInput] = {}
    view_files: List[Path] = []
    for alias, raw in inputs.items():
        if not isinstance(alias, str) or not _ALIAS_RE.match(alias):
            raise AnalyticsError("input", f"Invalid input alias {alias!r}.")
        if isinstance(raw, ViewInput):
            for f in raw.files:
                rf = Path(os.path.realpath(str(f)))
                if str(rf) != str(f) or not rf.is_file():
                    raise AnalyticsError("input", f"Input {alias!r}: file not found: {f}")
                view_files.append(rf)
            views[alias] = raw
            continue
        p = Path(os.path.realpath(str(raw)))
        if not p.is_file():
            raise AnalyticsError("input", f"Input {alias!r} not found: {raw}")
        _reader_for(p)
        resolved[alias] = p

    referenced = GuardResult()
    if not skip_guard:
        try:
            referenced = check_sql(sql, list(resolved) + list(views), macro_names, macro_table_args)
        except SqlRejected as e:
            hint = comma_hint(str(e), sql)
            raise AnalyticsError("rejected", f"{e}\n{hint}" if hint else str(e)) from None

    scratch = Path(os.path.realpath(tempfile.mkdtemp(prefix="ziya-analyze-")))
    con = duckdb.connect(":memory:")
    timer: Optional[threading.Timer] = None
    timed_out = threading.Event()
    try:
        allowed = list(resolved.values()) + view_files
        paths_list = "[" + ", ".join(_quote_str(str(p)) for p in allowed) + "]"
        if allowed:
            con.execute(f"SET allowed_paths={paths_list}")
        con.execute(f"SET allowed_directories=[{_quote_str(str(scratch))}]")
        con.execute(f"SET temp_directory={_quote_str(str(scratch))}")
        con.execute("SET enable_external_access=false")
        con.execute("SET autoload_known_extensions=false")
        con.execute("SET autoinstall_known_extensions=false")
        con.execute(f"SET memory_limit={_quote_str(memory_limit)}")
        con.execute(f"SET threads={int(threads)}")
        # Bins of zoned timestamps must not depend on the host's zone.
        con.execute("SET TimeZone='UTC'")
        con.execute("SET lock_configuration=true")
        for alias, p in resolved.items():
            con.execute(_view_sql(alias, p))
        for alias, v in views.items():
            con.execute(f"CREATE VIEW {_quote_ident(alias)} AS {v.sql}")
        for m in macros:
            con.execute(m)

        def _interrupt() -> None:
            timed_out.set()
            con.interrupt()

        timer = threading.Timer(timeout_s, _interrupt)
        timer.daemon = True
        started = time.monotonic()
        timer.start()
        dups: List[str] = []
        count: Optional[int] = None
        try:
            if result_path is not None:
                # Names first: CREATE TABLE AS renames a duplicate (a, a_1)
                # where the check below must see it.
                desc = con.execute("DESCRIBE " + sql).fetchall()
                columns = [r[0] for r in desc]
                types = [str(r[1]) for r in desc]
                dups = duplicate_columns(columns)
                rows = []
                if not dups:
                    con.execute("CREATE TEMP TABLE __z_result AS " + sql)
                    count = int(con.execute("SELECT count(*) FROM __z_result").fetchone()[0])
            else:
                cur = con.execute(sql)
                columns = [d[0] for d in (cur.description or [])]
                types = [str(d[1]) for d in (cur.description or [])]
                dups = duplicate_columns(columns)
                rows = [] if dups else cur.fetchmany(max_rows + 1)
        except Exception as e:  # noqa: BLE001
            if timed_out.is_set():
                raise AnalyticsError(
                    "timeout", f"The query exceeded the {timeout_s:g}s limit and was stopped."
                ) from None
            raise _classify(e, con, referenced, {**resolved, **views}, sql) from None
        finally:
            timer.cancel()
        elapsed = time.monotonic() - started
        if dups:
            # A result is stored as a dataset; two columns of one name
            # would silently drop one of them (D-49, spec §2.3).
            raise AnalyticsError(
                "duplicate_output_column",
                "The result has duplicate column names: "
                + ", ".join(dups)
                + ". Rename before chaining; see interval_join chaining "
                "(SELECT * EXCLUDE (iv, n_matches, ambiguous), iv AS leg, ...).",
            )
        if len(rows) > max_rows or (count is not None and count > max_rows):
            raise AnalyticsError(
                "too_large",
                f"The result has more than {max_rows:,} rows. Aggregate further "
                f"or add a LIMIT.",
            )
        if result_path is not None:
            from app.utils.dataset_io import parquet_safe_select
            out = scratch / "result.parquet"
            con.execute(f"COPY ({parquet_safe_select(con, '__z_result')}) TO "
                        f"{_quote_str(str(out))} (FORMAT parquet)")
            shutil.move(str(out), str(result_path))
        return QueryResult(columns, types, rows, elapsed, duckdb.__version__, referenced,
                           count=count)
    finally:
        if timer is not None:
            timer.cancel()
        con.close()
        shutil.rmtree(scratch, ignore_errors=True)


def duplicate_columns(columns: Sequence[str]) -> List[str]:
    """Names that occur more than once, compared as DuckDB binds them
    (case-insensitively), in first-seen order."""
    seen: Dict[str, int] = {}
    for c in columns:
        k = str(c).lower()
        seen[k] = seen.get(k, 0) + 1
    out: List[str] = []
    for c in columns:
        k = str(c).lower()
        if seen.get(k, 0) > 1 and k not in {o.lower() for o in out}:
            out.append(c)
    return out


def _classify(exc: Exception, con, referenced: GuardResult,
              resolved: Mapping[str, Path], sql: str = "") -> AnalyticsError:
    import duckdb

    msg = str(exc).strip()
    if isinstance(exc, duckdb.BinderException):
        # Names and types: most binder errors on a file read in place are a
        # type the query did not expect (a date column compared with LIKE).
        columns: Dict[str, Dict[str, str]] = {}
        names = referenced.tables or set(resolved)
        for alias in resolved:
            if alias.lower() not in names:
                continue
            try:
                columns[alias] = {r[0]: str(r[1]) for r in con.execute(
                    f"DESCRIBE {_quote_ident(alias)}").fetchall()}
            except Exception:  # noqa: BLE001
                pass
        hint = binder_hint(msg)
        return AnalyticsError("binder", f"{msg}\n{hint}" if hint else msg, columns)
    if isinstance(exc, duckdb.PermissionException):
        return AnalyticsError("rejected", msg)
    if isinstance(exc, duckdb.ParserException):
        # The comma first: after a stray comma the parser stops at whatever
        # follows, often a keyword (LIMIT, SELECT), which is not a name here.
        hint = comma_hint(msg, sql) or keyword_hint(msg)
        if hint:
            return AnalyticsError("engine", f"{msg}\n{hint}")
    return AnalyticsError("engine", msg)


_ARG_TYPES_RE = re.compile(
    r"""argument types '([^'(]+)\(([^']*)\)'|function call "([^"(]+)\(([^"]*)\)\"""")
_TEXT_FUNCTIONS = frozenset({
    "~~", "~~*", "!~~", "!~~*", "like", "ilike", "substr", "substring", "length", "lower", "upper",
    "strpos", "contains", "starts_with", "ends_with", "prefix", "suffix", "split_part", "left",
    "right", "regexp_matches", "regexp_extract", "regexp_replace", "replace", "trim",
})
_TIME_TYPES = ("DATE", "TIMESTAMP", "TIME")


def binder_hint(message: str) -> Optional[str]:
    """What to do about a binder error that is a type the query did not expect.

    A file is read with the types it holds: a quoted number is text, a date
    column is a DATE.  Queries written for the old reader's types fail here
    (66 of 110 on real files: .ziya/reader-validation-1215), and DuckDB's
    "add explicit type casts" does not say which cast.  None for any other
    binder error (an unknown column, an ambiguous name).
    """
    msg = message or ""
    text_cast = ("The column is text, as the file holds it. For a number use "
                 "TRY_CAST(col AS DOUBLE); for a time, TRY_CAST(col AS TIMESTAMP) (TIMESTAMPTZ "
                 "when the value carries an offset). A value that does not convert becomes NULL.")
    if "Cannot compare values of type" in msg and "VARCHAR" in msg:
        return text_cast
    m = _ARG_TYPES_RE.search(msg)
    if not m:
        return None
    fn = (m.group(1) or m.group(3) or "").strip().lower()
    args = [a.strip() for a in (m.group(2) or m.group(4) or "").split(",")]
    first = args[0] if args else ""
    if fn in _TEXT_FUNCTIONS:
        if first.startswith(_TIME_TYPES):
            return (f"The column is a {first}, not text. Compare it as a time (col >= DATE "
                    "'2026-01-01' AND col < DATE '2026-02-01'), take a part of it with "
                    "date_trunc('month', col) or strftime(col, '%Y-%m'), or write "
                    "CAST(col AS VARCHAR) to treat it as text.")
        if first and first not in ("VARCHAR", "STRING_LITERAL"):
            return f"The column is a {first}, not text: write CAST(col AS VARCHAR) to treat it as text."
        return None
    if "VARCHAR" in args:
        return text_cast
    return None


_NEAR_RE = re.compile(r'syntax error at or near "([^"]+)"')
_KEYWORDS: Optional[frozenset] = None
_KEYWORDS_LOCK = threading.Lock()


def comma_hint(message: str, sql: str) -> Optional[str]:
    """What to do when a parser error is a comma with nothing on one side.

    DuckDB accepts a trailing comma in a select list, in GROUP BY and in an
    IN list, so those are not errors.  What it refuses, with a message that
    names only the token it stopped at: two commas in a row or a comma
    straight after SELECT or ``(`` (stops at the comma); a comma before the
    ``)`` of a call (stops at the parenthesis); a comma that ends ORDER BY
    or a WITH list (stops at the next keyword, which ``keyword_hint`` would
    then call a name).  Decided on the statement's tokens, so a comma
    inside a string never counts.  None for anything else.
    """
    m = _NEAR_RE.search(message or "")
    # The guard parses the statement before DuckDB sees it and refuses some
    # of these itself ("could not be parsed", with no token): then the
    # first such comma in the statement is taken.
    if not sql or (not m and "could not be parsed" not in (message or "")):
        return None
    near = m.group(1).lower() if m else None
    try:
        import sqlglot
        from sqlglot.tokens import TokenType as T
        tokens = sqlglot.tokenize(sql, read="duckdb")
    except Exception:  # noqa: BLE001 -- a hint never replaces the error
        return None
    for prev, tok in zip(tokens, tokens[1:]):
        first = (tok.text or "").split(" ")[0].lower()
        if near is not None and first != near:
            continue
        if tok.token_type == T.COMMA and prev.token_type in (T.COMMA, T.L_PAREN, T.SELECT):
            what = ("two commas in a row" if prev.token_type == T.COMMA
                    else f"a comma straight after {prev.text.upper()}")
            return (f"The statement has {what}: an item is missing before the comma. "
                    "Remove the extra comma or write the missing item.")
        if prev.token_type != T.COMMA:
            continue
        if tok.token_type == T.R_PAREN:
            return ("A comma comes straight before this \")\": the call's last argument is "
                    "missing. Remove the comma or write the argument.")
        if tok.token_type not in (T.COMMA, T.VAR, T.IDENTIFIER, T.STRING, T.NUMBER):
            return (f"A comma comes straight before {tok.text.upper()}, with nothing after it. "
                    f"Remove that comma ({tok.text.upper()} is not a name here).")
    return None


def _duckdb_keywords() -> frozenset:
    """DuckDB's keywords, from its own catalogue, read once per process."""
    global _KEYWORDS
    if _KEYWORDS is None:
        with _KEYWORDS_LOCK:
            if _KEYWORDS is None:
                import duckdb
                con = duckdb.connect(":memory:")
                try:
                    _KEYWORDS = frozenset(
                        str(r[0]).lower()
                        for r in con.execute("SELECT keyword_name FROM duckdb_keywords()").fetchall())
                finally:
                    con.close()
    return _KEYWORDS


def keyword_hint(message: str) -> Optional[str]:
    """What to do when a parser error stops at a keyword used as a name.

    DuckDB takes an alias without AS only when it is not a keyword, so
    ``count(*) rows`` and ``s start`` fail at the keyword with nothing that
    says why (357 of 1,963 analyze failures in Task Card runs:
    round1-usage.md §6.1).  None when the token is not a keyword.
    """
    m = _NEAR_RE.search(message or "")
    if not m:
        return None
    word = m.group(1)
    try:
        if word.lower() not in _duckdb_keywords():
            return None
    except Exception:  # noqa: BLE001 -- a hint never replaces the error
        return None
    return (f'"{word}" is a keyword in DuckDB SQL. As a name it must be written with AS '
            f'or in double quotes: an alias written without AS, as in count(*) {word}, '
            f'becomes count(*) AS {word} or count(*) "{word}"; a column or table named '
            f'{word} is written "{word}".')
