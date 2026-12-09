"""H7 advisory lint (design/data-reuse-spec.md §7; §10.1 rows H7, D-19, D-54, D-64, D-69).

Rules are asserted by id and line, never by message formatting.  Cost
budgets are the spec's (< 20 ms prefilter-negative, < 250 ms worst case for
512 KB) multiplied by CI_MARGIN (default 3, env ZIYA_LINT_CI_MARGIN) so a
loaded CI host does not flake; the best of several runs is compared and the
measured numbers are printed (``-s``).
"""
import ast
import asyncio
import os
import time

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

from app.utils import script_lint as L  # noqa: E402

CI_MARGIN = float(os.environ.get("ZIYA_LINT_CI_MARGIN", "3"))

EXAMPLES = {
    "nocache_loop": "for t in slices:\n    rows = q(sql.format(t), nocache=True)\n",
    "config_from_source": 'LEB = open("anand_loss7d.py").read().split("LEB = [")[1]\n',
    "retry_loop": "for i in range(3):\n    try:\n        r = q(sql)\n    except Exception:\n        pass\n",
    "filter_after_load": "df = pd.read_parquet(f)\ndf = df[df.tiid.isin(cts)]\n",
    "groupby_apply_lambda": 'df.groupby("tiid").apply(lambda g: g.loss.quantile(.9))\n',
    "syspath_scrub": 'sys.path[:] = [p for p in sys.path if ".toolbox/tools/ziya" not in p]\n',
}

NEAR_MISSES = {
    # D-54: the call is in a different function after a dedent
    "nocache_loop": 'for k in cfg:\n    pass\n\ndef latest():\n    return q("SELECT max(ts) FROM t", nocache=True)\n',
    "config_from_source": 'LEB = open("anand_loss7d.txt").read().split("LEB = [")[1]\n',
    "retry_loop": "for i in range(3):\n    try:\n        r = df.q(sql)\n    except Exception:\n        pass\n",
    "filter_after_load": "df = pd.read_csv(f)\ndf = df[df.tiid.isin(cts)]\n",
    "groupby_apply_lambda": 'df.groupby("tiid").agg(lambda g: g.loss.quantile(.9))\n',
    "syspath_scrub": 'sys.path.insert(0, ".toolbox/tools/ziya")\n',
}

D69_MUST_FIRE = ('def main():\n    for t in slices:\n        sql = f"""\nSELECT * FROM t\n'
                 "WHERE ts >= '{t}'\n" '"""\n        rows = q(sql, nocache=True)\n')


@pytest.fixture(autouse=True)
def _reset():
    L.reset_for_tests()
    yield
    L.reset_for_tests()


def _ids(text, **kw):
    return [h["id"] for h in L.lint_python(text, **kw)]


# ── rule table ────────────────────────────────────────────────────────────

def test_rule_table_ids_and_constants():
    assert [r.id for r in L.RULES] == list(EXAMPLES)
    assert (L.SCAN_CAP_BYTES, L.MAX_HINTS, L.CONTEXT_LINES) == (512 * 1024, 5, 12)
    assert "clean environment (H6)" in {r.id: r for r in L.RULES}["syspath_scrub"].message


@pytest.mark.parametrize("rule_id", list(EXAMPLES))
def test_each_rule_fires_on_its_example(rule_id):
    hints = L.lint_python(EXAMPLES[rule_id])
    assert [h["id"] for h in hints] == [rule_id]
    assert hints[0]["line"] >= 1 and hints[0]["message"]


@pytest.mark.parametrize("rule_id", list(NEAR_MISSES))
def test_each_rule_silent_on_its_near_miss(rule_id):
    assert rule_id not in _ids(NEAR_MISSES[rule_id])
    assert rule_id in _ids(EXAMPLES[rule_id])          # positive pair


def test_bare_q_only_myq_does_not_match():
    myq = EXAMPLES["retry_loop"].replace("q(sql)", "myq(sql)")
    assert "retry_loop" not in _ids(myq)
    assert "retry_loop" in _ids(EXAMPLES["retry_loop"])


