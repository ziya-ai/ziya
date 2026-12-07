"""Cross-platform helpers for launching external commands and process I/O."""

import os
import re
import sys
from typing import Optional, Sequence


def configure_stdio() -> None:
    """Keep emoji status output from crashing on non-UTF-8 streams.

    When stdout is redirected on Windows (log files, IDE runners, services) it
    uses the ANSI code page, e.g. cp1252, with ``strict`` errors, so a bare
    ``print("✅ ...")`` raises ``UnicodeEncodeError``.  stderr already defaults
    to ``backslashreplace``; apply the same policy to stdout.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        encoding = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if reconfigure is None or encoding == "utf8":
            continue
        try:
            reconfigure(errors="backslashreplace")
        except (ValueError, OSError):
            pass
    if sys.platform == "win32":
        enable_virtual_terminal()


def enable_virtual_terminal(kernel32=None) -> None:
    """Have Windows consoles interpret ANSI colour and title sequences.

    Windows Terminal does by default; a conhost window (cmd.exe or
    PowerShell 5 on Windows 10, or any console when Windows Terminal is not
    the default) shows them as text, e.g. ``←[33m``.  Redirected streams
    are left alone.
    """
    import ctypes
    if kernel32 is None:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetStdHandle.restype = ctypes.c_void_p
    for std_handle in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
        handle = kernel32.GetStdHandle(std_handle)
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            kernel32.SetConsoleMode(ctypes.c_void_p(handle), mode.value | 0x0004)  # ENABLE_VIRTUAL_TERMINAL_PROCESSING


_EXPORT = re.compile(r"export ([A-Z_][A-Z0-9_]*=\S+(?:[ \t]+[A-Z_][A-Z0-9_]*=\S+)*)")


def env_hint(text: str) -> str:
    """Rewrite ``export NAME=value`` advice for the user's shell.

    ``export`` exists in neither PowerShell nor cmd.exe, so on Windows each
    assignment becomes PowerShell's ``$env:NAME = "value"``.
    """
    if sys.platform != "win32":
        return text

    def powershell(match):
        return "; ".join('$env:{} = "{}"'.format(*pair.split("=", 1)) for pair in match.group(1).split())

    return _EXPORT.sub(powershell, text)


def resolve_executable(command: str, path: Optional[str] = None) -> str:
    """On Windows, resolve a bare command name through PATH and PATHEXT.

    CreateProcess finds only ``.exe`` files, so ``npm`` and ``npx`` (which
    are ``npm.cmd`` and ``npx.cmd``) fail with FileNotFoundError.  *path*
    is the PATH the child will get, if not this process's.  Off Windows,
    or when nothing is found, the command is returned unchanged, keeping
    exec's own PATH search and the caller's usual error.

    Only absolute PATH entries are searched.  ``shutil.which`` also looks in
    the current directory first, which is usually the user's project, so a
    repository could otherwise supply its own ``npx.cmd``.
    """
    if sys.platform != "win32" or os.path.dirname(command):
        return command
    pathext = [e for e in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";") if e]
    if any(command.lower().endswith(ext.lower()) for ext in pathext):
        names = [command]
    else:
        names = [command + ext for ext in pathext]
    search = os.environ.get("PATH", "") if path is None else path
    for directory in search.split(os.pathsep):
        if not os.path.isabs(directory):
            continue
        for name in names:
            candidate = os.path.join(directory, name)
            if os.path.isfile(candidate):
                return candidate
    return command


def resolve_command(command: Sequence[str], path: Optional[str] = None) -> list:
    """Return *command* with its executable resolved (see resolve_executable)."""
    if not command:
        return []
    return [resolve_executable(command[0], path), *command[1:]]


# Windows runs a .bat/.cmd file through cmd.exe, which parses the command
# line a second time, and subprocess does not quote for it.
_BATCH_SUFFIXES = (".bat", ".cmd")
_BATCH_UNSAFE_CHARS = re.compile(r'["%&<>^|\r\n]')


class BatchArgumentError(ValueError):
    """An argument cmd.exe would reinterpret was bound for a batch file."""


def spawn_command(command: Sequence[str], path: Optional[str] = None) -> list:
    """resolve_command, refusing arguments a batch file cannot take safely.

    On Windows ``npx`` resolves to ``npx.cmd``.  cmd.exe reads that file's
    arguments as part of a command line, so ``&``, ``|``, ``<``, ``>``,
    ``^``, ``"``, ``%`` or a newline in one can run a command the caller
    never named.  Use this wherever the arguments are not constants.  The
    error names the argument by position, never by value: it may be a
    secret.  Off Windows this is resolve_command.
    """
    resolved = resolve_command(command, path)
    if (sys.platform == "win32" and resolved
            and str(resolved[0]).lower().endswith(_BATCH_SUFFIXES)):
        for index, arg in enumerate(resolved[1:], start=1):
            if isinstance(arg, str) and _BATCH_UNSAFE_CHARS.search(arg):
                raise BatchArgumentError(
                    f"{command[0]} is a batch file on Windows; argument "
                    f"{index} contains one of \" % & < > ^ | or a newline, "
                    f"which a batch file cannot take safely"
                )
    return resolved
