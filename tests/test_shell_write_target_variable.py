"""Shell write policy: a write target held in a variable the command sets.

Refused in real use (2026-12-03)::

    D=~/netscan/.ziya/netscan/.../deep; mkdir -p $D && cp /tmp/a /tmp/b $D/ && ls $D
    -> WRITE BLOCKED: 'mkdir $D' blocked ... (resolves to /Users/x/netscan/$D)

The same command with the path written out ran.  The write checker judged
the text ``$D`` as a file name in the cwd.  That failed in both directions:
a variable naming a writable directory was refused, and one naming a
directory outside the policy was admitted whenever the text around it
looked writable (``D=../src; cp x .ziya/$D/a``).

``ShellServer._literal_command_vars`` already proved, for command words,
which variables hold one literal word at every read.  The checker now
writes those values into each segment before judging it.

It also reads a ``for`` loop variable as each of its words and an
environment variable the command does not set as its value.  What is still
an expansion after that has no value the checker can know.  A target that
STARTS with one is refused, because the expansion decides where the path is
rooted: ``cd .ziya && D=/proj/src && cp x $D/a`` used to pass as the text
``.ziya/$D/a``.  Later in a path (``.ziya/out_$(date +%s).txt``) it is
judged as text, as before.
"""
import os

import pytest

from app.config.write_policy import WritePolicyManager
from app.mcp_servers import shell_server as ss
from app.mcp_servers import write_policy as wp
from app.mcp_servers.shell_server import ShellServer, _substitute_literal_vars
from app.mcp_servers.write_policy import ShellWriteChecker


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


@pytest.fixture
def root(home):
    proj = home / "proj"
    (proj / ".ziya").mkdir(parents=True)
    (proj / "src").mkdir()
    return str(proj)


@pytest.fixture
def src(home):
    f = home / "payload.txt"
    f.write_text("payload")
    return str(f)


@pytest.fixture(scope="module")
def server():
    return ShellServer()


@pytest.fixture
def split(server):
    return server._split_by_shell_operators


@pytest.fixture
def checker(server, root):
    pm = WritePolicyManager()
    pm.load_for_project("test-project", root)
    # Only the project's .ziya/ is writable, wherever pytest put tmp_path.
    pm._policy["safe_write_paths"] = [".ziya/"]
    pm._policy["allowed_write_patterns"] = []
    c = ShellWriteChecker(pm)
    # The hooks ShellServer.__init__ wires onto its own checker.
    c.subst_fn = server.write_checker.subst_fn
    c.vars_fn = getattr(server.write_checker, "vars_fn", None)
    c.expand_fn = getattr(server.write_checker, "expand_fn", None)
    c.mark_fn = getattr(server.write_checker, "mark_fn", None)
    c.set_project_root(root)
    try:
        yield c
    finally:
        c.clear_project_root()


def _files(root):
    out = set()
    for d, _dirs, names in os.walk(root):
        out.update(os.path.join(d, n) for n in names)
    return out


# ── allowed, and the file lands where the checker judged ────────────────

ALLOWED = [
    # The reported command.
    "D=~/proj/.ziya/deep; mkdir -p $D && cp {src} $D/ && ls $D | tr '\\n' ' '",
    "D={root}/.ziya/deep; mkdir -p $D && cp {src} $D/out.txt",
    'D=.ziya/deep; mkdir -p ${{D}} && cp {src} "$D/out.txt"',
    "D={root}/.ziya; echo hi > $D/out.txt",
    "B=~/proj/.ziya; D=$B/deep; mkdir -p $D && cp {src} ${{D}}/out.txt",
    "D={root}/.ziya; cd $D && cp {src} out.txt",
    "D={root}/.ziya; cp $(echo {src}) $D/out.txt",
    "D={root}/.ziya; echo $(cp {src} $D/out.txt)",
    # Compound: runs through sh -c rather than the orchestrator.
    "D={root}/.ziya; for f in a b; do true; cp {src} $D/$f.txt; done",
]