def test_format_and_first_match_per_rule_and_cap():
    text = EXAMPLES["groupby_apply_lambda"] * 3 + "".join(EXAMPLES.values())
    hints = L.lint_python(text)
    ids = [h["id"] for h in hints]
    assert len(ids) == len(set(ids)) <= L.MAX_HINTS == 5
    g = [h for h in hints if h["id"] == "groupby_apply_lambda"][0]
    assert g["line"] == 1
    assert L.format_hint(g) == f"[groupby_apply_lambda] L1: {g['message']}"


# ── nocache_loop AST (D-54) ───────────────────────────────────────────────

def test_nocache_nested_loop_fires_and_lambda_in_loop_does_not():
    nested = "def f():\n    for a in x:\n        for b in y:\n            q(s, nocache=True)\n"
    assert L.lint_python(nested)[0]["line"] == 4
    lam = "for t in s:\n    f = lambda: q(s, nocache=True)\n"
    assert "nocache_loop" not in _ids(lam)
    outside = "q(s, nocache=True)\nfor t in s:\n    pass\n"
    assert "nocache_loop" not in _ids(outside)


def test_nocache_syntax_error_uses_indent_checked_fallback():
    partial = "for t in slices:\n    rows = q(sql, nocache=True)\n    x = (\n"
    assert _ids(partial) == ["nocache_loop"]
    assert L.STATS["regex_fallbacks"] >= 1
    partial_near = ('for k in cfg:\n    pass\n\ndef latest():\n'
                    '    return q("SELECT max(ts) FROM t", nocache=True)\n    y = (\n')
    L.reset_for_tests()
    assert "nocache_loop" not in _ids(partial_near)
    assert L.STATS["regex_fallbacks"] >= 1


def test_d69_triple_quoted_sql_in_loop_fires():
    hints = L.lint_python(D69_MUST_FIRE)
    assert [(h["id"], h["line"]) for h in hints] == [("nocache_loop", 7)]


def test_string_state_scan_cases():
    text = ('x = rb"""a\n'        # 1  opener with prefix
            '\\"""still in\n'      # 2  escaped quote does not close
            '# not a comment\n'    # 3
            '"""\n'                # 4  closer line starts in-string
            'y = "# not \\" x"  # c """\n'  # 5  escaped quote, # in string, """ in comment
            "z = '''\n"            # 6
            "w\n"                  # 7
            "'''\n"                # 8
            "# '''\n"              # 9  comment, opener ignored
            "v = 1\n")             # 10
    flags = L.string_state_scan(text)
    assert list(flags[:10]) == [0, 1, 1, 1, 0, 0, 1, 1, 0, 0]


def test_d69_300kb_block_syntax_error_regex_fallback_skips_in_string_lines():
    filler = "".join(f"def g{i}(a):\n    return a + {i}\n\n" for i in range(9000))
    assert len(filler) > L.WHOLE_PARSE_MAX
    broken = ('def main():\n    for t in slices:\n        sql = f"""\nSELECT * FROM t\n'
              "WHERE ts >= '{t}'\n" '"""\n        rows = q(sql, nocache=True)\n        z = (\n')
    text = filler + broken
    t0 = time.perf_counter()
    hints = L.lint_python(text)
    dt = time.perf_counter() - t0
    assert [h["id"] for h in hints] == ["nocache_loop"]
    assert hints[0]["line"] == filler.count("\n") + 7
    assert L.STATS["whole_parses"] == 0 and L.STATS["regex_fallbacks"] >= 1
    assert dt < 0.250 * CI_MARGIN


# ── pragma, exclusions ────────────────────────────────────────────────────

def test_line_pragma_suppresses_only_its_rule():
    text = ("for t in slices:\n    rows = q(sql.format(t), nocache=True)  # ziya: lint-ok nocache_loop\n"
            + EXAMPLES["syspath_scrub"])
    assert _ids(text) == ["syspath_scrub"]


