"""H6 (design/data-reuse-spec.md §0.4.3, §6.1-6.3): clean job environment,
per-owner cache directory, import-error hint, cache_status registration.

The scrub is tested row by row with constructed environments (this host
runs Ziya from its own interpreter, so ``ziya_private_prefix()`` is None
here and a venv prefix has to be constructed).  The job tests run the real
chain: JobStartTool -> JobManager.start -> policy.child_env -> wrapper.
"""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")


# ── fixtures ──────────────────────────────────────────────────────────────

@pytest.fixture
def proj(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(root))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "home").mkdir()
    from app.context import set_project_root
    set_project_root(str(root))
    import app.jobs.manager as mgr_mod
    import app.jobs.policy as pol_mod
    mgr_mod._MANAGER = None
    pol_mod._POLICY = pol_mod._ShellPolicy()
    yield root
    try:
        for st in mgr_mod.get_job_manager().list(str(root)):
            if st["state"] == "running":
                mgr_mod.get_job_manager().kill(st["job_id"])
    except Exception:  # noqa: BLE001
        pass


def _run(coro):
    return asyncio.get_event_loop_policy().new_event_loop().run_until_complete(coro)


def _tool(cls, **kw):
    from app.mcp.tools import job_tools
    return _run(getattr(job_tools, cls)().execute(**kw))


def _probe(result):
    page = _tool("JobReadTool", job_id=result["job_id"], max_records=500)
    out = "".join(r.get("text", "") for r in page["records"] if r.get("t") == "output")
    probes = [l[len("PROBE="):] for l in out.splitlines() if l.startswith("PROBE=")]
    assert len(probes) == 1, out
    return json.loads(probes[0])


PROBE_CMD = (
    "python3 -c 'import json, os, sys; print(\"PROBE=\" + json.dumps({"
    "\"sys_path\": sys.path, \"pythonpath\": os.environ.get(\"PYTHONPATH\"), "
    "\"path\": os.environ.get(\"PATH\"), \"venv\": os.environ.get(\"VIRTUAL_ENV\"), "
    "\"job_id\": os.environ.get(\"ZIYA_JOB_ID\"), \"cache_dir\": os.environ.get(\"ZIYA_CACHE_DIR\"), "
    "\"cache_owner\": os.environ.get(\"ZIYA_CACHE_OWNER\"), "
    "\"sink\": os.environ.get(\"ZIYA_DATA_SINK\")}))'"
)


# ── scrub_child_env, row by row ───────────────────────────────────────────

def _dirs(tmp_path):
    R = tmp_path / "ziya_pkg"
    P = tmp_path / "ziya_venv"
    user = tmp_path / "user_libs"
    for d in (R, P / "bin", user, R / "app"):
        d.mkdir(parents=True, exist_ok=True)
    return str(R.resolve()), str(P.resolve()), str(user.resolve())


def test_prefix_none_leaves_path_and_venv_and_strips_only_pkg_root(tmp_path):
    from app.jobs.policy import scrub_child_env
    R, P, user = _dirs(tmp_path)
    env = {"PATH": os.pathsep.join([P + "/bin", "/usr/bin", "/bin"]),
           "VIRTUAL_ENV": P, "PYTHONHOME": P, "__PYVENV_LAUNCHER__": "x",
           "PYTHONPATH": os.pathsep.join([R, user, os.path.join(R, "app")]),
           "OTHER": "keep"}
    before = dict(env)
    out = scrub_child_env(env, prefix=None, pkg_root=R)
    # PATH / VIRTUAL_ENV / PYTHONHOME / launcher byte-identical with no private prefix
    for k in ("PATH", "VIRTUAL_ENV", "PYTHONHOME", "__PYVENV_LAUNCHER__", "OTHER"):
        assert out[k] == before[k]
    # ...while PYTHONPATH loses exactly the entries under R
    assert out["PYTHONPATH"] == user
    assert env == before  # pure


