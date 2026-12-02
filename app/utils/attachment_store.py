"""Attached documents get a path (design/attachment-handles.md).

A document dropped on the composer used to exist only as text on the
browser's copy of the message, and that text was sent again in full on
every later turn.  With a path the model can read or search the file with
its tools, and the replayed history can carry one line naming it.

The browser cannot report where a dropped file came from, so the path is
found here:

  * the same content under the same name already in the project: that
    file is referenced in place and nothing is copied;
  * otherwise (a file from outside the project, or text extracted from a
    PDF or Office document) the text is written under
    ``.ziya/attachments/<conversation>/``, which the tools can always read.

The entry tier is decided here too: an attachment over the project's
``contextManagement.auto_add_token_limit`` is never sent inline.
"""
from __future__ import annotations

import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional

from app.utils.logging_utils import logger

ATTACHMENTS_DIR = os.path.join(".ziya", "attachments")

_CONVERSATION_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
_MAX_NAME = 120
# Never the source of a dropped file, and large enough to dominate a walk.
_SKIP_DIRS = frozenset({".git", ".ziya", "node_modules", "__pycache__", ".venv", "venv"})
_FIND_BUDGET_S = 2.0


def safe_filename(filename: str) -> str:
    """A single path component made from ``filename``; never empty, never
    hidden, never a traversal."""
    name = os.path.basename((filename or "").replace("\\", "/"))
    name = _UNSAFE.sub("_", name).lstrip(".")
    if not name:
        return "attachment.txt"
    if len(name) > _MAX_NAME:
        stem, ext = os.path.splitext(name)
        ext = ext[:20]
        name = stem[: _MAX_NAME - len(ext)] + ext
    return name


def find_in_project(filename: str, data: bytes, project_root: str,
                    budget_s: float = _FIND_BUDGET_S) -> Optional[str]:
    """Project-relative path of a file named ``filename`` whose bytes are
    ``data``, or None.

    Candidates are filtered by name and size before any is hashed.  The walk
    stops after ``budget_s`` seconds: on a very large tree the attachment is
    copied instead of holding up the send.
    """
    name = os.path.basename((filename or "").replace("\\", "/"))
    if not name or not project_root:
        return None
    size = len(data)
    sha = hashlib.sha256(data).hexdigest()
    deadline = time.monotonic() + budget_s
    root = os.path.abspath(project_root)
    for dirpath, dirnames, filenames in os.walk(root):
        if time.monotonic() > deadline:
            logger.debug(f"find_in_project({name}): gave up after {budget_s}s")
            return None
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        if name not in filenames:
            continue
        candidate = os.path.join(dirpath, name)
        try:
            if os.path.islink(candidate) or os.path.getsize(candidate) != size:
                continue
            with open(candidate, "rb") as fh:
                if hashlib.sha256(fh.read()).hexdigest() != sha:
                    continue
        except OSError:
            continue
        return Path(os.path.relpath(candidate, root)).as_posix()
    return None


def _estimate_tokens(abs_path: str, text: str) -> int:
    from app.utils import chat_context_files as ccf
    tokens = ccf.estimate_file_tokens(abs_path)
    # 0 means the estimator could not size it; an attachment must still get
    # a tier, so fall back to the usual chars/4.
    return tokens if tokens > 0 else len(text) // 4


def save_attachment_text(conversation_id: str, filename: str, text: str,
                         project_root: str) -> Dict[str, Any]:
    """Give the attachment a path the tools can read.

    Returns ``path`` (project-relative, POSIX separators), ``source``
    (``"project"`` when an existing file is referenced, ``"copy"`` when the
    text was written under the attachment directory), ``chars``, ``sha256``,
    ``tokens`` and ``inline`` (False when the attachment is over the
    project's auto-add limit and must be sent as a handle from the start).

    A copy's file name carries a content hash, so the same content saved
    again returns the same path and different content under the same name
    does not overwrite it.

    Raises ``ValueError`` for a bad conversation id or non-string text.
    """
    if not isinstance(conversation_id, str) or not _CONVERSATION_ID.match(conversation_id):
        raise ValueError("invalid conversation id")
    if not isinstance(text, str):
        raise ValueError("attachment text must be a string")
    if not project_root:
        raise ValueError("no project root")

    data = text.encode("utf-8", errors="replace")
    sha = hashlib.sha256(data).hexdigest()

    existing = find_in_project(filename, data, project_root)
    if existing is not None:
        rel_posix, source = existing, "project"
        target = Path(project_root) / existing
    else:
        rel = Path(ATTACHMENTS_DIR) / conversation_id / f"{sha[:8]}-{safe_filename(filename)}"
        base = (Path(project_root) / ATTACHMENTS_DIR / conversation_id).resolve()
        target = (Path(project_root) / rel).resolve()
        if base not in target.parents:
            raise ValueError("attachment path escapes its directory")
        base.mkdir(parents=True, exist_ok=True)
        if not target.exists():
            tmp = target.with_name(target.name + f".{os.getpid()}.tmp")
            tmp.write_bytes(data)
            os.replace(tmp, target)
        rel_posix, source = rel.as_posix(), "copy"

    from app.utils import chat_context_files as ccf
    tokens = _estimate_tokens(str(target), text)
    limit = ccf.resolve_auto_add_token_limit(project_root)
    inline = limit <= 0 or tokens <= limit
    logger.info(f"📎 attachment {source}: {rel_posix} ({len(text)} chars, ~{tokens} tokens, "
                f"{'inline' if inline else 'handle'})")
    return {
        "path": rel_posix,
        "source": source,
        "chars": len(text),
        "sha256": sha,
        "tokens": tokens,
        "inline": inline,
    }
