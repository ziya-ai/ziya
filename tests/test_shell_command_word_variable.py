"""Shell allowlist: a command word held in a variable, and same-name PATH binaries.

Refused in real use::

    P="/opt/homebrew/bin/python3"; for s in a b; do PYTHONPATH= $P /tmp/$s.py; done
    -> '$P' is not allowed

The command word held an expansion, so there was nothing to match.  When the
variable's value is a literal word that provably holds at every read, the
word is judged as the command it names.  "Provably" is the whole feature: an
unset ``$P`` expands to nothing and the NEXT word runs, so every case where
the assignment might not have happened -- or might have been replaced -- must
stay refused.

Second half: ``/opt/homebrew/bin/python3`` is not the ``python3`` PATH lookup
picks when a pyenv one comes first, and was refused as a look-alike.  A file
in any PATH directory under an allowlisted name is now that command, unless
the write policy lets the model write it.
"""
import os
import pathlib
import shutil
import stat
import tempfile

import pytest

from app.mcp_servers.shell_server import ShellServer, _normalize_command_word

LS = shutil.which("ls")
CURL = shutil.which("curl")


@pytest.fixture(scope="module")
def server():
    return ShellServer()


# ── resolved ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("cmd", [
    "P=ls; $P -la",
    'P="ls"; "$P" -la',
    "P=ls\n${P} -la | wc -l",
    "A=1 P=ls; $P -la",
    "echo start && echo two; P=ls; $P -la",
    "P=ls; for f in a b; do $P -d $f; done",
    # The reported shape: env prefix, redirect and pipe inside a loop body.
    "P=ls; for s in u1 p8b; do echo \"#### $s\"; PYTHONPATH= $P /tmp/$s.py 2>&1 | grep -v W | tail -70; done",
    # ... and after a heredoc that writes the script.
    "cat > /tmp/zz_u1.py <<'PYEOF'\nimport sys\nP = 1\nPYEOF\nP=ls; for s in u1; do PYTHONPATH= $P /tmp/$s.py; done",
    "P=cat\n$P <<'EOF'\nbody\nEOF",
    "P=ls; echo $($P -d .)",
])
def test_literal_variable_command_word_is_allowed(server, cmd):
    assert server.is_command_allowed(cmd) == (True, "")


@pytest.mark.skipif(not LS, reason="ls not on PATH")
def test_absolute_path_in_variable(server):
    assert server.is_command_allowed(f'P="{LS}"; for f in a; do PYTHONPATH= $P -d .; done') == (True, "")


def test_runs_on_the_orchestrator_route(server):
    out = server._execute_pipeline("P=echo; $P hi", timeout=20, cwd=os.getcwd())
    assert (out.returncode, out.stdout.strip()) == (0, "hi")


def test_runs_on_the_sh_route(server):
    cmd = "P=echo; for x in a b; do X= $P $x; done"
    assert server.is_command_allowed(cmd)[0]
    out = server._execute_pipeline(cmd, timeout=20, cwd=os.getcwd())
    assert (out.returncode, out.stdout.split()) == (0, ["a", "b"])


def test_value_is_still_judged_by_the_allowlist(server):
    ok, reason = server.is_command_allowed("P=nosuchcmd; $P x")
    assert not ok and "nosuchcmd" in reason
    ok, reason = server.is_command_allowed("P=nosuchcmd; for i in 1; do $P x; done")
    assert not ok and "nosuchcmd" in reason


# ── not resolved: the value is not certain at the read ──────────────────

@pytest.mark.parametrize("cmd", [
    "$P -la",                                   # never assigned
    "$P rm -rf x; P=ls",                        # read before the assignment
    "false && P=ls; $P rm -rf x",               # conditional: $P may be empty
    "true || P=ls; $P rm -rf x",
    "P=ls | cat; $P rm -rf x",                  # pipeline member: subshell
    "if true; then P=ls; fi; $P rm -rf x",      # inside a branch
    "for i in 1; do P=ls; done; $P rm -rf x",
    "(P=ls); $P rm -rf x",                      # subshell
    "{ P=ls; }; $P rm -rf x",
    "x=$(echo 1); P=ls; $P rm -rf x",           # conservative: after a paren
    "P=ls; P=rm; $P -rf x",                     # assigned twice
    "P=ls; P+=x; $P",
    "P=ls; for P in rm; do $P -rf x; done",     # loop variable
    "P=ls; echo rm | while read P; do $P -rf x; done",
    "V=P; P=ls; read $V <<< rm; $P -rf x",      # written under a computed name
    "V=P; P=ls; printf -v $V rm; $P -rf x",
    "P=ls; : ${P:=rm}; $P -rf x",
    "P=ls; echo ${P:-rm}; $P",
    "P=ls; IFS=l; $P",                          # splitting changed
    'P="ls -la"; $P',                           # not one literal word
    "P=$HOME/ls; $P",
    "P=~/ls; $P",
    "P=l*; $P",
    "P=ls $P rm -rf x",                         # prefix: $P is expanded first
    "P=ls; '$P' x",                             # single-quoted: literal $P
    "P=ls; $P/x",                               # only the whole word
    "P=ls; \\$P x",
])
def test_uncertain_variable_is_refused(server, cmd):
    ok, reason = server.is_command_allowed(cmd)
    assert not ok, cmd
    assert "not allowed" in reason


