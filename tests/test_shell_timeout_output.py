"""Shell timeouts retain captured output without continuing execution."""
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.mcp_servers import shell_server as ss
from app.tool_execution import _process_result


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    return ss.ShellServer()


async def request(server, root, command):
    return await server.handle_request({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": "run_shell_command", "arguments": {
            "command": command, "timeout": 1, "_project_root": str(root),
        }},
    })


@pytest.mark.asyncio
@pytest.mark.parametrize("compound", [False, True])
async def test_timeout_returns_completed_and_partial_output(server, tmp_path, compound):
    quick = await request(server, tmp_path, "echo READY")
    assert "READY" in quick["result"]["content"][0]["text"]
    if compound:
        command = "while true; do echo PARTIAL_STDOUT; sleep 3; done"
        expected = ["PARTIAL_STDOUT"]
    else:
        command = (
            "echo FIRST_COMPLETED; python3 -c 'import sys,time; "
            'print("PARTIAL_STDOUT", flush=True); '
            'print("PARTIAL_STDERR", file=sys.stderr, flush=True); '
            "time.sleep(3)'; echo NEVER_RUN"
        )
        expected = ["FIRST_COMPLETED", "PARTIAL_STDOUT", "PARTIAL_STDERR"]
    response = await request(server, tmp_path, command)
    assert "result" not in response
    error = response["error"]
    assert error["code"] == -32603 and "job_start" in error["message"]
    text = _process_result(
        {"error": True, **error}, "run_shell_command", "run_shell_command",
    )
    assert text.startswith("ERROR:")
    assert "command incomplete" in text
    for marker in expected:
        assert text.count(marker) == 1
    assert "NEVER_RUN" not in text


@pytest.mark.asyncio
async def test_timeout_capture_is_bounded(server, tmp_path, monkeypatch):
    server.max_output_bytes = 80

    def timeout(*args):
        raise subprocess.TimeoutExpired(
            "echo", 1, output=b"HEAD" + b"x" * 2000 + b"TAIL",
        )

    monkeypatch.setattr(server, "_execute_pipeline", timeout)
    response = await request(server, tmp_path, "echo probe")
    message = response["error"]["message"]
    assert "HEAD" in message and "TAIL" in message
    assert "bytes of output truncated" in message
    assert "x" * 100 not in message


def test_drain_replaces_partial_capture_without_duplicates(monkeypatch):
    first = subprocess.TimeoutExpired("probe", 1, output=b"FIRST", stderr=b"ERR")
    proc = SimpleNamespace(
        communicate=Mock(side_effect=[first, (b"FIRST_MORE", b"ERR_MORE")]),
        kill=Mock(),
    )
    monkeypatch.setattr(ss, "_IS_WINDOWS", False)
    monkeypatch.setattr(ss.subprocess, "Popen", lambda *a, **kw: proc)
    kill_group = Mock()
    monkeypatch.setattr(ss, "_kill_process_group", kill_group)
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        ss._popen_group(["probe"], 1, None, env={})
    assert caught.value is first
    assert first.output == b"FIRST_MORE" and first.stderr == b"ERR_MORE"
    kill_group.assert_called_once_with(proc, None)
    assert proc.communicate.call_count == 2


def test_pipeline_timeout_does_not_expose_completed_pipe_input(server, tmp_path):
    # The completed echo feeds the sleeping consumer; it is not final output.
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        server._execute_pipeline("echo PIPE_INPUT | sleep 3", 0.2, str(tmp_path))
    assert b"PIPE_INPUT" not in (caught.value.output or b"")


@pytest.mark.asyncio
@pytest.mark.parametrize("substitution", [
    "$(echo INNER_CAPTURE; sleep 3)",
    "`echo INNER_CAPTURE; sleep 3`",
    "$(echo NESTED_OUTER $(echo INNER_CAPTURE; sleep 3))",
])
async def test_substitution_timeout_aborts_enclosing_command(
    server, tmp_path, monkeypatch, substitution,
):
    original = ss._popen_group
    executed = []

    def run(args, *a, **kw):
        executed.append(list(args))
        return original(args, *a, **kw)

    monkeypatch.setattr(ss, "_popen_group", run)
    response = await request(
        server, tmp_path,
        f'echo BEFORE_CAPTURE; echo OUTER_MUST_NOT_RUN "{substitution}"; echo AFTER_MUST_NOT_RUN',
    )
    assert ["echo", "BEFORE_CAPTURE"] in executed
    assert ["echo", "INNER_CAPTURE"] in executed
    assert ["sleep", "3"] in executed
    assert not any(
        marker in args
        for args in executed
        for marker in ("OUTER_MUST_NOT_RUN", "AFTER_MUST_NOT_RUN", "NESTED_OUTER")
    )
    assert "result" not in response
    error = response["error"]
    assert error["code"] == -32603
    assert "Command timed out" in error["message"] and "job_start" in error["message"]
    text = _process_result(
        {"error": True, **error}, "run_shell_command", "run_shell_command",
    )
    assert "command incomplete" in text
    assert text.count("BEFORE_CAPTURE") == 1
    assert text.count("INNER_CAPTURE") == 1


@pytest.mark.asyncio
async def test_substitution_execution_exception_is_not_success(server, tmp_path, monkeypatch):
    original = ss._popen_group
    executed = []

    def run(args, *a, **kw):
        executed.append(list(args))
        if args == ["sleep", "3"]:
            raise RuntimeError("substitution execution failed")
        return original(args, *a, **kw)

    monkeypatch.setattr(ss, "_popen_group", run)
    response = await request(server, tmp_path, 'echo OUTER "$(sleep 3)"; echo AFTER')
    assert executed == [["sleep", "3"]]
    assert "result" not in response
    assert response["error"]["message"] == "Error executing command: substitution execution failed"


@pytest.mark.asyncio
async def test_nonzero_substitution_exit_is_still_an_ordinary_result(server, tmp_path):
    response = await request(server, tmp_path, "echo [$(false)]; echo $(false || echo FALLBACK)")
    assert "error" not in response
    output = response["result"]["content"][0]["text"].split("\n", 1)[1]
    assert output == "[]\nFALLBACK\n"
