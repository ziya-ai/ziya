"""A server whose port is taken must refuse before lifespan startup runs.

2026-12-19: a second Ziya on 9112 ran the whole lifespan (MCP servers,
Midway sign-in, drag helper, a 3 s event-loop stall importing AppKit), then
uvicorn's bind failed with EADDRINUSE and everything was torn down again --
the chorus_mcp Midway line printed after "Shutting down gracefully".
"""
import socket
from pathlib import Path

from app.utils.bind_check import port_taken_message

MAIN = Path(__file__).parent.parent / "app" / "main.py"


def _listener():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    return s


def test_a_listening_port_is_reported():
    s = _listener()
    try:
        port = s.getsockname()[1]
        msg = port_taken_message("127.0.0.1", port)
        assert msg and str(port) in msg and "lsof" in msg
    finally:
        s.close()


def test_a_free_port_is_not():
    s = _listener()
    port = s.getsockname()[1]
    s.close()
    assert port_taken_message("127.0.0.1", port) is None


def test_main_checks_the_port_before_building_the_server():
    src = MAIN.read_text()
    start = src.index("def start_server(")
    body = src[start:]
    check = body.find("port_taken_message(bind_host, args.port)")
    server = body.find("uvicorn.Server(")
    assert server > 0, "start_server no longer builds a uvicorn.Server -- update this test"
    assert 0 < check < server, (
        "start_server does not refuse a taken port before uvicorn runs the "
        "lifespan; the bind then fails only after every startup side effect")