def test_pythonpath_removed_when_only_pkg_root_and_untouched_when_nothing_to_drop(tmp_path):
    from app.jobs.policy import scrub_child_env
    R, P, user = _dirs(tmp_path)
    assert "PYTHONPATH" not in scrub_child_env({"PYTHONPATH": R, "A": "1"}, prefix=None, pkg_root=R)
    assert scrub_child_env({"PYTHONPATH": R, "A": "1"}, prefix=None, pkg_root=R)["A"] == "1"
    # Nothing to drop: byte-identical, including an empty value and empty entries.
    assert scrub_child_env({"PYTHONPATH": ""}, prefix=None, pkg_root=R) == {"PYTHONPATH": ""}
    odd = os.pathsep + user + os.pathsep
    assert scrub_child_env({"PYTHONPATH": odd}, prefix=P, pkg_root=R)["PYTHONPATH"] == odd
    assert scrub_child_env({}, prefix=P, pkg_root=R) == {}


def test_venv_prefix_moves_bin_to_end_and_drops_venv_keys_under_prefix(tmp_path):
    from app.jobs.policy import scrub_child_env
    R, P, user = _dirs(tmp_path)
    pbin = os.path.join(P, "bin")
    env = {"PATH": os.pathsep.join([pbin, "/usr/bin", "/bin"]),
           "VIRTUAL_ENV": P, "PYTHONHOME": P, "__PYVENV_LAUNCHER__": sys.executable,
           "PYTHONPATH": os.pathsep.join([os.path.join(P, "lib", "site-packages"), user, R]),
           "HOME": "/home/x"}
    out = scrub_child_env(env, prefix=P, pkg_root=R)
    assert out["PATH"].split(os.pathsep) == ["/usr/bin", "/bin", pbin]
    assert "VIRTUAL_ENV" not in out and "PYTHONHOME" not in out
    assert "__PYVENV_LAUNCHER__" not in out
    assert out["PYTHONPATH"] == user           # user entry outside both survives
    assert out["HOME"] == "/home/x"


def test_venv_keys_outside_prefix_survive(tmp_path):
    from app.jobs.policy import scrub_child_env
    R, P, user = _dirs(tmp_path)
    users_venv = str((tmp_path / "users_own_venv").resolve())
    env = {"VIRTUAL_ENV": users_venv, "PATH": os.pathsep.join([users_venv + "/bin", P + "/bin"])}
    out = scrub_child_env(env, prefix=P, pkg_root=R)
    assert out["VIRTUAL_ENV"] == users_venv
    assert out["PATH"].split(os.pathsep) == [users_venv + "/bin", P + "/bin"]


def test_ziya_private_prefix_rules(tmp_path):
    from app.jobs.policy import ziya_private_prefix
    base = str(tmp_path / "base")
    venv = str(tmp_path / "venv")
    assert ziya_private_prefix(base, base) is None
    assert ziya_private_prefix(venv, base) == os.path.realpath(venv)
    tool = str(tmp_path / "x" / ".toolbox" / "tools" / "ziya")
    assert ziya_private_prefix(tool, tool) == os.path.realpath(tool)
    pipx = str(tmp_path / "pipx" / "venvs" / "ziya")
    assert ziya_private_prefix(pipx, pipx) == os.path.realpath(pipx)
    # Default: this process's own interpreter.
    expected = None if os.path.realpath(sys.prefix) == os.path.realpath(sys.base_prefix) else os.path.realpath(sys.prefix)
    if expected is None and any(m in os.path.realpath(sys.prefix) + "/" for m in ("/.toolbox/tools/", "/pipx/venvs/", "/uv/tools/")):
        expected = os.path.realpath(sys.prefix)
    assert ziya_private_prefix() == expected


# ── real jobs ─────────────────────────────────────────────────────────────

