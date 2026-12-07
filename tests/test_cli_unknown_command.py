"""Mistyped commands get a short, actionable error instead of a usage wall.

Reported transcript:
  ziya shodow --allow-control   -> 6-line server usage + "unrecognized arguments"
  ziya shadow help              -> started a shadow session that tried to exec
                                   ~/.local/bin/help, exit 127, journal removed
"""

import sys
from unittest.mock import patch

import pytest


# -- helper in app.cli_commands ---------------------------------------------

def test_typo_suggests_closest_command():
    from app.cli_commands import unknown_command_message
    msg = unknown_command_message(["shodow", "--allow-control"])
    assert msg is not None
    assert "'shodow'" in msg
    assert "ziya shadow" in msg


def test_unrelated_word_lists_commands():
    from app.cli_commands import unknown_command_message, TOP_LEVEL_COMMANDS
    msg = unknown_command_message(["zzzzzz"])
    assert msg is not None and "'zzzzzz'" in msg
    for cmd in TOP_LEVEL_COMMANDS:
        assert cmd in msg


def test_flags_only_returns_none():
    from app.cli_commands import unknown_command_message
    assert unknown_command_message(["--bogus-flag"]) is None
    assert unknown_command_message([]) is None


# -- server-mode parser seam (app.main.parse_arguments) ---------------------

def test_server_parser_typo_is_one_line_hint(monkeypatch, capsys):
    from app import main as ziya_main
    monkeypatch.setattr(sys, "argv", ["ziya", "shodow", "--allow-control"])
    with pytest.raises(SystemExit) as exc:
        ziya_main.parse_arguments()
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "Did you mean 'ziya shadow'?" in err
    assert "usage:" not in err


def test_server_parser_unknown_flag_still_argparse_error(monkeypatch, capsys):
    from app import main as ziya_main
    monkeypatch.setattr(sys, "argv", ["ziya", "--bogus-flag"])
    with pytest.raises(SystemExit) as exc:
        ziya_main.parse_arguments()
    assert exc.value.code == 2
    assert "unrecognized arguments: --bogus-flag" in capsys.readouterr().err


def test_server_parser_valid_args_still_parse(monkeypatch):
    from app import main as ziya_main
    monkeypatch.setattr(sys, "argv", ["ziya", "--port", "1234"])
    args = ziya_main.parse_arguments()
    assert args.port == 1234


# -- unknown option on a subcommand: the SUBCOMMAND's usage, not the root's --
#
# Reported transcript:
#   ziya shadow --allow-remote  -> "usage: ziya [-h] {chat,ask,...} ..." +
#                                  "unrecognized arguments" — the root usage,
#                                  which lists no shadow options at all
#   ziya -h shadow              -> started a shadow session (the -h was
#                                  silently dropped by the argv pre-processor)

def _run_cli_main(monkeypatch, argv):
    from app import cli
    monkeypatch.setattr(sys, "argv", ["ziya", *argv])
    with patch("app.shadow.pty_host.run_interactive", return_value=0) as run, \
         pytest.raises(SystemExit) as exc:
        cli.main()
    return exc.value.code, run


def test_unknown_subcommand_option_shows_subcommand_usage(monkeypatch, capsys):
    code, run = _run_cli_main(monkeypatch, ["shadow", "--allow-remote-control"])
    run.assert_not_called()
    assert code == 2
    err = capsys.readouterr().err
    assert "usage: ziya shadow" in err
    assert "--allow-control" in err              # the options are listed
    assert "unrecognized arguments: --allow-remote-control" in err
    assert "Did you mean --allow-control?" in err
    assert "{chat,ask" not in err                # not the root parser's usage


def test_help_before_command_prints_help_not_session(monkeypatch, capsys):
    code, run = _run_cli_main(monkeypatch, ["-h", "shadow"])
    run.assert_not_called()
    assert code == 0
    out = capsys.readouterr().out
    assert "usage: ziya shadow" in out
    assert "--allow-control" in out


