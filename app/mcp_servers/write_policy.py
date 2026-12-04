"""
Shell-specific write policy checks.

Uses WritePolicyManager for path approval. Adds shell-specific
checks: in-place flags, redirection, destructive commands, interpreter heuristics.
"""

import fnmatch
import itertools
import os
import re
import shlex
import sys
from contextvars import ContextVar
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app.config.write_policy import WritePolicyManager


# Per-call task scope, held in a ContextVar rather than on the checker
# instance. The shell server shares ONE ShellWriteChecker across all
# requests, so an instance attribute is only safe while the request loop
# is strictly serial. Once requests are dispatched concurrently, an
# instance attribute leaks across conversations: A's set_task_scope() is
# visible to B's allowlist/write checks, and A's clear_task_scope() in a
# finally block can erase the scope out from under B mid-validation. The
# envelope carries both ``writable`` paths and ``shell_commands`` grants,
# so a leak is an authorization bug, not just a race on throughput.
#
# A ContextVar is per-task, so each concurrently-dispatched request sees
# only its own grant. Default is None (not {}) to avoid sharing a single
# mutable dict across contexts.
_TASK_SCOPE: ContextVar[Optional[Dict[str, Any]]] = ContextVar(
    "ziya_shell_task_scope", default=None
)

# Per-call project root, same rationale as _TASK_SCOPE above: one
# ShellWriteChecker is shared across concurrently-dispatched requests, so the
# root a request is anchored to cannot live on the instance. Supplied by the
# caller on every call; the process environment is deliberately not a fallback,
# since it names whichever project the server process was launched in.
_PROJECT_ROOT: ContextVar[Optional[str]] = ContextVar(
    "ziya_shell_project_root", default=None
)


class _CwdState:
    """Candidate working directories for one command segment.

    ``cands`` is the set of absolute directories the segment may run in, as
    derived by ``_simulate_cwds`` from the ``cd`` segments preceding it.
    ``None`` means the cwd is not statically known (``cd $VAR``, ``cd -``,
    a ``cd`` inside a loop body or brace group); ``note`` names the segment
    that made it unknown so the denial can say so.
    """
    __slots__ = ("cands", "note")

    def __init__(self, cands: Optional[frozenset], note: str = ""):
        self.cands = cands
        self.note = note


# Per-segment cwd state, set by ``check`` while it validates each segment.
# Default None means no simulation is in progress: relative targets then
# resolve against the project root, which is what direct callers of
# ``_is_write_allowed`` (outside ``check``) have always relied on.
_CWD_STATE: ContextVar[Optional[_CwdState]] = ContextVar(
    "ziya_shell_cwd_state", default=None
)


# An expansion whose value is not known when the command is checked
# (``$X`` set by ``read`` or in a branch, ``$(cmd)``, ``$1``) is written into
# the judged text as OPEN + name + CLOSE; the name is empty for a command
# substitution.  The shell server's ``_mark_unresolved_expansions`` writes
# them.  A write target that STARTS with one is refused: the expansion
# decides where the path is rooted.  Later in a path it is judged as text.
UNRESOLVED_OPEN = '\ue000'
UNRESOLVED_CLOSE = '\ue001'
_UNRESOLVED_RE = re.compile(
    UNRESOLVED_OPEN + '([^' + UNRESOLVED_CLOSE + ']*)' + UNRESOLVED_CLOSE)

# A segment that reads a multi-valued variable (a ``for`` loop variable) is
# judged once per value, up to this many readings.
_MAX_SEGMENT_VARIANTS = 256


def _show(text: str) -> str:
    """*text* with unresolved-expansion markers written as the shell text."""
    return _UNRESOLVED_RE.sub(lambda m: '$' + (m.group(1) or '(...)'), text)


