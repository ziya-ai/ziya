"""`ziya-install-extras --memory`: local memory embeddings as an optional extra.

onnxruntime was a hard dependency.  It has no sdist and no wheel for glibc
older than 2.27, Intel macOS on Python 3.14, or macOS 13 on Python 3.14, so
Ziya could not be installed there at all (2026-12-25).  It is now the
`memory` extra, installed by the default `ziya-install-extras` run where a
wheel exists and left out, with the reason, where none does.
"""
import re
import sys
from pathlib import Path

import pytest

from app.utils import extras_registry as er
from app.utils import install_extras as ie
from app.utils import local_embeddings as le
from app.utils import optional_features as of

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def calls(monkeypatch):
    """Record pip and script invocations; nothing is installed or recorded."""
    seen = {"pip": [], "script": []}

    class _R:
        returncode = 0

    monkeypatch.setattr(ie.subprocess, "run", lambda cmd, **k: seen["pip"].append(cmd) or _R())
    monkeypatch.setattr(ie, "_run_script", lambda args: seen["script"].append(list(args)) or 0)
    monkeypatch.setattr(ie, "_record_installed", lambda targets: None)
    monkeypatch.setattr(ie, "_default_handler_targets", lambda: [])
    monkeypatch.setattr(ie, "python_extra_installed", lambda t: False)
    monkeypatch.setattr(er.Extra, "missing", lambda self: f"{self.key} bits")
    return seen


def _block(monkeypatch, reason):
    monkeypatch.setattr(er.Extra, "blocked",
                        lambda self: reason if self.key == "memory" else None)


# -- the seam: registry, the module that imports them, pyproject --------------

def test_registry_probes_are_the_modules_local_embeddings_needs():
    x = er.BY_KEY["memory"]
    assert x.kind == "pip" and x.target == "--memory" and x.default_in_all
    assert tuple(x.probe_modules) == tuple(le.DEPENDENCY_MODULES)
    assert "--memory" in ie.PYTHON_EXTRAS


def test_pip_packages_match_the_pyproject_extra_and_are_optional_there():
    text = (ROOT / "pyproject.toml").read_text()
    m = re.search(r"^memory = \[(.*)\]", text, re.M)
    assert m, "pyproject.toml has no `memory` extra"
    declared = {p.strip().strip('"') for p in m.group(1).split(",")}
    ours = {re.split(r"[<>=]", p)[0] for p in er.BY_KEY["memory"].pip_packages}
    assert ours == declared
    # A hard requirement on any of them brings the uninstallable hosts back.
    dep = text.split("[tool.poetry.extras]")[0]
    for name in declared:
        block = re.search(rf"^{re.escape(name)} = (\[.*?^\]|\{{.*?\}}|\".*?\")", dep, re.M | re.S)
        assert block, name
        entries = re.findall(r"\{[^}]*\}", block.group(1))
        assert entries and all("optional = true" in e for e in entries), (name, block.group(1))


# -- where onnxruntime has no wheel -------------------------------------------

@pytest.mark.parametrize("kw, blocked", [
    (dict(platform="linux", machine="x86_64", python=(3, 12), libc=("glibc", "2.26")), True),
    (dict(platform="linux", machine="aarch64", python=(3, 10), libc=("glibc", "2.26")), True),
    (dict(platform="linux", machine="x86_64", python=(3, 12), libc=("glibc", "2.27")), False),
    (dict(platform="linux", machine="x86_64", python=(3, 14), libc=("glibc", "2.34")), False),
    (dict(platform="linux", machine="x86_64", python=(3, 12), libc=("", "")), False),   # musl: unknown
    (dict(platform="darwin", machine="x86_64", python=(3, 14), mac_version="15.1"), True),
    (dict(platform="darwin", machine="x86_64", python=(3, 13), mac_version="13.0"), False),
    (dict(platform="darwin", machine="arm64", python=(3, 14), mac_version="13.6"), True),
    (dict(platform="darwin", machine="arm64", python=(3, 14), mac_version="14.0"), False),
    (dict(platform="darwin", machine="arm64", python=(3, 13), mac_version="13.6"), False),
    (dict(platform="win32", machine="AMD64", python=(3, 14)), False),
])
def test_blocked_reason_follows_the_published_wheels(kw, blocked):
    why = er.onnxruntime_blocked_reason(**kw)
    assert bool(why) is blocked, (kw, why)
    if blocked:
        assert "keyword-only" in why


def test_registry_entry_uses_that_probe(monkeypatch):
    monkeypatch.setattr(er, "onnxruntime_blocked_reason", lambda: "no wheel here")
    assert er.BY_KEY["memory"].blocked() == "no wheel here"
    assert ie.blocked_reason("--memory") == "no wheel here"
    monkeypatch.setattr(er, "onnxruntime_blocked_reason", lambda: None)
    assert ie.blocked_reason("--memory") is None


# -- the installer -------------------------------------------------------------

def test_default_run_installs_memory_where_a_wheel_exists(calls, monkeypatch):
    _block(monkeypatch, None)
    assert ie.run([]) == 0
    assert len(calls["pip"]) == 1
    cmd = calls["pip"][0]
    assert cmd[:4] == [sys.executable, "-m", "pip", "install"]
    for pkg in er.BY_KEY["memory"].pip_packages:
        assert pkg in cmd


def test_default_run_leaves_memory_out_and_says_why_where_none_does(calls, monkeypatch, capsys):
    _block(monkeypatch, "no wheel for glibc 2.26")
    assert ie.run([]) == 0                                   # the rest still installs
    cmd = calls["pip"][0]
    assert "duckdb>=1.4" in cmd                              # positive: pip did run
    assert not any(p.startswith("onnxruntime") for p in cmd)
    out = capsys.readouterr().out
    assert "skipped --memory" in out and "no wheel for glibc 2.26" in out


def test_explicit_flag_on_a_blocked_host_fails_without_calling_pip(calls, monkeypatch, capsys):
    _block(monkeypatch, "no wheel for glibc 2.26")
    assert ie.run(["--memory"]) == 1
    assert calls["pip"] == [] and calls["script"] == []
    assert "cannot be installed here: no wheel for glibc 2.26" in capsys.readouterr().out


def test_explicit_flag_installs_only_memory(calls, monkeypatch):
    _block(monkeypatch, None)
    assert ie.run(["--memory"]) == 0
    assert calls["script"] == []
    assert calls["pip"] == [[sys.executable, "-m", "pip", "install",
                             *er.BY_KEY["memory"].pip_packages]]


# -- the banner ----------------------------------------------------------------

def test_banner_offers_memory_only_where_it_can_be_installed(monkeypatch):
    monkeypatch.setattr(er.Extra, "supported", lambda self: True)
    monkeypatch.setattr(er.Extra, "missing", lambda self: f"{self.key} bits")
    _block(monkeypatch, None)
    assert "--memory" in "\n".join(of.missing_feature_lines())
    _block(monkeypatch, "no wheel")
    joined = "\n".join(of.missing_feature_lines())
    assert "--memory" not in joined and "--data" in joined
