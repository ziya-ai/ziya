"""
The startup banner's install command must actually install what it lists.

2026-11-19: the only missing extra was ziya:// links (``--links``), which the
bare / --all run then left out.  The banner said "Install everything with:
ziya-install-extras"; the user ran exactly that and got "Nothing to do" while
the gap remained.  Two fixes, both pinned here:

  * --all is all: the bare run registers the ziya:// handler when it is
    missing (and reports it, without re-registering, when it is present);
  * should an extra ever again be left out of the default run, the banner
    names its flag (keeping ``--all`` when default extras are missing too,
    since a handler flag alone skips the default run), and the bare run says
    what it skipped.
"""
from __future__ import annotations

import dataclasses
from unittest.mock import patch

import pytest

from app.utils import extras_registry as er
from app.utils import install_extras as ie
from app.utils import optional_features as of


@pytest.fixture
def only_missing(monkeypatch):
    def _set(*keys, non_default=()):
        monkeypatch.setattr(er.Extra, "missing",
                            lambda self: f"{self.key} bits" if self.key in keys else None)
        monkeypatch.setattr(er.Extra, "blocked", lambda self: None)
        monkeypatch.setattr(er.Extra, "supported", lambda self: True)
        monkeypatch.setattr(er, "_runs", {})
        if non_default:
            reg = [dataclasses.replace(x, default_in_all=False) if x.key in non_default else x
                   for x in er.REGISTRY]
            monkeypatch.setattr(er, "REGISTRY", reg)       # banner reads it at call time
            monkeypatch.setattr(ie, "_REGISTRY", reg)
    return _set


def _cmd_line(lines):
    (line,) = [l for l in lines if "Install " in l and "with:" in l]
    return line


# -- --all is all ----------------------------------------------------------------

def test_bare_run_registers_missing_links_and_runs_the_rest(only_missing):
    only_missing("links")
    with patch("app.utils.protocol_handler.register", return_value=0) as reg, \
         patch.object(ie, "_record_installed"), \
         patch.object(ie, "_run_pip_and_script", return_value=0) as rest:
        assert ie.run([]) == 0
    reg.assert_called_once_with(None, dry_run=False)
    rest.assert_called_once_with([])


def test_all_dry_run_plans_links_without_registering(only_missing):
    only_missing("links")
    with patch("app.utils.protocol_handler.register", return_value=0) as reg, \
         patch.object(ie, "_run_pip_and_script", return_value=0) as rest:
        ie.run(["--all", "--dry-run"])
    reg.assert_called_once_with(None, dry_run=True)
    rest.assert_called_once_with(["--all", "--dry-run"])


def test_bare_run_leaves_a_registered_handler_alone(only_missing, capsys):
    only_missing()  # links registered
    with patch("app.utils.protocol_handler.register") as reg, \
         patch.object(ie, "_run_pip_and_script", return_value=0) as rest:
        ie.run([])
    reg.assert_not_called()
    rest.assert_called_once_with([])
    assert "ok already installed: --links" in capsys.readouterr().out


def test_named_target_run_does_not_register_links(only_missing):
    only_missing("links")
    with patch("app.utils.protocol_handler.register") as reg, \
         patch.object(ie, "_run_pip_and_script", return_value=0) as rest:
        ie.run(["--data"])
    reg.assert_not_called()
    rest.assert_called_once_with(["--data"])


def test_banner_for_missing_links_is_the_command_that_installs_it(only_missing):
    only_missing("links")
    line = _cmd_line(of.missing_feature_lines())
    assert f"{of.INSTALL_CMD} --links" in line


def test_banner_bare_command_when_only_default_extras_missing(only_missing):
    only_missing("links", "data")
    line = _cmd_line(of.missing_feature_lines())
    assert line.strip().endswith(f"with:  {of.INSTALL_CMD}"), line


# -- the guard for an extra left out of the default run ---------------------------

def test_lone_non_default_extra_names_its_flag(only_missing):
    only_missing("links", non_default=("links",))
    line = _cmd_line(of.missing_feature_lines())
    assert f"{of.INSTALL_CMD} --links" in line
    assert "everything" not in line


def test_mixed_keeps_all_and_names_the_non_default(only_missing):
    only_missing("links", "data", non_default=("links",))
    line = _cmd_line(of.missing_feature_lines())
    assert line.strip().endswith(f"{of.INSTALL_CMD} --all --links"), line


def test_mixed_command_runs_both_paths():
    """``--all --links``: the handler registers once AND the default run happens."""
    with patch("app.utils.protocol_handler.register", return_value=0) as reg, \
         patch.object(ie, "_record_installed"), \
         patch.object(ie, "_run_pip_and_script", return_value=0) as rest:
        assert ie.run(["--all", "--links"]) == 0
    reg.assert_called_once()
    rest.assert_called_once_with(["--all"])


def test_bare_run_reports_skipped_non_default_extra(only_missing, capsys):
    only_missing("links", non_default=("links",))
    with patch("app.utils.protocol_handler.register") as reg, \
         patch.object(ie, "_run_pip_and_script", return_value=0):
        ie.run([])
    reg.assert_not_called()
    out = capsys.readouterr().out
    assert "Not part of the default run" in out
    assert "ziya-install-extras --links" in out


def test_bare_run_silent_when_nothing_skipped(only_missing, capsys):
    only_missing()
    with patch.object(ie, "_run_pip_and_script", return_value=0):
        ie.run([])
    assert "Not part of the default run" not in capsys.readouterr().out
