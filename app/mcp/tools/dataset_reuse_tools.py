"""Builtin ``dataset_append`` and ``dataset_search`` (design/dataset-reuse.md §8, §10, §12).

Thin wrappers over ``app/utils/dataset_keyed.py`` and
``app/utils/dataset_search.py``, which the HTTP interface for spawned
processes (``app/api/datasets_v1.py``) calls with the same fields.  Datasets
are keyed on the card's root inside a Task Card block with a scope ``cwd``,
as the ledger is, so the tool, the job's exit record and the script it
spawns see one dataset.
"""
from __future__ import annotations

import asyncio
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.fileio import (
    _resolve_and_validate, _get_project_root, _get_all_readable_prefixes,
)
from app.utils.logging_utils import logger


def _identity_root(kwargs: Dict[str, Any]) -> str:
    from app.utils.evidence.service import ledger_root
    workspace = _get_project_root(kwargs)
    return ledger_root(workspace) or workspace


def _err(code: str, message: str, **extra: Any) -> Dict[str, Any]:
    return {"error": True, "code": code, "message": message, **extra}


def _unknown_args(kwargs: Dict[str, Any], model) -> Optional[Dict[str, Any]]:
    """Builtins get their arguments unvalidated: refuse names the tool does not take."""
    internal = {"conversation_id", "_workspace_path", "_ledger_scope"}
    bad = sorted(k for k in kwargs if k not in model.model_fields and k not in internal
                 and not k.startswith("_"))
    if bad:
        return _err("bad_request", f"Unknown argument(s) {bad}; this tool takes "
                                   f"{', '.join(model.model_fields)}.")
    return None


class DatasetAppendInput(BaseModel):
    name: str = Field(..., description="The table's own name, lower case with no prefix (orders_daily). "
                                       "Unique in the project; usable as-is after FROM in analyze.")
    path: Optional[str] = Field(None, description="The batch: a Parquet, CSV, TSV, JSONL or JSON-array file "
                                                  "(project-relative or absolute).")
    records: Optional[List[Dict[str, Any]]] = Field(None, description="The batch as inline rows, instead of path.")
    format: Optional[str] = Field(None, description="parquet, csv, tsv, jsonl or json, overriding the extension.")
    cover: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Field(
        None, description="What you asked the source for in THIS request: {t0, t1, entities, provisional?}; "
                          "t0/t1 ISO 8601 with Z or an offset, half-open [t0, t1); entities a list of ids "
                          "(also those that returned nothing), \"@name\" for a saved entity set, or \"all\" only "
                          "if the fetch had no entity filter. One cover per request; a list for several. "
                          "A missing item from dataset_search, {entities, windows}, is one cover per window, "
                          "not a cover itself. "
                          "Shape follows the dataset: no t0/t1 without a time_col, no entities without an "
                          "entity_col.")
    remove_absent: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = Field(
        None, description="Only when the source really returned nothing for part of a cover: those places, "
                          "in the cover's shape ({t0, t1, entities} or a list). Stored rows there are removed. "
                          "Not true: a cover_would_remove refusal carries the value to send.")
    add_columns: Optional[bool] = Field(False, description="Add the batch's new columns (NULL in older rows).")
    new_dataset: Optional[bool] = Field(False, description="Create this dataset although one with the same key "
                                                           "and columns holds part of the window.")
    key: Optional[List[str]] = Field(None, description="First call only: the columns that identify a row.")
    time_col: Optional[str] = Field(None, description="First call only: the TIMESTAMP or DATE column covers refer to.")
    entity_col: Optional[str] = Field(None, description="First call only: the column the rows are per "
                                                        "(device, host, customer); must be in key.")
    partition: Optional[str] = Field(None, description="utc_day (default when time_col is in key), utc_month, "
                                                       "utc_year or none.")
    label: Optional[str] = Field(None, description="Words a later search may use (t.minute loss).")
    description: Optional[str] = Field(None, description="What the table holds, for a later reader.")
    producer: Optional[Dict[str, Any]] = Field(None, description="Who made the rows (script, source, query).")


