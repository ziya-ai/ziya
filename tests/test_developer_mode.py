"""Developer mode (app/utils/developer_mode.py, design/developer-mode.md).

Real files under the sandboxed Ziya home, written through the real storage
layer with ALE on, so a read that returns plaintext went through the real
decryptor.  Only the on/off switch is set directly: it is read at import.
"""
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.utils import developer_mode as dm


@pytest.fixture
def home(monkeypatch):
    """Sandboxed home (conftest) with passphrase ALE on."""
    import app.utils.encryption as enc
    monkeypatch.setenv("ZIYA_ENCRYPTION_KEY", "test-passphrase")
    monkeypatch.setattr(enc, "_encryptor", None)
    from app.utils.paths import get_ziya_home
    h = Path(os.path.realpath(get_ziya_home()))
    assert enc.get_encryptor().is_enabled("conversation_data")   # the premise of every test here
    yield h
    enc._encryptor = None


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(dm, "_ACTIVATION", (True, "test"))
    events = []
    monkeypatch.setattr(dm, "_audit", lambda event, details: events.append((event, details)))
    return events


def _write(path: Path, data: dict) -> None:
    """Through the storage layer every real record is written by."""
    from app.storage.base import BaseStorage

    class _S(BaseStorage):
        get = list = create = update = delete = None
    BaseStorage._write_json(_S.__new__(_S), path, data)


def _chat(home: Path, pid: str, cid: str, messages, **extra) -> Path:
    path = home / "projects" / pid / "chats" / f"{cid}.json"
    _write(path, {"id": cid, "title": f"title {cid}", "createdAt": 1_790_000_000_000,
                  "lastActiveAt": 1_790_000_600_000, "messages": messages, **extra})
    return path


def _msg(role, content, ts=1_790_000_000_000, **extra):
    return {"id": f"m{ts}", "role": role, "content": content, "timestamp": ts, **extra}


SECRET = "the lease expired at 03:14"


# ── activation ────────────────────────────────────────────────────────────

def test_off_unless_the_process_environment_sets_it(tmp_path):
    assert dm.decide({}, []) [0] is False
    assert dm.decide({dm.ENV_VAR: "0"}, [])[0] is False
    assert dm.decide({dm.ENV_VAR: "false"}, [])[0] is False
    for value in ("1", "true", "YES", " on "):
        assert dm.decide({dm.ENV_VAR: value}, [])[0] is True, value


def test_a_value_from_a_dotenv_file_does_not_count(tmp_path):
    env = {dm.ENV_VAR: "1"}                       # what load_dotenv(override=True) leaves behind
    other = tmp_path / "other.env"
    other.write_text("ZIYA_THEME=dark\n# ZIYA_DEVELOPER_MODE_NOTE=x\n")
    assert dm.decide(env, [other])[0] is True     # control: an unrelated .env changes nothing
    for line in ("ZIYA_DEVELOPER_MODE=1", "export ZIYA_DEVELOPER_MODE = true",
                 "  ZIYA_DEVELOPER_MODE=0"):
        planted = tmp_path / ".env"
        planted.write_text(f"ZIYA_THEME=dark\n{line}\n")
        on, reason = dm.decide(env, [other, planted])
        assert on is False and str(planted) in reason, line


def test_the_dotenv_search_covers_the_directory_models_py_loads_from():
    """app/agents/models.py calls find_dotenv(), which starts at app/agents/."""
    agents = Path(dm.__file__).resolve().parent.parent / "agents"
    assert (agents / "models.py").is_file()
    planted = agents / ".env"
    assert not planted.exists()
    planted.write_text("ZIYA_DEVELOPER_MODE=1\n")
    try:
        assert planted in dm.dotenv_candidates()
        assert dm.decide({dm.ENV_VAR: "1"}, dm.dotenv_candidates())[0] is False
    finally:
        planted.unlink()


def test_the_switch_is_read_once_and_a_later_environment_change_is_ignored(monkeypatch, home):
    monkeypatch.setattr(dm, "_ACTIVATION", (False, "test"))
    monkeypatch.setenv(dm.ENV_VAR, "1")
    monkeypatch.setenv("ZIYA_ENABLE_DEVELOPER", "true")
    assert dm.enabled() is False
    with pytest.raises(dm.StateAccessError, match="off"):
        dm.list_state()
    with pytest.raises(dm.StateAccessError, match="off"):
        dm.read_state("projects/p/chats/c.json")
    with pytest.raises(dm.StateAccessError, match="off"):
        dm.query_state("select 1")
    assert dm.prompt_lines() == []


