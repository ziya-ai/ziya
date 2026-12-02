"""Shadow PTY host (design doc §2, §6.2, §8).

Wraps a command (default ``$SHELL``) in a pseudo-terminal, passes bytes
through to the human's terminal untouched, and — on the local side of
the file descriptor — journals a segmented, secret-masked record of the
session and serves it over a Unix socket to other ziya processes.

Split per §6.2 from the start:

* ``ShadowCore`` — PTY management, segmenter, masking gate, journal,
  registry entry, socket server.  Has no dependency on a terminal, so
  it can run headless (agent-spawned sessions, tests).
* ``InteractiveFrontend`` — raw-mode passthrough to the human's
  terminal, SIGWINCH propagation, the overlay renderer, the ``C-x C-z``
  menu and the ask composer.  Present only in interactive mode.

Nothing is ever typed into the child invisibly: the only bytes the host
writes to the PTY master are the human's own keystrokes and, at the
human's explicit menu request, the shell-instrumentation snippet (§4.1),
which appears on screen exactly as if typed.
"""
import atexit
import errno
import fcntl
import os
import pty
import re
import select
import signal
import struct
import sys
import termios
import threading
import time
import tty
from typing import Dict, List, Optional

from app.shadow import registry
from app.shadow.journal import JournalWriter
from app.shadow.masking import MaskGate
from app.shadow.redaction import redact_argv, safe_terminal_text
from app.shadow.segmenter import Segmenter
from app.shadow.sock_server import ShadowSocketServer
from app.shadow.title import TitleRewriter
from app.shadow import prompt_marker


def child_env(session_id: str) -> Dict[str, str]:
    """Environment for the wrapped command.

    The host is a CLI process, so app.main set ZIYA_MODE=chat and defaulted
    ZIYA_LOG_LEVEL=WARNING for it.  Those describe this process, not what
    runs in the terminal: a `ziya` server started there would otherwise run
    in chat mode.  A log level the user chose (anything but the default) is
    kept.
    """
    env = dict(os.environ)
    env.pop("ZIYA_MODE", None)
    if env.get("ZIYA_LOG_LEVEL") == "WARNING":
        env.pop("ZIYA_LOG_LEVEL")
    env["ZIYA_SHADOW_SESSION"] = session_id
    return env

MENU_PREFIX = b"\x18"   # C-x
MENU_KEY = b"\x1a"      # C-z
# Overlay colour.  Not SGR 2 (dim): ghostty and some other emulators fade
# dim text almost to the background while the ⏺ emoji ignores the
# attribute, leaving a bright dot with unreadable text after it.  An
# explicit mid-grey reads as "secondary" on dark and light themes alike.
_DIM = "\x1b[38;5;245m"
_RESET = "\x1b[0m"
_TICK_S = 0.2
# Yield-to-human (§6.1a): a control-lease write starts only when the human
# has been quiet this long, has no partial line typed, and the child's
# output has settled.  No pause state, no keys to learn — the model simply
# waits its turn like a colleague reaching for your keyboard.
HUMAN_QUIET_S = 1.5
OUTPUT_QUIET_S = 0.3
SEND_WAIT_S = 10.0
# Hang-up (the human's terminal went away, or the host got SIGHUP/SIGTERM):
# the child gets one SIGHUP and this long to exit.  After that the host
# closes the PTY and exits anyway, as a closed terminal window would; a
# child that ignores SIGHUP is left running, detached.
HANGUP_GRACE_S = 2.0
REAP_WAIT_S = 1.0

# Shadow tint (§8): the one indicator that survives scrolling, `clear` and
# ssh hops, because it is the LOCAL emulator's background colour (OSC 11)
# and cursor colour (OSC 12), restored with OSC 111/112 on exit.  iTerm2
# and ghostty both honour all four.  A shadowed terminal must never look
# identical to an unshadowed one; a control lease deepens the tint so the
# human can see at a glance that a chat may type here.  Override with
# ZIYA_SHADOW_TINT / ZIYA_SHADOW_TINT_CONTROL (#rrggbb) or disable with
# ZIYA_SHADOW_TINT=off.
TINT_OBSERVE = os.environ.get("ZIYA_SHADOW_TINT", "#1a2230")
TINT_CONTROL = os.environ.get("ZIYA_SHADOW_TINT_CONTROL", "#2a2010")
CURSOR_CONTROL = os.environ.get("ZIYA_SHADOW_CURSOR_CONTROL", "#e0a020")
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


def tint_sequence(controlled: bool) -> bytes:
    """OSC 11 (+ OSC 12 under control) for the current shadow state, or b""
    when tinting is disabled or a colour is malformed."""
    if TINT_OBSERVE.lower() == "off":
        return b""
    bg = TINT_CONTROL if controlled else TINT_OBSERVE
    if not _HEX_RE.match(bg):
        return b""
    out = b"\x1b]11;" + bg.encode() + b"\x07"
    if controlled and _HEX_RE.match(CURSOR_CONTROL):
        out += b"\x1b]12;" + CURSOR_CONTROL.encode() + b"\x07"
    else:
        out += b"\x1b]112\x07"          # cursor back to the terminal default
    return out