def test_real_job_has_no_pkg_root_on_sys_path_and_has_cache_env(proj, monkeypatch, tmp_path):
    from app.jobs.policy import ziya_package_root
    R = ziya_package_root()
    user = str((tmp_path / "user libs").resolve())
    os.makedirs(user)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([R, user]))
    r = _tool("JobStartTool", command=PROBE_CMD, wait_s=20, conversation_id="conv-env-1")
    assert r["ok"] is True and r["exit_code"] == 0, r
    p = _probe(r)
    on_path = [os.path.realpath(x) for x in p["sys_path"] if x]
    assert R not in on_path
    assert user in on_path                      # the user's entry survived
    # Once slice D of design/dataset-reuse.md is applied, a directory that
    # holds only ziya_dataset_client.py follows it; nothing else of Ziya's.
    import inspect
    from app.jobs import policy
    expected = user
    if "max_runtime_s" in inspect.signature(policy.child_env).parameters:
        from app.utils.dataset_api import client_dir
        expected = os.pathsep.join([user, client_dir()])
    assert p["pythonpath"] == expected
    assert p["job_id"] == r["job_id"]
    assert p["cache_owner"] == "conv:conv-env-1"
    cache = Path(p["cache_dir"])
    assert cache == Path(os.path.realpath(proj)) / ".ziya" / "cache" / "conv" / "conv-env-1"
    assert cache.is_dir() and (cache.stat().st_mode & 0o777) == 0o700
    assert p["sink"] is None                    # ZIYA_DATA_SINK is not set in slice 1
    meta = json.loads((proj / ".ziya" / "jobs" / r["job_id"] / "job.json").read_text())
    assert meta["policy"]["inherit_env"] is False


