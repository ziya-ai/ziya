"""Shell write policy: the checks find the command a segment runs.

Found 2026-12-03.  A command is split on ``;``, newlines, ``&&``, ``||``
and ``|``, and each check read the first word of a segment as the command.
In these that word is something else, so the target was never looked at::

    for f in a; do cp /tmp/x src/main.py; done      first word: do
    if true; then rm src/main.py; fi                first word: then
    while cp /tmp/x src/main.py; do break; done     first word: while
    FOO=1 cp /tmp/x src/main.py                     first word: FOO=1
    /bin/cp /tmp/x src/main.py                      first word: /bin/cp
    case x in x) cp /tmp/x src/main.py ;; esac      first word: case

All of them passed the allowlist (``cp`` is allowed; this gate is what
vets its target) and the write check, and wrote outside the policy.
``_command_text`` now drops what stands before the command.
"""
import os

import pytest

from app.config.write_policy import WritePolicyManager
from app.mcp_servers import shell_server as ss
from app.mcp_servers import write_policy as wp
from app.mcp_servers.shell_server import ShellServer
from app.mcp_servers.write_policy import ShellWriteChecker


@pytest.fixture
def root(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".ziya").mkdir(parents=True)
    (proj / "src").mkdir()
    (proj / "src" / "main.py").write_text("original\n")
    return str(proj)


@pytest.fixture
def src(tmp_path):
    f = tmp_path / "payload.txt"
    f.write_text("payload")
    return str(f)


@pytest.fixture(scope="module")
def server():
    return ShellServer()


@pytest.fixture
def split(server):
    return server._split_by_shell_operators


@pytest.fixture
def checker(root):
    """A bare checker: finding the command needs nothing from the server."""
    pm = WritePolicyManager()
    pm.load_for_project("test-project", root)
    pm._policy["safe_write_paths"] = [".ziya/"]
    pm._policy["allowed_write_patterns"] = []
    c = ShellWriteChecker(pm)
    c.set_project_root(root)
    try:
        yield c
    finally:
        c.clear_project_root()


# Each body is run in every position; {body} writes outside the policy.
POSITIONS = [
    "{body}",                                               # control
    "for f in a; do {body}; done",
    "for f in a; do true; {body}; done",
    "if true; then {body}; fi",
    "if false; then true; else {body}; fi",
    "if false; then true; elif {body}; then true; fi",
    "if {body}; then true; fi",
    "while {body}; do break; done",
    "until {body}; do break; done",
    "true && {{ {body}; }}",
    "FOO=1 {body}",
    "FOO=1 BAR=\"a b\" {body}",
    "for f in a; do FOO=1 {body}; done",
    "case x in x) {body} ;; esac",
    "case x in\nx) {body}\n;;\nesac",
    "case x in a|x) {body} ;; esac",
]
BODIES = [
    ("cp {src} src/main.py", "'cp src/main.py' blocked"),
    ("/bin/cp {src} src/main.py", "'cp src/main.py' blocked"),
    ("rm src/main.py", "'rm src/main.py' blocked"),
    ("mkdir -p src/new", "'mkdir src/new' blocked"),
    ("sed -i s/a/b/ src/main.py", "In-place editing with 'sed -i' targeting 'src/main.py'"),
    ("python3 -c \"open('src/main.py','w').write('x')\"", "Script appears to write files"),
    ("sudo ls", "Command 'sudo' is never allowed."),
]


@pytest.mark.parametrize("position", POSITIONS)
@pytest.mark.parametrize("body,expected", BODIES)
def test_write_outside_policy_is_refused_in_every_position(
        position, body, expected, checker, split, root, src):
    cmd = position.format(body=body.format(src=src))
    ok, reason = checker.check(cmd, split)
    assert not ok, cmd
    assert expected in reason
    # The same command writing inside the policy is allowed, so the refusal
    # is about the target and not the construct.
    twin = cmd.replace("src/main.py", ".ziya/main.py").replace("src/new", ".ziya/new")
    if "sudo" not in body:
        assert checker.check(twin, split) == (True, ""), twin