class DatasetAppendTool(BaseMCPTool):
    name: str = "dataset_append"
    description: str = (
        "Add a batch of rows to a keyed dataset (a table that grows across conversations). A row whose "
        "key already exists replaces it; the same batch twice changes nothing. Pass cover = {t0, t1, "
        "entities} to record what you asked the source for in THIS request, not what came back and not "
        "everything the dataset now holds: later searches then know this window is held, even where it "
        "had no rows. With a cover, stored rows inside it that the batch lacks are removed, so send one "
        "cover per request you made (cover may be a list). Set provisional: true only on a window that "
        "may still change at the source. The first call names the key columns; use the table's own name, "
        "with no prefix."
    )
    InputSchema = DatasetAppendInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import dataset_keyed as K
        from app.utils.evidence.service import task_context
        bad = _unknown_args(kwargs, DatasetAppendInput)
        if bad:
            return bad
        root = _identity_root(kwargs)
        args = {k: v for k, v in kwargs.items() if k in DatasetAppendInput.model_fields and k != "name"}
        prefixes = await asyncio.to_thread(_get_all_readable_prefixes)
        if args.get("path"):
            raw = str(args["path"]).strip().strip("'\"")
            try:
                args["path"] = str(await asyncio.to_thread(
                    _resolve_and_validate, raw, root, allowed_absolute_prefixes=prefixes))
            except ValueError:
                return _err("path_refused", f"Path '{raw}' is outside the allowed directories. Nothing "
                            "was read. Do not copy the file somewhere else to get around this: tell the "
                            "user, who can add the directory to the paths this project may read.")
        ctx = task_context(kwargs.get("conversation_id"))
        owner = {k: ctx[k] for k in ("run_id", "block_id") if ctx.get(k)}
        try:
            return await asyncio.to_thread(
                K.append, root, kwargs.get("name"), allowed_prefixes=prefixes,
                conversation_id=ctx.get("conversation_id"), owner=owner, via="tool", **args)
        except K.KeyedError as e:
            return _err(e.code, str(e), **e.details)
        except Exception as e:  # noqa: BLE001 -- the model gets the error, not a crash
            logger.warning(f"dataset_append failed: {e!r}")
            return _err("internal", f"dataset_append failed: {e}")


class DatasetSearchInput(BaseModel):
    label: Optional[str] = Field(None, description="Words for what you need (ranks hits; does not exclude).")
    columns: Optional[List[str]] = Field(None, description="Columns a hit must have.")
    t0: Optional[str] = Field(None, description="Start of the window you are about to fetch (ISO 8601, UTC).")
    t1: Optional[str] = Field(None, description="End of the window, exclusive.")
    entities: Optional[Union[List[str], str]] = Field(
        None, description="The ids you are about to fetch, \"@name\" for a saved set, or \"all\".")
    limit: Optional[int] = Field(10, description="Hits to return (at most 50).")


class DatasetSearchTool(BaseMCPTool):
    name: str = "dataset_search"
    description: str = (
        "Call this before fetching rows from anywhere, also when a script will do the fetching and also "
        "when you expect nothing to be held. Finds datasets in this project that already hold what you "
        "need, by label, columns, time window (t0, t1; half-open, UTC) and entities. For each hit that "
        "records coverage it says which part of your window and entity list is covered and which is "
        "missing: fetch only the missing part and add it to the dataset it found. covered and missing "
        "are lists of {entities: [...], windows: [[t0, t1], ...]}; a cover you send is {t0, t1, "
        "entities}, so record a fetch of a missing item as one cover per window: {t0: w[0], t1: w[1], "
        "entities: item.entities}. Read a hit with analyze (FROM its name or id)."
    )
    InputSchema = DatasetSearchInput

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils.dataset_search import SearchError, search
        bad = _unknown_args(kwargs, DatasetSearchInput)
        if bad:
            return bad
        root = _identity_root(kwargs)
        args = {k: kwargs[k] for k in DatasetSearchInput.model_fields if kwargs.get(k) is not None}
        try:
            return await asyncio.to_thread(search, root, **args)
        except SearchError as e:
            return _err(e.code, str(e))
        except Exception as e:  # noqa: BLE001
            logger.warning(f"dataset_search failed: {e!r}")
            return _err("internal", f"dataset_search failed: {e}")


def get_tools() -> list:
    return [DatasetAppendTool, DatasetSearchTool]


__all__ = ["DatasetAppendTool", "DatasetSearchTool", "get_tools"]