class ShellWriteChecker:
    def __init__(self, pm: WritePolicyManager):
        self.pm = pm
        # Extractor for command-substitution bodies (``$(...)``/backticks),
        # returning the outermost bodies of a segment. Wired by the shell
        # server from its quote- and nesting-aware finder; the checker
        # cannot import it directly (the server imports this module). When
        # unset, bodies are opaque to the write policy.
        self.subst_fn: Optional[Callable[[str], List[str]]] = None
        # Literal shell variables, wired by the shell server for the same
        # reason: ``vars_fn(command)`` returns the names whose value is a
        # known literal word wherever they are read, and
        # ``expand_fn(segment, values)`` writes those values into a segment.
        # When unset, ``$D`` in a write target is judged as the text ``$D``.
        # A value may also be a list: every word the variable can hold (a
        # ``for`` loop variable).  ``mark_fn(segment)`` marks what is still
        # an expansion after that (UNRESOLVED_OPEN); when unset, such a
        # target is judged as text.
        self.vars_fn: Optional[Callable[[str], Dict[str, Any]]] = None
        self.expand_fn: Optional[Callable[[str, Dict[str, str]], str]] = None
        self.mark_fn: Optional[Callable[[str], str]] = None
        # Reset the context's task scope at construction. Previously the
        # scope was an instance attribute initialized to {}, so a fresh
        # checker always started with no grant. Moving the state to a
        # module-level ContextVar removed that guarantee: a scope set via
        # an earlier checker would still be visible here, since the
        # ContextVar outlives any single instance. Clearing it restores
        # the original "new checker => no grant" invariant, which both the
        # serial server path and per-test fixtures rely on.
        _TASK_SCOPE.set(None)

    @property
    def _task_scope(self) -> Dict[str, Any]:
        """The current context's task scope (empty dict when unset).

        Read-only. Set via ``set_task_scope`` / ``clear_task_scope`` so the
        value lands in the ContextVar and stays confined to this request's
        task. Kept under the original attribute name so the six existing
        read sites in this module need no change.

        When non-empty, ``_is_write_allowed`` consults it *in addition* to
        the base ``WritePolicyManager`` — a path the task has been granted
        is permitted even if the base policy would deny it. Each entry is
        ``{"path": str, "is_dir": bool}``, interpreted relative to the
        task's effective project root. The shape is intentionally an
        envelope so further per-task scope categories can be added without
        changing the wire payload.
        """
        return _TASK_SCOPE.get() or {}

    def set_task_scope(self, scope: Optional[Dict[str, Any]]) -> None:
        """Set the per-call task scope (or clear with ``None``).

        Expected shape: ``{"writable": [{"path": str, "is_dir": bool}, ...],
        "project_root": str}``.  Unknown keys are ignored so the same
        envelope can later carry e.g. ``{"commands": [...]}`` for Slice B.
        """
        _TASK_SCOPE.set(scope or {})

    def clear_task_scope(self) -> None:
        _TASK_SCOPE.set({})

    @property
    def _project_root(self) -> str:
        """The project root the caller anchored THIS request to."""
        return _PROJECT_ROOT.get() or ""

    def set_project_root(self, root: Optional[str]) -> None:
        """Anchor this request's write checks to *root*.

        The caller states which project the command belongs to; the checker
        never infers it from the process environment. Passing the root through
        to WritePolicyManager also makes it load THAT project's policy rather
        than whichever project last touched the shared manager.
        """
        _PROJECT_ROOT.set(root or None)

    def clear_project_root(self) -> None:
        _PROJECT_ROOT.set(None)

    @property
    def policy(self):
        return self.pm.policy

    def check(self, command: str, split_fn: Callable,
              subst_fn: Optional[Callable[[str], List[str]]] = None) -> Tuple[bool, str]:
        """Validate *command* against the write policy.

        *subst_fn* (default: ``self.subst_fn``) extracts command-substitution
        bodies from a segment; each body is validated as a command in its
        own right, starting from the enclosing segment's working directory.
        Without an extractor bodies are not inspected.

        A variable the command sets to a literal (``D=/x/y; mkdir -p $D``)
        is replaced by its value first, so the target judged is the path
        the shell will write.  A ``for`` loop variable is read as each of
        its words in turn.  A target that starts with an expansion whose
        value is still not known is refused.
        """
        lit_vars: Dict[str, str] = {}
        loop_vars: Dict[str, List[str]] = {}
        if self.vars_fn is not None and self.expand_fn is not None:
            try:
                found = self.vars_fn(command) or {}
            except Exception:
                found = {}
            for name, value in found.items():
                values = [value] if isinstance(value, str) else list(value)
                if len(values) == 1:
                    lit_vars[name] = values[0]
                elif values:
                    loop_vars[name] = values
        ok, reason = self._check(command, split_fn, subst_fn or self.subst_fn,
                                 None, lit_vars, loop_vars)
        return ok, _show(reason)

    def _judged_texts(self, seg: str,
                      loop_vars: Optional[Dict[str, List[str]]]) -> List[str]:
        """The readings of *seg* the checks run on.

        One per combination of the multi-valued variables it reads, each
        with what is still an expansion marked.
        """
        texts = [seg]
        if loop_vars and self.expand_fn is not None:
            names = [n for n in loop_vars if re.search(
                r'\$\{?' + re.escape(n) + r'(?![A-Za-z0-9_])', seg)]
            count = 1
            for n in names:
                count *= len(loop_vars[n])
            if names and count <= _MAX_SEGMENT_VARIANTS:
                texts = [self.expand_fn(seg, dict(zip(names, combo)))
                         for combo in itertools.product(*(loop_vars[n] for n in names))]
        if self.mark_fn is not None:
            texts = [self.mark_fn(t) for t in texts]
        return texts

    def _check(self, command: str, split_fn: Callable,
               subst_fn: Optional[Callable[[str], List[str]]],
               start: "Optional[_CwdState]",
               lit_vars: Optional[Dict[str, str]] = None,
               loop_vars: Optional[Dict[str, List[str]]] = None) -> Tuple[bool, str]:
        # Heredoc bodies are stdin *data*, not commands. Strip them before
        # splitting so body lines containing words like ``rm`` or ``sudo``
        # aren't mistaken for command segments.
        # Comments go too: the line split below skips a line that starts
        # with ``#``, and an apostrophe in a comment (``# it's``) opened a
        # quote that ran on, so ``# it's\ncp a app/x`` was one "line"
        # starting with ``#`` and the ``cp`` was never checked.
        scan_command = _strip_shell_comments(_strip_heredoc_bodies(command))
        # A command hidden after a heredoc terminator — e.g.
        # ``cat <<EOF\n..\nEOF\nrm /etc/passwd`` — must not collapse into a
        # single unchecked segment, so split on line boundaries here rather
        # than relying on ``split_fn`` to do it. A line boundary separates
        # commands like ``;`` and is recorded as one, so the cwd simulation
        # knows a command on the next line runs whether or not the ``cd``
        # before it succeeded. Only UNQUOTED newlines separate commands: a
        # newline inside ``python3 -c "..."`` is data, and shredding it left
        # later lines with no quote context, so ``if len(x)>1:`` in Python
        # source was read as a shell redirection to a file named ``1:``.
        segments: List[Tuple[str, str]] = []
        for raw_line in _split_unquoted_lines(scan_command):
            line = raw_line.strip()
            if not line or line.startswith('#'):
                continue
            for op, seg in split_fn(line):
                op = op or ""
                if segments and not op:
                    op = ";"
                if lit_vars:
                    seg = self.expand_fn(seg, lit_vars)
                segments.append((op, seg))
        # The executor applies ``cd`` in-process, so a relative write target
        # after one resolves against the new directory, not the project
        # root. Judge each segment against the directory it will actually
        # run in; otherwise ``cd /tmp && cp a b`` is refused while
        # ``cd ~ && cp x .ziya/y`` is waved through.
        states = _simulate_cwds(segments, self._project_root, start)
        token = _CWD_STATE.set(None)
        try:
            for (_op, seg), state in zip(segments, states):
                _CWD_STATE.set(state)
                for text in self._judged_texts(seg, loop_vars):
                    # ``do cp a b``, ``FOO=1 cp a b`` and ``/bin/cp a b`` all
                    # run cp; the checks below read the first word.
                    cmd = _command_text(text)
                    for fn in (self._always_blocked, self._destructive,
                               self._inplace_edit, self._interpreter):
                        ok, reason = fn(cmd) if cmd else (True, "")
                        if not ok:
                            return False, reason
                    ok, reason = self._redirection(text)
                    if not ok:
                        return False, reason
                # A substitution body is a command the segment runs (in a
                # subshell, in the segment's cwd). The allowlist admits
                # cp/rm/sed expecting this gate to vet their targets, so a
                # body must get the same scrutiny as a top-level segment;
                # otherwise ``echo $(cp x app/main.py)`` writes unchecked.
                if subst_fn is not None:
                    for body in subst_fn(seg):
                        if not body.strip():
                            continue
                        ok, reason = self._check(body, split_fn, subst_fn, state,
                                                 lit_vars, loop_vars)
                        if not ok:
                            return False, f"(in command substitution) {reason}"
        finally:
            _CWD_STATE.reset(token)
        # The shell expands ``$(...)``/backticks inside an UNQUOTED heredoc
        # body, and the body was stripped from ``scan_command`` above, so
        # those commands have not been seen yet.  Judged from the project
        # root rather than the heredoc's segment cwd: the conservative
        # direction (a relative target can only be refused, never admitted,
        # by that simplification).  No literal variables either: the
        # analysis that found them did not read heredoc bodies, so a body
        # that runs before the assignment would be given the later value.
        for body in _heredoc_body_commands(command):
            if body.strip():
                ok, reason = self._check(body, split_fn, subst_fn, None)
                if not ok:
                    return False, f"(in heredoc substitution) {reason}"
        return True, ""

    def _always_blocked(self, cmd: str) -> Tuple[bool, str]:
        tok = _tokenize(cmd)
        if tok and tok[0] in self.policy.get('always_blocked', []):
            return False, f"Command '{tok[0]}' is never allowed."
        return True, ""

    def _destructive(self, cmd: str) -> Tuple[bool, str]:
        # Drop redirection operators/targets (``2>&1``, ``> log``, ``2>/dev/null``)
        # before extracting write targets. Otherwise a redirection token gets
        # mistaken for the destructive command's target — e.g. ``cp src dst 2>&1``
        # validated ``2>&1`` as the cp destination and blocked it. Redirection
        # targets are validated separately by ``_redirection``.
        tok = _strip_redirections(_tokenize(cmd))
        if not tok or tok[0] not in self.policy.get('destructive_commands', []):
            return True, ""
        # Slice B: per-task ``shell_commands`` grant overrides the
        # destructive-command block.  ``_always_blocked`` (caller)
        # and redirection rules remain hard ceilings — those are
        # checked separately and not bypassable per-task.
        if self._task_scope_grants_command(cmd):
            return True, ""
        targets = _destructive_write_targets(tok[0], tok[1:])
        if not targets:
            return False, f"Command '{tok[0]}' requires a target path."
        for t in targets:
            if not self._is_write_allowed(t):
                why = self._unresolved_reason(t)
                if why:
                    return False, f"'{tok[0]} {t}' blocked. {why}"
                return False, (f"'{tok[0]} {t}' blocked — use git diffs for project file changes."
                               + self._target_detail(t) + self._writable_hint(t))
        return True, ""

    def _inplace_edit(self, cmd: str) -> Tuple[bool, str]:
        for prog, flags in self.policy.get('inplace_edit_flags', {}).items():
            s = cmd.strip()
            if not (s.startswith(prog + ' ') or s == prog):
                continue
            tok = _tokenize(cmd)
            matched_flag = None
            for flag in flags:
                for t in tok[1:]:
                    if t == flag or t.startswith(flag):
                        matched_flag = flag
                        break
                if matched_flag:
                    break
            if not matched_flag:
                continue
            # In-place edit detected. Rather than a blanket block, allow it
            # when every file being edited in place resolves to a path the
            # write policy (safe_write_paths / allowed_write_patterns) or
            # active task scope already approves -- the same config gate
            # cp/mv/rm already respect via _destructive/_is_write_allowed.
            # Redirections are dropped first (as _destructive does) so
            # ``2>/dev/null`` is not mistaken for a file; their targets are
            # policed by _redirection.
            targets = _inplace_targets(prog, _strip_redirections(tok))
            if not targets:
                return False, f"In-place editing with '{prog} {matched_flag}' is not allowed. Use git diffs."
            for t in targets:
                if not self._is_write_allowed(t):
                    why = self._unresolved_reason(t)
                    if why:
                        return False, (f"In-place editing with '{prog} {matched_flag}' "
                                       f"targeting '{t}' is not allowed. {why}")
                    return False, (
                        f"In-place editing with '{prog} {matched_flag}' targeting '{t}' is not allowed. "
                        f"Use git diffs, or target a path approved by write policy."
                        + self._target_detail(t) + self._writable_hint(t)
                    )
        return True, ""

    def _interpreter(self, cmd: str) -> Tuple[bool, str]:
        tok = _tokenize(cmd)
        if not tok or tok[0] not in self.policy.get('allowed_interpreters', []):
            return True, ""
        s = cmd.strip()

        # Process-spawning check runs unconditionally, before any safe-pattern
        # short-circuit. interpreter_safe_patterns (e.g. the blanket
        # ``python3 -c`` match) only certifies the *shape* of the invocation,
        # not what the interpreted code does — a one-liner that spawns a
        # process via os.system/subprocess(shell=True)/eval/exec never
        # touches the filesystem, so script_write_indicators never fires,
        # letting an allowlisted interpreter become a full shell escape
        # [PenPal #157, CWE-94]. Same task-scope and redirection handling as
        # the write-indicator path below, for consistency.
        for pat in self.policy.get('script_process_indicators', []):
            if re.search(pat, cmd):
                if self._task_scope_grants_command(cmd):
                    return self._redirection(cmd)
                return False, f"Script appears to spawn a process (matched: {pat}). Use an allowlisted command directly instead."
        
        # Check if command matches a safe pattern
        matched_safe_pattern = False
        for pat in self.policy.get('interpreter_safe_patterns', []):
            if re.match(pat, s):
                matched_safe_pattern = True
                break
        
        # Even if safe pattern matched, check for obvious write operations in -c commands
        if matched_safe_pattern and re.match(r'^python3?\s+-c\s+', s):
            for pat in self.policy.get('script_write_indicators', []):
                if re.search(pat, cmd):
                    # Scope-aware exemption: if every file the script
                    # writes is inside permitted writable scope, the
                    # write is allowed — fall through to the redirection
                    # check instead of a blanket block.
                    if self._writes_within_scope(cmd):
                        return self._redirection(cmd)
                    return False, f"Script appears to write files (matched: {pat}). Use git diffs."
        
        # Safe pattern matched and no obvious writes → only check redirection
        if matched_safe_pattern:
            return self._redirection(cmd)
        
        # Not a safe pattern → check all write indicators
        for pat in self.policy.get('script_write_indicators', []):
            if re.search(pat, cmd):
                # Scope-aware exemption (see above): allow when every
                # write target resolves inside writable scope.
                if self._writes_within_scope(cmd):
                    return self._redirection(cmd)
                # Slice B: per-task shell command grant overrides the
                # script-write-indicator block.  Useful for tasks that
                # legitimately need an interpreter one-liner ``python -c``.
                if self._task_scope_grants_command(cmd):
                    return self._redirection(cmd)
                return False, f"Script appears to write files (matched: {pat}). Use git diffs."
        return True, ""

    def _writes_within_scope(self, cmd: str) -> bool:
        """Return True iff every file the one-liner writes is in scope.

        Conservative: returns False unless all of the script's writes map
        to recognized path-bearing forms with a literal path.  Any
        destructive/opaque write keeps the blanket block (see
        _extract_write_target_paths).
        """
        paths, complete = _extract_write_target_paths(cmd)
        if not complete or not paths:
            return False
        return all(self._is_write_allowed(p) for p in paths)

    def _redirection(self, command: str) -> Tuple[bool, str]:
        # Strip heredoc bodies — they aren't shell-level I/O but contain
        # arbitrary code that may include >, >=, >> operators.
        command = _strip_heredoc_bodies(command)
        i, ln = 0, len(command)
        sq = dq = False
        while i < ln:
            ch = command[i]
            if ch == '\\' and i + 1 < ln:
                i += 2; continue
            if ch == "'" and not dq:
                sq = not sq; i += 1; continue
            if ch == '"' and not sq:
                dq = not dq; i += 1; continue
            if sq or dq:
                i += 1; continue
            if ch in '>&' or (ch.isdigit() and i + 1 < ln and command[i + 1] == '>'):
                if ch.isdigit():
                    i += 1
                if ch == '&':
                    i += 1
                if i < ln and command[i] == '>':
                    i += 1
                    if i < ln and command[i] == '>':
                        i += 1
                    while i < ln and command[i] in ' \t':
                        i += 1
                    if i < ln:
                        target, end = _extract_target(command, i)
                        if target and not self._is_write_allowed(target):
                            why = self._unresolved_reason(target)
                            if why:
                                return False, f"Redirection to '{target}' blocked. {why}"
                            return False, (f"Redirection to '{target}' blocked."
                                           + self._target_detail(target)
                                           + self._writable_hint(target))
                        i = end
                continue
            i += 1
        return True, ""

    # -- Task scope (additive write grant) -----------------------------

    def _is_write_allowed(self, target_path: str) -> bool:
        """Return True iff the base policy or the active task scope
        permits a write to *target_path*.

        The check is additive: if the base ``WritePolicyManager``
        already allows the write, we return True without consulting
        the task scope.  Only when the base check fails do we fall
        back to the task grant.

        A relative *target_path* is first resolved against the segment's
        candidate working directories (``_CWD_STATE``); the write must be
        permitted under every candidate, and is refused when the cwd is
        not statically known.
        """
        # Special device files are not real filesystem writes — writing
        # or redirecting to them is always permitted (matches the DEVNULL
        # handling in shell_server.py).
        if _is_special_device(target_path):
            return True
        if self._unresolved_reason(target_path):
            return False
        candidates = self._resolve_targets(target_path)
        if candidates is None:
            return False
        for path in candidates:
            # Before the task-scope fallback, which would otherwise reopen it.
            if self.pm.is_server_only_path(path, self._project_root):
                return False
            if self.pm.is_write_allowed(path, self._project_root):
                continue
            if self._task_scope_grants_write(path):
                continue
            return False
        return True

    @staticmethod
    def _unresolved_reason(target_path: str) -> str:
        """Why *target_path* cannot be judged, when it starts with an
        expansion whose value is not known; else ``""``.

        ``$D/x`` is ``/etc/x`` or ``../x`` depending on ``$D``, so the text
        says nothing about where the write lands.
        """
        m = _UNRESOLVED_RE.match((target_path or "").strip().strip("'\""))
        if not m:
            return ""
        name = m.group(1)
        if not name:
            return ("The path starts with a command substitution, whose output is "
                    "not known when the command is checked. Write the path out.")
        tail = ""
        if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', name):
            tail = f", or set it first as a statement of its own ({name}=<path>;)"
        return (f"The path starts with ${name}, whose value is not known when the "
                f"command is checked. Write the path out{tail}.")

    def _resolve_targets(self, target_path: str) -> Optional[List[str]]:
        """Absolute path(s) *target_path* may denote in the current segment.

        Returns ``None`` when the target is relative and the segment's cwd
        is unknown. Outside a ``check`` run (no cwd state) the target is
        returned as given so the policy manager resolves it against the
        project root exactly as before.
        """
        raw = (target_path or "").strip().strip("'\"")
        expanded = os.path.expanduser(raw)
        state = _CWD_STATE.get()
        if state is None or os.path.isabs(expanded):
            return [raw]
        if state.cands is None:
            return None
        return sorted(
            os.path.normpath(os.path.join(c, expanded)) for c in state.cands
        )

    def _target_detail(self, target_path: str) -> str:
        """Suffix for a denial: the path the target actually resolved to."""
        state = _CWD_STATE.get()
        if state is None:
            return ""
        raw = (target_path or "").strip().strip("'\"")
        if os.path.isabs(os.path.expanduser(raw)):
            return ""
        if state.cands is None:
            return (f" (cwd after '{state.note}' is not statically known — "
                    f"use an absolute path)")
        resolved = self._resolve_targets(target_path) or []
        if len(resolved) == 1:
            return f" (resolves to {resolved[0]})"
        return f" (may resolve to any of: {', '.join(resolved)})"

    def _writable_hint(self, target_path: str) -> str:
        """Denial suffix: the safety posture, and how the user can widen it.

        A new user reads a bare "blocked" as "this command is broken".  Say
        why (writes are confined to safe paths; project files change through
        reviewed diffs) and name the Project Settings entry that would admit
        this target.  Project entries reach the shell only when it spawns
        (manager._apply_project_write_paths), so a restart is part of it.
        """
        targets = self._resolve_targets(target_path) or [target_path]
        if any(self.pm.is_server_only_path(p, self._project_root) for p in targets):
            return (" This path holds records only the Ziya server writes"
                    " (server_only_paths); no setting makes it writable from"
                    " the shell.")
        safe = [p for p in self.policy.get('safe_write_paths', [])
                if not _is_special_device(p)]
        return (
            " Shell writes are limited to safe paths (currently: "
            + (", ".join(safe) or "none")
            + "); project files change through git diffs you review."
            + f" To let the shell write here, add {self._writable_entry(target_path)}"
            " in Project Settings (Manage Projects), then restart the shell"
            " server (Shell Configuration)."
        )

    def _writable_entry(self, target_path: str) -> str:
        """The Project Settings entry that would admit *target_path*.

        Suggests the narrowest useful entry: the target's directory as an
        Additional Safe Write Path, or, for a file directly in the project
        root, the file name as an Allowed Write Pattern (a root prefix would
        open the whole project).  Falls back to a generic phrase when the
        target cannot be pinned to a single path.
        """
        generic = "the target's directory under Additional Safe Write Paths"
        cands = self._resolve_targets(target_path)
        if not cands or len(cands) != 1:
            return generic
        raw = (target_path or "").strip().strip("'\"")
        path = os.path.expanduser(cands[0])
        root = os.path.normpath(self._project_root) if self._project_root else ""
        if not os.path.isabs(path):
            if not root:
                return generic
            path = os.path.join(root, path)
        path = os.path.normpath(path)
        is_dir = raw.endswith("/") or os.path.isdir(path)
        directory = path if is_dir else os.path.dirname(path)
        if root and (directory == root or directory.startswith(root + os.sep)):
            rel = os.path.relpath(directory, root)
            if rel == ".":
                name = os.path.basename(path)
                if is_dir or not name:
                    return generic
                return f"'{name}' under Allowed Write Patterns"
            return f"'{rel}/' under Additional Safe Write Paths"
        return f"'{directory.rstrip(os.sep)}/' under Additional Safe Write Paths"

    def _task_scope_grants_write(self, target_path: str) -> bool:
        if not self._task_scope:
            return False
        entries = self._task_scope.get("writable") or []
        if not entries:
            return False
        # Both candidates are caller-supplied for this call, so they agree in
        # practice; the task envelope wins because the grant was minted against
        # that frame. Neither falls back to the environment: a grant resolved
        # against the wrong root would authorize writes into a project nobody in
        # the request chain named.
        project_root = (
            self._task_scope.get("project_root") or self._project_root
        )
        raw = (target_path or "").strip().strip("'\"")
        expanded = os.path.expanduser(raw)
        target_abs = expanded if os.path.isabs(expanded) else (
            os.path.join(project_root, expanded) if project_root else expanded
        )
        target_norm = os.path.normpath(target_abs)
        root_norm = os.path.normpath(project_root) if project_root else ""
        # Project-relative form of the target, or None when it lies outside
        # the project (a sibling "<root>2/" is outside). Glob grants are
        # project-scoped, like allowed_write_patterns, so None never
        # matches one; explicit path grants below use target_norm directly
        # and may point anywhere.
        rel: Optional[str] = None
        if root_norm:
            if target_norm == root_norm:
                rel = ""
            elif target_norm.startswith(root_norm + os.sep):
                rel = target_norm[len(root_norm) + 1:]
        for entry in entries:
            try:
                # Glob grant (CLI task write_patterns, e.g. "*.toml"): match the
                # project-relative path and its basename, mirroring
                # WritePolicyManager.allowed_write_patterns semantics.
                pat = (entry.get("pattern") or "").strip()
                if pat:
                    if rel is not None and (
                        fnmatch.fnmatch(rel, pat)
                        or fnmatch.fnmatch(os.path.basename(rel), pat)
                    ):
                        return True
                    continue
                ep = (entry.get("path") or "").strip()
                if not ep:
                    continue
                ep_abs = ep if os.path.isabs(ep) else (
                    os.path.join(project_root, ep) if project_root else ep
                )
                ep_norm = os.path.normpath(ep_abs)
                if entry.get("is_dir"):
                    if target_norm == ep_norm or target_norm.startswith(ep_norm + os.sep):
                        return True
                else:
                    if target_norm == ep_norm:
                        return True
            except Exception:
                continue
        return False

    def _task_scope_grants_command(self, cmd: str) -> bool:
        """Slice B: return True if a per-task ``shell_commands`` grant matches.

        Each grant is one of:
          • ``"<token>"`` — literal first-token allowlist (e.g.
            ``"pytest"`` grants any ``pytest …`` invocation).
          • ``"<tok> <tok> …"`` — multi-word token-prefix allowlist (e.g.
            ``"git commit"`` grants any ``git commit …`` invocation but
            not ``git push``).  Mirrors the base allowlist's multi-word form.
          • ``"re:<regex>"`` — regex against the full command line.

        Grants are additive over base policy and consulted only after
        the base policy has decided to deny.  They cannot bypass
        ``always_blocked`` (sudo/vi/etc.) or redirection blocking.
        """
        scope = self._task_scope or {}
        grants = scope.get("shell_commands") or []
        if not grants:
            return False

        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = cmd.split()
        first_token = tokens[0] if tokens else ""
        first_basename = os.path.basename(first_token) if first_token else ""

        for raw in grants:
            if not isinstance(raw, str) or not raw.strip():
                continue
            entry = raw.strip()
            if entry.startswith("re:"):
                pattern = entry[3:]
                if not pattern:
                    continue
                try:
                    if re.search(pattern, cmd):
                        return True
                except re.error:
                    continue
            else:
                # Split the grant into tokens.  A single token keeps the
                # original first-token / basename semantics; a multi-word
                # grant ("git commit") must match the command's leading
                # tokens in order, with basename tolerance on the first
                # token only (mirrors the base allowlist).
                try:
                    grant_tokens = shlex.split(entry)
                except ValueError:
                    grant_tokens = entry.split()
                if not grant_tokens:
                    continue
                if len(grant_tokens) > len(tokens):
                    continue
                head = grant_tokens[0]
                if head != first_token and head != first_basename:
                    continue
                if grant_tokens[1:] == tokens[1:len(grant_tokens)]:
                    return True
        return False