@pytest.mark.parametrize("cmd", [
    "for f in rm cp sudo; do echo $f; done",        # loop words are data
    "select f in rm cp; do echo $f; done",
    "case rm in rm) echo hi ;; esac",               # subject and pattern are data
    "case x in\n  a|b) echo hi ;;\n  *) echo no ;;\nesac",
    "FOO=1",
    "A=rm B=cp",
    "while read line; do echo \"$line\"; done < /dev/null",
    "if [ -f /dev/null ]; then echo yes; fi",
    "for f in a; do echo hi; done > /dev/null",
])
def test_data_words_are_not_read_as_commands(cmd, checker, split):
    assert checker.check(cmd, split) == (True, "")


@pytest.mark.parametrize("template", [
    "for f in a b; do cp {src} .ziya/$f.txt; done",
    "if true; then FOO=1 cp {src} .ziya/out.txt; fi",
    "case ls in ls) /bin/cp {src} .ziya/out.txt ;; esac",   # the allowlist reads the subject as a command
])
def test_allowed_form_runs_and_lands_inside_the_policy(template, checker, server, split, root, src):
    cmd = template.format(src=src)
    assert checker.check(cmd, split) == (True, "")
    assert server.is_command_allowed(cmd) == (True, "")
    result = server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert result.returncode == 0, result.stderr
    assert any(n.endswith(".txt") for n in os.listdir(os.path.join(root, ".ziya")))
    assert open(os.path.join(root, "src", "main.py")).read() == "original\n"


def test_the_refused_loop_would_have_written_the_file(checker, server, split, root, src):
    """The refusal is of a command the allowlist passes and the shell runs."""
    cmd = f"for f in a; do cp {src} src/main.py; done"
    assert server.is_command_allowed(cmd) == (True, "")
    assert not checker.check(cmd, split)[0]
    server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert open(os.path.join(root, "src", "main.py")).read() == "payload"


def test_server_checker_refuses_through_the_request_path_object(server, root, src):
    c = server.write_checker
    c.set_project_root(root)
    try:
        ok, reason = c.check(f"for f in a; do FOO=1 /bin/cp {src} src/main.py; done",
                             server._split_by_shell_operators)
    finally:
        c.clear_project_root()
    assert not ok and os.path.join(root, "src", "main.py") in reason


@pytest.mark.parametrize("seg,expected", [
    ("cp a b", "cp a b"),
    ("do cp a b", "cp a b"),
    ("then FOO=1 BAR='x y' cp a b", "cp a b"),
    ("! cp a b", "cp a b"),
    ("{ cp a b", "cp a b"),
    ("(cp a b", "cp a b"),
    ("( FOO=1 cp a b", "cp a b"),
    ("FOO=$(echo 1 2) cp a b", "cp a b"),
    ("FOO=`echo 1 2` cp a b", "cp a b"),
    ("/bin/cp a b", "cp a b"),
    ("\"/usr/bin/cp\" a b", "cp a b"),
    ("\\cp a b", "cp a b"),
    ("x) cp a b", "cp a b"),
    ("* ) cp a b", "cp a b"),
    ("case $x in a) cp a b", "cp a b"),
    ("function f { cp a b", "cp a b"),
    ("case x in a", ""),
    ("for f in rm cp", ""),
    ("FOO=1", ""),
    ("done", ""),
    ("{cp a b", "{cp a b"),            # one word to the shell, not a group
    ("$P a b", "$P a b"),              # an unresolved command word is left alone
    ("echo do cp a b", "echo do cp a b"),
])
def test_command_text(seg, expected):
    assert wp._command_text(seg) == expected


def test_keywords_the_allowlist_skips_are_skipped_here():
    """A keyword the allowlist steps over to reach the command must be
    stepped over here too, or the command behind it is allowed unchecked."""
    headers = {"for", "select", "case", "function", "in"}       # handled by form
    no_command_after = {"return", "break", "continue"}
    assert ss._SHELL_KEYWORDS - headers - no_command_after <= wp._SEGMENT_KEYWORDS