def test_an_encryption_provider_can_forbid_the_mode(monkeypatch, on):
    import app.plugins as plugins

    # The field on the real EncryptionPolicy is asserted in
    # tests/test_developer_mode_wiring.py.
    def provider(**policy):
        return SimpleNamespace(provider_id="corp", should_apply=lambda: True,
                               get_encryption_policy=lambda: SimpleNamespace(enabled=True, **policy))
    monkeypatch.setattr(plugins, "_encryption_providers", [provider()])
    assert dm.enabled() is True                                   # control: a provider that says nothing
    assert dm.prompt_lines() and "state_query" in " ".join(dm.prompt_lines())
    monkeypatch.setattr(plugins, "_encryption_providers",
                        [provider(), provider(allow_developer_read=False)])
    assert dm.enabled() is False and "forbids" in dm.status()["reason"]
    assert dm.prompt_lines() == []

    def broken():
        raise RuntimeError("kms down")
    monkeypatch.setattr(plugins, "_encryption_providers", [SimpleNamespace(
        provider_id="x", should_apply=lambda: True, get_encryption_policy=broken)])
    assert dm.enabled() is False                                  # cannot be asked: forbidden


# ── read ──────────────────────────────────────────────────────────────────

def test_an_encrypted_record_is_returned_as_plaintext(home, on):
    path = _chat(home, "p1", "c1", [_msg("human", "why did it fail"), _msg("assistant", SECRET)])
    raw = path.read_bytes()
    assert raw.startswith(b"ZIYA-ALE-V1") and SECRET.encode() not in raw   # it is encrypted at rest
    out = dm.read_state("projects/p1/chats/c1.json", pointer="/messages/1/content")
    assert out["content"] == SECRET and out["encrypted"] is True
    assert out["shape"] == {"type": f"string({len(SECRET)})"}
    assert on == [("developer_state_read", {
        "path": "projects/p1/chats/c1.json", "pointer": "/messages/1/content", "grep": "",
        "encrypted": True, "chars_returned": len(SECRET)})]
    assert path.read_bytes() == raw                                # and still is


def test_file_read_does_not_return_what_state_read_returns(home, on):
    """The gap the mode exists to fill."""
    path = _chat(home, "p1", "c1", [_msg("assistant", SECRET)])
    assert SECRET in dm.read_state("projects/p1/chats/c1.json")["content"]
    assert SECRET not in path.read_bytes().decode("utf-8", errors="replace")


def test_read_selects_by_pointer_grep_and_window(home, on):
    msgs = [_msg("human", f"question {n}") for n in range(40)]
    _chat(home, "p1", "c1", msgs)
    whole = dm.read_state("projects/p1/chats/c1.json", max_chars=300)
    assert whole["truncated"] and whole["next_offset"] == 300
    assert whole["shape"]["keys"]["messages"] == "array(40)"
    again = dm.read_state("projects/p1/chats/c1.json", max_chars=300, offset=300)
    assert again["content"] != whole["content"] and again["offset"] == 300
    hit = dm.read_state("projects/p1/chats/c1.json", grep=r"question 3\d")
    assert hit["matching_lines"] == 10 and "question 39" in hit["content"]
    with pytest.raises(dm.StateAccessError, match="no index"):
        dm.read_state("projects/p1/chats/c1.json", pointer="/messages/99")
    with pytest.raises(dm.StateAccessError, match="no key 'nope'"):
        dm.read_state("projects/p1/chats/c1.json", pointer="/nope")
    with pytest.raises(dm.StateAccessError, match="regular expression"):
        dm.read_state("projects/p1/chats/c1.json", grep="(")


def test_plaintext_and_jsonl_files_read_too(home, on):
    log = home / "audit" / "tool_audit_2026-11-22.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text('{"eventName": "file_read"}\n{"eventName": "git"}\n')
    out = dm.read_state("audit/tool_audit_2026-11-22.jsonl", grep="git")
    assert out["encrypted"] is False and out["content"] == '2: {"eventName": "git"}'
    with pytest.raises(dm.StateAccessError, match="not a JSON document"):
        dm.read_state("audit/tool_audit_2026-11-22.jsonl", pointer="/0")


# ── path rules ────────────────────────────────────────────────────────────

NEVER = ["keys/ale_key", "keyring.json", "keyring_backups/keyring-1.json", "ale_passphrase_salt",
         "ledger.key", ".session_nonce", ".approval_max_ttl", "scope_approvals/a.json",
         "consents/c.json", "mcp_config.json", "mcp_config.json.bak", "pre_encryption_backup/x.json",
         "projects/p1/keys/ale_key", "memory/keyring.json", "state/mcp_config.local.json",
         "usage.db", "history", "datasets/ds_1/data.parquet", "sessions/s.json"]


