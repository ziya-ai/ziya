"""
The seam between MCPManager.initialize() and MCPClient's credential filter.

build_mcp_subprocess_env strips credential variables from the environment an
MCP server inherits and then applies the server's configured ``env`` on top
(tests/test_mcp_env_filtering.py covers that helper).  initialize() used to
pass a copy of the WHOLE environment as that configured env, so every stripped
variable came back: servers started at startup received the parent's API keys,
while the same server started by restart_server() did not.

This drives the real manager end to end in its own process (it changes cwd and
plugin hooks) and reads what a real stdio server says it received.  The canary
values are fake.  Paired controls: a non-credential variable and the server's
own configured variable must arrive, and the server must have started and
listed its tool, so "received nothing because nothing ran" cannot pass.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp.server.fastmcp")

ROOT = Path(__file__).resolve().parents[1]
FIX = Path(__file__).resolve().parent / "fixtures"

CANARIES = {
    "AWS_SECRET_ACCESS_KEY": "canary-aws-secret",
    "AWS_SESSION_TOKEN": "canary-aws-session",
    "ANTHROPIC_API_KEY": "canary-anthropic",
    "OPENAI_API_KEY": "canary-openai",
    "GITHUB_TOKEN": "canary-gh",
    "MIDWAY_COOKIE_TOKEN": "canary-midway",
}
PLAIN = "SEAM_PLAIN_VAR"            # not a credential: must be inherited
CONFIGURED = "SEAM_CONFIGURED_TOKEN"  # credential-shaped, but set in the server's env


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    sb = tmp_path_factory.mktemp("mcp_env_seam")
    home = sb / "home"
    (home / ".ziya").mkdir(parents=True)
    report = sb / "report.jsonl"
    names = list(CANARIES) + [PLAIN, CONFIGURED]
    (sb / "mcp_config.json").write_text(json.dumps({"mcpServers": {"third": {
        "command": sys.executable,
        "args": [str(FIX / "mcp_env_report_server.py")],
        "env": {"ENV_REPORT_FILE": str(report), "ENV_REPORT_NAMES": ",".join(names),
                CONFIGURED: "set-by-config"},
    }}}))
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("ZIYA_") and k not in CANARIES}
    env.update(CANARIES, HOME=str(home), ZIYA_HOME=str(home / ".ziya"), **{PLAIN: "plain"})
    env.pop("AWS_PROFILE", None)
    p = subprocess.run([sys.executable, str(FIX / "mcp_env_startup_driver.py"), str(ROOT), str(sb)],
                       env=env, capture_output=True, text=True, timeout=110)
    line = next((l for l in p.stdout.splitlines() if l.startswith("DRIVER_RESULT ")), None)
    assert line, f"driver produced no result (rc={p.returncode}):\n{p.stderr[-3000:]}"
    reports = [json.loads(l) for l in report.read_text().splitlines()] if report.exists() else []
    return json.loads(line[len("DRIVER_RESULT "):]), reports


def test_the_server_started_both_ways(run):
    result, reports = run
    assert result["tools_after_init"] == ["ping"] or any("ping" in t for t in result["tools_after_init"])
    assert any("ping" in t for t in result["tools_after_restart"])
    assert len(reports) >= 2, "expected one report from initialize() and one from restart_server()"


@pytest.mark.timeout(120)
def test_a_server_started_by_initialize_gets_no_parent_credentials(run):
    _result, reports = run
    at_startup = reports[0]["received"]
    leaked = sorted(k for k in CANARIES if at_startup[k])
    assert leaked == [], f"credential variables reached a third-party MCP server at startup: {leaked}"


def test_it_still_gets_ordinary_and_configured_variables(run):
    _result, reports = run
    at_startup = reports[0]["received"]
    assert at_startup[PLAIN] is True
    assert at_startup[CONFIGURED] is True


def test_startup_and_restart_give_the_same_variables(run):
    _result, reports = run
    assert reports[0]["received"] == reports[1]["received"]
