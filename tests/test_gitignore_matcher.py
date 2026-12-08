"""The ignore-rule matcher normalises a path once per check, not once per rule.

``parse_gitignore_patterns`` returns the function every tree scan, the
documentation walk, the AST indexer and the file watcher call for each path
they see.  It used to call ``IgnoreRule.match`` per rule, and each call
normalised the path and took it relative to the rule's base with pathlib:
about 43 µs a rule.  Measured 2026-12-05 on real rule sets: 2.5 ms a path
against one project's 135 rules and 22 ms against the 501 rules of a
directory of many repositories, where the documentation walk had read 2,032
of 3,102 directories after 45 s.  With the matcher below the same checks
take 25 µs and 44 µs, and that walk 0.8 s.

The answers must not change.  ``IgnoreRule.match`` and ``handle_negation``
are still in the module and are the reference here.
"""
import os
import re
from pathlib import Path

import pytest

from app.utils import gitignore_parser as gp


def _rules(patterns):
    """The rules ``parse_gitignore_patterns`` builds, for the reference."""
    out = []
    for n, (pattern, directory) in enumerate(patterns, start=1):
        rule = gp.rule_from_pattern(pattern, base_path=gp._normalize_path(directory),
                                    source=("in-memory", n))
        if rule:
            out.append(rule)
    return out


def _reference(patterns):
    rules = _rules(patterns)
    if any(r.negation for r in rules):
        return lambda path: gp.handle_negation(path, rules)
    return lambda path: any(r.match(path) for r in rules)


PLAIN = [
    "node_modules", "*.pyc", "build/", "/dist", "docs/*.tmp", "**/cache", "logs/**",
    "*.py[cod]", "a?c", "# a comment", "", "/", "sp ace", "[unclosed", "x[!a-c]z",
]
NEGATED = PLAIN + [
    "*.md", "!AGENTS.md", "/notes/*.md", "!/notes/AGENTS.md", "keep/", "!keep/",
    "!**/cache", "again.md", "!again.md", "again.md",
]
NAMES = [
    "", "a.pyc", "abc", "a/c", "node_modules", "node_modules/x/y.js", "build", "build/",
    "build/out.o", "dist", "src/dist", "docs/a.tmp", "docs/sub/a.tmp", "x/cache",
    "x/cache/", "cache/f", "logs/a/b", "README.md", "AGENTS.md", "notes/README.md",
    "notes/AGENTS.md", "keep", "keep/", "keep/f.md", "again.md", "sp ace", "[unclosed",
    "xdz", "xaz", "src/main.py", "src/", ".", "./", "pkg", "pkg/", "pkg/sub/a.pyc",
    "pkg/sub/", "pkg/keep/", "pkg/AGENTS.md", "pkg/notes/x.md",
]


def _corpus(root: Path):
    """(pattern sets, paths): several bases, inside and outside them."""
    bases = [str(root), str(root / "pkg"), str(root / "pkg" / "sub"), os.sep]
    if os.sep == "/":
        bases.append("//net/share")          # pathlib keeps '//' apart from '/'
    sets = {
        "plain": [(p, b) for b in bases for p in PLAIN],
        "negated": [(p, b) for b in bases for p in NEGATED],
        # Bases interleaved, so neighbouring rules rarely share one.
        "interleaved": [(p, bases[i % len(bases)]) for i, p in enumerate(NEGATED * 3)],
    }
    paths = []
    for top in [str(root), str(root.parent / "elsewhere"), os.sep.rstrip(os.sep)]:
        for name in NAMES:
            paths.append(f"{top}/{name}" if name else top or os.sep)
    paths += [Path(p) for p in paths[:len(NAMES)]]
    paths += ["src/main.py", "build/", "notes/AGENTS.md", "../elsewhere/a.pyc"]   # relative to cwd
    if os.sep == "/":
        paths += ["//net/share/build/x", "//net/share/AGENTS.md", "//net/other/a.pyc",
                  "/net/share/a.pyc", "//", "/"]
    return sets, paths


@pytest.mark.parametrize("plain_paths", [True, False], ids=["string", "pathlib"])
@pytest.mark.parametrize("which", ["plain", "negated", "interleaved"])
def test_answers_are_those_of_the_per_rule_matcher(tmp_path, monkeypatch, which, plain_paths):
    if plain_paths and not gp._PLAIN_PATHS:
        pytest.skip("paths are not compared as plain strings on this platform")
    monkeypatch.setattr(gp, "_PLAIN_PATHS", plain_paths)
    root = tmp_path / "root"
    root.mkdir()
    monkeypatch.chdir(root)
    sets, paths = _corpus(root)
    patterns = sets[which]
    should_ignore = gp.parse_gitignore_patterns(patterns)
    reference = _reference(patterns)

    got = [should_ignore(p) for p in paths]
    want = [reference(p) for p in paths]
    wrong = [(str(p), g, w) for p, g, w in zip(paths, got, want) if g != w]
    assert wrong == []
    # The corpus exercises both answers, so agreement means something.
    assert want.count(True) > 20 and want.count(False) > 20
    assert all(type(g) is bool for g in got)