def test_literal_vars_seen_by_the_analysis(server):
    # Positive counterpart of the refusals above: the analysis itself runs
    # and returns exactly the certain names.
    assert server._literal_command_vars("A=1 P=/x/y; echo $A; $P") == {"A": "1", "P": "/x/y"}
    assert server._literal_command_vars("P=ls; Q=cat; read Q; $P") == {}
    assert server._literal_command_vars("P=ls; Q=cat; Q=rm; $P") == {"P": "ls"}
    assert server._literal_command_vars("P=ls; grep -P x f; $P") == {}


# ── guards see the resolved word ────────────────────────────────────────

@pytest.mark.skipif(not CURL, reason="curl not on PATH")
def test_variable_cannot_route_around_the_curl_guard(server):
    url = "http://169.254.169.254/latest/meta-data/"
    plain = server.is_command_allowed(f"curl {url}")
    assert plain[0] is False
    assert server.is_command_allowed(f"C=curl; $C {url}") == plain
    assert server.is_command_allowed("C=curl; $C -s https://example.com")[0]


@pytest.mark.skipif(not LS, reason="ls not on PATH")
def test_path_prefix_check_applies_to_the_resolved_word(server, tmp_path):
    fake = tmp_path / "ls"
    fake.write_text("#!/bin/sh\necho pwned\n")
    fake.chmod(0o755)
    ok, reason = server.is_command_allowed(f"P=ls; PATH={tmp_path} $P")
    assert not ok and "PATH= prefix" in reason
    assert server.is_command_allowed("P=ls; FOO=1 $P")[0]


# ── same-name binary elsewhere on PATH ──────────────────────────────────

def _exe(path):
    path.write_text("#!/bin/sh\necho hi\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_normalize_accepts_a_later_path_directory(tmp_path, monkeypatch):
    d1, d2, d3 = (tmp_path / n for n in ("d1", "d2", "d3"))
    for d in (d1, d2, d3):
        d.mkdir()
        _exe(d / "zztool")
    (d2 / "plain").write_text("not executable")
    monkeypatch.setenv("PATH", f"{d1}{os.pathsep}{d2}")
    assert _normalize_command_word(f"{d1}/zztool -x") == ("zztool -x", "zztool")
    assert _normalize_command_word(f"{d2}/zztool -x") == ("zztool -x", "zztool")
    # Not on PATH, not executable, or model-writable: left as the path.
    assert _normalize_command_word(f"{d3}/zztool -x")[0] == f"{d3}/zztool -x"
    assert _normalize_command_word(f"{d2}/plain -x")[0] == f"{d2}/plain -x"
    assert _normalize_command_word(f"{d2}/zztool -x", lambda p: True)[0] == f"{d2}/zztool -x"


@pytest.mark.skipif(not LS, reason="ls not on PATH")
def test_server_accepts_shadowed_binary_but_not_a_writable_path_dir(server, tmp_path, monkeypatch):
    # Separate files named ``ls`` (not links to the real one, which the
    # same-file rule already accepts wherever they live).
    shadow = tmp_path / "bin"
    shadow.mkdir()
    _exe(shadow / "ls")
    writable = tempfile.mkdtemp(dir="/tmp", prefix="zz_shpath_")
    try:
        _exe(pathlib.Path(writable) / "ls")
        monkeypatch.setenv(
            "PATH", os.pathsep.join([os.environ["PATH"], str(shadow), writable]))
        assert not server._model_writable(str(shadow / "ls"))
        assert server.is_command_allowed(f"{shadow}/ls -la") == (True, "")
        assert server.is_command_allowed(f"P={shadow}/ls; for i in 1; do $P -la; done") == (True, "")
        # /tmp is writable under the policy: a file there is not trusted
        # even though PATH lists its directory.
        assert server._model_writable(os.path.join(writable, "ls"))
        ok, reason = server.is_command_allowed(f"{writable}/ls -la")
        assert not ok and writable in reason
    finally:
        shutil.rmtree(writable, ignore_errors=True)
