"""
Static checks on a server launch stanza (``command`` / ``args`` / ``env``)
that has not been started: is the command there, and do the paths it names
exist.  Used for servers a package describes but Ziya does not run
(app/services/bench.missing_capabilities), so the Bench can say what a
server is waiting on before anyone adds it to mcp_config.json.

Nothing is executed.  What a launcher needs at run time (a module its
interpreter lacks, credentials) cannot be seen from here; an empty result
means "nothing found wrong", not "will start".
"""
from __future__ import annotations

import os
import shutil
from typing import Any, Dict, List, Optional

# A long list helps nobody; the first few name the thing to fix.
MAX_BLOCKERS = 5


def launch_config(raw: Any) -> Optional[Dict[str, Any]]:
    """``raw`` as ``{"command": str, "args": [str], "env": {str: str}}``,
    or None when it names no command.  Other keys are dropped."""
    if not isinstance(raw, dict):
        return None
    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    args = raw.get("args")
    env = raw.get("env")
    return {
        "command": command.strip(),
        "args": [str(a) for a in args if isinstance(a, (str, int, float))] if isinstance(args, list) else [],
        "env": ({str(k): str(v) for k, v in env.items() if v is not None}
                if isinstance(env, dict) else {}),
    }


def _abs_path(value: str) -> Optional[str]:
    """``value`` with ``~`` and variables expanded when it is an absolute
    path, else None (a flag, a URL, a name)."""
    expanded = os.path.expanduser(os.path.expandvars(value))
    return expanded if os.path.isabs(expanded) else None


def launch_blockers(config: Any) -> List[str]:
    """What the stanza cannot find on this machine, one sentence each:
    a command that is not on PATH or not at its path, and absolute paths
    among the arguments and environment values that do not exist."""
    cfg = launch_config(config)
    if cfg is None:
        return []
    out: List[str] = []

    def add(text: str) -> None:
        if text not in out:
            out.append(text)

    command = os.path.expanduser(os.path.expandvars(cfg["command"]))
    if os.path.isabs(command):
        if not os.path.isfile(command):
            add(f"{command} does not exist")
    elif shutil.which(command) is None:
        add(f"'{command}' is not on PATH")
    for value in list(cfg["args"]) + list(cfg["env"].values()):
        path = _abs_path(value)
        if path is not None and not os.path.exists(path):
            add(f"{path} does not exist")
    return out[:MAX_BLOCKERS]
