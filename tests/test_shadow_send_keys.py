"""Control keys under a line-control lease (design doc §6.1a, §10.2 C21-C25).

``send_line`` sends exactly one printable line, so a model that started
``tail -f`` or landed in a pager had no way out.  ``send_keys`` sends named
keys.  The rules under test:

* the caller names keys; the host chooses the bytes, and text is not a key;
* ctrl-c runs under every mode, q only to a program known to be running;
* every other key is "not allowed" and falls to the mode table, because
  Enter and history recall submit text the command policy never saw;
* keys reach a program that is still printing and yield to a human typing.

Three layers, each through the real seam above it: the policy functions,
the socket server's dispatch, and a real PTY child driven by the tools.
"""
import asyncio
import sys
import threading
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX pty only")

CONV = "conv-keys-test"


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def _wait(pred, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.03)
    return False


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PS1", "tst$ ")
    return tmp_path


# ---------------------------------------------------------------------------
# policy: the key table and the verdict
# ---------------------------------------------------------------------------

def test_key_names_are_normalised_and_mapped_to_fixed_bytes():
    from app.shadow.policy import KEY_BYTES, parse_keys
    assert parse_keys(["Ctrl+C", "^d", "C-z", "Return", "ESCAPE", "PageDown"]) == [
        "ctrl-c", "ctrl-d", "ctrl-z", "enter", "esc", "pgdn"]
    assert parse_keys("ctrl-c, q") == ["ctrl-c", "q"]
    assert KEY_BYTES["ctrl-c"] == b"\x03" and KEY_BYTES["ctrl-d"] == b"\x04"
    assert KEY_BYTES["ctrl-z"] == b"\x1a" and KEY_BYTES["ctrl-\\"] == b"\x1c"
    assert KEY_BYTES["enter"] == b"\r" and KEY_BYTES["up"] == b"\x1b[A"


@pytest.mark.parametrize("bad", [
    [], None, 7, [3], ["ls"], ["rm -rf /"], ["\x03"], ["ctrl-c", "x"], ["a"],
    ["ctrl-c"] * 17,
])
def test_only_named_keys_are_accepted(bad):
    """Text is not a key: a letter, a command or a raw control byte is
    refused, so keys cannot spell a line the policy never checked."""
    from app.shadow.policy import parse_keys
    with pytest.raises(ValueError):
        parse_keys(bad)


@pytest.mark.parametrize("keys,mode,foreground,verdict", [
    (["ctrl-c"], "strict", False, "run"),
    (["ctrl-c"], "gated", False, "run"),
    (["ctrl-c"], "unrestricted", False, "run"),
    (["ctrl-c"], "supervised", False, "confirm"),
    (["enter"], "strict", False, "deny"),
    (["enter"], "gated", False, "confirm"),
    (["enter"], "unrestricted", False, "run"),
    (["up", "enter"], "strict", True, "deny"),
    (["ctrl-c", "enter"], "strict", False, "deny"),      # one stop key shelters nothing
    (["ctrl-d"], "strict", True, "deny"),
    (["ctrl-d"], "gated", True, "confirm"),
    (["q"], "strict", True, "run"),
    (["q"], "strict", False, "deny"),
    (["q"], "gated", False, "confirm"),
    (["ctrl-c", "q"], "strict", True, "run"),
])
def test_key_verdicts(keys, mode, foreground, verdict):
    from app.shadow.policy import decide_keys
    got, reason = decide_keys(keys, mode, foreground=foreground)
    assert got == verdict
    assert bool(reason) == (verdict != "run" or mode == "unrestricted" and keys != ["ctrl-c"])


# ---------------------------------------------------------------------------
# socket server: lease, mode table, confirm banner, journal
# ---------------------------------------------------------------------------

class _Host:
    def __init__(self, *, ceiling="unrestricted", headless=True, confirm=True):
        from app.shadow import registry
        from app.shadow.journal import JournalWriter
        from app.shadow.sock_server import ShadowSocketServer
        self.entry = registry.create_session("keys", ["sh"], control_ceiling=ceiling,
                                             headless=headless)
        self.journal = JournalWriter(self.entry.journal)
        self.keys, self.lines, self.confirms = [], [], []
        self.foreground = False

        def on_send_keys(keys, conversation_id):
            self.keys.append((list(keys), conversation_id))
            return {"sent_at_seq": 1, "altscreen": False}

        def on_send_line(text):
            self.lines.append(text)
            return {"cmd_seq": 1, "sent_at_seq": 1}

        self.srv = ShadowSocketServer(
            self.entry, self.journal, on_send_line=on_send_line, on_send_keys=on_send_keys,
            on_foreground=lambda: self.foreground,
            on_confirm=(lambda *a: self.confirms.append(a)) if confirm else None)

    def op(self, op, **kw):
        return self.srv.dispatch({"v": 1, "op": op, **kw})

    def lease(self, restriction="strict", policy="builtin"):
        r = self.op("control_acquire", conversation_id=CONV, mode="line",
                    restriction=restriction, policy=policy)
        assert r.get("lease_id"), r
        return r["lease_id"]

    def metas(self, event):
        from app.shadow.journal import JournalReader
        recs = JournalReader(self.entry.journal).read(1, 1000)["records"]
        return [r for r in recs if r.get("t") == "meta" and r.get("event") == event]