# Single source of truth for heredoc detection / body-stripping.
#
# A heredoc body is stdin *data*, not executable commands, so a command using
# one must be handed to a real shell (sh -c); the manual shell=False
# orchestrator in shell_server cannot feed a body to stdin and would pass
# "<<DELIM" plus every body line as literal argv.  Both shell_server's routing
# (_execute_pipeline) and validation (is_command_allowed) consult this module,
# so detection and stripping can no longer drift out of lockstep.
#
# The ``[^\n]*`` before the newline tolerates trailing content on the opener
# line — a pipe/redirect/arg after the delimiter (``cat <<EOF | grep h``,
# ``cat <<EOF > out``).  Without it those forms weren't recognized as heredocs,
# so they bypassed the sh -c route and their body lines were either rejected by
# the validator or passed as literal argv by the manual orchestrator.
_HEREDOC_OPENER_RE = re.compile(
    r"""<<(-?)\s*(?:'([^']+)'|"([^"]+)"|(\S+))[^\n]*\n""",
    re.MULTILINE,
)


def _next_heredoc_opener(command: str, pos: int = 0) -> Optional['re.Match']:
    """First heredoc opener at or after *pos* that the shell would honour.

    ``_HEREDOC_OPENER_RE.search`` alone matched ``<<`` anywhere, including
    inside a quoted argument: ``python3 -c "...' <<<'..."`` was read as a
    heredoc whose "opener line" ran to a newline that is itself inside the
    quotes.  Scan with quote state instead, and skip ``#`` comments so an
    apostrophe in a comment cannot open a phantom quote.  *pos* must be an
    unquoted position (start of command, or just past a terminator line).
    """
    in_sq = in_dq = False
    i, n = pos, len(command)
    while i < n:
        ch = command[i]
        if in_sq:
            if ch == "'":
                in_sq = False
            i += 1
            continue
        if ch == '\\':
            i += 2
            continue
        if ch == '"':
            in_dq = not in_dq
        elif in_dq:
            pass
        elif ch == "'":
            in_sq = True
        elif ch == '#' and (i == pos or command[i - 1] in ' \t\n;&|('):
            nl = command.find('\n', i)
            if nl < 0:
                return None
            i = nl
            continue
        elif ch == '<' and command.startswith('<<', i):
            m = _HEREDOC_OPENER_RE.match(command, i)
            if m:
                return m
            while i < n and command[i] == '<':
                i += 1
            continue
        i += 1
    return None