def test_flags_before_command_still_move_after_it():
    from app.cli import _reorder_argv
    assert _reorder_argv(["--profile", "x", "chat", "src/"]) == \
        ["chat", "src/", "--profile", "x"]
    # Nothing before the command is dropped any more, whatever it looks like.
    assert _reorder_argv(["-m", "haiku", "ask", "q"]) == ["ask", "q", "-m", "haiku"]
    assert _reorder_argv(["ask", "q"]) == ["ask", "q"]


# -- ziya shadow: unresolvable command never starts a session ---------------

def _shadow_args(argv):
    from app.cli import create_parser
    return create_parser().parse_args(["shadow", *argv])


def test_shadow_help_word_prints_help(capsys):
    from app.cli import cmd_shadow
    args = _shadow_args(["help"])
    with patch("shutil.which", return_value=None), \
         patch("app.shadow.pty_host.run_interactive") as run:
        cmd_shadow(args)
    run.assert_not_called()
    out = capsys.readouterr().out
    assert "--allow-control" in out


def test_shadow_bare_option_name_hints_flag(capsys):
    from app.cli import cmd_shadow
    args = _shadow_args(["allow-control"])
    with patch("shutil.which", return_value=None), \
         patch("app.shadow.pty_host.run_interactive") as run, \
         pytest.raises(SystemExit) as exc:
        cmd_shadow(args)
    run.assert_not_called()
    assert exc.value.code == 127
    assert "--allow-control" in capsys.readouterr().err


def test_shadow_missing_command_not_found(capsys):
    from app.cli import cmd_shadow
    args = _shadow_args(["definitely-not-a-command-xyz"])
    with patch("app.shadow.pty_host.run_interactive") as run, \
         pytest.raises(SystemExit) as exc:
        cmd_shadow(args)
    run.assert_not_called()
    assert exc.value.code == 127
    assert "command not found: definitely-not-a-command-xyz" in capsys.readouterr().err


def test_shadow_resolvable_command_still_runs():
    from app.cli import cmd_shadow
    args = _shadow_args(["--allow-control", "gated", "true"])
    with patch("app.shadow.pty_host.run_interactive", return_value=0) as run, \
         pytest.raises(SystemExit) as exc:
        cmd_shadow(args)
    assert exc.value.code == 0
    run.assert_called_once()
    assert run.call_args[0][0] == ["true"]
    assert run.call_args.kwargs["control_ceiling"] == "gated"


# -- a command written as an option: ziya --shadow ... ----------------------
#
# Reported transcript (all answered by the SERVER parser, which has no
# --shadow and knows nothing about shadow's options):
#   ziya --shadow --help                         -> the server's --help
#   ziya --shadow help                           -> "unknown command 'help'"
#   ziya --shadow --allow-remote-control help    -> "unknown command 'help'"
#   ziya --shadow --allow-remote-control         -> server usage + "unrecognized"

def test_command_flag_is_rewritten_to_the_command():
    from app.cli_commands import command_flag_to_word
    assert command_flag_to_word(["--shadow", "--help"]) == ["shadow", "--help"]
    assert command_flag_to_word(["--profile", "x", "--chat"]) == ["--profile", "x", "chat"]
    # Only the first one: the rest is for the command's own parser to judge.
    assert command_flag_to_word(["--shadow", "--jobs"]) == ["shadow", "--jobs"]


def test_command_flag_rewrite_leaves_other_invocations_alone():
    from app.cli_commands import command_flag_to_word
    # Server invocation, no command spelled either way.
    assert command_flag_to_word(["--port", "1234"]) == ["--port", "1234"]
    # A command word is present: --jobs belongs to the wrapped program.
    assert command_flag_to_word(["shadow", "--", "prog", "--jobs"]) == \
        ["shadow", "--", "prog", "--jobs"]
    # Nothing after the option terminator is an option.
    assert command_flag_to_word(["--", "--shadow"]) == ["--", "--shadow"]
    # The input list is not modified.
    argv = ["--shadow"]
    assert command_flag_to_word(argv) == ["shadow"] and argv == ["--shadow"]