@pytest.mark.parametrize("template", ALLOWED)
def test_literal_variable_target_is_allowed_and_lands_there(
        template, checker, server, split, root, src):
    cmd = template.format(root=root, src=src)
    assert checker.check(cmd, split) == (True, "")
    assert server.is_command_allowed(cmd) == (True, "")
    before = _files(root)
    result = server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert result.returncode == 0, result.stderr
    created = _files(root) - before
    assert created, cmd
    ziya = os.path.join(root, ".ziya") + os.sep
    assert all(p.startswith(ziya) for p in created), created


def test_server_checker_is_wired(server, root, src):
    """The checker the request path and job_start use resolves ``$D`` itself."""
    c = server.write_checker
    c.set_project_root(root)
    try:
        allowed = c.check(f"D={root}/.ziya/deep; mkdir -p $D", server._split_by_shell_operators)
        refused = c.check(f"D={root}/src/deep; mkdir -p $D", server._split_by_shell_operators)
    finally:
        c.clear_project_root()
    assert allowed == (True, "")
    assert not refused[0] and os.path.join(root, "src", "deep") in refused[1]


# ── refused: the variable names a path outside the policy ───────────────

def test_variable_cannot_carry_a_target_out_of_a_writable_prefix(
        checker, server, split, root, src):
    cmd = f"D=../src; cp {src} .ziya/$D/evil.txt"
    ok, reason = checker.check(cmd, split)
    landed = os.path.join(root, "src", "evil.txt")
    assert not ok and landed in reason
    # The refusal names where the executor would have put it.
    server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert os.path.exists(landed)


def test_absolute_value_is_not_read_as_relative_to_a_writable_cwd(checker, split, root, src):
    ok, reason = checker.check(f"D={root}/src; cd .ziya; cp {src} $D/evil.txt", split)
    assert not ok and os.path.join(root, "src", "evil.txt") in reason
    # Same shape, value inside the policy.
    assert checker.check(f"D={root}/.ziya; cd .ziya; cp {src} $D/ok.txt", split) == (True, "")


def test_denial_names_the_path_not_the_variable(checker, split, root):
    ok, reason = checker.check(f"D={root}/src; mkdir -p $D/new", split)
    assert not ok
    assert f"'mkdir {root}/src/new'" in reason
    assert "'src/' under Additional Safe Write Paths" in reason
    assert "$D" not in reason


# ── not resolved: the value is not certain, so it is not guessed ────────

@pytest.mark.parametrize("template", [
    "false && D={root}/.ziya/x; mkdir -p $D",          # assignment may be skipped
    "D={root}/.ziya/x; D={root}/src; mkdir -p $D",     # assigned twice
    "D={root}/.ziya/x; read D; mkdir -p $D",           # rewritten by a builtin
    "mkdir -p $D; D={root}/.ziya/x",                   # read before it is set
    'D="~/proj/.ziya/x"; mkdir -p $D',                 # quoted tilde is not home
    "true && HOME={root}/src; D=~/proj/.ziya/x; mkdir -p $D",  # ~ may not be the real home
    "D=~other/x; mkdir -p $D",
])
def test_uncertain_variable_is_not_guessed(template, checker, split, root, monkeypatch):
    monkeypatch.delenv("D", raising=False)
    # Control: the certain form of the same write is allowed.
    assert checker.check(f"D={root}/.ziya/x; mkdir -p $D", split) == (True, "")
    ok, reason = checker.check(template.format(root=root), split)
    assert not ok
    assert "'mkdir $D' blocked. The path starts with $D, whose value is not known" in reason
    assert "D=<path>;" in reason
    # The hint to add '$D' to the project settings is gone.
    assert "Project Settings" not in reason


def test_single_quoted_dollar_is_a_file_name(checker, server, split, root, src):
    ok, reason = checker.check(f"D={root}/.ziya/x; mkdir -p '$D'", split)
    assert not ok and os.path.join(root, "$D") in reason
    cmd = f"cd .ziya; cp {src} '$D'"
    assert checker.check(cmd, split) == (True, "")
    server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert os.path.exists(os.path.join(root, ".ziya", "$D"))