def _has_heredoc(command: str) -> bool:
    return _next_heredoc_opener(command) is not None


def _heredoc_spans(command: str) -> List[Tuple[int, int, str, bool]]:
    """Locate every terminated heredoc body in *command*.

    Returns ``(body_start, body_end, body, quoted)`` per heredoc, in order,
    where ``body_end`` is just past the terminator line and ``quoted`` is
    True when the delimiter was quoted (``<<'EOF'`` / ``<<"EOF"``), which
    is what decides whether the shell expands the body.  Each search for the
    next opener resumes after the previous terminator, so an opener-looking
    token inside a body is not mistaken for a second heredoc.

    With the ``<<-`` form the shell strips leading TABS from every body
    line, including the terminator, so ``\\tEOF`` ends the body.  The
    terminator pattern used to demand the delimiter at column 0, so a
    tab-indented terminator went unrecognised and the stripper ran on to a
    later bare ``EOF``: everything between -- which the shell executes --
    was classified as body and skipped by both gates.
    """
    spans: List[Tuple[int, int, str, bool]] = []
    pos = 0
    while True:
        m = _next_heredoc_opener(command, pos)
        if not m:
            return spans
        dash, sq, dq, bare = m.groups()
        delim = sq or dq or bare
        lead = r'\t*' if dash else ''
        end_match = re.compile(
            r'^' + lead + re.escape(delim) + r'[ \t]*$', re.MULTILINE,
        ).search(command, m.end())
        if not end_match:
            return spans  # unterminated — the remainder is left intact
        spans.append((m.end(), end_match.end(), command[m.end():end_match.start()],
                      bool(sq or dq)))
        pos = end_match.end()


