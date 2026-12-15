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
import sys
import time
import warnings

import pytest

os.environ.setdefault("ZIYA_TESTING", "1")

from app.utils import script_lint as L  # noqa: E402

CI_MARGIN = float(os.environ.get("ZIYA_LINT_CI_MARGIN", "3"))

EXAMPLES = {
    "nocache_loop": "for t in slices:\n    rows = q(sql.format(t), nocache=True)\n",
    "config_from_source": 'LEB = open("anand_loss7d.py").read().split("LEB = [")[1]\n',
    "retry_loop": ("for i in range(3):\n    try:\n        r = q(sql)\n        break\n"
                   "    except Exception:\n        time.sleep(2)\n"),
    "filter_after_load": "df = pd.read_parquet(f)\ndf = df[df.tiid.isin(cts)]\n",
    "groupby_apply_lambda": 'df.groupby("tiid").apply(lambda g: g.loss.quantile(.9))\n',
    "syspath_scrub": 'sys.path[:] = [p for p in sys.path if ".toolbox/tools/ziya" not in p]\n',
}

NEAR_MISSES = {
    # D-54: the call is in a different function after a dedent
    "nocache_loop": 'for k in cfg:\n    pass\n\ndef latest():\n    return q("SELECT max(ts) FROM t", nocache=True)\n',
    "config_from_source": 'LEB = open("anand_loss7d.txt").read().split("LEB = [")[1]\n',
    # the handler names the errors it retries
    "retry_loop": ("for i in range(3):\n    try:\n        r = q(sql)\n        break\n"
                   "    except (TimeoutError, ConnectionError):\n        time.sleep(2)\n"),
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


def test_no_rule_is_keyed_on_one_librarys_helper():
    # nocache_loop and retry_loop used to match only `nocache=` and a bare
    # `q(` call, the names of one connector skill's helper.
    by = {r.id: r for r in L.RULES}
    for rid in ("nocache_loop", "retry_loop"):
        assert "q(" not in by[rid].message, rid
        assert "q\\(" not in by[rid].pattern.pattern, rid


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


# ── nocache_loop: any usual spelling of "do not use the cache" ────────────

@pytest.mark.parametrize("kw", [
    "nocache=True", "no_cache=True", "bypass_cache=True", "skip_cache=True", "ignore_cache=True",
    "disable_cache=True", "force_refresh=True", "force_download=True",
    "use_cache=False", "cache=False", "cached=False", "use_query_cache=False", "from_cache=False",
])
def test_cache_bypass_spellings_fire_in_a_loop(kw):
    text = f"for u in urls:\n    r = client.fetch(u, {kw})\n"
    assert [(h["id"], h["line"]) for h in L.lint_python(text)] == [("nocache_loop", 2)]
    # The same call outside the loop is not the pattern.
    assert "nocache_loop" not in _ids(f"r = client.fetch(u, {kw})\nfor u in urls:\n    pass\n")


@pytest.mark.parametrize("kw", [
    "nocache=False", "use_cache=True", "cache=True", "cache=None", "cache_dates=False",
    "my_use_cache=False", "cache_dir=False", "force=True", "refresh=True", "nocache=flag",
])
def test_keywords_that_do_not_switch_a_cache_off_stay_silent(kw):
    assert "nocache_loop" not in _ids(f"for u in urls:\n    r = client.fetch(u, {kw})\n")
    assert "nocache_loop" in _ids("for u in urls:\n    r = client.fetch(u, use_cache=False)\n")


def test_cache_assignment_in_a_loop_is_not_a_call_keyword():
    text = "for m in models:\n    m.config.use_cache = False\n    cache = False\n"
    assert "nocache_loop" not in _ids(text)
    assert "nocache_loop" in _ids("for m in models:\n    m.run(use_cache=False)\n")


def test_cache_bypass_in_a_multi_line_call_fires_on_the_keyword_line():
    text = "for u in urls:\n    r = client.fetch(\n        u,\n        use_cache=False,\n    )\n"
    assert [(h["id"], h["line"]) for h in L.lint_python(text)] == [("nocache_loop", 4)]


def test_generalised_spelling_uses_the_fallback_when_the_block_does_not_parse():
    partial = "for t in slices:\n    rows = fetch(t, use_cache=False)\n    x = (\n"
    assert _ids(partial) == ["nocache_loop"]
    assert L.STATS["regex_fallbacks"] >= 1


# ── the fast candidate searches find what the rule patterns find ──────────

def _pattern_offsets(rule_id, text):
    return [m.start() for m in {r.id: r for r in L.RULES}[rule_id].pattern.finditer(text)]


def test_bypass_offsets_equal_the_rule_pattern():
    names = ["nocache", "no_cache", "use_cache", "cache", "cached", "use_query_cache", "skip_cache",
             "force_refresh", "force_download", "my_use_cache", "cache_dir", "nocaches", "xcache",
             "use_cached_results", "refresh", "obj.cache", "self.use_cache"]
    ops = ["=", " = ", "==", " == ", "!=", " :=", "\t=\t", " =\n    "]
    vals = ["True", "False", "None", "Truex", "flag", "True)", "False,"]
    text = "".join(f"    f(a, {n}{o}{v})\n" for n in names for o in ops for v in vals)
    want = _pattern_offsets("nocache_loop", text)
    assert len(want) > 40                                  # the fixture has matches to compare
    assert L._bypass_offsets(text) == want


def test_blanket_except_offsets_equal_the_rule_pattern():
    heads = ["except:", "except Exception:", "except BaseException as e:", "except (ValueError, Exception):",
             "except ValueError:", "except MyException:", "except requests.RequestException as e:",
             "except  Exception  as  e  :", "except Exception as e:  # noqa", "exceptional = 1",
             "x = 1  # except Exception:", "except Exception as e: pass"]
    text = "".join(f"{' ' * ind}{h}\n" for h in heads for ind in (0, 4, 8)) + "\texcept:\n"
    want = _pattern_offsets("retry_loop", text)
    assert len(want) >= 20
    assert L._blanket_except_offsets(text) == want


# ── retry_loop: the shape of a retry, whatever is called ──────────────────

RETRY = ("for attempt in range(5):\n    try:\n        rows = {call}\n        break\n"
         "    except Exception as e:\n        time.sleep(2 ** attempt)\n")


@pytest.mark.parametrize("call", ["q(sql)", "df.q(sql)", "requests.get(url, timeout=30)",
                                  "client.query(sql).result()", "fetch()"])
def test_retry_rule_does_not_depend_on_what_is_called(call):
    hints = L.lint_python(RETRY.format(call=call))
    assert [(h["id"], h["line"]) for h in hints] == [("retry_loop", 5)]   # the except line


@pytest.mark.parametrize("name,text", [
    ("bare except in a while loop",
     "while True:\n    try:\n        x = get()\n        break\n    except:\n        time.sleep(1)\n"),
    ("return on success",
     "def pull():\n    for _ in range(3):\n        try:\n            return get()\n"
     "        except BaseException:\n            pass\n"),
    ("break after the try, handler continues",
     "for i in range(4):\n    try:\n        x = get()\n    except Exception:\n"
     "        time.sleep(1)\n        continue\n    break\n"),
    ("re-raising only on the last attempt still retries permanent errors",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception:\n"
     "        if i == 2:\n            raise\n        time.sleep(1)\n"),
    ("keeping the exception but deciding only on the attempt number",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception as e:\n"
     "        last = e\n        if i == 2:\n            raise last\n        time.sleep(1)\n"),
    ("a tuple that includes Exception",
     "for i in range(3):\n    try:\n        x = get()\n        break\n"
     "    except (ValueError, Exception):\n        pass\n"),
    ("delays listed in a tuple",
     "for delay in (1, 2, 4):\n    try:\n        x = get()\n        break\n"
     "    except Exception:\n        time.sleep(delay)\n"),
])
def test_blanket_retry_shapes_fire(name, text):
    assert "retry_loop" in _ids(text), name


@pytest.mark.parametrize("name,text", [
    ("the handler names the errors it retries", NEAR_MISSES["retry_loop"]),
    ("the handler inspects the exception and gives up on some",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception as e:\n"
     "        if not is_transient(e):\n            raise\n        time.sleep(1)\n"),
    ("an isinstance check on the exception",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception as err:\n"
     "        if isinstance(err, PermissionError):\n            raise\n        time.sleep(1)\n"),
    ("the handler decides on a value derived from the exception",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception as e:\n"
     "        err = str(e)\n        transient = 'timed out' in err or 'Throttling' in err\n"
     "        if not transient:\n            raise\n        time.sleep(1)\n"),
    ("skipping bad items: success does not leave the loop",
     "for row in rows:\n    try:\n        out.append(parse(row))\n    except Exception:\n"
     "        continue\n"),
    ("skipping bad items over a range",
     "for i in range(len(rows)):\n    try:\n        out.append(parse(rows[i]))\n"
     "    except Exception:\n        time.sleep(0.1)\n"),
    ("a service loop that must stay up",
     "while running:\n    try:\n        step()\n    except Exception:\n"
     "        log.exception('step')\n        time.sleep(1)\n"),
    ("the first candidate that works",
     "def load_any(paths):\n    for p in paths:\n        try:\n            return load(p)\n"
     "        except Exception:\n            continue\n"),
    ("the handler always re-raises",
     "for i in range(3):\n    try:\n        x = get()\n        break\n    except Exception:\n"
     "        cleanup()\n        raise\n"),
    ("a blanket except outside any loop",
     "try:\n    x = get()\nexcept Exception:\n    time.sleep(1)\n"),
])
def test_loops_that_are_not_blanket_retries_stay_silent(name, text):
    assert "retry_loop" not in _ids(text), name
    assert "retry_loop" in _ids(EXAMPLES["retry_loop"])          # the rule is live


def test_retry_in_a_block_that_does_not_parse_gives_no_hint_and_does_not_raise():
    # retry_loop has no regex fallback: an unparseable block is dropped.
    broken = EXAMPLES["retry_loop"] + "        y = (\n"
    assert "retry_loop" not in _ids(broken)
    assert "retry_loop" in _ids(EXAMPLES["retry_loop"] + "y = 1\n")


@pytest.mark.skipif(sys.version_info < (3, 12),
                    reason="an invalid escape is a DeprecationWarning before 3.12")
def test_parsing_a_script_with_an_invalid_escape_does_not_warn():
    # ast.parse reports the linted script's invalid escape as a SyntaxWarning,
    # which the server would print once per script and line.
    text = EXAMPLES["retry_loop"].replace("q(sql)", "q('\\d+')")
    assert "'\\d+'" in text
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        ast.parse(text)                                   # control: parsed plainly, it warns
        assert [w for w in seen if issubclass(w.category, SyntaxWarning)]
    L.reset_for_tests()                                   # so the block is parsed, not cached
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        L.install_parse_warning_filter()
        assert "retry_loop" in _ids(text)                 # it was parsed and decided
        assert L.STATS["block_parses"] >= 1
        assert not [w for w in seen if issubclass(w.category, SyntaxWarning)]


def test_line_pragma_on_the_except_line_suppresses_retry_loop():
    text = EXAMPLES["retry_loop"].replace(
        "except Exception:", "except Exception:  # ziya: lint-ok retry_loop")
    assert text != EXAMPLES["retry_loop"] and "retry_loop" not in _ids(text)


def test_cost_many_blanket_excepts_in_loops_parse_within_the_budget(monkeypatch):
    # Every function holds a loop and a blanket except, and none is a retry:
    # each block has to be parsed to find that out, up to the budget.
    fn = ("def step_{i}(xs):\n    for x in xs:\n        try:\n            work(x, {i})\n"
          "        except Exception:\n            pass\n\n")
    text = "".join(fn.format(i=i) for i in range(4200))
    assert 400 * 1024 < len(text) <= L.SCAN_CAP_BYTES
    parsed = []
    real = ast.parse

    def spy(src, *a, **kw):
        parsed.append(len(src))
        return real(src, *a, **kw)

    monkeypatch.setattr(ast, "parse", spy)
    assert L.lint_python(text, path="/p/many.py") == []
    monkeypatch.setattr(ast, "parse", real)
    assert parsed and sum(parsed) <= L.RETRY_PARSE_BUDGET < len(text)
    dt = _best(lambda: L.lint_python(text, path="/p/many.py"), n=3)
    print(f"\nlint {len(text) // 1024} KB, 4200 blanket excepts in loops: {dt * 1000:.1f} ms")
    assert dt < 0.250 * CI_MARGIN


@pytest.mark.parametrize("name,fn", [
    ("no loop in the block",
     "def step_{i}(x):\n    try:\n        return work(x, {i})\n    except Exception:\n"
     "        return None\n\n"),
    ("a loop in the block, but the try is not in it",
     "def step_{i}(xs):\n    for x in xs:\n        work(x, {i})\n    try:\n        done({i})\n"
     "    except Exception:\n        pass\n\n"),
    ("the try is under an if inside the loop",
     "def step_{i}(xs):\n    for x in range(3):\n        if x:\n            try:\n"
     "                return work(x, {i})\n            except Exception:\n                pass\n\n"),
])
def test_a_blanket_except_whose_try_is_not_directly_in_a_loop_is_not_parsed(monkeypatch, name, fn):
    # A blanket except is common and most are not in a retry: the indentation
    # test rules these out without a parse (776 repo files: 91 ms before the
    # rule was generalised, 1,702 ms with a parse per blanket except).
    text = "".join(fn.format(i=i) for i in range(300))
    parsed = []
    real = ast.parse
    monkeypatch.setattr(ast, "parse",
                        lambda src, *a, **kw: (parsed.append(len(src)), real(src, *a, **kw))[1])
    assert L.lint_python(text, path="/p/noloop.py") == [], name
    assert parsed == [], name
    monkeypatch.setattr(ast, "parse", real)
    assert "retry_loop" in _ids(text + EXAMPLES["retry_loop"])       # the rule still ran


@pytest.mark.parametrize("name,text,line", [
    ("one-line try", "def runq(s):\n    for attempt in range(3):\n        try: return run(s)\n"
                     "        except Exception:\n            time.sleep(2)\n", 4),
    ("comment and blank line between the loop and the try",
     "for i in range(3):\n    # one attempt\n\n    try:\n        x = get()\n        break\n"
     "    except Exception:\n        pass\n", 7),
    ("an earlier handler on the same try",
     "while True:\n    try:\n        x = get()\n        break\n    except KeyError:\n        raise\n"
     "    except Exception:\n        time.sleep(1)\n", 7),
    ("a loop header spread over two lines",
     "for a, b in range(\n        3):\n    try:\n        x = get()\n        break\n"
     "    except Exception:\n        pass\n", 6),
])
def test_layouts_the_indentation_test_must_let_through(name, text, line):
    assert [(h["id"], h["line"]) for h in L.lint_python(text)] == [("retry_loop", line)], name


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
