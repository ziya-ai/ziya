"""
Read-only serving endpoint for the session dataset store.

The frontend Vega-Lite plugin resolves ``ziya://dataset/<id>`` references
by fetching ``/api/datasets/<id>/rows``.  Ids are validated against the
strict store pattern and every read goes through ``dataset_store``, which
only ever opens files inside ``~/.ziya/datasets/<id>/`` — so this endpoint
cannot be turned into a file reader, and the Vega SSRF hardening
(PenPal #83) is preserved: the only URL scheme the renderer resolves maps
to this endpoint, which serves only registered datasets.
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import PlainTextResponse, Response

from app.api.datasets_v1 import router as _v1_router
from app.utils import dataset_store as ds
from app.utils.display_executor import encode_json, run_for_display

router = APIRouter(prefix="/api/datasets", tags=["datasets"])
# The interface for spawned processes (design/dataset-reuse.md §11), before
# the routes below so that /v1/... is matched ahead of /{dataset_id}.
router.include_router(_v1_router)



def _validate_id(dataset_id: str) -> str:
    if not ds.is_valid_dataset_id(dataset_id):
        raise HTTPException(status_code=400, detail="Invalid dataset id")
    return dataset_id


def _split_columns(columns: Optional[str]):
    if not columns:
        return None
    cols = [c.strip() for c in columns.split(",") if c.strip()]
    return cols or None


@router.get("")
async def list_datasets(
    conversation_id: Optional[str] = None,
    name_contains: Optional[str] = Query(None, max_length=200),
    label: Optional[str] = Query(None, max_length=200),
    columns: Optional[str] = Query(None, description="Comma-separated; all must be present"),
    path_prefix: Optional[str] = Query(None, max_length=4096),
    kind: Optional[str] = Query(None, pattern="^(file|job|records|analyze|keyed)$"),
    since_days: Optional[float] = Query(None, gt=0),
    project_root: Optional[str] = Query(None, description="Only this project's datasets"),
    limit: int = Query(50, ge=0, le=500),
    offset: int = Query(0, ge=0),
):
    """One page of datasets, newest first, with the total that matched.

    Unfiltered this returned every dataset of every project: 10.7 MB for
    16,198 (design/dataset-reuse.md, section 10).
    """
    import time
    from app.utils import dataset_catalog as cat
    from app.utils import entity_sets as es
    try:
        page = await asyncio.to_thread(
            cat.query,
            project_key=es.project_key(project_root) if project_root else None,
            name_contains=name_contains, label=label, columns=_split_columns(columns),
            path_prefix=path_prefix, kind=kind, conversation_id=conversation_id,
            since=time.time() - since_days * 86400 if since_days else None,
            limit=limit, offset=offset,
        )
    except cat.CatalogError as e:
        raise HTTPException(status_code=503, detail=str(e))
    return {"total": page["total"], "count": len(page["datasets"]), "offset": offset,
            "datasets": page["datasets"]}


@router.get("/{dataset_id}")
async def get_dataset(dataset_id: str):
    _validate_id(dataset_id)
    try:
        meta = await asyncio.to_thread(ds.load_meta, dataset_id)
    except ds.DatasetError:
        raise HTTPException(status_code=404, detail="Unknown dataset")
    return ds.public_describe(meta)


@router.get("/{dataset_id}/rows")
async def get_rows(
    dataset_id: str,
    limit: Optional[int] = Query(None, ge=0, le=ds.MAX_SERVE_ROWS),
    offset: int = Query(0, ge=0),
    columns: Optional[str] = Query(None, description="Comma-separated column subset"),
    format: str = Query("json", pattern="^(json|csv)$"),
):
    _validate_id(dataset_id)
    cols = _split_columns(columns)
    # On the display pool, body included: a chart is waiting for these rows,
    # and encoding 50,000 of them on the event loop took 428 ms idle
    # (app/utils/display_executor.py).
    try:
        if format == "csv":
            text = await run_for_display(ds.rows_as_csv, dataset_id, limit=limit, columns=cols)
            return PlainTextResponse(
                text, media_type="text/csv",
                headers={"Content-Disposition": f'attachment; filename="{dataset_id}.csv"'},
            )
        body = await run_for_display(
            lambda: encode_json(ds.read_rows(dataset_id, limit=limit, offset=offset,
                                             columns=cols)))
        return Response(content=body, media_type="application/json")
    except ds.DatasetError as e:
        msg = str(e)
        if msg.startswith("Unknown dataset") or "has no data file" in msg:
            raise HTTPException(status_code=404, detail=msg)
        raise HTTPException(status_code=400, detail=msg)


@router.delete("/{dataset_id}")
async def delete_dataset(dataset_id: str):
    _validate_id(dataset_id)
    removed = await asyncio.to_thread(ds.drop_dataset, dataset_id)
    if not removed:
        raise HTTPException(status_code=404, detail="Unknown dataset")
    return {"success": True, "id": dataset_id}


__all__ = ["router"]