def test_header_pragma_suppresses_listed_rules():
    text = "#!/usr/bin/env python3\n# ziya: lint-ok retry_loop,syspath_scrub\nimport sys\n" + \
        EXAMPLES["retry_loop"] + EXAMPLES["syspath_scrub"] + EXAMPLES["groupby_apply_lambda"]
    assert _ids(text) == ["groupby_apply_lambda"]


def test_should_lint_exclusions():
    assert L.should_lint("scripts/pull.py")
    assert L.should_lint("/abs/proj/app/utils/other.py", "/abs/proj")
    assert not L.should_lint("app/utils/script_lint.py")
    assert not L.should_lint("/abs/proj/app/utils/script_lint.py", "/abs/proj")
    assert not L.should_lint("tests/test_x.py")
    assert not L.should_lint("pkg/tests/helper.py")
    assert not L.should_lint("notes.md")


def test_script_lint_source_itself_would_fire_but_is_excluded():
    src = open(L.__file__, encoding="utf-8").read()
    assert not L.should_lint("app/utils/script_lint.py")
    assert L.should_lint("app/utils/copy_of_lint.py")
    assert isinstance(L.lint_python(src), list)


# ── region, once per conversation ─────────────────────────────────────────

def test_patch_region_only_lints_changed_lines():
    filler = "".join(f"x{i} = {i}\n" for i in range(100))
    text = EXAMPLES["syspath_scrub"] + filler + EXAMPLES["groupby_apply_lambda"]
    last = text.count("\n")
    assert _ids(text, region=(last, last)) == ["groupby_apply_lambda"]
    assert _ids(text, region=(1, 1)) == ["syspath_scrub"]
    assert _ids(text, region=(50, 55)) == []
    # ±CONTEXT_LINES: 12 lines away still counts, 13 does not
    assert _ids(text, region=(last - 12, last - 12)) == ["groupby_apply_lambda"]
    assert _ids(text, region=(last - 13, last - 13)) == []


def test_once_per_conversation_path_rule():
    t = EXAMPLES["syspath_scrub"]
    first = L.surface_hints(t, path="/p/a.py", conversation_id="c1")
    assert first and first[0].startswith("[syspath_scrub] L1: ")
    assert L.surface_hints(t, path="/p/a.py", conversation_id="c1") == []
    assert L.surface_hints(t, path="/p/b.py", conversation_id="c1")
    assert L.surface_hints(t, path="/p/a.py", conversation_id="c2")


# ── cost (D-64) ───────────────────────────────────────────────────────────

def _negative_512k(target=None):
    chunk = ("def handler_{i}(rows, cfg):\n"
             "    out = []\n"
             "    n = len(list(range(3))) + len(cfg.fh.read())\n"
             "    for r in rows:\n"
             "        if r.get('ts') and r['ts'] > cfg.start:\n"
             "            out.append({{'k': r['k'], 'v': r['v'] * 2}})\n"
             "    return sorted(out, key=lambda d: d['k'])\n\n")
    parts, n, i = [], 0, 0
    target = target or L.SCAN_CAP_BYTES - 400
    while n < target:
        s = chunk.format(i=i)
        parts.append(s)
        n += len(s)
        i += 1
    return "".join(parts)


def _best(fn, n=5):
    best = float("inf")
    for _ in range(n):
        L.reset_for_tests()
        t0 = time.perf_counter()
        fn()
        best = min(best, time.perf_counter() - t0)
    return best


def test_cost_prefilter_negative_512k_full_and_patch():
    text = _negative_512k()
    assert len(text) > 500 * 1024
    assert L.lint_python(text) == []
    full = _best(lambda: L.lint_python(text))
    mid = text.count("\n") // 2
    patch = _best(lambda: L.lint_python(text, region=(mid, mid + 5)))
    print(f"\nlint 512KB negative: full {full * 1000:.1f} ms, patch {patch * 1000:.1f} ms")
    assert full < 0.020 * CI_MARGIN
    assert patch < 0.020 * CI_MARGIN


