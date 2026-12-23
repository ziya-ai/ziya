"""
Serve one project file for a drag-out (frontend/src/utils/fileDrag.ts).

A file-operation block in the chat (``file write: Docs/x.md``) names a path
but does not hold the file: a patch-mode write carries only the hunk, a
``file_read`` result may be a window of a large file, and persisted history
drops tool inputs.  When the user presses the block's file chip the frontend
asks ``GET /api/v1/drag/file?path=...`` for the bytes and publishes them on
the drag.  The path is resolved and confined exactly as ``file_read`` does
(``fileio._resolve_and_validate`` with the readable-prefix allowlist), so
this exposes nothing the model could not already read in that project.
"""
from __future__ import annotations

import mimetypes
import shutil
import sys
from pathlib import Path
from typing import List, Optional, Tuple

# Files larger than this are not dragged: the frontend base64s the whole
# body into the drag payload and the macOS helper copies it again.
MAX_DRAG_FILE_BYTES = 8 * 1024 * 1024

_TEXT_MIMES = {
    ".md": "text/markdown", ".markdown": "text/markdown",
    ".json": "application/json", ".yaml": "text/yaml", ".yml": "text/yaml",
    ".csv": "text/csv", ".tsv": "text/tab-separated-values",
    ".py": "text/x-python", ".ts": "text/typescript", ".tsx": "text/typescript",
    ".js": "text/javascript", ".txt": "text/plain", ".log": "text/plain",
}


def mime_for(path: str) -> str:
    """A MIME type for the dropped file; text/plain for the unknown."""
    suffix = Path(path).suffix.lower()
    if suffix in _TEXT_MIMES:
        return _TEXT_MIMES[suffix]
    guessed, _ = mimetypes.guess_type(path)
    return guessed or "text/plain"


class DragFileError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def resolve_drag_file(path: str, project_root: Optional[str],
                      max_bytes: Optional[int] = MAX_DRAG_FILE_BYTES) -> Tuple[Path, str]:
    """``(absolute path, mime)`` for a readable project file, or DragFileError.

    404 for a missing/non-regular file, 403 for a path outside the readable
    set, 413 for one over ``max_bytes`` (None: no cap, for opening a file
    in place rather than copying it), 400 for a blank request.
    """
    from app.mcp.tools.fileio import _get_all_readable_prefixes, _resolve_and_validate

    rel = (path or "").strip().strip("'\"")
    if not rel:
        raise DragFileError(400, "path is required")
    if not project_root:
        raise DragFileError(400, "no project root for this request")
    try:
        resolved = _resolve_and_validate(
            rel, project_root, allowed_absolute_prefixes=_get_all_readable_prefixes())
    except ValueError as e:
        raise DragFileError(403, str(e))
    if not resolved.is_file():
        raise DragFileError(404, f"not a file: {rel}")
    if max_bytes is not None and resolved.stat().st_size > max_bytes:
        raise DragFileError(413, f"file too large to drag ({resolved.stat().st_size} bytes)")
    return resolved, mime_for(rel)


# GET /api/v1/drag/pdf: the one response the app's own pages may frame
# (app/middleware/security_headers.py).  It is served only for a file that is
# a PDF by name and by content, so nothing that could run as a page in the
# app's origin is ever sent with the framing headers.
VIEW_PDF_PATH = "/api/v1/drag/pdf"
_PDF_MAGIC_WINDOW = 1024  # the header may be preceded by junk (PDF 1.7, App. H)


def resolve_view_pdf(path: str, project_root: Optional[str]) -> Path:
    """The absolute path of a readable PDF, or DragFileError.

    Confined as ``resolve_drag_file`` (no size cap: the file is streamed to
    the browser's viewer, not copied into a drag payload).  415 for a file
    that is not a PDF.
    """
    resolved, _ = resolve_drag_file(path, project_root, max_bytes=None)
    is_pdf = resolved.suffix.lower() == ".pdf"
    if is_pdf:
        try:
            with open(resolved, "rb") as fh:
                is_pdf = b"%PDF-" in fh.read(_PDF_MAGIC_WINDOW)
        except OSError as e:
            raise DragFileError(404, f"cannot read {path}: {e}")
    if not is_pdf:
        raise DragFileError(415, f"not a PDF: {path}")
    return resolved


# Hosts a browser on the server's own machine connects from.  An SSH tunnel
# also arrives as loopback, so this is a necessary, not sufficient, test.
_LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "localhost", "::ffff:127.0.0.1"})


def is_local_client(host: Optional[str]) -> bool:
    """True when ``host`` (the request's client address) is this machine."""
    return host is None or host in _LOCAL_HOSTS


def open_argv(path: Path, reveal: bool, platform: str = sys.platform) -> Optional[List[str]]:
    """The command that opens ``path`` in its default application, or with
    ``reveal`` selects it in the file browser (Finder / Explorer; on Linux
    the parent directory is opened, xdg-open has no select).  None when the
    host has no opener, e.g. a headless Linux server without xdg-open."""
    p = str(path)
    if platform == "darwin":
        return ["open", "-R", p] if reveal else ["open", p]
    if platform.startswith("win"):
        return ["explorer", f"/select,{p}"] if reveal else ["cmd", "/c", "start", "", p]
    if shutil.which("xdg-open") is None:
        return None
    return ["xdg-open", str(path.parent) if reveal else p]
