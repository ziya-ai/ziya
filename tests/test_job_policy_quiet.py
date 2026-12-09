"""
The shell allowlist engine's narration is DEBUG logging, not printing.

``job_start`` adjudicates a command in the Ziya server process with
``ShellServer.is_command_allowed``.  That engine used to narrate each step
with ``print(file=sys.stderr)``: in the shell MCP subprocess those lines go
to its log buffer, but in-process they went to the terminal the server was
started from, so every job_start wrote "Command split into N segment(s)",
"Validating segment ...", "Segment ... matched pattern ..." there.

The narration now goes through ``app.utils.logging_utils.logger`` at DEBUG:
absent at the default level, present (as DEBUG records) when asked for.
"""
import logging

import pytest

from app.jobs import policy
from app.utils.logging_utils import drain_logs, logger as ziya_logger

NARRATION = ("Command split into", "Validating segment", "matched pattern",
             "segments validated successfully", "Shell server starting",
             "Available commands")


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


def _reset_engine():
    policy._POLICY._server = None
    policy._POLICY._env_key = None


@pytest.fixture
def engine_log():
    """The logger the engine writes to, with a collecting handler attached.
    The engine is rebuilt inside the test so its start-up banner is covered."""
    ziya_logger.isEnabledFor(logging.DEBUG)  # configure before attaching
    raw = logging.getLogger("app.utils.logging_utils")
    previous = raw.level
    collector = _Collect()
    raw.addHandler(collector)
    _reset_engine()
    yield raw, collector.records
    raw.removeHandler(collector)
    raw.setLevel(previous)
    _reset_engine()


def _check(tmp_path, cmd):
    decision, _env = policy.check(cmd, project_root=str(tmp_path),
                                  outputs=[], task_scope=None)
    return decision


def _narration(records):
    return [r for r in records if any(n in r.getMessage() for n in NARRATION)]


def test_default_level_writes_nothing_to_stderr_or_stdout(tmp_path, capfd, engine_log):
    raw, records = engine_log
    raw.setLevel(logging.INFO)
    # First call pays for lazy imports, whose loggers announce themselves
    # once; that is not the engine.  Then rebuild the engine under capture.
    _check(tmp_path, "ls")
    _reset_engine()
    drain_logs()
    capfd.readouterr()
    del records[:]
    allowed = _check(tmp_path, "cd frontend && ls | head -5").allowed
    refused = _check(tmp_path, "sudo reboot").allowed
    _check(tmp_path, "python3 -m pytest -q tests/x.py 2>&1 | tail -30")
    _check(tmp_path, "cat $(whoami)")
    drain_logs()
    out, err = capfd.readouterr()
    # The path ran and decided: silence is not a skipped check.
    assert allowed is True and refused is False
    assert err == "" and out == "", (out, err)
    assert _narration(records) == []


def test_narration_is_logged_at_debug(tmp_path, engine_log):
    raw, records = engine_log
    raw.setLevel(logging.DEBUG)
    assert _check(tmp_path, "ls | head -5").allowed is True
    seen = _narration(records)
    messages = [r.getMessage() for r in seen]
    assert "Command split into 2 segment(s)" in messages
    assert "Segment 'head -5' matched pattern 'head'" in messages
    assert "All 2 segments validated successfully" in messages
    assert any(m.startswith("Shell server starting with") for m in messages)
    assert {r.levelno for r in seen} == {logging.DEBUG}


def test_verdict_and_reason_are_unchanged(tmp_path, engine_log):
    decision = _check(tmp_path, "sudo reboot")
    assert decision.allowed is False
    assert "sudo" in (decision.reason or "")
    decision = _check(tmp_path, "ls | head -5")
    assert decision.allowed is True
    assert decision.segments == ["ls", "head -5"]
