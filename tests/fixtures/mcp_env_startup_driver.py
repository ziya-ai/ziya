"""Driver for tests/test_mcp_startup_env_seam.py, run as its own process.

Starts the REAL MCPManager.initialize() on a config holding one third-party
stdio server (tests/fixtures/mcp_env_report_server.py), then restarts that
server, and prints one JSON line: the tools listed after each start.  The
server itself reports which variables it received.

argv: <repo root> <sandbox dir>.  The caller sets HOME / ZIYA_HOME and the
canary variables in this process's environment.
"""
import asyncio
import json
import os
import sys

ROOT, SB = sys.argv[1], sys.argv[2]
sys.path.insert(0, ROOT)
os.environ["ZIYA_ENABLE_MCP"] = "true"
os.chdir(SB)                       # ./mcp_config.json is the config in effect

import app.plugins as plugins  # noqa: E402

plugins.get_active_config_providers = lambda: []
from app.mcp import manager as M  # noqa: E402

M.MCPManager._get_builtin_server_definitions = lambda self: {}


async def main():
    mgr = M.MCPManager()
    ok = await mgr.initialize()
    first = sorted(t.name for t in mgr.get_all_tools())
    await mgr.restart_server("third")
    second = sorted(t.name for t in mgr.get_all_tools())
    await mgr.shutdown()
    print("DRIVER_RESULT " + json.dumps({"init": bool(ok), "tools_after_init": first,
                                         "tools_after_restart": second}))


asyncio.run(main())
sys.stdout.flush()
os._exit(0)