def _code(resp):
    return (resp.get("error") or {}).get("code")


def test_ctrl_c_is_sent_under_a_strict_lease_and_journaled(home):
    h = _Host()
    resp = h.op("send_keys", lease_id=h.lease("strict"), keys=["Ctrl+C"])
    assert resp.get("ok") is True and resp["keys"] == ["ctrl-c"], resp
    assert h.keys == [(["ctrl-c"], CONV)]
    meta = h.metas("control_keys")
    assert len(meta) == 1 and meta[0]["data"]["keys"] == ["ctrl-c"]
    assert meta[0]["data"]["conversation_id"] == CONV


def test_other_keys_are_denied_under_strict_and_nothing_is_written(home):
    h = _Host()
    lease = h.lease("strict")
    for keys in (["enter"], ["up", "enter"], ["ctrl-d"], ["ctrl-c", "enter"], ["q"]):
        resp = h.op("send_keys", lease_id=lease, keys=keys)
        assert _code(resp) == "command_denied", (keys, resp)
    assert h.keys == []
    assert len(h.metas("control_denied")) == 5 and not h.metas("control_keys")
    # The path is live: the same lease sends ctrl-c.
    assert h.op("send_keys", lease_id=lease, keys=["ctrl-c"]).get("ok") is True


def test_q_is_sent_unasked_only_to_a_foreground_program(home):
    h = _Host()
    lease = h.lease("strict")
    assert _code(h.op("send_keys", lease_id=lease, keys=["q"])) == "command_denied"
    h.foreground = True
    assert h.op("send_keys", lease_id=lease, keys=["q"]).get("ok") is True
    assert h.keys == [(["q"], CONV)]


def test_unrestricted_lease_sends_any_named_key(home):
    h = _Host()
    lease = h.lease("unrestricted", "none")
    assert h.op("send_keys", lease_id=lease, keys=["up", "enter"]).get("ok") is True
    assert h.keys == [(["up", "enter"], CONV)]


@pytest.mark.parametrize("keys", [["ls"], ["\x03"], "rm -rf /", [], None, ["ctrl-c"] * 17])
def test_bad_keys_are_refused_before_the_lease_is_consulted(home, keys):
    h = _Host()
    resp = h.op("send_keys", lease_id=h.lease("unrestricted", "none"), keys=keys)
    assert _code(resp) == "bad_request", resp
    assert h.keys == []


def test_keys_need_the_ceiling_and_a_live_lease(home):
    h = _Host()
    assert _code(h.op("send_keys", lease_id="nope", keys=["ctrl-c"])) == "no_lease"
    lease = h.lease("strict")
    assert h.op("send_keys", lease_id=lease, keys=["ctrl-c"]).get("ok") is True
    h.op("control_release", lease_id=lease, conversation_id=CONV)
    assert _code(h.op("send_keys", lease_id=lease, keys=["ctrl-c"])) == "no_lease"
    assert len(h.keys) == 1
    closed = _Host(ceiling="none")
    assert _code(closed.op("send_keys", lease_id="x", keys=["ctrl-c"])) == "control_disabled"


def test_gated_key_waits_for_the_humans_keystroke(home):
    h = _Host(ceiling="gated", headless=False)
    lease = h.lease("gated")
    out = {}
    t = threading.Thread(target=lambda: out.update(
        r=h.op("send_keys", lease_id=lease, keys=["up", "enter"])), daemon=True)
    t.start()
    assert _wait(lambda: h.confirms)
    text, reason, conv, confirm_id = h.confirms[0]
    assert text == "send keys: up enter" and conv == CONV and "policy" in reason
    assert h.keys == []                                   # nothing typed while it waits
    assert h.srv.resolve_confirm(True, confirm_id)
    t.join(timeout=5)
    assert out["r"].get("ok") is True and h.keys == [(["up", "enter"], CONV)]

    # Refused at the banner: not written.
    t = threading.Thread(target=lambda: out.update(
        r=h.op("send_keys", lease_id=lease, keys=["ctrl-d"])), daemon=True)
    t.start()
    assert _wait(lambda: len(h.confirms) == 2)
    assert h.srv.resolve_confirm(False, h.confirms[1][3])
    t.join(timeout=5)
    assert _code(out["r"]) == "command_denied" and len(h.keys) == 1
    # ctrl-c needs no keystroke under the same lease.
    assert h.op("send_keys", lease_id=lease, keys=["ctrl-c"]).get("ok") is True
    assert len(h.confirms) == 2