def _hits_512k():
    loop_fn = ("def pull_{n}(slices):\n" + "".join(
        f"    a{j} = {j}\n" for j in range(300)) +
        "    for t in slices:\n        rows = q(sql.format(t), nocache=True)\n    return rows\n\n")
    base = _negative_512k(L.SCAN_CAP_BYTES - 2 * len(loop_fn) - 400)
    half = len(base) // 2
    cut = base.index("\ndef ", half) + 1
    text = base[:cut] + loop_fn.format(n=1) + base[cut:] + loop_fn.format(n=2)
    assert 500 * 1024 < len(text) <= L.SCAN_CAP_BYTES
    return text


def test_cost_worst_case_512k_with_hits_parses_only_enclosing_blocks(monkeypatch):
    text = _hits_512k()
    seen = []
    real = ast.parse

    def spy(src, *a, **kw):
        seen.append(len(src))
        return real(src, *a, **kw)

    monkeypatch.setattr(ast, "parse", spy)
    hints = L.lint_python(text, path="/p/big.py")
    monkeypatch.setattr(ast, "parse", real)
    assert [h["id"] for h in hints] == ["nocache_loop"]
    assert len(seen) == 1                      # first hit only: first match per rule decides
    assert max(seen) < 64 * 1024 < len(text)   # only an enclosing block was parsed

    # the second function's hit, linted in patch mode, parses its own block
    last = text.count("\n")
    seen.clear()
    monkeypatch.setattr(ast, "parse", spy)
    hints2 = L.lint_python(text, region=(last - 2, last - 2), path="/p/big.py")
    monkeypatch.setattr(ast, "parse", real)
    assert hints2 and hints2[0]["line"] > hints[0]["line"]
    assert seen and max(seen) < 64 * 1024

    worst = _best(lambda: L.lint_python(text, path="/p/big.py"))
    print(f"\nlint 512KB with hits: {worst * 1000:.1f} ms")
    assert worst < 0.250 * CI_MARGIN


def test_block_cache_hit_on_unchanged_block():
    text = _hits_512k()
    L.lint_python(text, path="/p/c.py")
    parses = L.STATS["block_parses"]
    assert parses >= 1 and L.STATS["cache_hits"] == 0
    L.lint_python(text + "\nz = 1\n", path="/p/c.py")
    assert L.STATS["block_parses"] == parses
    assert L.STATS["cache_hits"] >= 1


# ── job_start surfacing (seam: registered, callable, described) ──────────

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


def _job(**kw):
    from app.mcp.tools.job_tools import JobStartTool
    return asyncio.new_event_loop().run_until_complete(JobStartTool().execute(**kw))


def test_job_start_seam_registered_and_described():
    from app.mcp.builtin_tools import get_job_tools
    from app.mcp.tools.job_tools import JobStartTool
    assert JobStartTool in get_job_tools()
    assert "lint_hints" in JobStartTool().description


def test_job_start_python_script_returns_lint_hints(proj):
    (proj / "scripts").mkdir()
    (proj / "scripts" / "scrub.py").write_text(
        'import sys\nsys.path[:] = [p for p in sys.path if ".toolbox/tools/ziya" not in p]\nprint("ran")\n')
    (proj / "scripts" / "clean.py").write_text('print("ran")\n')
    r = _job(command="python3 -u scripts/scrub.py", wait_s=20, conversation_id="conv-h7-job")
    assert r["ok"] is True and r.get("still_running") is False
    assert [h.split("]")[0] for h in r["lint_hints"]] == ["[syspath_scrub"]
    assert r["lint_hints"][0].startswith("[syspath_scrub] L2: ")
    assert "ran" in r["tail"]                       # the job ran: advisory only
    clean = _job(command="python3 scripts/clean.py", wait_s=20, conversation_id="conv-h7-job")
    assert clean["ok"] is True and "lint_hints" not in clean
    inline = _job(command="python3 -c 'print(1)'", wait_s=20, conversation_id="conv-h7-job")
    assert inline["ok"] is True and "lint_hints" not in inline
    no_wait = _job(command="python3 scripts/scrub.py", conversation_id="conv-h7-job2")
    assert no_wait["ok"] is True and "lint_hints" in no_wait
