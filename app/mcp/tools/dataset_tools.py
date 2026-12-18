"""
Builtin ``dataset_*`` tools: tabular data by reference.

``dataset_register`` makes a dataset of a file (read where it lies when
DuckDB reads its format), inline records or CSV text, and returns a compact
schema summary plus a ``ziya://dataset/<id>`` handle.  Vega-Lite specs
reference the handle via ``data: {"url": "ziya://dataset/<id>"}``; the
frontend resolves it to inline rows at render time (see
design/dataset-store.md), so the model never transcribes data into a spec
and large files never enter the prompt.  design/dataset-reuse.md covers the
kinds of dataset, keyed datasets and coverage.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Literal, Optional, Union

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.fileio import (
    _resolve_and_validate, _get_project_root, _get_all_readable_prefixes,
)
from app.utils.logging_utils import logger


def _conversation_id() -> Optional[str]:
    try:
        from app.context import get_conversation_id_or_none
        return get_conversation_id_or_none()
    except Exception:
        return None


def _err(message: str) -> Dict[str, Any]:
    return {"error": True, "message": message}


def _identity_root(project_root: str) -> str:
    """The project a dataset or entity set belongs to.

    Inside a Task Card block with ``scope.cwd`` the workspace is a
    subdirectory, and the scope token a spawned script holds names the
    card's root.  Records are keyed on the card's root so that a tool and
    the script it spawns see the same ones (design/dataset-reuse.md,
    section 5).  Relative paths still resolve against the workspace.
    """
    try:
        from app.utils.evidence.service import ledger_root
        return ledger_root(project_root) or project_root
    except Exception:  # noqa: BLE001 -- outside a card the workspace is the project
        return project_root


# Set by the executor on every builtin call; never a tool argument.
_INJECTED_ARGS = frozenset({"conversation_id"})


def _unknown_args(kwargs: Dict[str, Any], schema: Any) -> List[str]:
    """Arguments the tool does not have.  The executor passes the model's
    arguments straight to ``execute``, so an argument a tool no longer
    takes would otherwise be accepted and ignored."""
    known = set(schema.model_fields)
    return sorted(k for k in kwargs
                  if k not in known and k not in _INJECTED_ARGS and not k.startswith("_"))


# --------------------------------------------------------------------------- #
# dataset_register
# --------------------------------------------------------------------------- #

class DatasetRegisterInput(BaseModel):
    path: Optional[str] = Field(
        None,
        description="Tabular file (project-relative or absolute): .csv .tsv .jsonl .parquet and a "
                    ".json array are read where they lie; .xlsx .xls and other JSON documents are copied.",
    )
    records: Optional[List[Dict[str, Any]]] = Field(
        None, description="Inline rows (list of objects) — e.g. a tool result you want to chart.",
    )
    csv_text: Optional[str] = Field(None, description="Inline CSV/TSV text (delimiter sniffed).")
    name: Optional[str] = Field(None, description="Display name (defaults to file name).")
    sheet: Optional[str] = Field(None, description="Workbook sheet name; required when the workbook has several.")
    format: Optional[Literal["csv", "tsv", "json", "jsonl", "parquet"]] = Field(
        None,
        description="Explicit file format, overriding the filename extension. Requires path; useful for .out or extensionless files.",
    )
    record_path: Optional[str] = Field(
        None,
        description="For a JSON file, select its table member using dotted keys (e.g. 'run.items'). Required when several tables are present.",
    )
    label: Optional[str] = Field(None, description="Words a later dataset_search may use (t.minute loss).")
    description: Optional[str] = Field(None, description="What the rows are, for a later reader.")
    time_col: Optional[str] = Field(
        None, description="A file read in place: the TIMESTAMP or DATE column its covers refer to.")
    entity_col: Optional[str] = Field(
        None, description="A file read in place: the column the rows are per (device, host, customer).")
    covers: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Field(
        None, description="A file read in place: what was asked of the source to make it, "
                          "{t0, t1, entities, provisional?} or a list of them (as dataset_append's cover). "
                          "Registering the same path again replaces them.")
    key: Optional[List[str]] = Field(
        None, description="Make a keyed dataset instead (needs name): the columns that identify a "
                          "row. The file or records are its first batch; add more with dataset_append.")


class DatasetRegisterTool(BaseMCPTool):
    name: str = "dataset_register"
    description: str = (
        "Make a dataset of a file, inline records or CSV text. A CSV, TSV, JSONL, JSON-array or "
        "Parquet file needs no registration to be read or to see its columns: analyze(sql=..., "
        "inputs={'t': path}) reads it where it lies, and a job's declared outputs are registered for "
        "you. Registering such a file reads it where it lies too: no copy, no row limit, column types "
        "taken from the whole file; registering the same path again updates its one dataset. A "
        "workbook, another JSON document, records and CSV text are copied (at most 1,000,000 rows). "
        "Returns row count, per-column types (vega_type: quantitative/temporal/nominal/ordinal "
        "— trust these), null counts, ranges, a 5-row head, and vega_data: {url: "
        "'ziya://dataset/<id>'}. Put that object in a Vega-Lite spec's `data` field instead of "
        "inlining values, and use Vega-Lite `transform` (aggregate/bin/filter/window) for "
        "computation. Never hand-copy numbers out of a file."
    )
    InputSchema = DatasetRegisterInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_store as ds
        project_root = _get_project_root(kwargs)
        unknown = _unknown_args(kwargs, DatasetRegisterInput)
        if unknown:
            return _err(f"dataset_register does not take {', '.join(unknown)}. Its arguments: "
                        f"{', '.join(DatasetRegisterInput.model_fields)}.")
        path_arg = (kwargs.get("path") or "").strip().strip("'\"") or None
        records = kwargs.get("records")
        csv_text = kwargs.get("csv_text")
        resolved = None
        if path_arg:
            # In a worker thread: the allowlist walks every user skills root.
            def _validate():
                return _resolve_and_validate(
                    path_arg, project_root,
                    allowed_absolute_prefixes=_get_all_readable_prefixes(),
                )
            try:
                resolved = await asyncio.to_thread(_validate)
            except ValueError:
                return _err(f"Path '{path_arg}' is outside the allowed directories.")
            if not resolved.is_file():
                return _err(f"Not a file: {path_arg}")
        if kwargs.get("key"):
            return await _register_keyed(kwargs, resolved, project_root)
        try:
            # Reading a large file is CPU-bound; keep it off the loop.
            return await asyncio.to_thread(
                ds.register_dataset,
                path=resolved,
                records=records,
                csv_text=csv_text,
                name=kwargs.get("name"),
                sheet=kwargs.get("sheet"),
                record_path=kwargs.get("record_path"),
                format=kwargs.get("format"),
                project_root=_identity_root(project_root),
                conversation_id=_conversation_id(),
                label=kwargs.get("label"),
                description=kwargs.get("description"),
                time_col=kwargs.get("time_col"),
                entity_col=kwargs.get("entity_col"),
                covers=kwargs.get("covers"),
            )
        except ds.DatasetError as e:
            return _err(str(e))
        except Exception as e:  # pandas/openpyxl surface many error types
            logger.warning(f"dataset_register failed: {e}")
            return _err(f"Could not register dataset: {e}")


async def _register_keyed(kwargs: Dict[str, Any], resolved: Any, project_root: str) -> Dict[str, Any]:
    """``dataset_register(key=...)``: a keyed dataset whose first batch is the
    file or the records (the HTTP ``register`` with ``key`` does the same)."""
    from app.utils import dataset_keyed as K
    if not kwargs.get("name"):
        return _err("A keyed dataset needs name: the table's own name, lower case (orders_daily).")
    copied_only = [k for k in ("csv_text", "sheet", "record_path") if kwargs.get(k)]
    if copied_only:
        return _err(f"{', '.join(copied_only)} cannot make a keyed dataset; pass path or records.")
    fields = {k: kwargs.get(k) for k in ("records", "format", "key", "time_col", "entity_col",
                                         "label", "description") if kwargs.get(k) is not None}
    if resolved is not None:
        fields["path"] = str(resolved)
    if kwargs.get("covers") is not None:
        fields["cover"] = kwargs["covers"]
    try:
        return await asyncio.to_thread(
            K.append, _identity_root(project_root), kwargs["name"],
            allowed_prefixes=[str(resolved)] if resolved is not None else [],
            conversation_id=_conversation_id(), via="tool", **fields)
    except K.KeyedError as e:
        return {"error": True, "code": e.code, "message": str(e), **e.details}


def _find_dataset(ref: Any, project_root: str) -> Dict[str, Any]:
    """The record of a dataset id or of a keyed dataset's name.  Raises
    ``dataset_store.DatasetError``."""
    from app.utils import dataset_keyed as K
    from app.utils import dataset_store as ds
    ref = (ref or "").strip() if isinstance(ref, str) else ""
    if ds.is_valid_dataset_id(ref):
        return ds.load_meta(ref)
    meta = K.find(_identity_root(project_root), ref) if ref else None
    if meta is None:
        raise ds.DatasetError(f"No dataset {ref!r}: give a ds_ id, or the name of a keyed dataset "
                              "of this project (dataset_list or dataset_search finds it).")
    return meta


# --------------------------------------------------------------------------- #
# dataset_describe
# --------------------------------------------------------------------------- #

class DatasetDescribeInput(BaseModel):
    id: str = Field(..., description="Dataset id (ds_…), or a keyed dataset's name.")
    t0: Optional[str] = Field(None, description="With t1: say what of [t0, t1) the dataset covers "
                                                "and what is missing (ISO 8601, UTC).")
    t1: Optional[str] = Field(None, description="End of the window, exclusive.")
    entities: Optional[Union[List[str], str]] = Field(
        None, description="The ids to ask about, \"@name\" for a saved set, or \"all\".")


class DatasetDescribeTool(BaseMCPTool):
    name: str = "dataset_describe"
    description: str = (
        "Schema summary for a dataset (by id, or a keyed dataset by name): columns with type, "
        "vega_type, nulls, ranges/samples, row count, 5-row head, its ziya://dataset URL, and for "
        "a keyed or covered dataset its covers. With t0/t1 (and entities) it also says what of "
        "that window is covered, missing and provisional, as dataset_search does for a hit."
    )
    InputSchema = DatasetDescribeInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_store as ds
        from app.utils.dataset_search import SearchError, answer_for
        project_root = _get_project_root(kwargs)
        unknown = _unknown_args(kwargs, DatasetDescribeInput)
        if unknown:
            return _err(f"dataset_describe does not take {', '.join(unknown)}. Its arguments: "
                        f"{', '.join(DatasetDescribeInput.model_fields)}.")

        def describe() -> Dict[str, Any]:
            meta = _find_dataset(kwargs.get("id"), project_root)
            out = ds.public_describe(meta)
            if any(kwargs.get(k) is not None for k in ("t0", "t1", "entities")):
                out["coverage_answer"] = answer_for(
                    _identity_root(project_root), meta, t0=kwargs.get("t0"), t1=kwargs.get("t1"),
                    entities=kwargs.get("entities"))
            return out
        try:
            return await asyncio.to_thread(describe)
        except (ds.DatasetError, SearchError) as e:
            return _err(str(e))


# --------------------------------------------------------------------------- #
# dataset_preview
# --------------------------------------------------------------------------- #

class DatasetPreviewInput(BaseModel):
    id: str = Field(..., description="Dataset id (ds_…), or a keyed dataset's name.")
    limit: int = Field(20, ge=1, le=200, description="Rows to return (max 200).")
    offset: int = Field(0, ge=0, description="Row offset.")
    columns: Optional[List[str]] = Field(None, description="Subset of columns.")


class DatasetPreviewTool(BaseMCPTool):
    name: str = "dataset_preview"
    description: str = (
        "Return up to 200 rows of a dataset for spot-checking values or column "
        "formats. Not for reading a whole file into context — chart from the "
        "ziya://dataset URL and compute with Vega-Lite transforms instead."
    )
    InputSchema = DatasetPreviewInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_store as ds
        project_root = _get_project_root(kwargs)
        try:
            limit = min(int(kwargs.get("limit") or 20), ds.MAX_PREVIEW_ROWS)
            dataset_id = (await asyncio.to_thread(_find_dataset, kwargs.get("id"), project_root))["id"]
            return await asyncio.to_thread(
                ds.read_rows,
                dataset_id,
                limit=limit,
                offset=int(kwargs.get("offset") or 0),
                columns=kwargs.get("columns"),
                hard_max=ds.MAX_PREVIEW_ROWS,
            )
        except ds.DatasetError as e:
            return _err(str(e))
        except (TypeError, ValueError) as e:
            return _err(f"Bad arguments: {e}")


# --------------------------------------------------------------------------- #
# dataset_list
# --------------------------------------------------------------------------- #

class DatasetListInput(BaseModel):
    name_contains: Optional[str] = Field(
        None, description="Substring of the dataset name, case-insensitive.")
    label: Optional[str] = Field(
        None, description="Words that say what the rows are. A dataset whose label or name "
                          "shares a word matches; case and punctuation are ignored.")
    columns: Optional[List[str]] = Field(None, description="Column names; all must be present.")
    path_prefix: Optional[str] = Field(
        None, description="The dataset's source file path starts with this.")
    kind: Optional[Literal["file", "job", "records", "analyze", "keyed"]] = Field(
        None, description="How the dataset was made: a registered file, a job output, inline "
                          "records, an analyze result, or a keyed dataset.")
    conversation: Optional[str] = Field(
        None, description="'current' for datasets this conversation made, or a conversation id.")
    since_days: Optional[float] = Field(
        None, gt=0, description="Only datasets created within this many days.")
    all_projects: bool = Field(False, description="Include datasets of other projects.")
    limit: int = Field(50, ge=0, le=500, description="Entries to return (default 50, at most 500).")
    offset: int = Field(0, ge=0, description="Entries to skip.")


class DatasetListTool(BaseMCPTool):
    name: str = "dataset_list"
    description: str = (
        "What is here: lists the datasets of this project, newest first, with filters and "
        "paging. Returns total (all matches), the filters applied, and per dataset its id, "
        "name, kind, row count, first 12 column names and column count. Narrow with "
        "name_contains, columns, kind, conversation or since_days before raising limit. "
        "Entity sets are listed by entity_set_list."
    )
    InputSchema = DatasetListInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_catalog as cat
        from app.utils import dataset_store as ds
        from app.utils import entity_sets as es
        project_root = _get_project_root(kwargs)
        unknown = _unknown_args(kwargs, DatasetListInput)
        if unknown:
            hint = ""
            if "all_conversations" in unknown:
                hint = (" all_conversations is gone: the listing covers the whole project; "
                        "pass conversation='current' to narrow it to this conversation.")
            return _err(f"dataset_list does not take {', '.join(unknown)}. Its arguments: "
                        f"{', '.join(DatasetListInput.model_fields)}.{hint}")
        kind = kwargs.get("kind")
        if kind and kind not in cat.KINDS:
            return _err(f"kind must be one of {', '.join(cat.KINDS)}.")
        conversation = kwargs.get("conversation") or None
        if conversation == "current":
            # The executor passes the calling conversation with every builtin call.
            conversation = kwargs.get("conversation_id") or _conversation_id()
            if not conversation:
                return _err("conversation='current' needs a conversation; none is set here.")
        try:
            limit = int(kwargs["limit"]) if kwargs.get("limit") is not None else cat.DEFAULT_LIMIT
            offset = int(kwargs.get("offset") or 0)
            since_days = kwargs.get("since_days")
            since = time.time() - float(since_days) * 86400 if since_days else None
            if limit < 0 or offset < 0 or (since_days is not None and float(since_days) <= 0):
                raise ValueError("limit and offset must not be negative; since_days must be positive")
        except (TypeError, ValueError) as e:
            return _err(f"Bad arguments: {e}")
        columns = kwargs.get("columns") or None
        if columns is not None and not (isinstance(columns, list)
                                        and all(isinstance(c, str) for c in columns)):
            return _err("columns must be a list of column names.")
        all_projects = bool(kwargs.get("all_projects"))
        filters: Dict[str, Any] = {"project": "all projects" if all_projects else "this project"}
        for key in ("name_contains", "label", "columns", "path_prefix", "kind", "since_days"):
            if kwargs.get(key):
                filters[key] = kwargs[key]
        if conversation:
            filters["conversation"] = conversation
        try:
            page = await asyncio.to_thread(
                cat.query,
                project_key=None if all_projects else es.project_key(_identity_root(project_root)),
                name_contains=kwargs.get("name_contains"), label=kwargs.get("label"),
                columns=columns, path_prefix=kwargs.get("path_prefix"), kind=kind,
                conversation_id=conversation, since=since, limit=limit, offset=offset,
            )
        except (cat.CatalogError, es.EntitySetError) as e:
            return _err(f"dataset_list failed: {e}")
        for item in page["datasets"]:
            item["vega_data"] = {"url": ds.dataset_url(item["id"])}
        out: Dict[str, Any] = {"total": page["total"], "count": len(page["datasets"]),
                               "offset": offset, "filters": filters,
                               "datasets": page["datasets"]}
        if offset + len(page["datasets"]) < page["total"]:
            out["next_offset"] = offset + len(page["datasets"])
        return out


# --------------------------------------------------------------------------- #
# entity_set_save / entity_set_get / entity_set_list (design/dataset-reuse.md §14)
# --------------------------------------------------------------------------- #

class EntitySetSaveInput(BaseModel):
    name: str = Field(..., description="Set name: lowercase letter first, then [a-z0-9_], at most 64 characters.")
    ids: Optional[List[Union[str, int]]] = Field(None, description="The ids (strings or integers).")
    from_dataset: Optional[str] = Field(None, description="ds_ id; take distinct values of `column`.")
    column: Optional[str] = Field(None, description="Column of from_dataset whose distinct values are the ids.")
    kind: str = Field("id", description="What the ids are (e.g. 'host', 'tiid'): 1-32 of [a-z_].")
    note: str = Field("", description="How the set was chosen.")


def _id_value(v: Any) -> Any:
    if hasattr(v, "item"):
        try:
            v = v.item()
        except Exception:  # noqa: BLE001
            pass
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, (str, int)) and not isinstance(v, bool):
        return v
    return str(v)


def _ids_from_dataset(dataset_id: str, column: str) -> List[Any]:
    """Distinct values, by DuckDB: a file read in place is not loaded, and a
    10-million-row one is not cut at the copy row limit."""
    from app.utils import dataset_store as ds
    return [_id_value(v) for v in ds.distinct_values(dataset_id, column)]


class EntitySetSaveTool(BaseMCPTool):
    name: str = "entity_set_save"
    description: str = (
        "Save a named list of ids (hosts, devices, tenants…) once, from `ids` or "
        "from the distinct values of one column of a dataset (from_dataset + column), "
        "so later calls cite it instead of re-pasting it: pass '@name' (latest) or "
        "'@name@vN' (pinned) in analyze inputs. Each save that changes the ids, "
        "kind or note creates a new immutable version; an identical save returns "
        "the latest version with unchanged=true. Cite sets as @name@vN in reports."
    )
    InputSchema = EntitySetSaveInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_store as ds
        from app.utils import entity_sets as es
        project_root = _identity_root(_get_project_root(kwargs))
        ids = kwargs.get("ids")
        from_dataset = kwargs.get("from_dataset")
        column = kwargs.get("column")
        if (ids is None) == (from_dataset is None):
            return _err("Give exactly one of ids or from_dataset (with column).")
        try:
            if from_dataset is not None:
                if not column:
                    return _err("from_dataset needs column: the column whose distinct values are the ids.")
                if not ds.is_valid_dataset_id(from_dataset):
                    return _err(f"Invalid dataset id: {from_dataset!r}")
                ids = await asyncio.to_thread(_ids_from_dataset, from_dataset, column)
            elif column:
                return _err("column is only used with from_dataset.")
            out = await asyncio.to_thread(
                es.save, project_root, kwargs.get("name") or "", ids,
                kind=kwargs.get("kind") or "id", note=kwargs.get("note") or "",
                conversation_id=_conversation_id(),
            )
        except (es.EntitySetError, ds.DatasetError, ValueError) as e:
            return _err(str(e))
        except Exception as e:  # noqa: BLE001 -- the model gets the error, not a crash
            logger.warning(f"entity_set_save failed: {e}")
            return _err(f"entity_set_save failed: {e}")
        if from_dataset is not None:
            out["from_dataset"] = {"id": from_dataset, "column": column}
        return out


class EntitySetGetInput(BaseModel):
    name: str = Field(..., description="'name' or '@name@vN'.")
    version: Optional[int] = Field(None, description="Version to read (latest when omitted).")


class EntitySetGetTool(BaseMCPTool):
    name: str = "entity_set_get"
    description: str = (
        "Read a saved entity set: its ids, kind, note, sha256 and the list of versions. "
        "name is 'name' or '@name@vN'; version selects one (latest when omitted)."
    )
    InputSchema = EntitySetGetInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import entity_sets as es
        project_root = _identity_root(_get_project_root(kwargs))
        try:
            rec = await asyncio.to_thread(
                es.get, project_root, kwargs.get("name") or "", kwargs.get("version"))
        except es.EntitySetError as e:
            return _err(str(e))
        rec.pop("project_root", None)
        return rec


class EntitySetListInput(BaseModel):
    name_contains: Optional[str] = Field(None, description="Substring of the set name.")
    limit: int = Field(50, ge=1, le=500, description="Sets to return (default 50, at most 500).")
    offset: int = Field(0, ge=0, description="Sets to skip.")


class EntitySetListTool(BaseMCPTool):
    name: str = "entity_set_list"
    description: str = (
        "List the entity sets saved in this project, by name: each set's latest version, "
        "size (n), kind, note and the versions it has. Read the ids with entity_set_get; "
        "cite a set as @name@vN."
    )
    InputSchema = EntitySetListInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import entity_sets as es
        project_root = _identity_root(_get_project_root(kwargs))
        unknown = _unknown_args(kwargs, EntitySetListInput)
        if unknown:
            return _err(f"entity_set_list does not take {', '.join(unknown)}. Its arguments: "
                        f"{', '.join(EntitySetListInput.model_fields)}.")
        try:
            limit = max(1, min(int(kwargs.get("limit") or 50), 500))
            offset = max(0, int(kwargs.get("offset") or 0))
        except (TypeError, ValueError) as e:
            return _err(f"Bad arguments: {e}")
        needle = kwargs.get("name_contains") or None

        def page():
            names = es.set_names(project_root, needle)
            return len(names), es.list_sets(project_root, name_contains=needle,
                                            limit=limit, offset=offset)
        total, sets = await asyncio.to_thread(page)
        for s in sets:
            s.pop("conversation_id", None)
            s.pop("supersedes", None)
        out: Dict[str, Any] = {"total": total, "count": len(sets), "entity_sets": sets}
        if offset + len(sets) < total:
            out["next_offset"] = offset + len(sets)
        return out


# --------------------------------------------------------------------------- #
# analyze (design/local-analytics.md)
# --------------------------------------------------------------------------- #

def _analyze_description() -> str:
    from app.utils.analytics.analyze import tool_description
    return tool_description()


class AnalyzeInput(BaseModel):
    sql: str = Field(..., description="One read-only SELECT (or WITH ... SELECT), DuckDB dialect.")
    inputs: Optional[Dict[str, Union[str, Dict[str, str]]]] = Field(
        None,
        description="{alias: dataset id (ds_...), file path, or entity set '@name' / '@name@vN' "
                    "(one column `id`)}. A file whose extension does not say its format is "
                    "{path: ..., format: csv|tsv|json|jsonl|parquet}. Datasets named in the SQL "
                    "by id need no entry.",
    )
    name: Optional[str] = Field(None, description="Name for the result dataset.")
    max_inline_rows: int = Field(200, ge=0, le=1000, description="Return rows inline up to this many (and 32 KB).")
    entity: Optional[str] = Field(
        None, description="Entity column for the distribution block; overrides the name heuristic.",
    )


class AnalyzeTool(BaseMCPTool):
    name: str = "analyze"
    description: str = _analyze_description()
    InputSchema = AnalyzeInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils.analytics.analyze import run_analyze
        project_root = _get_project_root(kwargs)

        def resolve(p: str):
            return _resolve_and_validate(
                p.strip().strip("'\""), project_root,
                allowed_absolute_prefixes=_get_all_readable_prefixes(),
            )

        try:
            # DuckDB and pandas work is CPU-bound; keep it off the loop.
            return await asyncio.to_thread(
                run_analyze,
                sql=kwargs.get("sql") or "",
                inputs=kwargs.get("inputs") or {},
                name=kwargs.get("name"),
                max_inline_rows=int(kwargs.get("max_inline_rows", 200) or 0),
                entity=kwargs.get("entity"),
                resolve_path=resolve,
                project_root=_identity_root(project_root),
                conversation_id=_conversation_id(),
            )
        except Exception as e:  # noqa: BLE001 -- the model gets the error, not a crash
            logger.warning(f"analyze failed: {e}")
            return _err(f"analyze failed: {e}")


__all__ = [
    "DatasetRegisterTool",
    "DatasetDescribeTool",
    "DatasetPreviewTool",
    "DatasetListTool",
    "EntitySetSaveTool",
    "EntitySetGetTool",
    "EntitySetListTool",
    "AnalyzeTool",
]