TINT_RESET = b"\x1b]111\x07\x1b]112\x07"
_LINE_TERM_RE = re.compile(rb"(\r\n|\r|\n)")
# DECSET/DECRST 2004: the child (its line editor) asked the terminal to
# bracket pastes.  Tracked from output so a multi-statement snippet we type
# on the human's behalf can be delivered as one paste rather than a burst
# of keystrokes that a configured ZLE (p10k, autosuggest) would mangle.
_BRACKETED_PASTE_RE = re.compile(rb"\x1b\[\?2004([hl])")
_PASTE_BEGIN, _PASTE_END = b"\x1b[200~", b"\x1b[201~"

# On-demand OSC 133 instrumentation (§4.1).  Typed visibly into the PTY at
# the human's request.  Opportunistic: nothing depends on it working.
INSTRUMENT_SNIPPETS: Dict[str, str] = {
    "bash": (
        "__zs_pc(){ local s=$?; [ -n \"$__zs_in\" ] && printf '\\e]133;D;%s\\a' \"$s\"; "
        "__zs_in=; printf '\\e]133;A\\a'; }; "
        "__zs_dbg(){ [ -z \"$__zs_in\" ] && [ \"$BASH_COMMAND\" != __zs_pc ] && "
        "{ __zs_in=1; printf '\\e]133;C\\a'; }; }; "
        "PROMPT_COMMAND=\"__zs_pc${PROMPT_COMMAND:+;$PROMPT_COMMAND}\"; "
        "PS1=\"$PS1\"'\\[\\e]133;B\\a\\]'; trap __zs_dbg DEBUG"
    ),
    "zsh": (
        "autoload -Uz add-zsh-hook; __zs_pre(){ printf '\\e]133;C\\a' }; "
        "__zs_cmd(){ printf '\\e]133;D;%s\\a\\e]133;A\\a' \"$?\" }; "
        "add-zsh-hook preexec __zs_pre; add-zsh-hook precmd __zs_cmd; "
        "PS1=\"$PS1\"$'%{\\e]133;B\\a%}'"
    ),
}


def _winsize(fd: int):
    try:
        return fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\x00" * 8)
    except (OSError, termios.error):
        return None