def test_headless_gated_key_is_refused_not_typed(home):
    h = _Host(ceiling="gated", headless=True)
    resp = h.op("send_keys", lease_id=h.lease("gated"), keys=["enter"])
    assert _code(resp) == "confirm_required" and h.keys == []


def test_send_line_still_takes_no_control_characters(home):
    """Keys did not open a second path for bytes: text with a control code
    is still refused, and a plain line still goes."""
    h = _Host()
    lease = h.lease("unrestricted", "none")
    for text in ("ls\x03", "ls\rrm -rf /", "ls\x1b[A"):
        assert _code(h.op("send_line", lease_id=lease, text=text)) == "bad_request"
    assert h.lines == []
    assert h.op("send_line", lease_id=lease, text="ls -la").get("ok") is True
    assert h.lines == ["ls -la"]


# ---------------------------------------------------------------------------
# real PTY child
# ---------------------------------------------------------------------------

def _core(argv, **kw):
    from app.shadow.pty_host import ShadowCore
    c = ShadowCore(argv, label="k", headless=True, control_ceiling="unrestricted", **kw)
    c.spawn()
    c.seen = []
    c.journal.add_listener(c.seen.append)
    t = threading.Thread(target=c.run, kwargs={"stdin_fd": None}, daemon=True)
    t.start()
    time.sleep(0.6)
    return c, t


@pytest.fixture
def core(home):
    c, t = _core(["sh", "-i"])
    yield c
    c.terminate_child()
    t.join(timeout=5)


def _learn_prompt(c):
    """Type a command keystroke by keystroke so the segmenter learns the
    prompt (whole-line input never teaches it) and records command ends."""
    from app.shadow import pty_host
    for ch in b"true":
        c.handle_input(bytes([ch]))
        time.sleep(0.05)
    time.sleep(0.2)
    c.handle_input(b"\r")
    assert _wait(lambda: c.segmenter.mode == "prompt-heuristic"), "prompt was not learned"
    time.sleep(pty_host.HUMAN_QUIET_S + 0.2)


def _out(c, needle):
    return any(x["t"] == "output" and needle in x["text"] for x in c.seen)


def test_ctrl_c_stops_a_command_that_never_stops_printing(core):
    """The case send_line cannot handle: output never settles, so a line
    waits its whole budget.  Keys do not wait for quiet.

    One process, not a shell loop: ``while :; do echo tick; sleep 0.05;
    done`` in /bin/sh kept running after a single ctrl-c in 2 of 24 tries
    here, which is the shell's behaviour, not the key's.
    """
    ticker = "import time, itertools; [print('tick') or time.sleep(0.05) for _ in itertools.count()]"
    assert "error" not in core.send_line_to_child(
        f'{sys.executable} -u -c "{ticker}"', wait_s=2.0)
    time.sleep(0.5)
    # The condition holds: a line is held off for as long as output arrives.
    blocked = core.send_line_to_child("echo too-early", wait_s=0.4)
    assert blocked == {"error": "terminal_busy", "detail": "output still arriving"}, blocked
    r = core.send_keys_to_child(["ctrl-c"], CONV, wait_s=1.0)
    assert "error" not in r and r["altscreen"] is False, r
    # The loop is dead: output settles and the shell takes the next line.
    assert "error" not in core.send_line_to_child("echo after-interrupt", wait_s=5.0)
    assert _wait(lambda: _out(core, "after-interrupt"))
    assert not _out(core, "too-early")


def test_keys_yield_to_a_human_with_a_partial_line(core):
    from app.shadow import pty_host
    core.handle_input(b"echo hum")
    time.sleep(pty_host.HUMAN_QUIET_S + 0.2)
    r = core.send_keys_to_child(["ctrl-c"], CONV, wait_s=0.3)
    assert r.get("error") == "terminal_busy" and "partial line" in r["detail"]
    core.handle_input(b"an-line\r")
    assert _wait(lambda: _out(core, "human-line"))        # their line was not wiped
    time.sleep(pty_host.HUMAN_QUIET_S + 0.2)
    assert "error" not in core.send_keys_to_child(["ctrl-c"], CONV, wait_s=1.0)


def test_a_key_without_enter_does_not_read_as_a_partial_line(core):
    """A space or q read by a pager is not line editing.  Left in the
    segmenter's typed buffer it would hold every later send off as
    terminal_busy until someone pressed Enter."""
    assert "error" not in core.send_keys_to_child(["space"], CONV, wait_s=1.0)
    assert core.terminal_busy(ignore_output=True) is None
    assert "error" not in core.send_keys_to_child(["ctrl-u"], CONV, wait_s=1.0)   # tidy the line
    assert "error" not in core.send_line_to_child("echo line-still-goes", wait_s=3.0)
    assert _wait(lambda: _out(core, "line-still-goes"))