def test_heredoc_body_before_the_assignment_does_not_get_the_value(checker, split, root, src):
    body_first = f"cat <<EOF\n$(cp {src} $D/x.txt)\nEOF\nD={root}/.ziya"
    ok, reason = checker.check(body_first, split)
    assert not ok and "$D/x.txt" in reason


# ── the two pieces ──────────────────────────────────────────────────────

def test_substitution_follows_shell_quoting():
    v = {"D": "/v"}
    assert _substitute_literal_vars(
        'cp a $D/x ${D} "$D" \'$D\' \\$D $Dx $$D ${D:-y}', v
    ) == 'cp a /v/x /v "/v" \'$D\' \\$D $Dx $$D ${D:-y}'
    # A single quote inside double quotes is text; the reference expands.
    assert _substitute_literal_vars('echo "it\'s $D"', v) == 'echo "it\'s /v"'
    # Substitution bodies are left for the caller; text after one is not.
    assert _substitute_literal_vars('echo "$(cp a \'$D\')" $D', v) == 'echo "$(cp a \'$D\')" /v'
    assert _substitute_literal_vars("echo $D", {}) == "echo $D"


def test_literal_vars_for_paths(server, home):
    lit = lambda cmd, **kw: server._literal_command_vars(cmd, **kw)
    h = str(home)
    assert lit("D=~/x; mkdir $D", paths=True) == {"D": h + "/x"}
    assert lit("D=~; ls $D", paths=True) == {"D": h}
    # Command words keep the stricter rule.
    assert lit("D=~/x; mkdir $D") == {}
    assert lit("D=~other/x; ls $D", paths=True) == {}
    assert lit("D=/a:~/b; ls $D", paths=True) == {}
    assert lit('D=~"/x"; ls $D', paths=True) == {}
    # Chained values, in either mode.
    assert lit('A=/a; B=$A/b; C="${B}/c"; ls $C') == {"A": "/a", "B": "/a/b", "C": "/a/b/c"}
    assert lit("A=/a; B='$A/b'; ls $B") == {"A": "/a"}
    # A dropped name takes the names that read it with it.
    assert lit("A=/a; A=/z; B=$A/b; ls $B") == {}
    assert lit("A=/a; B=$A/b; A=/z; ls $B") == {}


# ── a target that starts with an expansion nobody can resolve ───────────

def test_unresolved_variable_cannot_root_a_target_in_a_writable_cwd(
        checker, server, split, root, src, monkeypatch):
    monkeypatch.delenv("D", raising=False)
    cmd = f"cd .ziya && D={root}/src && cp {src} $D/evil.txt"
    ok, reason = checker.check(cmd, split)
    assert not ok
    assert "'cp $D/evil.txt' blocked. The path starts with $D" in reason
    # It was judged as the text .ziya/$D/evil.txt; this is where it goes.
    assert server.is_command_allowed(cmd) == (True, "")
    server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert os.path.exists(os.path.join(root, "src", "evil.txt"))


@pytest.mark.parametrize("body,shown", [
    ("cp {src} $ZZ_UNSET/x", "'cp $ZZ_UNSET/x' blocked"),
    ("echo hi > $ZZ_UNSET", "Redirection to '$ZZ_UNSET' blocked"),
    ("sed -i s/a/b/ $ZZ_UNSET", "targeting '$ZZ_UNSET' is not allowed"),
    ('rm "$1"', "'rm $1' blocked"),
    ("cp {src} ${{ZZ_UNSET:-/etc}}/x", "'cp $ZZ_UNSET/x' blocked"),
    ("cp {src} $(echo {root}/src)/evil.txt", "'cp $(...)/evil.txt' blocked"),
    ("cp {src} `echo {root}/src`/evil.txt", "'cp $(...)/evil.txt' blocked"),
    ("for f in a; do FOO=1 cp {src} $ZZ_UNSET/x; done", "'cp $ZZ_UNSET/x' blocked"),
])
def test_target_starting_with_an_unknown_expansion_is_refused(
        body, shown, checker, split, root, src, monkeypatch):
    monkeypatch.delenv("ZZ_UNSET", raising=False)
    # In a writable cwd, where the text of any relative target looks fine.
    assert checker.check(f"cd .ziya; cp {src} x.txt", split) == (True, "")
    ok, reason = checker.check("cd .ziya; " + body.format(src=src, root=root), split)
    assert not ok
    assert shown in reason
    assert "not known when the command is checked" in reason
    assert "Project Settings" not in reason