def test_a_path_is_normalised_once_however_many_rules_there_are(tmp_path, monkeypatch):
    patterns = [(f"gen{i}/", str(tmp_path)) for i in range(60)]
    patterns += [("*.log", str(tmp_path / "pkg")), ("*.tmp", str(tmp_path / "other"))]
    should_ignore = gp.parse_gitignore_patterns(patterns)

    normalised, built = [], []
    real_abspath, real_path = gp.abspath, gp.Path
    monkeypatch.setattr(gp, "abspath", lambda p: (normalised.append(p), real_abspath(p))[1])
    monkeypatch.setattr(gp, "Path", lambda *a: (built.append(a), real_path(*a))[1])
    # Each expression was compiled when the rules were read.
    monkeypatch.setattr(gp.re, "search",
                        lambda *a, **k: pytest.fail("an expression was looked up during a check"))

    # No rule matches, so every rule is consulted.
    assert should_ignore(str(tmp_path / "pkg" / "src" / "main.py")) is False
    assert len(normalised) == 1                  # 62 with the per-rule matcher
    assert len(built) <= 1                       # 62; none where paths are plain strings
    if gp._PLAIN_PATHS:
        assert built == []
    # The rules do apply: the last of the 60, and one under a nested base.
    assert should_ignore(str(tmp_path / "gen59") + "/") is True
    assert should_ignore(str(tmp_path / "pkg" / "a.log")) is True
    assert should_ignore(str(tmp_path / "a.log")) is False       # outside that base
    assert len(normalised) == 4


def test_later_rules_still_override_earlier_ones(tmp_path):
    root = str(tmp_path)
    should_ignore = gp.parse_gitignore_patterns([
        ("*.md", root), ("!AGENTS.md", root),            # a negation re-includes
        ("again.md", root), ("!again.md", root), ("again.md", root),   # and can be undone
        ("!*.md", str(tmp_path / "docs")),               # a nested base overrides the root's
        ("cache/", root), ("!cache/", str(tmp_path / "keep")),
    ])
    at = lambda *parts: os.path.join(root, *parts)       # noqa: E731
    assert should_ignore(at("README.md")) is True
    assert should_ignore(at("AGENTS.md")) is False
    assert should_ignore(at("lib", "AGENTS.md")) is False
    assert should_ignore(at("again.md")) is True
    assert should_ignore(at("docs", "guide.md")) is False
    assert should_ignore(at("cache") + "/") is True
    assert should_ignore(at("keep", "cache") + "/") is False
    assert should_ignore(at("src", "main.py")) is False


def test_an_expression_that_does_not_compile_fails_when_used_as_before():
    rule = gp.IgnoreRule(pattern="broken", regex="(", negation=False, directory_only=False,
                         anchored=False, base_path=None, source=None)
    should_ignore = gp._compile_matcher([rule])          # reading the rules does not raise
    with pytest.raises(re.error):
        rule.match("/x")                                 # the per-rule matcher
    with pytest.raises(re.error):
        should_ignore("/x")


def test_no_rules_ignore_nothing():
    assert gp.parse_gitignore_patterns([])("/anything") is False
    assert gp.parse_gitignore_patterns([("# only a comment", "/")])("/anything") is False


# ── the outer surface: a walk that checks every path it sees ──────────────

@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZIYA_INCLUDE_DIRS", raising=False)
    monkeypatch.delenv("ZIYA_INCLUDE_ONLY_DIRS", raising=False)
    root = tmp_path / "project"
    root.mkdir()
    (root / ".gitignore").write_text("/generated/\n/notes/*.md\n!/notes/AGENTS.md\n")
    for name in ("AGENTS.md", "README.md", "lib/AGENTS.md", "generated/AGENTS.md",
                 "notes/AGENTS.md", "notes/README.md", "lib/cache/AGENTS.md",
                 "src/a/b/AGENTS.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("guidance\n")
    (root / "lib" / ".gitignore").write_text("cache/\n")
    return root


def test_the_documentation_walk_normalises_each_path_it_checks_once(project, monkeypatch):
    from app.services import folder_service

    normalised = []
    real_abspath = gp.abspath
    monkeypatch.setattr(gp, "abspath", lambda p: (normalised.append(p), real_abspath(p))[1])
    per_check, seen = [], {}
    real_parse = gp.parse_gitignore_patterns

    def parse(patterns):
        seen["rules"] = len(patterns)
        should_ignore = real_parse(patterns)

        def counted(path):
            before = len(normalised)
            answer = should_ignore(path)
            per_check.append(len(normalised) - before)
            return answer
        return counted

    monkeypatch.setattr(gp, "parse_gitignore_patterns", parse)
    keys = folder_service.collect_documentation_file_keys(
        str(project), True, str(project), readme_root_only=True)

    # The walk ran with the project's rules and they were applied.
    assert set(keys) == {"AGENTS.md", "README.md", "lib/AGENTS.md", "notes/AGENTS.md",
                         "src/a/b/AGENTS.md"}
    assert seen["rules"] >= 4 and len(per_check) >= 10
    # Up to one normalisation per rule with the per-rule matcher.
    assert set(per_check) == {1}
