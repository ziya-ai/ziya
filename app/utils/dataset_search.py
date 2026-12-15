"""``dataset_search``: is what I am about to fetch already here (design/dataset-reuse.md §10).

A hit is a dataset of this project that was fetched or registered (kinds
``keyed``, ``job``, ``file``) and has every column asked for.  ``label``
ranks, it does not exclude (except when it is the only thing asked: then a
hit shares a word with the label or name).  For a hit that records coverage
and a window, the reply says what of the window and entity list is
covered, missing and provisional.  A file's first and last row time is
reported as ``row_time_range``, never as coverage.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Sequence

from app.utils import dataset_covers as dc

DEFAULT_LIMIT = 10
MAX_LIMIT = 50
MAX_CANDIDATES = 200
SEARCH_KINDS = ("keyed", "job", "file")


class SearchError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def _words(text: Any) -> set:
    from app.utils.dataset_catalog import words
    return set(words(text))


def _coverage(meta: Dict[str, Any]) -> Optional[dc.Coverage]:
    from app.utils import dataset_keyed as K
    from app.utils import dataset_refs as R
    from app.utils.dataset_store import store_root
    if meta.get("storage") == "keyed":
        return K._coverage(store_root() / meta["id"], meta)
    if meta.get("storage") == "ref" and meta.get("covers"):
        return R.coverage_of(meta)
    return None


def search(project_root: Any, *, label: Optional[str] = None,
           columns: Optional[Sequence[str]] = None, t0: Any = None, t1: Any = None,
           entities: Any = None, limit: Optional[int] = DEFAULT_LIMIT) -> Dict[str, Any]:
    """``{hits: [...], total}`` for this project.  Raises ``SearchError``."""
    from app.utils import dataset_catalog, dataset_store as ds
    from app.utils.dataset_keyed import _entity_resolver
    from app.utils.entity_sets import project_key
    if columns is not None and (not isinstance(columns, (list, tuple))
                                or any(not isinstance(c, str) for c in columns)):
        raise SearchError("bad_request", "columns must be a list of column names.")
    if label is not None and not isinstance(label, str):
        raise SearchError("bad_request", "label must be text.")
    try:
        n = DEFAULT_LIMIT if limit is None else max(1, min(int(limit), MAX_LIMIT))
    except (TypeError, ValueError):
        raise SearchError("bad_request", f"limit must be an integer from 1 to {MAX_LIMIT}.") from None
    window = None
    resolved: List[str] = []
    try:
        if t0 is not None or t1 is not None:
            window = dc.parse_window(t0, t1)
        all_only = entities == dc.ALL
        ents = None if entities is None or all_only else dc.normalize_entities(
            entities, resolve_set=_entity_resolver(project_root, resolved))
    except dc.CoverError as e:
        raise SearchError(e.code, str(e)) from None
    only_label = bool(label) and not columns and window is None and entities is None
    page = dataset_catalog.query(project_key=project_key(project_root), kinds=SEARCH_KINDS,
                                 columns=list(columns) if columns else None,
                                 label=label if only_label else None, limit=MAX_CANDIDATES)
    want = _words(label)
    ranked: List[tuple] = []
    for i, entry in enumerate(page.get("datasets") or []):
        try:
            meta = ds.load_meta(entry["id"])
        except Exception:  # noqa: BLE001 -- a vanished record is not a hit
            continue
        hit = _hit(meta, entry)
        shared = len(want & (_words(meta.get("label")) | _words(meta.get("name"))))
        cov = _coverage(meta)
        timeless = not meta.get("time_col")
        fraction = None
        if cov is not None and (window is not None or timeless) and (ents is not None or all_only
                                                                     or not meta.get("entity_col")):
            lo, hi = (dc.EVER if timeless else window)
            ans = dc.answer(cov, lo, hi, None if (all_only or not meta.get("entity_col")) else ents,
                            timeless=timeless)
            if all_only and not ans["covered"] and not ans["provisional"]:
                continue
            hit.update({k: ans[k] for k in ("covered", "missing", "provisional", "covered_fraction")})
            if ans.get("truncated"):
                hit["truncated"] = True
            fraction = ans["covered_fraction"]
        elif cov is not None:
            lo, hi = (None, None) if window is None or timeless else window
            h = dc.held(cov, lo, hi, timeless=timeless)
            hit.update(covered=h["covered"], provisional=h["provisional"], covered_fraction=None)
            fraction = 0.0 if (h["covered"] or h["provisional"]) else None
        elif all_only:
            continue
        else:
            hit["covered_fraction"] = None
        ranked.append((0 if fraction is not None else 1, -(fraction or 0.0), -shared, i, hit))
    ranked.sort(key=lambda r: r[:4])
    out = {"total": len(ranked), "hits": [r[4] for r in ranked[:n]]}
    if resolved:
        out["entity_sets"] = resolved
    if not ranked:
        out["note"] = ("Nothing in this project holds it. Fetch it, and add it with dataset_append "
                       "(or declare the job's output file) so the next search finds it.")
    return out


def answer_for(project_root: Any, meta: Dict[str, Any], *, t0: Any = None, t1: Any = None,
               entities: Any = None) -> Dict[str, Any]:
    """``covered``, ``missing``, ``provisional`` and ``covered_fraction`` of one
    dataset for a window and entity list: what ``dataset_describe(id, t0, t1,
    entities)`` adds.  A dataset that declares no coverage says so.  Raises
    ``SearchError``."""
    from app.utils.dataset_keyed import _entity_resolver
    cov = _coverage(meta)
    if cov is None:
        return {"coverage": None, "note": "This dataset declares no coverage: its rows are all "
                                          "it says. Its row_time_range is not coverage."}
    timeless = not meta.get("time_col")
    resolved: List[str] = []
    try:
        if timeless:
            lo, hi = dc.EVER
        elif t0 is None or t1 is None:
            raise SearchError("bad_window", "This dataset has a time column: give t0 and t1, "
                                            "half-open [t0, t1).")
        else:
            lo, hi = dc.parse_window(t0, t1)
        ents = None
        if meta.get("entity_col") and entities is not None and entities != dc.ALL:
            ents = dc.normalize_entities(entities, resolve_set=_entity_resolver(project_root, resolved))
    except dc.CoverError as e:
        raise SearchError(e.code, str(e)) from None
    ans = dc.answer(cov, lo, hi, ents, timeless=timeless)
    out = {k: ans[k] for k in ("covered", "missing", "provisional", "covered_fraction")}
    if ans.get("truncated"):
        out["truncated"] = True
    if resolved:
        out["entity_sets"] = resolved
    return out


def _hit(meta: Dict[str, Any], entry: Dict[str, Any]) -> Dict[str, Any]:
    cols = [c.get("name") for c in meta.get("columns") or []]
    keyed = meta.get("storage") == "keyed"
    hit: Dict[str, Any] = {
        "id": meta["id"], "name": meta.get("name"), "label": meta.get("label"),
        "kind": entry.get("kind"), "key": meta.get("key"), "columns": cols[:12],
        "n_columns": len(cols), "row_count": meta.get("row_count"),
        "last_write_at": meta.get("updated_at") or meta.get("created_at"),
        "read_with": meta["name"] if keyed else meta["id"],
    }
    for k in ("state", "time_col", "entity_col", "row_time_range"):
        if meta.get(k) is not None:
            hit[k] = meta[k]
    return hit
