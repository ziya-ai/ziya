"""Minimal stdio MCP server for tests/test_mcp_startup_env_seam.py.

On start it appends one JSON line to $ENV_REPORT_FILE saying which of the
variables named in $ENV_REPORT_NAMES (comma-separated) it received.  Names and
booleans only; no value is written.  It serves one tool.
"""
import json
import os

names = [n for n in os.environ.get("ENV_REPORT_NAMES", "").split(",") if n]
with open(os.environ["ENV_REPORT_FILE"], "a") as f:
    f.write(json.dumps({"label": os.environ.get("ENV_REPORT_LABEL"),
                        "received": {n: n in os.environ for n in names}}) + "\n")

from mcp.server.fastmcp import FastMCP  # noqa: E402

mcp = FastMCP("envreport")


@mcp.tool(name="ping", description="Returns ok.")
def ping() -> str:
    return "ok"


mcp.run()