class ShadowCore:
    """Everything about a shadow session that does not need a terminal."""

    def __init__(self, argv: List[str], *, label: Optional[str] = None,
                 allow_exec: bool = False, control_ceiling: str = "none",
                 meta: Optional[Dict[str, str]] = None, headless: bool = False,
                 spawned_by: Optional[Dict[str, object]] = None,
                 redact_patterns: Optional[List] = None):
        self.argv = list(argv) or [os.environ.get("SHELL", "/bin/sh")]
        # What is *recorded* (registry, journal, shadow_list) is the
        # redacted argv; the child receives self.argv unchanged.
        self.safe_argv = redact_argv(self.argv)
        self.entry = registry.create_session(
            label or " ".join(self.safe_argv), self.safe_argv, allow_exec=allow_exec,
            control_ceiling=control_ceiling, meta=meta, headless=headless,
            spawned_by=spawned_by)
        from app.shadow.redaction import Redactor
        self.journal = JournalWriter(self.entry.journal, Redactor(redact_patterns))
        self.segmenter = Segmenter(self.journal, on_mode_change=self._on_mode_change)
        self.master_fd: int = -1
        self.child_pid: int = -1
        self.exit_code: Optional[int] = None
        self.gate: Optional[MaskGate] = None
        self.server: Optional[ShadowSocketServer] = None
        self.frontend: Optional["InteractiveFrontend"] = None
        self.bracketed_paste = False
        self._write_lock = threading.Lock()
        self._closed = False
        self._last_human_key_at = 0.0
        self._hangup_at: Optional[float] = None

    # -- lifecycle ------------------------------------------------------------

    def spawn(self) -> None:
        """Fork the child inside a new PTY and start the socket server."""
        env = child_env(self.entry.session_id)
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.execvpe(self.argv[0], self.argv, env)
            except OSError as e:
                os.write(2, f"ziya shadow: cannot exec {self.argv[0]}: {e}\n".encode())
                os._exit(127)
        self.child_pid, self.master_fd = pid, fd
        self.gate = MaskGate(fd)
        self.server = ShadowSocketServer(
            self.entry, self.journal,
            on_comment=self._render_comment, on_meta_change=self._on_meta_change,
            on_attach=self._on_attach, on_send_line=self.send_line_to_child,
            on_control=self._on_control, on_confirm=self._on_confirm,
            on_confirm_timeout=self._on_confirm_timeout,
            on_send_keys=self.send_keys_to_child, on_foreground=self.foreground_running)
        self.server.start()
        self.journal.meta("start", {"argv": self.safe_argv, "label": self.entry.label,
                                    "pid": pid, "headless": self.entry.headless})
        atexit.register(self.close)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.segmenter.close()
            self.journal.meta("exit_session", {"code": self.exit_code})
        except Exception:  # noqa: BLE001 — teardown must finish
            pass
        if self.server is not None:
            self.server.stop()
        if self.master_fd >= 0:
            try:
                os.close(self.master_fd)
            except OSError:
                pass
        self.entry.remove()

    def hang_up(self) -> None:
        """The session is to end without the child's say: SIGHUP it once and
        start the grace clock ``run`` enforces.  Safe from a signal handler
        and from any thread; repeated calls do nothing."""
        if self._hangup_at is None:
            self._hangup_at = time.monotonic()
            self.terminate_child()

    def terminate_child(self, sig: int = signal.SIGHUP) -> None:
        if self.child_pid > 0:
            try:
                os.kill(self.child_pid, sig)
            except ProcessLookupError:
                pass

    # -- I/O plumbing ---------------------------------------------------------

    def write_to_child(self, data: bytes) -> None:
        with self._write_lock:
            self._write_locked(data)

    def _write_locked(self, data: bytes) -> None:
        """Write to the PTY; caller holds ``_write_lock``."""
        view = memoryview(data)
        while view:
            try:
                n = os.write(self.master_fd, view)
            except InterruptedError:
                continue
            view = view[n:]

    def terminal_busy(self, ignore_output: bool = False) -> Optional[str]:
        """Why a control write must wait right now, or None if the terminal
        is free: the human typed recently, has an unfinished line, or the
        child is still producing output.  ``ignore_output`` drops the last
        condition: keys go to a program that may never stop printing."""
        now = time.monotonic()
        if now - self._last_human_key_at < HUMAN_QUIET_S:
            return "human typing"
        seg = self.segmenter
        with seg._lock:
            if seg._typed or seg._typed_lines:
                return "human has a partial line typed"
            if not ignore_output and now - seg._last_output_at < OUTPUT_QUIET_S:
                return "output still arriving"
        return None

    def foreground_running(self) -> bool:
        """True when the host knows a program has the terminal: a full-screen
        program, or a command the segmenter has seen start and not end.  Raw
        segmentation records no ends, so there it is False."""
        seg = self.segmenter
        return bool(seg.altscreen or seg.state == "output")

    def send_keys_to_child(self, keys: List[str], conversation_id: str = "",
                           wait_s: float = SEND_WAIT_S) -> Dict[str, object]:
        """Write named keys to the PTY (§6.1a).  Core-side half of the
        ``send_keys`` op: the server has checked the lease and the verdict.

        Unlike a line, keys are sent into a full-screen program (leaving it
        is what they are for) and while output is arriving (ctrl-c exists to
        stop it).  At a password prompt only the stop keys are sent.  The
        yield to a human who is typing or has a partial line is the same.
        Returns {"sent_at_seq": int, "altscreen": bool} or {"error": code}.
        """
        from app.shadow.masking import echo_off
        from app.shadow.policy import KEY_BYTES, STOP_KEYS
        data = b"".join(KEY_BYTES[k] for k in keys)
        # The segmenter follows line editing only: Enter opens a command and
        # ctrl-c / ctrl-u clear the line.  A q or an arrow read by a pager is
        # not part of any line, and left in the typed buffer it would read as
        # a partial line and hold every later send off as terminal_busy.
        cut = max(data.rfind(b) for b in (b"\r", b"\n", b"\x03", b"\x15")) + 1
        deadline = time.monotonic() + max(0.0, wait_s)
        while True:
            if self.master_fd < 0:
                return {"error": "no_child"}
            if echo_off(self.master_fd) and any(k not in STOP_KEYS for k in keys):
                return {"error": "echo_off"}
            with self._write_lock:
                busy = self.terminal_busy(ignore_output=True)
                if busy is None:
                    sent_at = self.journal._seq
                    alt = self.segmenter.altscreen
                    if cut:
                        self._account_input(data[:cut])
                    self._write_locked(data)
                    break
            if time.monotonic() >= deadline:
                return {"error": "terminal_busy", "detail": busy}
            time.sleep(0.05)
        if self.frontend is not None and not alt:
            # Some keys echo nothing; say who pressed them.  Not over a
            # full-screen program, whose display the line would corrupt.
            self.frontend.overlay(f"chat {str(conversation_id)[:8]} sent {' '.join(keys)}")
        return {"sent_at_seq": sent_at, "altscreen": alt}

    def send_line_to_child(self, text: str, wait_s: float = SEND_WAIT_S) -> Dict[str, object]:
        """Write a control-lease line to the PTY (§6.1a).  Core-side half of
        the ``send_line`` op: the server has already checked the lease and
        the policy verdict; this enforces the guards that depend on live PTY
        state and then writes.

        Never types blind: refuses while the child is in the alternate
        screen (a TUI we cannot see) or has ECHO off (a password prompt).
        Never types over the human: waits up to ``wait_s`` for the terminal
        to be free (see ``terminal_busy``), then reports ``terminal_busy`` so
        the model tries again later.  Two typists can therefore never share
        a line; the human needs no pause key and no precedence model.
        Returns {"cmd_seq": None|int, "sent_at_seq": int} on success or
        {"error": code, ...} for a rejection.
        """
        from app.shadow.masking import echo_off
        deadline = time.monotonic() + max(0.0, wait_s)
        payload = text.rstrip("\r\n").encode("utf-8", errors="replace")
        while True:
            if self.master_fd < 0:
                return {"error": "no_child"}
            if self.segmenter.altscreen:
                return {"error": "altscreen_active"}
            if echo_off(self.master_fd):
                return {"error": "echo_off"}
            # The decisive check and the write are one critical section:
            # ``handle_input`` records the keystroke, then takes this same
            # lock to write it, so a human byte can land wholly before this
            # check (→ busy, we wait) or wholly after our "\r" (→ a fresh
            # line), never between the check and our write.
            with self._write_lock:
                busy = self.terminal_busy()
                if busy is None:
                    sent_at = self.journal._seq
                    # Feed the segmenter first (same ordering as human
                    # input, so the cmd record precedes its output).
                    self.segmenter.feed_input(payload)
                    cmd_seq = self.segmenter.on_enter(masked=False)
                    # In a prompt-heuristic stretch, append a POSIX suffix
                    # that has the host's shell report the exit status.
                    # Added after the policy verdict, which judged the line.
                    typed = self.segmenter.with_exit_report(text.rstrip("\r\n"), cmd_seq)
                    if typed != text.rstrip("\r\n"):
                        payload = typed.encode("utf-8", errors="replace")
                    self._write_locked(payload + b"\r")
                    return {"cmd_seq": cmd_seq, "sent_at_seq": sent_at}
            if time.monotonic() >= deadline:
                return {"error": "terminal_busy", "detail": busy}
            time.sleep(0.05)

    def handle_input(self, data: bytes) -> None:
        """The human typed ``data``: account for it, then forward it.

        Accounting runs *before* the bytes reach the child so the ``cmd``
        record always precedes the output it produces.  If the write came
        first, a fast child could echo and answer before ``on_enter`` ran
        (observed from another thread), leaving the output journaled with
        ``cmd_seq=None`` ahead of its own command — which ``tail`` then
        hides.  The masking decision is likewise made per Enter before
        the child sees the terminator, so echo-off state reflects the
        prompt the line answers.
        """
        if not data:
            return
        self._last_human_key_at = time.monotonic()
        self._account_input(data)
        self.write_to_child(data)

    def _account_input(self, data: bytes) -> None:
        """Feed input bytes to the segmenter, one ``on_enter`` per line
        terminator (see ``handle_input``).  Does not write."""
        # Split into lines so each terminator gets its own on_enter().  Only
        # the FIRST line can be checked against the gate: termios reflects
        # the prompt on screen now, and the child has not yet run anything
        # the later lines answer (a pasted ``sudo cmd⏎password⏎``).  Lines
        # after the first are therefore masked fail-closed.  Their kernel
        # echo, if echo is on, still reaches the journal as output — the
        # same bytes the human sees on screen — and is the redactor's job.
        parts = _LINE_TERM_RE.split(data)
        first = True
        for i in range(0, len(parts), 2):
            seg = parts[i]
            term = parts[i + 1] if i + 1 < len(parts) else b""
            self.segmenter.feed_input(seg + term)
            if not term:
                break
            if first:
                reason = self.gate.check() if self.gate else None
                first = False
            else:
                reason = "multi-line-input"
            if reason:
                self.journal.meta("mask", {"reason": reason})
                self.segmenter.on_enter(masked=True, reason=reason)
            else:
                self.segmenter.on_enter(masked=False)

    def handle_output(self, data: bytes) -> None:
        """Bytes from the child: display (frontend) then journal."""
        if self.frontend is not None:
            self.frontend.write_child_output(data)
        for m in _BRACKETED_PASTE_RE.finditer(data):
            self.bracketed_paste = m.group(1) == b"h"
        self.segmenter.feed_output(data)
        if self.gate is not None:
            self.gate.feed_output(data.decode("utf-8", errors="replace"))

    def resize(self, rows: int, cols: int) -> None:
        if self.master_fd < 0:
            return
        try:
            fcntl.ioctl(self.master_fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", rows, cols, 0, 0))
        except (OSError, termios.error):
            return
        self.journal.meta("resize", {"rows": rows, "cols": cols})

    def copy_winsize_from(self, fd: int) -> None:
        ws = _winsize(fd)
        if ws:
            rows, cols = struct.unpack("HHHH", ws)[:2]
            self.resize(rows, cols)

    def _on_mode_change(self, old: str, new: str) -> None:
        self.entry.segmentation = new
        self.entry.save()

    def _on_meta_change(self) -> None:
        if self.frontend is not None:
            self.frontend.titles.set_prefix(self.frontend._title_prefix())
            self.frontend.overlay(f'label is now "{self.entry.label}"')

    def _on_attach(self) -> None:
        """Chat attached/detached: banner + title update for the human (§6.1)."""
        if self.frontend is None:
            return
        conv = (self.entry.attached or {}).get("conversation_id")
        self.frontend.overlay(f"attached to chat {str(conv)[:8]}" if conv
                              else "detached from chat")
        self.frontend.refresh_title()

    def _on_control(self, lease) -> None:
        """Lease requested / released (§6.1): the human at the canvas decides."""
        if self.frontend is not None:
            self.frontend.control_event(lease)

    def _on_confirm(self, text: str, reason: str, conversation_id: str,
                    confirm_id: str = "") -> None:
        """A gated command needs the human's keystroke (§6.3)."""
        if self.frontend is not None:
            self.frontend.confirm_request(text, reason, conversation_id, confirm_id)

    def _on_confirm_timeout(self, confirm_id: str) -> None:
        """The gated command timed out at the banner; release the keystroke mode."""
        if self.frontend is not None:
            self.frontend.confirm_timeout(confirm_id)

    def _render_comment(self, text: str, provenance: Dict) -> bool:
        if self.frontend is None:
            return False  # headless: comment channel is a no-op (§6.2)
        who = provenance.get("conversation_id", "chat") if isinstance(provenance, dict) else "chat"
        self.frontend.overlay(f"{str(who)[:8]}: {text}")
        return True

    # -- main loop ------------------------------------------------------------

    def run(self, stdin_fd: Optional[int] = None) -> int:
        """Pump bytes until the child exits.  Returns its exit code.

        ``stdin_fd`` is the human's input (interactive); ``None`` runs
        headless — output is journaled, nothing is displayed.
        """
        fds = [self.master_fd] + ([stdin_fd] if stdin_fd is not None else [])
        child_closed = False
        try:
            while True:
                try:
                    ready, _, _ = select.select(fds, [], [], _TICK_S)
                except InterruptedError:
                    continue
                if self.master_fd in ready:
                    try:
                        data = os.read(self.master_fd, 65536)
                    except OSError as e:
                        if e.errno == errno.EIO:
                            data = b""
                        else:
                            raise
                    if not data:
                        child_closed = True
                        break
                    self.handle_output(data)
                if stdin_fd is not None and stdin_fd in ready:
                    try:
                        data = os.read(stdin_fd, 4096)
                    except OSError:
                        data = b""
                    if not data:
                        # Human's terminal went away: hang up the child, and
                        # stop polling a descriptor that reads EOF forever
                        # (it made this loop spin at 100% CPU).
                        self.hang_up()
                        fds.remove(stdin_fd)
                        stdin_fd = None
                    elif self.frontend is not None:
                        self.frontend.handle_keys(data)
                    else:
                        self.handle_input(data)
                if (self._hangup_at is not None
                        and time.monotonic() - self._hangup_at >= HANGUP_GRACE_S):
                    break
                self.segmenter.tick()
        finally:
            self.exit_code = self._reap(block=child_closed)
            self.close()
        return self.exit_code if self.exit_code is not None else 0

    def _reap(self, block: bool = True) -> Optional[int]:
        """Collect the child's exit status.

        ``block`` is for the normal end, where the child closed the PTY and
        is exiting.  Otherwise (hang-up grace expired, or an error left the
        loop) the child may never exit: close the master, which hangs up its
        session as a closed terminal does, and wait only ``REAP_WAIT_S``.
        """
        if self.child_pid <= 0:
            return None
        try:
            if block:
                _, status = os.waitpid(self.child_pid, 0)
            else:
                with self._write_lock:
                    if self.master_fd >= 0:
                        try:
                            os.close(self.master_fd)
                        except OSError:
                            pass
                        self.master_fd = -1
                deadline = time.monotonic() + REAP_WAIT_S
                while True:
                    pid, status = os.waitpid(self.child_pid, os.WNOHANG)
                    if pid:
                        break
                    if time.monotonic() >= deadline:
                        return None
                    time.sleep(0.05)
        except ChildProcessError:
            return None
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return 128 + os.WTERMSIG(status)
        return None


class InteractiveFrontend:
    """Terminal-facing half: passthrough, overlay, menu, ask composer (§8)."""

    def __init__(self, core: ShadowCore, stdin_fd: int = 0, stdout_fd: int = 1):
        self.core = core
        self.stdin_fd = stdin_fd
        self.stdout_fd = stdout_fd
        self._out_lock = threading.Lock()
        self._prefix_pending = False
        # None = passthrough; "menu" = awaiting one menu key;
        # ("compose", purpose, buffer) = one-line composer
        self._mode = None
        self._compose_purpose = ""
        self._compose_buf: List[str] = []
        # What the last confirm banner named, so the keystroke that answers
        # it cannot be redirected to a command that arrived later.
        self._confirm_id: Optional[str] = None
        self._tty_gone = False
        core.frontend = self
        self.titles = TitleRewriter(self._title_prefix())
        self._shell_kind: Optional[str] = None

    def _title_prefix(self) -> str:
        """Window-title prefix: label, plus the attached chat when bound (§8)."""
        e = self.core.entry
        prefix = f"⏺ {e.label}"
        conv = (e.attached or {}).get("conversation_id")
        if conv:
            prefix += f" · chat {str(conv)[:8]}"
        return prefix

    def refresh_title(self) -> None:
        self.titles.set_prefix(self._title_prefix())
        self.write_raw(self.titles.emit())

    def refresh_tint(self) -> None:
        """Re-assert the background/cursor tint for the current lease state."""
        srv = self.core.server
        lease = srv.current_lease() if srv else None
        self.write_raw(tint_sequence(bool(lease and lease.granted)))

    # -- output -----------------------------------------------------------------

    def write_raw(self, data: bytes) -> None:
        if self._tty_gone:
            return
        with self._out_lock:
            view = memoryview(data)
            while view:
                try:
                    n = os.write(self.stdout_fd, view)
                except InterruptedError:
                    continue
                except OSError:
                    # The terminal is gone (EIO on a closed window).  Raising
                    # took run() out through a blocking waitpid on a child
                    # that had not been told to exit.
                    self._tty_gone = True
                    self.core.hang_up()
                    return
                view = view[n:]

    def write_child_output(self, data: bytes) -> None:
        """Display path for child bytes: rewrite window-title OSCs so the
        shadow prefix is always shown (§8), then emit.  The journal is fed
        the original bytes in ``handle_output`` and never sees the rewrite."""
        self.write_raw(self.titles.filter(data))

    def overlay(self, text: str) -> None:
        """One dim ⏺-prefixed line for the human's eyes only (§8).

        ``text`` may originate from the chat model (comment, label,
        provenance).  It is reduced to printable text first: a raw escape
        sequence here would be an injection into the terminal emulator,
        and terminal *replies* (DSR/CPR, answerback) arrive on stdin and
        would be forwarded to the wrapped shell as keystrokes.
        """
        safe = safe_terminal_text(text)
        self.write_raw(f"\r\n{_DIM}⏺ {safe}{_RESET}\r\n".encode("utf-8"))

    # -- input ------------------------------------------------------------------

    def handle_keys(self, data: bytes) -> None:
        if self._mode == "confirm":
            self._mode = None
            self._confirm_key(data[:1])
            if len(data) > 1:
                self.handle_keys(data[1:])
            return
        if self._mode == "menu":
            self._mode = None
            self._menu_key(data[:1])
            if len(data) > 1:
                self.handle_keys(data[1:])
            return
        if self._mode == "compose":
            self._compose_keys(data)
            return
        out = bytearray()
        for i, b in enumerate(data):
            byte = bytes([b])
            if self._prefix_pending:
                self._prefix_pending = False
                if byte == MENU_KEY:
                    if out:
                        self.core.handle_input(bytes(out))
                        out.clear()
                    self._open_menu()
                    # Whatever follows in this read is menu input.
                    if i + 1 < len(data):
                        self.handle_keys(data[i + 1:])
                    return
                if byte == MENU_PREFIX:       # double-press passes a literal C-x
                    out += MENU_PREFIX
                    continue
                out += MENU_PREFIX            # not the menu: deliver the held C-x
            if byte == MENU_PREFIX:
                self._prefix_pending = True
                continue
            out += byte
        if out:
            self.core.handle_input(bytes(out))

    # -- menu -----------------------------------------------------------------------

    def _open_menu(self) -> None:
        e = self.core.entry
        conv = (e.attached or {}).get("conversation_id")
        bound = f"chat {str(conv)[:8]}" if conv else "no chat attached"
        lease = self.core.server.current_lease() if self.core.server else None
        if lease is not None:
            state = "active, approve-all" if lease.auto_approve else "active"
            ctl = (f"control: chat {lease.conversation_id[:8]} ({lease.restriction}, "
                   f"{lease.policy_set}, {state}) · [r] revoke control · ")
        else:
            ctl = ""
        self.overlay(
            f'shadow {e.session_id} ("{e.label}") · seg={e.segmentation} · {bound} · {ctl}'
            f"[a] ask · [l] relabel · [i] instrument shell · "
            f"[c] control ceiling: {e.control_ceiling} · "
            + (f"[p] add ⏺ prompt marker to {prompt_marker.rc_path(self._shell_kind).name} · "
               if self._shell_kind and not prompt_marker.is_installed(self._shell_kind) else "")
            +             f"[q] end session · other key: cancel")
        self._mode = "menu"

    def _menu_key(self, key: bytes) -> None:
        e = self.core.entry
        if key == b"a":
            self._start_compose("ask", "ask (Enter to send, Esc to cancel): ")
        elif key == b"l":
            self._start_compose("label", f'new label [{e.label}]: ')
        elif key == b"i":
            self._start_compose("instrument", "instrument which shell? [b]ash / [z]sh: ")
        elif key == b"c":
            # Cycle the shadow-side control ceiling (§6.1) on a live session:
            # none → supervised → gated → unrestricted → none.  (strict is the
            # headless/chat-requestable tier and is not offered here.)  Persisted
            # so a chat's next shadow_control sees it without a restart.
            # Lowering to none also ends any live lease, so the human can
            # always turn control off with one keystroke.
            order = ["none", "supervised", "gated", "unrestricted"]
            e.control_ceiling = (order[(order.index(e.control_ceiling) + 1) % len(order)]
                                 if e.control_ceiling in order else "none")
            e.save()
            self.core.journal.meta("control_ceiling", {"ceiling": e.control_ceiling})
            revoked = (e.control_ceiling == "none" and self.core.server is not None
                       and self.core.server.revoke_lease())
            self.overlay(f"control ceiling: {e.control_ceiling}"
                         + (" — live lease revoked" if revoked else "")
                         + ("  (a chat may now take control with shadow_control; "
                            "you will be told when one does)" if e.control_ceiling != "none" else ""))
            self.refresh_title()
        elif key == b"p" and self._shell_kind and not prompt_marker.is_installed(self._shell_kind):
            try:
                path = prompt_marker.install(self._shell_kind)
                self.core.journal.meta("prompt_marker_installed", {"rc": str(path)})
                self.overlay(f"added to {path} — takes effect in the next shadowed shell")
            except OSError as ex:
                self.overlay(f"could not write rc file: {ex}")
        elif key == b"r":
            if self.core.server and self.core.server.revoke_lease():
                self.overlay("control lease revoked")
            else:
                self.overlay("no control lease to revoke")
        elif key == b"q":
            self.overlay("ending shadow session (SIGHUP to child)")
            self.core.terminate_child()
        else:
            self.overlay("cancelled")

    # -- control grant / gated confirm (§6.1, §6.3) ----------------------------------

    def control_event(self, lease) -> None:
        """Server callback: a lease was taken (announce it) or ended (None).

        No keystroke is asked for.  The session's control ceiling is the
        grant (see ShadowSocketServer._op_control_acquire); the human is
        told who took control and how to take it back.
        """
        if lease is None:
            self.overlay("control lease ended")
            self.refresh_tint()
            return
        from app.shadow.sock_server import ShadowSocketServer
        self.overlay(f"chat {lease.conversation_id[:8]} now has control of this terminal "
                     f"({lease.restriction}: "
                     f"{ShadowSocketServer.describe_restriction(lease.restriction)}; "
                     f"allowlist: {lease.policy_set}) — C-x C-z, r to revoke")
        self.refresh_tint()

    def confirm_request(self, text: str, reason: str, conversation_id: str,
                        confirm_id: Optional[str] = None) -> None:
        """Server callback: a gated command awaits the human's decision."""
        self.overlay(f"chat {conversation_id[:8]} asks to run:  {text}")
        self.overlay(f"  why it asks: {reason}")
        self.overlay("  [y] run it   [a] run it and stop asking for this chat   "
                     "[n] refuse   [x] refuse and revoke control")
        self._confirm_id = confirm_id
        self._mode = "confirm"

    def confirm_timeout(self, confirm_id: Optional[str]) -> None:
        """Server callback: the banner's command was denied by timeout.  Only
        leaves confirm mode if that banner is still the one on screen."""
        if self._mode == "confirm" and self._confirm_id == confirm_id:
            self._mode = None
            self._confirm_id = None
            self.overlay("no confirmation — command denied")

    def _confirm_key(self, key: bytes) -> None:
        srv = self.core.server
        shown, self._confirm_id = self._confirm_id, None
        approve = key in (b"y", b"a")
        ok = srv is not None and srv.resolve_confirm(
            approve, shown, approve_all=(key == b"a"), revoke=(key == b"x"))
        if not ok:
            self.overlay("nothing awaiting confirmation")
        elif key == b"a":
            self.overlay("approved — this chat's further commands run without asking "
                         "(C-x C-z, r to revoke)")
        elif key == b"y":
            self.overlay("approved")
        elif key == b"x":
            self.overlay("refused and control revoked")
        else:
            self.overlay("refused")

    # -- one-line composer -----------------------------------------------------------

    def _start_compose(self, purpose: str, prompt: str) -> None:
        self._mode = "compose"
        self._compose_purpose = purpose
        self._compose_buf = []
        self.write_raw(f"\r\n{_DIM}⏺ {prompt}".encode("utf-8"))

    def _compose_keys(self, data: bytes) -> None:
        for b in data:
            ch = chr(b)
            if ch in ("\r", "\n"):
                self.write_raw(f"{_RESET}\r\n".encode())
                self._mode = None
                self._compose_done("".join(self._compose_buf))
                return
            if b in (0x1b, 0x03):             # Esc / ^C
                self.write_raw(f" (cancelled){_RESET}\r\n".encode())
                self._mode = None
                return
            if b in (0x7f, 0x08):
                if self._compose_buf:
                    self._compose_buf.pop()
                    self.write_raw(b"\b \b")
                continue
            if b >= 0x20:
                self._compose_buf.append(ch)
                self.write_raw(ch.encode("utf-8", errors="replace"))

    def _compose_done(self, text: str) -> None:
        core, e = self.core, self.core.entry
        purpose = self._compose_purpose
        if purpose == "label":
            if text.strip():
                e.label = text.strip()[:120]
                e.save()
                self.titles.set_prefix(f"⏺ {e.label}")
                core.journal.meta("meta", {"label": e.label, "provenance": {"by": "shadow-menu"}})
                self.overlay(f'label is now "{e.label}"')
        elif purpose == "ask":
            if text.strip():
                tail = core.journal._seq
                seq = core.journal.meta("ask", {
                    "question": text.strip(),
                    "context_from_seq": max(1, tail - 40),
                    "context_to_seq": tail})
                e.pending_ask = True
                e.save()
                self.overlay(f"asked (journal seq {seq}); an attached chat will pick it up")
        elif purpose == "instrument":
            shell = {"b": "bash", "z": "zsh"}.get(text.strip()[:1].lower())
            if shell is None:
                self.overlay("cancelled")
                return
            snippet = INSTRUMENT_SNIPPETS[shell].encode("utf-8")
            core.journal.meta("instrument", {"shell": shell,
                                             "bracketed_paste": core.bracketed_paste})
            # Typed visibly, exactly as the human would — §6 principle.  When
            # the line editor has bracketed paste on, deliver it as a paste:
            # a bare burst of ``;``, ``{`` and quotes trips ZLE widgets
            # (p10k, autosuggest) and the snippet arrives mangled.
            if core.bracketed_paste:
                snippet = _PASTE_BEGIN + snippet + _PASTE_END
            core.handle_input(snippet + b"\r")

    # -- run ----------------------------------------------------------------------

    def run(self) -> int:
        core = self.core
        if not os.isatty(self.stdin_fd):
            raise RuntimeError("ziya shadow needs an interactive terminal")
        core.spawn()
        core.copy_winsize_from(self.stdin_fd)
        saved = termios.tcgetattr(self.stdin_fd)

        def _on_winch(signum, frame):
            core.copy_winsize_from(self.stdin_fd)

        def _on_term(signum, frame):
            core.hang_up()

        signal.signal(signal.SIGWINCH, _on_winch)
        signal.signal(signal.SIGTERM, _on_term)
        signal.signal(signal.SIGHUP, _on_term)
        e = core.entry
        self.overlay(f'shadow session {e.session_id} ("{e.label}") — journaling locally. '
                     f"C-x C-z for menu.")
        self.write_raw(tint_sequence(False))
        self._shell_kind, hint = prompt_marker.should_hint(core.argv)
        if hint:
            self.overlay(f"tip: add a ⏺ to your prompt while shadowed — C-x C-z, p appends "
                         f"this to {prompt_marker.rc_path(self._shell_kind).name}: "
                         f"{prompt_marker.snippet(self._shell_kind)}")
            prompt_marker.mark_hinted()
        try:
            tty.setraw(self.stdin_fd)
            code = core.run(stdin_fd=self.stdin_fd)
        finally:
            try:
                termios.tcsetattr(self.stdin_fd, termios.TCSADRAIN, saved)
            except (termios.error, OSError):
                pass  # the terminal is gone; nothing to restore
            if TINT_OBSERVE.lower() != "off":
                self.write_raw(TINT_RESET)
        self.write_raw(f"\r\n{_DIM}⏺ shadow session {e.session_id} ended "
                       f"(exit {code}); journal removed.{_RESET}\r\n".encode("utf-8"))
        return code


def run_interactive(argv: List[str], *, label: Optional[str] = None,
                    allow_exec: bool = False, control_ceiling: str = "none",
                    meta: Optional[Dict[str, str]] = None,
                    redact_patterns: Optional[List] = None) -> int:
    """Entry point for ``ziya shadow`` (§2).  Returns the child's exit code."""
    core = ShadowCore(argv, label=label, allow_exec=allow_exec,
                      control_ceiling=control_ceiling, meta=meta,
                      redact_patterns=redact_patterns)
    return InteractiveFrontend(core).run()


def run_headless(argv: List[str], *, label: Optional[str] = None,
                 control_ceiling: str = "gated",
                 spawned_by: Optional[Dict[str, object]] = None) -> int:
    """Run a session with no human terminal (§6.2 core-only).

    Phase 1 exposes this for tests and for the phase-3 ``shadow_spawn``
    tool; it is not reachable from the CLI yet.
    """
    core = ShadowCore(argv, label=label, headless=True,
                      control_ceiling=control_ceiling, spawned_by=spawned_by)
    core.spawn()
    return core.run(stdin_fd=None)