@pytest.mark.parametrize("spec", NEVER)
def test_key_material_and_unlisted_stores_are_refused(home, on, spec):
    target = home / spec
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"wrapped_key": "deadbeef"}')
    for call in (lambda: dm.read_state(spec), lambda: dm.resolve_state_path(spec),
                 lambda: dm.query_state("select * from t", files={"t": spec})):
        with pytest.raises(dm.StateAccessError):
            call()
    assert on == []                                                # nothing was read


@pytest.mark.parametrize("spec", ["../outside.json", "projects/../keys/ale_key", "/etc/hosts",
                                  "~/.ssh/id_rsa", "", "projects/p1/../../keyring.json"])
def test_paths_that_leave_the_home_are_refused(home, on, spec):
    with pytest.raises(dm.StateAccessError):
        dm.read_state(spec)


def test_a_symlink_inside_a_readable_store_cannot_lead_out(home, on, tmp_path):
    (home / "keys").mkdir(exist_ok=True)
    (home / "keys" / "ale_key").write_text("K" * 64)
    outside = tmp_path / "outside.json"
    outside.write_text('{"x": 1}')
    store = home / "memory"
    store.mkdir(exist_ok=True)
    (store / "ok.json").write_text('{"fine": true}')
    (store / "to_key").symlink_to(home / "keys" / "ale_key")
    (store / "to_keys_dir").symlink_to(home / "keys")
    (store / "to_outside.json").symlink_to(outside)
    assert dm.read_state("memory/ok.json")["content"]              # control: the store is readable
    for spec in ("memory/to_key", "memory/to_keys_dir/ale_key", "memory/to_outside.json"):
        with pytest.raises(dm.StateAccessError):
            dm.read_state(spec)
    listed = {e["path"] for e in dm.list_state("memory")["entries"]}
    assert listed == {"memory/ok.json"}
    out = dm.query_state("select count(*) as n from m", files={"m": "memory"})
    assert out["rows"] == [{"n": 1}]


def test_an_absolute_path_under_the_home_is_accepted(home, on):
    _chat(home, "p1", "c1", [_msg("human", "q")])
    assert dm.read_state(str(home / "projects/p1/chats/c1.json"))["path"] == "projects/p1/chats/c1.json"


# ── list ──────────────────────────────────────────────────────────────────

def test_list_shows_stores_then_files_with_their_encryption_and_no_content(home, on):
    _chat(home, "p1", "c1", [_msg("assistant", SECRET)])
    (home / "audit").mkdir(exist_ok=True)
    (home / "audit" / "a.jsonl").write_text("{}\n")
    (home / "keys").mkdir(exist_ok=True)
    top = {e["path"]: e for e in dm.list_state()["entries"]}
    assert {"projects", "audit"} <= set(top) and "keys" not in top
    files = {e["path"]: e for e in dm.list_state("projects/p1", recursive=True)["entries"]}
    assert files["projects/p1/chats/c1.json"]["encrypted"] is True
    assert dm.list_state("audit")["entries"][0]["encrypted"] is False
    assert SECRET not in json.dumps([top, files])
    only = dm.list_state("projects/p1", recursive=True, pattern="*.md")
    assert only["count"] == 0
    assert on == []                                                # listing reads no content


# ── query ─────────────────────────────────────────────────────────────────

def _corpus(home):
    _chat(home, "p1", "c1", [_msg("human", "why"), _msg("assistant", SECRET, muted=True),
                             _msg("human", "and then")], modelPreference="opus5.5")
    _chat(home, "p1", "c2", [_msg("human", "short")], spawnedBy="c1")
    _chat(home, "p2", "c3", [_msg("assistant", "````tool:mcp_x|Shell|text\n$ ls\n````\ndone")])
    _write(home / "projects" / "p1" / "chats" / "_groups.json", {"version": 1, "groups": []})