def _heredoc_body_commands(command: str) -> List[str]:
    """Command substitutions the shell would RUN from *command*'s heredoc bodies.

    A body is stdin data, so both gates strip it before validating -- but
    that is only true in full for a QUOTED delimiter.  With a bare one the
    shell performs ``$(...)`` and backtick substitution inside the body,
    so ``cat <<EOF\\n$(cmd)\\nEOF`` runs ``cmd``; stripping the body hid it
    from the allowlist and the write gate alike.  This returns those
    substitution bodies so the caller can validate each as a command.

    Heredoc quoting rules differ from a command line: quote characters in
    the body are literal (they never suppress a substitution), only a
    backslash escapes ``$``, backtick and backslash.  Inside the ``$(...)``
    itself normal shell parsing resumes, so quotes there do protect ``)``.
    An unterminated substitution is returned up to the end of the body: the
    shell would refuse it, and refusing here is the conservative reading.
    """
    found: List[str] = []
    for _s, _e, body, quoted in _heredoc_spans(command):
        if quoted:
            continue
        i, n = 0, len(body)
        while i < n:
            ch = body[i]
            if ch == '\\':
                i += 2
                continue
            if ch == '`':
                j = i + 1
                while j < n and body[j] != '`':
                    j += 2 if body[j] == '\\' else 1
                found.append(body[i + 1:j])
                i = j + 1
                continue
            if ch == '$' and body.startswith('$(', i):
                depth, j, in_sq, in_dq = 1, i + 2, False, False
                while j < n and depth:
                    c = body[j]
                    if c == '\\' and not in_sq:
                        j += 2
                        continue
                    if c == "'" and not in_dq:
                        in_sq = not in_sq
                    elif c == '"' and not in_sq:
                        in_dq = not in_dq
                    elif not (in_sq or in_dq):
                        depth += (c == '(') - (c == ')')
                    j += 1
                found.append(body[i + 2:j - 1 if not depth else j])
                i = j
                continue
            i += 1
    return found


def _split_unquoted_lines(text: str) -> List[str]:
    """Split *text* on newlines that are NOT inside a quoted string.

    A bare newline is a shell command separator, but a newline inside a
    quoted argument is data. ``str.split`` cannot tell the two apart, so a
    multi-line quoted argument (``python3 -c "..."``) would be shredded into
    fragments that lose their quote context. Walk the text tracking quote
    state and break only on newlines seen outside quotes. Backslash escapes
    are honoured outside single quotes so an escaped quote does not flip
    the state (inside single quotes a backslash is literal).
    """
    lines: List[str] = []
    current: List[str] = []
    in_single = in_double = False
    escaped = False
    for ch in text:
        if ch == '\n' and not (in_single or in_double):
            lines.append(''.join(current))
            current = []
            escaped = False
            continue
        current.append(ch)
        if escaped:
            escaped = False
            continue
        if ch == '\\' and not in_single:
            escaped = True
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
    lines.append(''.join(current))
    return lines


# Unescaped characters after which a ``#`` begins a word, and so a comment.
_COMMENT_WORD_BREAKS = frozenset(' \t\n;&|()<>')