def test_inherit_env_skips_scrub_and_default_scrubs(proj, monkeypatch, tmp_path):
    import app.jobs.policy as pol
    P = str((tmp_path / "fake_ziya_venv").resolve())
    os.makedirs(os.path.join(P, "bin"))
    pbin = os.path.join(P, "bin")
    monkeypatch.setattr(pol, "ziya_private_prefix", lambda *a, **k: P)
    monkeypatch.setenv("PATH", pbin + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("VIRTUAL_ENV", P)
    pol._POLICY = pol._ShellPolicy()

    default = _tool("JobStartTool", command=PROBE_CMD, wait_s=20)
    assert default["ok"] is True and default["exit_code"] == 0, default
    d = _probe(default)
    assert d["venv"] is None
    assert d["path"].split(os.pathsep)[-1] == pbin and d["path"].split(os.pathsep)[0] != pbin

    kept = _tool("JobStartTool", command=PROBE_CMD, wait_s=20, inherit_env=True)
    assert kept["ok"] is True and kept["exit_code"] == 0, kept
    k = _probe(kept)
    assert k["venv"] == P
    assert k["path"].split(os.pathsep)[0] == pbin
    meta = json.loads((proj / ".ziya" / "jobs" / kept["job_id"] / "job.json").read_text())
    assert meta["policy"]["inherit_env"] is True
    # the cache env is set either way
    assert k["cache_dir"] and d["cache_dir"]


# ── import-error hint ─────────────────────────────────────────────────────

def test_hint_fires_for_import_failure_on_wait_status_and_read(proj):
    from app.jobs.manager import IMPORT_ERROR_HINT
    r = _tool("JobStartTool", command="python3 -c 'import no_such_module_h6xyz'", wait_s=20)
    assert r["ok"] is True and r["exit_code"] not in (None, 0), r
    assert r.get("hint") == IMPORT_ERROR_HINT
    w = _tool("JobWaitTool", job_id=r["job_id"], timeout_s=5)
    assert w.get("hint") == IMPORT_ERROR_HINT
    assert _tool("JobStatusTool", job_id=r["job_id"]).get("hint") == IMPORT_ERROR_HINT
    assert _tool("JobReadTool", job_id=r["job_id"]).get("hint") == IMPORT_ERROR_HINT


def test_hint_absent_without_pattern_or_with_inherit_env(proj):
    from app.jobs.manager import IMPORT_ERROR_HINT
    plain = _tool("JobStartTool", command="python3 -c 'import sys; sys.exit(3)'", wait_s=20)
    assert plain["ok"] is True and plain["exit_code"] == 3, plain
    assert "hint" not in plain
    assert "hint" not in _tool("JobWaitTool", job_id=plain["job_id"], timeout_s=5)
    assert "hint" not in _tool("JobStatusTool", job_id=plain["job_id"])
    inherited = _tool("JobStartTool", command="python3 -c 'import no_such_module_h6xyz'",
                      wait_s=20, inherit_env=True)
    assert inherited["exit_code"] not in (None, 0)
    assert "hint" not in inherited
    # Positive pair: the same failure under the clean default does carry it.
    clean = _tool("JobStartTool", command="python3 -c 'import no_such_module_h6xyz'", wait_s=20)
    assert clean.get("hint") == IMPORT_ERROR_HINT


def test_hint_only_reads_first_200_journal_lines(tmp_path):
    from app.jobs.manager import _journal_head_matches
    j = tmp_path / "journal.jsonl"
    late = [{"t": "output", "text": f"{i}\n"} for i in range(250)]
    late.append({"t": "output", "text": "ModuleNotFoundError: No module named 'x'\n"})
    j.write_text("".join(json.dumps(r) + "\n" for r in late))
    assert _journal_head_matches(j) is False
    early = [{"t": "cmd", "text": "python3"}, {"t": "output", "text": "ImportError: cannot import name\n"}]
    j.write_text("".join(json.dumps(r) + "\n" for r in early))
    assert _journal_head_matches(j) is True


# ── shell envelope ────────────────────────────────────────────────────────

def test_shell_envelope_carries_cache_dir_and_owner(proj):
    from app.utils.evidence import scope
    from app.mcp_servers import shell_server as ss
    env = scope.build_envelope(str(proj), "conv-sh-1")
    assert env["url"] and env["token"]
    assert env["cache_owner"] == "conv:conv-sh-1"
    assert env["cache_dir"].endswith(os.path.join(".ziya", "cache", "conv", "conv-sh-1"))
    tok = ss._LEDGER_SCOPE.set(env)
    try:
        child = ss._clean_child_env()
    finally:
        ss._LEDGER_SCOPE.reset(tok)
    assert child["ZIYA_CACHE_DIR"] == env["cache_dir"]
    assert child["ZIYA_CACHE_OWNER"] == "conv:conv-sh-1"
    assert child["ZIYA_LEDGER_SCOPE"] == env["token"]
    assert os.path.isdir(env["cache_dir"])
    assert "ZIYA_DATA_SINK" not in child


def test_cache_owner_mapping():
    from app.utils.evidence.scope import cache_owner
    assert cache_owner({"conversation_id": "c1"}) == ("conv:c1", "conv/c1")
    assert cache_owner({"conversation_id": "c1", "run_id": "r9"}) == ("run:r9", "run/r9")
    assert cache_owner({}) == ("adhoc", "adhoc")
    owner, path = cache_owner({"conversation_id": "../../etc"})
    assert owner == "conv:../../etc" and "/" not in path[len("conv/"):] and ".." != path[len("conv/"):]


# ── registration seam ─────────────────────────────────────────────────────

def test_cache_status_registered_described_and_callable(proj):
    from app.mcp.builtin_tools import BUILTIN_TOOL_CATEGORIES, get_job_tools
    from app.mcp.tools.job_tools import CacheStatusTool
    assert CacheStatusTool in get_job_tools()
    assert "cache_status" in BUILTIN_TOOL_CATEGORIES["jobs"]["description"]
    (proj / ".ziya" / "cache" / "conv" / "c1").mkdir(parents=True)
    (proj / ".ziya" / "cache" / "conv" / "c1" / "f.bin").write_bytes(b"x" * 10)
    out = _tool("CacheStatusTool")
    assert out["ok"] is True
    assert [(o["owner"], o["bytes"], o["purgeable"]) for o in out["owners"]] == [("conv:c1", 10, True)]
    assert out["datasets"]["retired_bytes"] == 0 and out["connectors"] == []
    assert out["total_bytes"] >= 10
    assert _tool("CacheStatusTool", owner="run:*")["owners"] == []


def test_prompt_and_job_start_description_name_clean_env_and_cache_status():
    from app.utils.session_context_prompt import _format_jobs_section
    from app.mcp.tools.job_tools import JobStartTool, JobStartInput
    text = "\n".join(_format_jobs_section())
    assert "cache_status" in text and "inherit_env" in text and "ZIYA_CACHE_DIR" in text
    assert "ZIYA_DATA_SINK" not in text and "dataset_pull" not in text
    assert "clean environment" in JobStartTool().description
    assert "inherit_env" in JobStartInput.model_fields