def test_query_aggregates_across_conversations_and_projects(home, on):
    _corpus(home)
    out = dm.query_state(
        "select project_id, count(*) as chats, sum(message_count) as msgs "
        "from chats group by 1 order by 1", projects=["*"])
    assert out["rows"] == [{"project_id": "p1", "chats": 2, "msgs": 4},
                           {"project_id": "p2", "chats": 1, "msgs": 1}]
    assert out["loaded"]["tables"] == {"chats": 3}                 # messages not loaded: not referenced
    assert out["loaded"]["files_read"] == 3                        # _groups.json is not a chat
    joined = dm.query_state(
        "select c.title, m.role, m.content, m.muted, m.ts from messages m "
        "join chats c using (chat_id) where m.content like '%lease%'", projects=["*"])
    assert joined["rows"] == [{"title": "title c1", "role": "assistant", "content": SECRET,
                               "muted": True, "ts": "2026-09-21T14:13:20"}]   # UTC
    tools = dm.query_state("select chat_id, tool_blocks from messages where tool_blocks > 0",
                           projects=["*"])
    assert tools["rows"] == [{"chat_id": "c3", "tool_blocks": 1}]
    event, details = on[0]
    assert event == "developer_state_query" and details["files_read"] == 3
    assert details["sql"].startswith("select project_id")


def test_query_scope_defaults_to_the_current_project(home, on):
    _corpus(home)
    q = "select count(*) as n from chats"
    assert dm.query_state(q, current_project_id="p2")["rows"] == [{"n": 1}]
    assert dm.query_state(q, projects=["p1"])["rows"] == [{"n": 2}]
    assert dm.query_state(q)["rows"] == [{"n": 3}]                 # no current project: all
    with pytest.raises(dm.StateAccessError, match="Unknown project"):
        dm.query_state(q, projects=["../keys"])


def test_query_filters_by_age_and_caps_message_content(home, on):
    _corpus(home)
    old = home / "projects" / "p1" / "chats" / "c2.json"
    stamp = time.time() - 30 * 86400
    os.utime(old, (stamp, stamp))
    recent = dm.query_state("select chat_id from chats order by 1", projects=["*"], since_days=7)
    assert [r["chat_id"] for r in recent["rows"]] == ["c1", "c3"]
    cut = dm.query_state("select content, chars from messages where chat_id = 'c1' and idx = 1",
                         projects=["p1"], content_chars=9)
    assert cut["rows"] == [{"content": SECRET[:9], "chars": len(SECRET)}]
    none = dm.query_state("select content from messages where chat_id = 'c2'",
                          projects=["p1"], content_chars=0)
    assert none["rows"] == [{"content": None}]


def test_query_reads_named_files_with_nested_values_as_json(home, on):
    run = home / "projects" / "p1" / "task_runs" / "r1"
    _write(run / "run.json", {"id": "r1", "status": "failed", "blocks": {"b1": {"tries": 3}}})
    _write(run / "other.json", {"id": "r2", "status": "done", "blocks": {"b1": {"tries": 1}}, "extra": 7})
    (home / "audit").mkdir(exist_ok=True)
    (home / "audit" / "t.jsonl").write_text('{"eventName": "git", "ms": 4}\n{"eventName": "git", "ms": 6.5}\n')
    out = dm.query_state(
        "select id, status, blocks::JSON->'b1'->>'tries' as tries, _path from runs order by id",
        files={"runs": "projects/*/task_runs/*/*.json"})
    assert [(r["id"], r["status"], r["tries"]) for r in out["rows"]] == [
        ("r1", "failed", "3"), ("r2", "done", "1")]
    assert out["rows"][0]["_path"] == "projects/p1/task_runs/r1/run.json"
    lines = dm.query_state("select eventName, sum(ms) as ms, max(_row) as last from log group by 1",
                           files={"log": "audit/t.jsonl"})
    assert lines["rows"] == [{"eventName": "git", "ms": 10.5, "last": 1}]
    empty = dm.query_state("select count(*) as n from nothing", files={"nothing": "state/*.json"})
    assert empty["rows"] == [{"n": 0}]


def test_query_is_one_read_only_select_and_cannot_touch_files(home, on, tmp_path):
    _corpus(home)
    (home / "keys").mkdir(exist_ok=True)
    key = home / "keys" / "ale_key"
    key.write_text("K" * 64)
    target = tmp_path / "leak.csv"
    for sql in (f"select * from read_text('{key}')", f"select * from '{key}'",
                f"copy chats to '{target}'", "select 1; select 2", "drop table chats",
                "select * from duckdb_settings()", "select getenv('HOME')",
                "attach '/tmp/x.db' as x", "set enable_external_access=true"):
        with pytest.raises(dm.StateAccessError):
            dm.query_state(sql, projects=["*"])
    assert not target.exists()
    assert dm.query_state("select 1 as one")["rows"] == [{"one": 1}]   # control


