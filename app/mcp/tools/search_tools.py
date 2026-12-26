"""file_search: file content search through the search service.

design/file-search.md.  A thin wrapper over ``app.utils.search_service``:
the path is checked by the rule ``file_read`` and ``file_list`` use, the
search runs on the service's own pool, and a user message ends the wait.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field

from app.mcp.tools.base import BaseMCPTool
from app.mcp.tools.fileio import _get_project_root, _validate_readable_async

_ARGS = ("pattern", "patterns", "fixed", "ignore_case", "include", "exclude", "mode",
         "by_pattern", "max_results", "timeout_s", "max_file_mb", "fresh")


class FileSearchInput(BaseModel):
    pattern: Optional[str] = Field(None, description="What to search for: a regular expression, or "
                                                     "literal text with fixed=true.")
    patterns: Optional[List[str]] = Field(None, description="Several patterns searched in ONE pass "
                                                            "(up to 500). Use this instead of one "
                                                            "call, or one grep, per key.")
    path: str = Field(".", description="Directory or file to search, relative to the project root. "
                                       "Name the narrowest directory that holds what you need.")
    fixed: bool = Field(False, description="Treat the patterns as literal text, not regular "
                                           "expressions.")
    ignore_case: bool = Field(False, description="Case-insensitive match.")
    include: Optional[List[str]] = Field(None, description="Only files these globs cover, by "
                                                           ".gitignore rules relative to path: "
                                                           "'*.md' (any depth), 'notes/' (a "
                                                           "directory, any depth), 'runs/*/RESULT.md' "
                                                           "(anchored at path).")
    exclude: Optional[List[str]] = Field(None, description="Files and directories to leave out, same "
                                                           "glob rules: ['data/', 'raw/', '*.csv'].")
    mode: str = Field("files", description="'files': the files with a match. 'matches': each "
                                           "matching line (path, line number, text cut to a window "
                                           "around the match). 'count': matches per file.")
    by_pattern: bool = Field(False, description="With fixed=true: report files and matches per "
                                                "pattern, the patterns found in each file, and the "
                                                "patterns with no match.")
    max_results: int = Field(200, description="Rows returned inline (max 2000). When there are more, "
                                              "all rows are written to a JSONL file named in "
                                              "full_results; read it with analyze.")
    timeout_s: float = Field(60, description="Time limit (max 900). At the limit the search returns "
                                             "what it found, with complete=false.")
    max_file_mb: Optional[float] = Field(None, description="Skip files larger than this (raw data); "
                                                           "the skipped files are reported.")
    fresh: bool = Field(False, description="Read every file again. By default a search repeated "
                                           "with the same arguments reads only the directories "
                                           "whose files changed since (reported as 'reused').")


class FileSearchTool(BaseMCPTool):
    name: str = "file_search"
    description: str = (
        "[DIRECT] Search the contents of files under a directory. Use this instead of grep -r, "
        "find | xargs grep or a loop in the shell or a job: it runs the fastest engine on the "
        "machine (ripgrep), only a few searches run at once on the server and the rest wait "
        "their turn, an identical search already running is not started twice, and a search "
        "repeated later reads only the directories that changed. One call takes many patterns "
        "(patterns=[...], fixed=true, by_pattern=true says which matched where). Narrow with "
        "path, include, exclude and max_file_mb. Symbolic links are not followed and binary "
        "files are skipped. complete=false means the time limit was reached and the result "
        "covers part of the tree: narrow the search, do not repeat it. error='busy' means wait "
        "and try again, not fall back to the shell."
    )
    InputSchema = FileSearchInput

    def exec_timeout_for(self, args: Dict[str, Any]) -> Optional[float]:
        from app.utils.search_service import DEFAULT_TIMEOUT_S, MAX_TIMEOUT_S
        try:
            t = float(args.get("timeout_s") or DEFAULT_TIMEOUT_S)
        except (TypeError, ValueError):
            t = DEFAULT_TIMEOUT_S
        # Waiting for a slot and searching each take up to timeout_s.
        return 2 * min(max(t, 1.0), MAX_TIMEOUT_S) + 30

    async def execute(self, **kwargs) -> Dict[str, Any]:
        from app.utils import search_service, tool_interrupt
        project_root = _get_project_root(kwargs)
        path = str(kwargs.get("path") or ".").strip().strip("'\"") or "."
        try:
            await _validate_readable_async(path, project_root)
        except ValueError as e:
            return {"ok": False, "error": "path_refused", "message": str(e)}
        params = {k: kwargs[k] for k in _ARGS if kwargs.get(k) is not None}
        try:
            out = await search_service.search_async(
                project_root, path=path, cancelled=tool_interrupt.requested, **params)
        except search_service.SearchError as e:
            return {"ok": False, "error": e.code, "message": str(e)}
        if out.get("reason") == tool_interrupt.REASON:
            out["interrupted_by_user"] = True
        return out