@pytest.mark.parametrize("template", [
    "cp {src} .ziya/out_$(echo 7).txt",
    "echo hi > .ziya/log.$$",
    "n=$(basename {src}); cp {src} .ziya/$n",
    "for f in a b; do cp {src} .ziya/$f.txt; done",
])
def test_expansion_after_a_literal_directory_is_still_allowed(
        template, checker, server, split, root, src):
    cmd = template.format(src=src)
    assert checker.check(cmd, split) == (True, "")
    assert server.is_command_allowed(cmd) == (True, "")
    before = _files(root)
    result = server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert result.returncode == 0, result.stderr
    created = _files(root) - before
    assert created and all(p.startswith(os.path.join(root, ".ziya") + os.sep) for p in created)


# ── for loop variables ──────────────────────────────────────────────────

def test_loop_variable_is_read_as_each_word(checker, server, split, root):
    cmd = "for d in .ziya/a .ziya/b; do mkdir -p $d; done"
    assert checker.check(cmd, split) == (True, "")
    assert server._execute_pipeline(cmd, timeout=20, cwd=root).returncode == 0
    assert os.path.isdir(os.path.join(root, ".ziya", "a"))
    assert os.path.isdir(os.path.join(root, ".ziya", "b"))
    # One word outside the policy refuses the loop, naming that path.
    ok, reason = checker.check("for d in .ziya/a src/b; do mkdir -p $d; done", split)
    assert not ok and "'mkdir src/b' blocked" in reason
    assert os.path.join(root, "src", "b") in reason


def test_loop_word_cannot_carry_a_target_out_of_a_writable_prefix(
        checker, server, split, root, src):
    cmd = f"for f in ok.txt ../src/evil.txt; do cp {src} .ziya/$f; done"
    ok, reason = checker.check(cmd, split)
    landed = os.path.join(root, "src", "evil.txt")
    assert not ok and landed in reason
    server._execute_pipeline(cmd, timeout=20, cwd=root)
    assert os.path.exists(landed)


def test_glob_loop_word_is_judged_as_the_glob(checker, server, split, root):
    open(os.path.join(root, ".ziya", "old.txt"), "w").close()
    cmd = "for f in .ziya/*.txt; do rm $f; done"
    assert checker.check(cmd, split) == (True, "")
    assert server._execute_pipeline(cmd, timeout=20, cwd=root).returncode == 0
    assert not os.path.exists(os.path.join(root, ".ziya", "old.txt"))
    ok, reason = checker.check("for f in src/*.txt; do rm $f; done", split)
    assert not ok and "'rm src/*.txt' blocked" in reason


@pytest.mark.parametrize("cmd", [
    "for d in .ziya/a; do true; done; mkdir -p $d",                      # after the loop
    "for d in .ziya/a; do true; done | cat; mkdir -p $d",                # unset: ran in a subshell
    "for a in .ziya/x; do for d in y; do mkdir -p $d; done; done",       # more than one loop
    "for d in $(echo .ziya/a); do mkdir -p $d; done",                    # words not literal
    "for d in .ziya/a; do d=src; mkdir -p $d; done",                     # reassigned in the body
    "while read d; do mkdir -p $d; done < /dev/null",
])
def test_loop_variable_that_is_not_certain_is_not_resolved(cmd, checker, split, monkeypatch):
    monkeypatch.delenv("d", raising=False)
    assert checker.check("for d in .ziya/a; do mkdir -p $d; done", split) == (True, "")
    ok, reason = checker.check(cmd, split)
    assert not ok and "The path starts with $d, whose value is not known" in reason