def _strip_shell_comments(text: str) -> str:
    """Remove shell comments from *text*, keeping every newline.

    A ``#`` starts a comment when it begins a word: unquoted, unescaped,
    and at the start of the text or right after an unescaped blank or
    metacharacter.  ``a#b``, ``$#``, ``${#x}`` and ``a\\ #`` are not
    comments.  The quote scanners did not know this, so an apostrophe in
    a comment (``# don't``) opened a quote that ran to the end of the
    command: the command was refused as unterminated, and the executor
    ran ``#`` as a command name.

    Stripping stops at the first command substitution or process
    substitution (``$(``, backtick, ``<(``, ``>(``); the rest is copied
    verbatim.  Inside one, whether a ``)`` or backtick after a ``#`` still
    closes it depends on parser details this scanner does not model.
    Leaving text in can only make a later check stricter; removing text
    the shell would run could hide a command.
    """
    out: List[str] = []
    in_sq = in_dq = False
    word_start = True
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            out.append(ch)
            in_sq = ch != "'"
            i += 1
            continue
        if ch == '\\':
            out.append(text[i:i + 2])
            i += 2
            word_start = False
            continue
        if ch == '`' or (ch in '$<>' and text.startswith('(', i + 1)):
            out.append(text[i:])
            break
        if ch == '#' and word_start and not in_dq:
            nl = text.find('\n', i)
            if nl < 0:
                break
            i = nl
            continue
        out.append(ch)
        i += 1
        if ch == '"':
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = True
        word_start = not in_dq and ch in _COMMENT_WORD_BREAKS
    return ''.join(out)


def _strip_heredoc_bodies(command: str) -> str:
    """Remove heredoc bodies so their content isn't mistaken for redirection.

    Handles:  cmd << DELIM ... DELIM
              cmd << 'DELIM' ... DELIM
              cmd << "DELIM" ... DELIM
              cmd <<- DELIM ... DELIM   (dash variant)
    """
    # Spans are computed on the original string and spliced out from the
    # end, so no offset goes stale as the text shrinks (multi-heredoc fix).
    result = command
    for body_start, body_end, _body, _quoted in reversed(_heredoc_spans(command)):
        result = result[:body_start] + result[body_end:]
    return result


# Options through which sed/perl/awk accept their program text. When one is
# present, the positional "first non-flag token is the script" rule does not
# apply and every remaining operand is a file being edited.
_INPLACE_SCRIPT_OPTS: Dict[str, Tuple[str, Tuple[str, ...], str]] = {
    # prog: (script letters, long script options, other value-taking letters)
    "sed": ("ef", ("--expression", "--file"), "l"),
    "perl": ("eE", (), ""),
    "awk": ("f", ("--file",), "ivF"),
}


def _inplace_targets(prog: str, tok: List[str]) -> List[str]:
    """Files an in-place ``prog`` invocation edits, given its argv tokens.

    The script may be positional (``sed -i s/a/b/ FILE``) or supplied by an
    option in separate (``-e S``, ``--expression S``), glued (``-eS``) or
    ``--expression=S`` form; a short-option cluster whose last letter is a
    script letter takes the next token (``perl -pe S``); other value-taking
    letters (gawk ``-i inplace``, ``-v x=1``) consume theirs the same way
    without being a script. If any option form
    is seen, every operand is a file. Otherwise the first operand is the
    script and the rest are files. ``--`` ends option parsing.

    Misreading a suffix cluster such as ``-ie`` as "script given" only
    widens the target list, so the outcome errs toward refusing.
    """
    short, longs, valued = _INPLACE_SCRIPT_OPTS.get(prog, ("", (), ""))
    operands: List[str] = []
    script_given = False
    i = 1
    while i < len(tok):
        t = tok[i]
        i += 1
        # BSD/macOS sed: ``-i ''`` gives the (empty) backup suffix as a
        # separate argument.  Read as an operand it shifted the real script
        # into the file list and blocked allowed writes.  GNU sed given an
        # empty script is a no-op, so skipping it cannot hide a write.
        if prog == "sed" and t == "-i" and i < len(tok) and tok[i] == "":
            i += 1
            continue
        if t == "--":
            operands.extend(tok[i:])
            break
        if t.startswith("--"):
            name, eq, _val = t.partition("=")
            if name in longs:
                script_given = True
                if not eq:
                    i += 1  # separate value
            continue
        if t.startswith("-") and len(t) > 1:
            cluster = t[1:]
            for pos, ch in enumerate(cluster):
                if ch in short or ch in valued:
                    if ch in short:
                        script_given = True
                    if pos == len(cluster) - 1:
                        i += 1  # value is the next token
                    break
            continue
        operands.append(t)
    if script_given:
        return operands
    return operands[1:] if len(operands) > 1 else []


# Words that may stand between the start of a segment and the command it
# runs.  Segments are split on ``;``, newlines, ``&&``, ``||`` and ``|``, so
# a loop or branch body arrives as ``do cp a b`` / ``then rm x``.
_SEGMENT_KEYWORDS = frozenset({
    'if', 'then', 'else', 'elif', 'fi', 'do', 'done', 'while', 'until',
    '{', '}', '!', 'esac',
})
_ENV_PREFIX_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*\+?=')


def _first_raw_word(text: str) -> str:
    """The first whitespace-delimited word of *text*, quotes intact.

    Whitespace inside quotes, backticks or ``$(...)`` does not end the word.
    """
    i, n = 0, len(text)
    in_sq = in_dq = in_bt = False
    depth = 0
    while i < n:
        ch = text[i]
        if in_sq:
            in_sq = ch != "'"
        elif ch == '\\' and i + 1 < n:
            i += 1
        elif in_bt:
            in_bt = ch != '`'
        elif ch == '`':
            in_bt = True
        elif ch == '"':
            in_dq = not in_dq
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '(' and (depth or text[i - 1:i] == '$'):
            depth += 1
        elif ch == ')' and depth:
            depth -= 1
        elif ch.isspace() and not in_dq and not depth:
            break
        i += 1
    return text[:i]


def _after_case_pattern(text: str) -> Optional[str]:
    """What follows the first unquoted ``)`` in *text*; None without one."""
    in_sq = in_dq = False
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if in_sq:
            in_sq = ch != "'"
        elif ch == '\\':
            i += 1
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif ch == ')' and not in_dq:
            return text[i + 1:]
        i += 1
    return None


def _command_text(seg: str) -> str:
    """*seg* from the command it runs onward, or ``""`` when it runs none.

    The checks read a segment's first word as the command.  That word is
    not the command in ``do cp a b``, ``if cp a b``, ``FOO=1 cp a b``,
    ``x) cp a b`` (a ``case`` branch) or ``(cp a b``, and ``/bin/cp`` is
    cp.  Shell keywords, ``NAME=value`` prefixes, ``case`` patterns and
    subshell parentheses are dropped, and a command word given as a path
    is reduced to its base name: a file named like a destructive command
    has its targets checked whichever directory it is in.  A ``for`` or
    ``select`` header is data and runs nothing.  Wrappers that run another
    command (``time``, ``timeout``, ``xargs``, ``find -exec``, ``bash -c``)
    are not followed.
    """
    rest = seg.strip()
    raw = after = ""
    while rest:
        opened = rest.lstrip('(').lstrip()
        if opened != rest:
            rest = opened
            continue
        raw = _first_raw_word(rest)
        after = rest[len(raw):].lstrip()
        if raw in ('for', 'select'):
            return ""
        if raw == 'case':
            # case WORD in [PATTERN) command]
            subject = _first_raw_word(after)
            tail = after[len(subject):].lstrip()
            if _first_raw_word(tail) != 'in':
                return ""
            rest = (_after_case_pattern(tail[2:]) or "").strip()
        elif raw == 'function':
            rest = after[len(_first_raw_word(after)):].lstrip()
        elif raw in _SEGMENT_KEYWORDS or _ENV_PREFIX_RE.match(raw):
            rest = after
        elif raw.endswith(')') and '(' not in raw:
            rest = after                    # ``pattern) command``
        elif after.startswith(')'):
            rest = after[1:].lstrip()       # ``pattern ) command``
        else:
            break
    else:
        return ""
    try:
        parts = shlex.split(raw)
    except ValueError:
        parts = []
    word = parts[0] if len(parts) == 1 else raw
    if '/' in word and not any(c in word for c in '$`*?[' + UNRESOLVED_OPEN):
        word = os.path.basename(word.rstrip('/')) or word
    if word != raw and (not word or re.search(r'[\s\'"\\]', word)):
        word = shlex.quote(word)
    return word + (' ' + after if after else '')