def _run_ziya_main(monkeypatch, argv):
    """Run ``app.main.main()``, the dispatcher behind the ``ziya`` command."""
    import shutil
    from app import main as ziya_main
    # main() assigns these; setting them through monkeypatch restores them.
    monkeypatch.setenv("ZIYA_MODE", "chat")
    monkeypatch.setenv("ZIYA_LOG_LEVEL", "WARNING")
    monkeypatch.setattr(sys, "argv", ["ziya", *argv])
    real_which = shutil.which

    def which(name, *a, **kw):
        return None if name == "help" else real_which(name, *a, **kw)

    code = 0
    with patch("shutil.which", side_effect=which), \
         patch("app.shadow.pty_host.run_interactive", return_value=0) as run:
        try:
            ziya_main.main()
        except SystemExit as exc:
            code = exc.code or 0
    return code, run


@pytest.mark.parametrize("argv, expected_code, stream, also", [
    (["--shadow", "--help"], 0, "out", None),
    (["--shadow", "help"], 0, "out", None),
    (["--allow-control", "--shadow", "help"], 0, "out", None),
    (["--shadow", "--allow-remote-control", "help"], 2, "err",
     "Did you mean --allow-control?"),
    (["--shadow", "--allow-remote-control"], 2, "err",
     "Did you mean --allow-control?"),
    (["--allow-remote-control", "--shadow"], 2, "err",
     "Did you mean --allow-control?"),
])
def test_command_flag_reaches_the_shadow_help(monkeypatch, capsys, argv,
                                              expected_code, stream, also):
    code, run = _run_ziya_main(monkeypatch, argv)
    run.assert_not_called()
    captured = capsys.readouterr()
    text = getattr(captured, stream)
    assert "usage: ziya shadow" in text
    assert "--allow-control" in text
    if also:
        assert also in text
    assert code == expected_code
    everything = captured.out + captured.err
    assert "--port" not in everything            # not the server parser's help
    assert "unknown command" not in everything


def test_command_flag_with_valid_options_runs_the_command(monkeypatch):
    """Positive control: the rewritten argv is parsed as a shadow invocation."""
    code, run = _run_ziya_main(
        monkeypatch, ["--shadow", "--allow-control", "gated", "true"])
    assert code == 0
    run.assert_called_once()
    assert run.call_args[0][0] == ["true"]
    assert run.call_args.kwargs["control_ceiling"] == "gated"


def test_command_flag_selects_cli_mode_at_import():
    """app.main decides chat-vs-server mode while it is being imported."""
    import os
    import subprocess
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = {k: v for k, v in os.environ.items()
           if k not in ("ZIYA_MODE", "ZIYA_LOG_LEVEL")}
    code = ("import sys, os; sys.argv = ['ziya', '--shadow', '--help']; "
            "import app.main; "
            "print('MODE=' + os.environ.get('ZIYA_MODE', '') + "
            "' LOG=' + os.environ.get('ZIYA_LOG_LEVEL', ''))")
    proc = subprocess.run([sys.executable, "-c", code], cwd=root, env=env,
                          capture_output=True, text=True, timeout=50)
    assert "MODE=chat LOG=WARNING" in proc.stdout, proc.stdout + proc.stderr


def test_shadow_help_word_followed_by_options_prints_help(capsys):
    """``ziya shadow help --allow-control``: everything after ``help`` lands
    in the wrapped command, so the word is no longer alone."""
    from app.cli import cmd_shadow
    args = _shadow_args(["help", "--allow-control"])
    with patch("shutil.which", return_value=None), \
         patch("app.shadow.pty_host.run_interactive") as run:
        cmd_shadow(args)
    run.assert_not_called()
    out = capsys.readouterr().out
    assert "usage: ziya shadow" in out
    assert "--allow-control" in out
