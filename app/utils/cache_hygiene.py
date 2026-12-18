"""Per-owner cache directories under ``<project>/.ziya/cache`` (design/data-reuse-spec.md §6.2, §6.3).

Layout: ``conv/<id>`` (owner ``conv:<id>``), ``run/<id>`` (``run:<id>``) and
``adhoc``.  ``policy.child_env`` and the shell envelope point
``ZIYA_CACHE_DIR`` at the caller's directory; this module measures them
(``scan``) and removes stale purgeable ones (``prune``).

Purgeable owners are ``conv:*`` and ``adhoc``.  A run's cache is evidence
of that run and is never pruned here.  Nothing outside ``.ziya/cache`` is
touched: job directories (``.ziya/jobs``), datasets and the ledger live
elsewhere, symlinks are removed as links (never followed), and an owner
directory whose real path leaves the cache root is skipped.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import time
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

DEFAULT_OLDER_THAN_S = 7 * 86400
DEFAULT_MAX_BYTES = 20 * 2 ** 30
DEFAULT_PRUNE_GLOB = "conv:*"


def cache_root(project_root: str) -> Path:
    # The card root inside a Task block with a scope ``cwd``, where
    # ``evidence.scope.cache_envelope`` puts the directories.
    from app.utils.evidence.service import ledger_root
    return Path(os.path.realpath(ledger_root(project_root) or project_root)) / ".ziya" / "cache"


def is_purgeable(owner: str) -> bool:
    return owner == "adhoc" or owner.startswith("conv:")


def _owner_dirs(root: Path) -> Iterator[Tuple[str, Path]]:
    if not root.is_dir():
        return
    adhoc = root / "adhoc"
    if adhoc.is_dir() and not adhoc.is_symlink():
        yield "adhoc", adhoc
    for kind in ("conv", "run"):
        base = root / kind
        if not base.is_dir() or base.is_symlink():
            continue
        for child in sorted(base.iterdir()):
            if child.is_dir() and not child.is_symlink():
                yield f"{kind}:{child.name}", child


def _measure(path: Path) -> Dict[str, Any]:
    total = files = 0
    oldest: Optional[float] = None
    newest: Optional[float] = None
    try:
        newest = path.stat().st_mtime
    except OSError:
        pass
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            try:
                st = os.lstat(os.path.join(dirpath, name))
            except OSError:
                continue
            total += st.st_size
            files += 1
            oldest = st.st_mtime if oldest is None else min(oldest, st.st_mtime)
            newest = st.st_mtime if newest is None else max(newest, st.st_mtime)
    return {"bytes": total, "files": files, "oldest": oldest, "newest": newest}


def _matches(owner: str, owner_glob: Optional[str]) -> bool:
    return not owner_glob or fnmatch.fnmatchcase(owner, owner_glob)


def scan(project_root: str, *, owner_glob: Optional[str] = None) -> Dict[str, Any]:
    """``{root, owners: [{owner, path, bytes, files, oldest, newest, purgeable}], total_bytes}``."""
    root = cache_root(project_root)
    owners: List[Dict[str, Any]] = []
    for owner, path in _owner_dirs(root):
        if not _matches(owner, owner_glob):
            continue
        owners.append({"owner": owner, "path": str(path), **_measure(path),
                       "purgeable": is_purgeable(owner)})
    return {"root": str(root), "owners": owners,
            "total_bytes": sum(o["bytes"] for o in owners)}


def _inside(path: Path, root: Path) -> bool:
    try:
        real = os.path.realpath(path)
        r = os.path.realpath(root)
        return real != r and real.startswith(r + os.sep)
    except OSError:
        return False


def prune(project_root: str, *, older_than_s: float = DEFAULT_OLDER_THAN_S,
          max_bytes: int = DEFAULT_MAX_BYTES, owner_glob: str = DEFAULT_PRUNE_GLOB,
          dry_run: bool = False, now: Optional[float] = None) -> Dict[str, Any]:
    """Remove purgeable owner directories matching ``owner_glob``.

    First every one whose newest file is older than ``older_than_s``; then,
    while the whole cache is still over ``max_bytes``, the remaining
    matching purgeable owners, least recently used first.  ``dry_run``
    reports the same plan and removes nothing.
    """
    now = time.time() if now is None else now
    root = cache_root(project_root)
    state = scan(project_root)
    total = state["total_bytes"]
    candidates = [o for o in state["owners"]
                  if o["purgeable"] and _matches(o["owner"], owner_glob)]
    plan: List[Dict[str, Any]] = []
    chosen = set()
    for o in candidates:
        newest = o["newest"] if o["newest"] is not None else now
        if now - newest > older_than_s:
            plan.append({**o, "reason": "age"})
            chosen.add(o["owner"])
            total -= o["bytes"]
    if max_bytes is not None and total > max_bytes:
        rest = sorted((o for o in candidates if o["owner"] not in chosen),
                      key=lambda o: o["newest"] if o["newest"] is not None else now)
        for o in rest:
            if total <= max_bytes:
                break
            plan.append({**o, "reason": "size"})
            total -= o["bytes"]
    removed: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    for o in plan:
        path = Path(o["path"])
        if not _inside(path, root):
            errors.append({"owner": o["owner"], "error": "outside the cache root; skipped"})
            continue
        if not dry_run:
            try:
                shutil.rmtree(path)
            except OSError as e:
                errors.append({"owner": o["owner"], "error": str(e)})
                continue
        removed.append({"owner": o["owner"], "path": o["path"], "bytes": o["bytes"],
                        "reason": o["reason"]})
    return {"root": str(root), "dry_run": bool(dry_run), "removed": removed,
            "freed_bytes": sum(r["bytes"] for r in removed),
            "remaining_bytes": state["total_bytes"] - sum(r["bytes"] for r in removed),
            "errors": errors}


def dataset_store_usage() -> Dict[str, Any]:
    """Bytes and count of the (per-user) dataset store, for ``cache_status``.

    ``retired_bytes`` is 0 until partitioned datasets exist (slice 2)."""
    try:
        from app.utils.dataset_store import store_root, is_valid_dataset_id
        root = store_root()
    except Exception:  # noqa: BLE001
        return {"bytes": 0, "n": 0, "retired_bytes": 0}
    n = 0
    total = 0
    for child in root.iterdir():
        if child.is_dir() and is_valid_dataset_id(child.name):
            n += 1
            total += _measure(child)["bytes"]
    return {"bytes": total, "n": n, "retired_bytes": 0}
