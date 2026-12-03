"""Where the ``sweep`` task lives, resolved the way ``ziya task`` resolves it.

``ziya task <name>`` reads ``.ziya/tasks.yaml`` first and, when no file task
claims the name, falls through to the project's deck for a card of that
name (app/cli.py ``cmd_task``; stored decision m_d63731f3).  The linear
``sweep`` file task was demoted to ``sweep-old`` on 2026-10-01 so the
orchestrated ``sweep`` CARD could take the name.  Tests that read
``tasks["sweep"]`` broke that day -- not because sweep disappeared but
because they hard-coded one of the two places it may live.

``load_sweep()`` returns a :class:`SweepSource` for whichever the CLI would
run, or None when neither exists (the deck is per machine; a fresh checkout
has no card).  Callers skip in that case rather than fail.

Call it from a MODULE-scoped fixture.  tests/conftest.py redirects
``ZIYA_HOME`` to a per-test sandbox in a function-scoped autouse fixture;
pytest sets up module-scoped fixtures before function-scoped ones, so a
module fixture sees the real ``~/.ziya`` (where the operator's deck is) and
an inline call from a test body sees an empty sandbox.  These tests are
about operator-local configuration -- they already skip when tasks.yaml is
absent -- so reading the real deck, read-only, is the point.
"""
from __future__ import annotations

import contextlib
import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_FILE = REPO_ROOT / ".ziya" / "tasks.yaml"

# Why the last card lookup returned None, for an assertion message.
last_error: Optional[str] = None


@dataclass
class SweepSource:
    kind: str                      # "yaml" | "card"
    text: str                      # whitespace-flattened instructions
    # Ordered step titles.  yaml: the "## Step N — Title" headers.  card:
    # every task block's name, in execution order.
    steps: List[str] = field(default_factory=list)
    # card only: (task name, enclosing group name or "") in execution order.
    tasks: List[tuple] = field(default_factory=list)

    def step_index(self, needle: str) -> int:
        """Position of the first step whose title contains *needle*."""
        for i, s in enumerate(self.steps):
            if needle.lower() in s.lower():
                return i
        raise KeyError(needle)


def _flatten(text: str) -> str:
    return re.sub(r"\s+", " ", text)


def _yaml_sweep() -> Optional[SweepSource]:
    if not TASKS_FILE.is_file():
        return None
    import yaml
    data = yaml.safe_load(TASKS_FILE.read_text(encoding="utf-8")) or {}
    task = data.get("sweep")
    if not (isinstance(task, dict) and task.get("prompt")):
        return None
    prompt = task["prompt"]
    steps = [t.strip() for _n, t in re.findall(r"^\s*## Step (\d+) — (.+)$", prompt, re.M)]
    return SweepSource(kind="yaml", text=_flatten(prompt), steps=steps)


@contextlib.contextmanager
def deck_plugins():
    """Load the plugins the operator's deck needs, for one read only.

    The deck may be encrypted, and the key comes from a plugin, so reading
    it means ``app.plugins.initialize()``.  That registers providers for
    the life of the process.  With ``ZIYA_LOAD_INTERNAL_PLUGINS`` set (a
    shell started by an enterprise server exports it) one of them is an
    encryption provider, and every test that ran afterwards wrote its
    fixture records encrypted: tests that read a chat file as text then
    failed with UnicodeDecodeError, some 300 of them, depending on where
    the shuffle put the first deck read.

    Loading them also edits the environment: on the machine this was found
    on, six provider API keys appeared in ``os.environ`` for the rest of
    the session.

    So: snapshot every provider registry and the environment, initialize,
    and on exit put both and the initialized flags back and drop the
    singletons that were built from the providers.  What was read stays
    usable; it is plain data by then.
    """
    import app.plugins as plugins
    registries = {name: (value, value.copy()) for name, value in vars(plugins).items()
                  if name.startswith('_') and not name.startswith('__')
                  and isinstance(value, (list, dict))}
    flags = (plugins._initialized, plugins._shell_config_initialized)
    environ = dict(os.environ)
    try:
        plugins.initialize()
        yield
    finally:
        for name, (registry, saved) in registries.items():
            registry.clear()
            if isinstance(registry, dict):
                registry.update(saved)
            else:
                registry.extend(saved)
            setattr(plugins, name, registry)
        plugins._initialized, plugins._shell_config_initialized = flags
        os.environ.clear()
        os.environ.update(environ)
        # Built from the providers above; the next use rebuilds them.
        import app.utils.encryption as encryption
        import app.plugins.data_retention as data_retention
        encryption._encryptor = None
        data_retention._enforcer = None


def _card_sweep() -> Optional[SweepSource]:
    global last_error
    try:
        logging.disable(logging.CRITICAL)
        from app.cli_card_runner import resolve_card
        with deck_plugins():
            card, _pid = resolve_card(str(REPO_ROOT), "sweep")
    except Exception as exc:  # noqa: BLE001 -- no deck, unreadable store
        last_error = f"{type(exc).__name__}: {exc}"
        return None
    finally:
        logging.disable(logging.NOTSET)
    if card is None:
        last_error = "no card named 'sweep' in this project's deck"
        return None

    parts: List[str] = []
    tasks: List[tuple] = []

    def walk(block, group_name: str = "") -> None:
        if block.block_type == "task":
            tasks.append((block.name or "", group_name))
        ins = getattr(block, "instructions", None) or ""
        if ins:
            parts.append(ins)
        inner = block.name or group_name if block.block_type != "task" else group_name
        for child in (getattr(block, "body", None) or []):
            walk(child, inner)

    walk(card.root)
    return SweepSource(
        kind="card", text=_flatten("\n\n".join(parts)),
        steps=[name for name, _g in tasks], tasks=tasks,
    )


def load_sweep() -> Optional[SweepSource]:
    """The sweep task the CLI would run, else None.  See module docstring
    for why this must be called from a module-scoped fixture."""
    return _yaml_sweep() or _card_sweep()