def _tokenize(cmd: str) -> List[str]:
    try:
        return shlex.split(cmd)
    except ValueError:
        return cmd.split()


# Matches a shell redirection operator, optionally with an attached target
# (``2>&1``, ``&>``, ``2>/dev/null``, ``>>log`` ...). Optional leading fd digit,
# an optional ``&``, one or two ``>``/``<``, then an optional inline target.
_REDIR_RE = re.compile(r"^(?:\d*&?[<>]{1,2}|&>{1,2})(?:&?\d+|.*)?$")


def _strip_redirections(tokens: List[str]) -> List[str]:
    """Remove shell redirection operators and their targets from a token list.

    ``cp src dst 2>&1`` tokenizes to ``['cp','src','dst','2>&1']``; without this
    the trailing ``2>&1`` is mistaken for the cp destination. Redirections are
    validated separately by ``_redirection``, so they are safe to drop here.
    A bare operator (``>``, ``2>``) also consumes the following token, which is
    its target file (``> out.log`` -> drop both ``>`` and ``out.log``).
    """
    out: List[str] = []
    skip_next = False
    for t in tokens:
        if skip_next:
            skip_next = False
            continue
        # Bare operator whose target is the next token.
        if re.fullmatch(r"\d*&?[<>]{1,2}|&>{1,2}", t):
            skip_next = True
            continue
        # Operator with an attached target (``2>&1``, ``2>/dev/null``, ``>>x``).
        if _REDIR_RE.match(t) and re.match(r"^\d*&?[<>]", t):
            continue
        out.append(t)
    return out


# GNU cp/mv/ln options that take a value.  GNU getopt permutes, so a value
# may sit anywhere on the line and must not be read as an operand: in
# ``cp /tmp/a src/x -S /tmp/z`` the destination is ``src/x``, not the
# backup suffix ``/tmp/z``.
_GNU_SHORT_VALUE_OPTS = "St"
_GNU_LONG_VALUE_OPTS = {
    "cp": ("suffix", "target-directory", "sparse", "no-preserve"),
    "mv": ("suffix", "target-directory"),
    "ln": ("suffix", "target-directory"),
}


def _gnu_operands(prog: str, args: List[str]) -> Tuple[List[str], List[str]]:
    """Operands and ``-t`` directories of *args* as GNU getopt_long reads them.

    Options may appear anywhere until ``--``, and a long option may be
    abbreviated to any unambiguous prefix (``--t`` is ``--target-directory``).
    Commands without value-taking options get the plain reading: every
    non-dash token before ``--``, and every token after it.
    """
    longs = _GNU_LONG_VALUE_OPTS.get(prog, ())
    shorts = _GNU_SHORT_VALUE_OPTS if longs else ""
    operands: List[str] = []
    target_dirs: List[str] = []
    i = 0
    while i < len(args):
        t = args[i]
        i += 1
        if t == "--":
            operands.extend(args[i:])
            break
        if t.startswith("--"):
            name, eq, value = t[2:].partition("=")
            matches = [o for o in longs if o.startswith(name)]
            if not matches:
                continue
            if not eq:
                if i >= len(args):
                    continue  # value missing: GNU refuses to run
                value = args[i]
                i += 1
            if matches == ["target-directory"]:
                target_dirs.append(value)
            continue
        if t.startswith("-") and t != "-":
            # A short cluster (``-rt``); a value option ends it, taking the
            # rest of the cluster (``-tDIR``) or the next token as its value.
            for j in range(1, len(t)):
                if t[j] not in shorts:
                    continue
                if j + 1 < len(t):
                    value = t[j + 1:]
                elif i < len(args):
                    value = args[i]
                    i += 1
                else:
                    value = None
                if t[j] == "t" and value is not None:
                    target_dirs.append(value)
                break
            continue
        operands.append(t)
    return operands, target_dirs


def _bsd_operands(prog: str, args: List[str]) -> Optional[List[str]]:
    """Operands of *args* as a non-permuting (BSD/macOS) getopt reads them.

    Option parsing stops at the first operand or ``--``; everything after
    is an operand, dash-words included, so macOS ``cp /tmp/a -v`` writes
    ``./-v``.  Returns None when the command is refused before it writes:
    BSD cp/mv/ln reject ``-t`` and long options ("illegal option", verified
    on macOS), so a leading one means only the GNU reading can write.
    """
    for i, t in enumerate(args):
        if t == "--":
            return args[i + 1:]
        if not t.startswith("-") or t == "-":
            return args[i:]
        if prog in _GNU_LONG_VALUE_OPTS and (t.startswith("--") or "t" in t[1:]):
            return None
    return []


def _destination(prog: str, operands: List[str]) -> List[str]:
    """The path a cp/mv/ln with these operands creates or overwrites."""
    if len(operands) >= 2:
        return [operands[-1]]
    if len(operands) == 1 and prog == "ln":
        # One-operand ln creates ./basename(TARGET).
        return [os.path.basename(operands[0].rstrip("/")) or operands[0]]
    return []


def _destructive_write_targets(prog: str, args: List[str]) -> List[str]:
    """Every path *prog* may write, under either getopt convention.

    Which implementation is on PATH is not known here (macOS ships BSD,
    Linux and Homebrew coreutils are GNU) and they read the same line
    differently, so the targets of BOTH readings are returned and every one
    must pass the write policy.  cp writes only its destination.  mv also
    REMOVES each source, which is ``rm SOURCE`` in effect, so its sources
    must be writable too; ``mv src/x /tmp/y`` deletes a project file just
    as ``rm src/x`` would.  ln keeps its operands, as before, since a link
    into the project can be written through later.  Other commands write
    every operand.
    """
    gnu_ops, target_dirs = _gnu_operands(prog, args)
    bsd_ops = _bsd_operands(prog, args)
    if prog not in _GNU_LONG_VALUE_OPTS:
        targets = gnu_ops + (bsd_ops or [])
    else:
        targets = list(target_dirs) or _destination(prog, gnu_ops)
        if bsd_ops is not None:
            targets += _destination(prog, bsd_ops)
        if prog in ("mv", "ln"):
            targets += gnu_ops + (bsd_ops or [])
    return list(dict.fromkeys(targets))


def _extract_target(cmd: str, pos: int) -> Tuple[str, int]:
    target = ""
    if pos < len(cmd) and cmd[pos] in "'\"":
        q = cmd[pos]; pos += 1
        while pos < len(cmd) and cmd[pos] != q:
            target += cmd[pos]; pos += 1
        if pos < len(cmd):
            pos += 1  # skip closing quote
    else:
        # Stop at whitespace, pipeline/list operators, and command-
        # substitution / subshell boundaries so a trailing ``)`` or
        # backtick from ``$(... >/dev/null)`` isn't swept into the target.
        while pos < len(cmd) and cmd[pos] not in ' \t\r\n;|&()`':
            target += cmd[pos]; pos += 1
    return target, pos


# Special device files that are never real filesystem writes.  Redirecting
# or writing to any of these (or a /dev/fd/N descriptor) is always allowed.
_SPECIAL_DEVICES = frozenset({
    '/dev/null', '/dev/zero', '/dev/full', '/dev/tty',
    '/dev/stdout', '/dev/stderr', '/dev/stdin',
    '/dev/random', '/dev/urandom',
})


