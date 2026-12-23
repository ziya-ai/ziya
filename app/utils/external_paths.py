"""Per-project allowlist of external folders.

A folder the user adds to a project ("Add External Path") extends where
that project may read, and where a diff may be applied, beyond its root.
The allowlist used to be one process-wide set, so with two projects open
on one server a folder added to the first was readable from, and an
accepted Apply target in, the second.

``ProjectExternalPaths`` keeps one set per project root.  It is also
usable as a set: ``add``, ``in``, iteration and ``clear`` act on the
project of the current request (``app.context.get_project_root``), which
is what the code written against the old process-wide set gets without
change.  Code that knows its project root should say so, through
``external_paths_for(root)``.
"""

from __future__ import annotations

import os
import threading
from typing import Dict, Iterable, Iterator, List, Optional, Set

_key_memo: Dict[str, str] = {}


def _root_key(project_root: Optional[str]) -> str:
    """The registry key for a project root; None means the current request's."""
    if not project_root:
        from app.context import get_project_root
        project_root = get_project_root()
    root = str(project_root)
    key = _key_memo.get(root)
    if key is None:
        # realpath, so a root reached through a symlink and the same root
        # resolved (ProjectStorage stores it resolved) share one entry.
        key = os.path.normcase(os.path.realpath(os.path.abspath(root)))
        _key_memo[root] = key
    return key


class ProjectExternalPaths:
    """External folders added by the user, one set per project root."""

    def __init__(self) -> None:
        self._by_root: Dict[str, Set[str]] = {}
        self._lock = threading.Lock()

    def for_root(self, project_root: Optional[str] = None) -> Set[str]:
        """The live set for ``project_root`` (the current request's when None)."""
        key = _root_key(project_root)
        with self._lock:
            return self._by_root.setdefault(key, set())

    def roots(self) -> List[str]:
        """Roots that have at least one external folder."""
        with self._lock:
            return sorted(k for k, v in self._by_root.items() if v)

    def clear_all(self) -> None:
        with self._lock:
            self._by_root.clear()

    # Set interface, acting on the current request's project.

    def add(self, path: str) -> None:
        self.for_root().add(path)

    def discard(self, path: str) -> None:
        self.for_root().discard(path)

    def update(self, paths: Iterable[str]) -> None:
        self.for_root().update(paths)

    def clear(self) -> None:
        self.for_root().clear()

    def copy(self) -> Set[str]:
        return set(self.for_root())

    def __contains__(self, path: object) -> bool:
        return path in self.for_root()

    def __iter__(self) -> Iterator[str]:
        # A snapshot: another request may add a folder while this one iterates.
        return iter(tuple(self.for_root()))

    def __len__(self) -> int:
        return len(self.for_root())

    def __repr__(self) -> str:
        with self._lock:
            return f"ProjectExternalPaths({ {k: sorted(v) for k, v in self._by_root.items()} })"


def external_paths_for(project_root: Optional[str] = None) -> Set[str]:
    """The live allowlist of ``project_root`` (the current request's when None).

    Reads ``folder_service._explicit_external_paths`` at call time.  When
    that name holds a plain set (tests install one), the set is returned
    as is and applies to every project.
    """
    from app.services import folder_service
    registry = folder_service._explicit_external_paths
    for_root = getattr(registry, "for_root", None)
    return for_root(project_root) if for_root else registry