# ── environment variables ───────────────────────────────────────────────

def test_environment_variable_is_read_as_its_value(checker, server, split, root, src, home):
    cmd = f"mkdir -p $HOME/proj/.ziya/deep && cp {src} ${{HOME}}/proj/.ziya/deep/"
    assert checker.check(cmd, split) == (True, "")
    assert server._execute_pipeline(cmd, timeout=20, cwd=root).returncode == 0
    assert os.path.exists(os.path.join(root, ".ziya", "deep", "payload.txt"))

    ok, reason = checker.check(f"cp {src} $HOME/proj/src/evil.txt", split)
    assert not ok and f"'cp {root}/src/evil.txt' blocked" in reason
    # ``cd $HOME`` is now a known directory, and it is not the project.
    ok, reason = checker.check(f"cd $HOME && cp {src} .ziya/x", split)
    assert not ok and os.path.join(str(home), ".ziya", "x") in reason
    # Set by the command in a way that may not run: not the environment's value.
    ok, reason = checker.check(f"true && HOME={root}/.ziya; mkdir -p $HOME/x", split)
    assert not ok and "The path starts with $HOME, whose value is not known" in reason


def test_a_job_is_judged_with_the_environment_it_will_run_in(monkeypatch):
    monkeypatch.delenv("ZZ_OUT", raising=False)
    job_server = ShellServer(env=dict(os.environ, ZZ_OUT="/zz/out"))
    assert job_server._write_target_vars("mkdir -p $ZZ_OUT/x") == {"ZZ_OUT": ["/zz/out"]}
    # The executor sets PWD for each segment; its value here is not the command's.
    assert job_server._write_target_vars("cp a $PWD/x $OLDPWD/y") == {}


# ── the pieces ──────────────────────────────────────────────────────────

def test_marking_follows_shell_quoting():
    o, c = wp.UNRESOLVED_OPEN, wp.UNRESOLVED_CLOSE
    mark = ss._mark_unresolved_expansions
    assert mark('cp a $D/x "${E:-y}" \'$F\' \\$G $$ $? $1 $(ls x y) `ls z`') == (
        f'cp a {o}D{c}/x "{o}E{c}" \'$F\' \\$G $$ $? {o}1{c} {o}{c} {o}{c}')
    assert mark("echo plain 'text'") == "echo plain 'text'"
    assert wp._show(f"cp {o}D{c}/x {o}{c}/y") == "cp $D/x $(...)/y"
    # A marked word is one word to the tokenizer, whatever the expansion held.
    assert len(wp._tokenize(mark('rm "$(ls x y)/a b" $Z'))) == 3


def test_write_target_vars(server, home, monkeypatch):
    for name in ("d", "ZZ_UNSET"):
        monkeypatch.delenv(name, raising=False)
    v = server._write_target_vars
    h = str(home)
    assert v('for d in a "b" ~/x *.txt; do ls $d; done') == {"d": ["a", "b", h + "/x", "*.txt"]}
    # A word naming the variable is data, not a use of it.
    assert v("for d in /tmp/d /tmp/e; do ls ${d}; done") == {"d": ["/tmp/d", "/tmp/e"]}
    assert v("for d in a 'b c'; do ls $d; done") == {}
    assert v("for d in a; do ls $d; done; ls $d") == {}
    assert v("for d in a; do for e in b; do ls $d $e; done; done") == {}
    assert v("for d in a; do ls ${d%x}; done") == {}
    assert v("ls $HOME ${HOME}/x") == {"HOME": [h]}
    assert v("HOME=/x; ls $HOME") == {"HOME": ["/x"]}
    assert v("true && HOME=/x; ls $HOME") == {}
    assert v("ls $PWD $PATH $ZZ_UNSET $1") == {}
    assert v("D=/a; for d in x y; do ls $D/$d $HOME; done") == {
        "D": ["/a"], "d": ["x", "y"], "HOME": [h]}