def _is_special_device(path: str) -> bool:
    p = (path or "").strip().strip("'\"")
    return p in _SPECIAL_DEVICES or p.startswith('/dev/fd/')


_DESTRUCTIVE_SCRIPT_RE = re.compile(
    r"shutil\.\s*(?:copy|move|rmtree|copytree)"
    r"|os\.\s*(?:rename|remove|unlink|makedirs|mkdir|rmdir)"
    r"|(?:pathlib\.)?Path\s*\([^)]*\)\s*\.\s*(?:unlink|mkdir|rename|rmdir|replace)"
    r"|subprocess\.\s*(?:run|call|Popen)"
)


def _extract_write_target_paths(command: str) -> Tuple[List[str], bool]:
    """Find filesystem paths a Python one-liner writes to.

    Returns ``(paths, complete)``.  ``complete`` is True only when every
    write maps to a recognized path-bearing form — ``open(P, 'w'|'a'|'x')``
    or ``Path(P).write_text/bytes`` — with a literal path.  Any
    destructive/opaque write (shutil/os/subprocess or a non-literal path)
    sets ``complete`` False so the caller keeps the blanket block.
    """
    paths: List[str] = []
    for m in re.finditer(r"open\s*\(([^)]*)\)", command, re.DOTALL):
        args = m.group(1)
        mode_m = re.search(r"""(?:,\s*|mode\s*=\s*)(['"])([rwaxbt+]*)\1""", args)
        if not mode_m or not any(c in mode_m.group(2) for c in 'wax+'):
            continue
        path_m = re.match(r"""\s*[frbu]*(['"])((?:\\.|(?!\1).)*)\1""", args)
        if not path_m:
            return paths, False
        paths.append(path_m.group(2))
    for m in re.finditer(
        r"""(?:pathlib\.)?Path\s*\(\s*(['"])((?:\\.|(?!\1).)*)\1\s*\)\s*\.\s*write_(?:text|bytes)""",
        command,
    ):
        paths.append(m.group(2))
    complete = _DESTRUCTIVE_SCRIPT_RE.search(command) is None
    return paths, complete


# -- cwd simulation --------------------------------------------------------

# Characters in a ``cd`` argument whose expansion happens at run time
# (variables, command substitution, globs); the resulting directory cannot
# be known statically.
_CD_DYNAMIC_CHARS = frozenset("$`*?[")

_ASSIGN_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')


def _is_plain_assignment(seg: str, tokens: List[str]) -> bool:
    """A bare ``NAME=value`` segment that runs nothing.

    Substitutions are excluded: ``X=$(rmdir D)`` runs a command, and that
    command could remove the directory a later ``cd`` is assumed to reach.
    The executor leaves ``$?`` untouched across a bare assignment, so it
    does not change whether a following ``&&`` segment runs.
    """
    if '$(' in seg or '`' in seg or '<(' in seg or '>(' in seg:
        return False
    return bool(tokens) and all(_ASSIGN_RE.match(t) for t in tokens)


def _apply_cd(cands: Optional[frozenset], args: List[str]) -> Optional[frozenset]:
    """Map candidate cwds through ``cd <args>``; ``None`` when unpredictable."""
    if cands is None:
        return None
    rest = list(args)
    while rest and rest[0].startswith('-') and rest[0] != '-':
        if rest.pop(0) == '--':
            break
    if not rest:
        return frozenset({os.path.expanduser('~')})
    if len(rest) != 1 or rest[0] == '-':
        # ``cd -`` (OLDPWD) or bash's two-argument substitution form.
        return None
    target = rest[0]
    if any(ch in _CD_DYNAMIC_CHARS for ch in target):
        return None
    target = os.path.expanduser(target)
    if target.startswith('~'):
        return None  # ``~nosuchuser`` was left unexpanded
    return frozenset(os.path.normpath(os.path.join(c, target)) for c in cands)


def _simulate_cwds(segments: List[Tuple[str, str]], project_root: str,
                   start: Optional[_CwdState] = None) -> List[_CwdState]:
    """Candidate working directory of each segment of an operator-split command.

    *start* seeds the simulation with an enclosing segment's state (used for
    command-substitution bodies, which run where their segment runs);
    otherwise the first segment runs in *project_root*.

    Mirrors how ``shell_server._execute_pipeline`` applies ``cd`` in-process
    for the segments after it, as a static over-approximation:

    * ``cd`` with a literal target maps every candidate through it.
    * A segment reached from the ``cd`` purely via ``&&`` sees only the new
      directory. Once a ``||`` appears in the chain, or across ``;`` and
      line breaks, later segments may run whether or not the ``cd``
      succeeded, so they see the union of every directory the chain has
      visited.
    * A ``cd`` that is a member of a pipeline has no effect: a shell runs
      each pipeline element in a subshell, and the in-process orchestrator
      mirrors that.
    * ``cd $VAR``, ``cd -``, or a ``cd`` that is not in command position
      (``do cd x``, ``{ cd x``, ``(cd x``) makes the cwd unknown for the
      rest of the command.

    * A ``cd`` whose success is CERTAIN replaces the candidates outright,
      so a later ``;`` segment does not union in the old directory.  The
      executor's ``cd`` succeeds iff ``os.path.isdir(target)``, and
      validation runs immediately before execution, so success is certain
      when the target is literal, already exists, and the ``cd`` is
      reached only through earlier certain ``cd``s and substitution-free
      bare assignments (no ``||``, no pipe).  Anything else earlier could
      remove the directory first (``rm -rf D; cd D; cp a b``), so it
      forfeits the shortcut for the rest of the command.

    A relative write target is then judged under every candidate.
    """
    if start is not None:
        initial: Optional[frozenset] = start.cands
        note = start.note
    else:
        initial = frozenset(
            {os.path.normpath(project_root) if project_root else ""}
        )
        note = ""
    cands = initial
    group_union = initial   # every state visited in the current ``;``-group
    all_and = True          # no ``||`` seen yet in this group
    pipe_base = initial     # cwd at the head of the current pipeline
    # True while every segment so far is a certain cd or a plain
    # assignment: nothing that could have removed a directory has run.
    certain_prefix = True
    out: List[_CwdState] = []
    n = len(segments)
    for i, (op, seg) in enumerate(segments):
        op = op or ""
        if op in ("", ";"):
            if i:
                cands = group_union
            group_union = cands
            all_and = True
        elif op == "&&":
            if not all_and:
                cands = group_union
        elif op == "||":
            all_and = False
            cands = group_union
        elif op == "|":
            cands = pipe_base
        if op != "|":
            pipe_base = cands
        out.append(_CwdState(cands, note))

        reached = certain_prefix and op in ("", ";", "&&")
        tokens = _strip_redirections(_tokenize(seg))
        if not tokens:
            certain_prefix = False
            continue
        if tokens[0] == 'cd':
            in_pipeline = op == "|" or (
                i + 1 < n and (segments[i + 1][0] or "") == "|"
            )
            if in_pipeline:
                certain_prefix = False
                continue
            new = _apply_cd(cands, tokens[1:])
            if reached and new and all(os.path.isdir(c) for c in new):
                # Certain success: the old directory is unreachable from
                # here on, even across ``;``.
                cands = group_union = new
                continue
            certain_prefix = False
            cands = new
        elif any(t.lstrip('({') == 'cd' for t in tokens):
            certain_prefix = False
            cands = None
        else:
            if not (reached and _is_plain_assignment(seg, tokens)):
                certain_prefix = False
            continue
        if cands is None:
            group_union = None
            if not note:
                note = seg
        elif group_union is not None:
            group_union = group_union | cands
    return out