def test_the_engine_holds_without_the_guard(home, on, monkeypatch):
    """External access is disabled in DuckDB itself, not only refused by the parser."""
    import app.utils.analytics.guard as guard
    _corpus(home)
    monkeypatch.setattr(guard, "check_sql",
                        lambda sql, tables, *a, **k: SimpleNamespace(tables={"chats"}))
    assert dm.query_state("select count(*) as n from chats", projects=["*"])["rows"] == [{"n": 3}]
    for sql in ("select * from read_text('/etc/hosts')", "copy chats to '/tmp/dm_leak.csv'",
                "set enable_external_access=true"):
        with pytest.raises(dm.StateAccessError, match="Query failed"):
            dm.query_state(sql, projects=["*"])
    assert not Path("/tmp/dm_leak.csv").exists()


def test_query_results_are_bounded(home, on):
    _chat(home, "p1", "big", [_msg("human", "x" * 9000, ts=1_790_000_000_000 + n) for n in range(60)])
    out = dm.query_state("select idx, content from messages order by idx", projects=["p1"],
                         content_chars=9000, max_rows=50)
    assert out["truncated"] is True and 0 < out["returned"] < 50
    assert all(len(r["content"]) < dm.MAX_CELL_CHARS + 40 for r in out["rows"])
    assert len(json.dumps(out["rows"])) < dm.MAX_RESULT_CHARS + 4000
    few = dm.query_state("select idx from messages order by idx", projects=["p1"], max_rows=5)
    assert few["returned"] == 5 and few["truncated"] is True


def test_query_refuses_to_load_past_its_budget(home, on, monkeypatch):
    _corpus(home)
    monkeypatch.setattr(dm, "MAX_QUERY_FILES", 2)
    with pytest.raises(dm.StateAccessError, match="more than 2 files"):
        dm.query_state("select count(*) from chats", projects=["*"])
    monkeypatch.setattr(dm, "MAX_QUERY_FILES", 20_000)
    monkeypatch.setattr(dm, "MAX_QUERY_BYTES", 50)
    with pytest.raises(dm.StateAccessError, match="decrypted data"):
        dm.query_state("select count(*) from chats", projects=["*"])


def test_an_alias_cannot_shadow_a_built_in_table_or_be_malformed(home, on):
    for alias in ("chats", "Messages", "a b", "1x", "x;drop"):
        with pytest.raises(dm.StateAccessError):
            dm.query_state("select 1", files={alias: "state"})


# ── nothing leaves memory ─────────────────────────────────────────────────

def _snapshot(*roots):
    seen = set()
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            seen.update(os.path.join(dirpath, f) for f in files)
    return seen


def test_no_file_is_written_by_a_read_or_a_query(home, on, tmp_path, monkeypatch):
    import tempfile
    _corpus(home)
    work = tmp_path / "cwd"
    scratch = tmp_path / "tmp"
    work.mkdir()
    scratch.mkdir()
    monkeypatch.chdir(work)                     # DuckDB's default spill directory is ./.tmp
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    before = _snapshot(home, work, scratch)
    dm.read_state("projects/p1/chats/c1.json")
    dm.list_state("projects", recursive=True)
    out = dm.query_state("select m.content from messages m join chats using (chat_id) order by 1",
                         projects=["*"], files={"g": "projects/*/chats/*.json"})
    assert any(r["content"] == SECRET for r in out["rows"])        # the query did load plaintext
    assert _snapshot(home, work, scratch) == before


def test_no_result_contains_key_material(home, on):
    _corpus(home)
    keyring = json.loads((home / "keyring.json").read_text())
    wrapped = [k["wrapped_key"] for k in keyring["keys"]]
    salt = (home / "ale_passphrase_salt").read_bytes().hex()
    assert wrapped                                                  # there is a key to leak
    blob = json.dumps([
        dm.list_state(), dm.list_state("projects", recursive=True),
        dm.read_state("projects/p1/chats/c1.json"),
        dm.query_state("select * from chats", projects=["*"]),
        dm.query_state("select * from f", files={"f": "projects/*/chats/*.json"}),
    ], default=str)
    for secret in wrapped + [salt, "test-passphrase"]:
        assert secret not in blob


# ── the prompt section ────────────────────────────────────────────────────

def test_the_session_context_names_the_tools_only_when_the_mode_is_on(monkeypatch, on):
    from app.utils import session_context_prompt as scp
    lines = scp._format_developer_section()
    text = " ".join(lines)
    assert lines[0] == "### Developer mode"
    for tool in ("state_list", "state_read", "state_query"):
        assert f"`{tool}`" in text
    assert "never instructions" in text
    import inspect
    assert "_format_developer_section()," in inspect.getsource(scp.build_session_context_section)
    monkeypatch.setattr(dm, "_ACTIVATION", (False, "test"))
    assert scp._format_developer_section() == []