def test_foreground_running_follows_the_command(core):
    assert not core.foreground_running()        # raw: no command ends, so never "running"
    _learn_prompt(core)
    assert not core.foreground_running()
    assert "error" not in core.send_line_to_child("sleep 30", wait_s=3.0)
    assert _wait(lambda: core.foreground_running())
    # "Running" is set when the line is written.  A ctrl-c within
    # milliseconds of it can reach the shell before sleep has started and
    # is then lost (1 of 14 tries; 0 of 45 with this gap).
    time.sleep(0.5)
    assert "error" not in core.send_keys_to_child(["ctrl-c"], CONV, wait_s=1.0)
    assert _wait(lambda: not core.foreground_running())


def test_only_ctrl_c_is_sent_at_a_password_prompt(home):
    """ECHO off with ICANON on is a secret being read (masking.echo_off)."""
    c, t = _core(["sh", "-c", "stty -echo; while read l; do eval \"$l\"; done"])
    try:
        from app.shadow.masking import echo_off
        assert _wait(lambda: echo_off(c.master_fd))
        assert c.send_keys_to_child(["enter"], CONV, wait_s=0.3) == {"error": "echo_off"}
        assert c.send_keys_to_child(["ctrl-c", "enter"], CONV, wait_s=0.3) == {"error": "echo_off"}
        assert "error" not in c.send_keys_to_child(["ctrl-c"], CONV, wait_s=1.0)
    finally:
        c.terminate_child()
        t.join(timeout=5)


# ---------------------------------------------------------------------------
# chat-side tool, end to end
# ---------------------------------------------------------------------------

@pytest.fixture
def spawned(home):
    c, t = _core(["sh", "-i"])
    yield c
    c.terminate_child()
    t.join(timeout=5)
    from app.mcp.tools import shadow_tools
    for k in list(shadow_tools._LEASES):
        shadow_tools._forget_lease(k)


def _tools():
    from app.mcp.tools.shadow_tools import (
        ShadowControlTool, ShadowSendTool, ShadowSendKeysTool)
    return ShadowControlTool(), ShadowSendTool(), ShadowSendKeysTool()


def test_the_tool_is_registered():
    from app.mcp.builtin_tools import get_shadow_tools
    assert "shadow_send_keys" in [t().name for t in get_shadow_tools()]


def test_tool_interrupts_a_command_shadow_send_left_running(spawned):
    ctl, send, keys = _tools()
    sid = spawned.entry.session_id
    assert _run(keys.execute(session=sid, keys=["ctrl-c"], conversation_id=CONV))["error"] == "no_lease"
    assert _run(ctl.execute(session=sid, restriction="unrestricted", conversation_id=CONV))["ok"]
    _learn_prompt(spawned)

    out = _run(send.execute(session=sid, line="sleep 30", timeout_ms=1500,
                            conversation_id=CONV))
    assert out["ok"] and out.get("still_running") is True, out
    assert "shadow_send_keys" in out["interrupt"] and "ctrl-c" in out["interrupt"]
    cmd_seq = out["cmd_seq"]
    assert cmd_seq is not None                              # the heuristic path ran

    started = time.monotonic()
    k = _run(keys.execute(session=sid, keys=["Ctrl+C"], conversation_id=CONV))
    assert k["ok"] and k["sent"] == ["ctrl-c"], k
    # The interrupted command is closed in the journal, so a wait on it wakes.
    assert _wait(lambda: any(x["t"] == "exit" and x.get("cmd_seq") == cmd_seq
                             for x in spawned.seen))
    after = _run(send.execute(session=sid, line="echo back-at-prompt", conversation_id=CONV))
    assert after["ok"] and "back-at-prompt" in after["transcript"], after
    assert time.monotonic() - started < 20                  # not the sleep's 30 s


def test_tool_reports_a_denied_key_and_a_bad_name(spawned):
    ctl, _, keys = _tools()
    sid = spawned.entry.session_id
    assert _run(ctl.execute(session=sid, restriction="strict", conversation_id=CONV))["ok"]
    denied = _run(keys.execute(session=sid, keys=["up", "enter"], conversation_id=CONV))
    assert denied["ok"] is False and denied["error"] == "command_denied", denied
    bad = _run(keys.execute(session=sid, keys=["ls -la"], conversation_id=CONV))
    assert bad["ok"] is False and bad["error"] == "bad_request" and "unknown key" in bad["message"]
    ok = _run(keys.execute(session=sid, keys=["ctrl-c"], conversation_id=CONV))
    assert ok["ok"] is True, ok
