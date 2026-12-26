#!/usr/bin/env python3
"""Fail a test run only for failures that are not already known.

The suite has failures that predate the gate.  Requiring zero would leave
the gate permanently red and therefore ignored, so the known ones are
listed in a baseline file and the gate fails on anything else:

    python scripts/ci_gate.py check  --junit junit.xml --baseline tests/known_failures.txt
    python scripts/ci_gate.py update --junit junit.xml --baseline tests/known_failures.txt
    python scripts/ci_gate.py check  --jest jest.json --baseline tests/known_failures_frontend.txt

``check`` exits 1 when
  * a test failed or errored that the baseline does not list;
  * the result files hold no test at all (a run that collected nothing must
    not pass);
  * with ``--strict``: a listed test ran and passed, so the list can only
    shrink.  Remove the line (or run ``update``).
A listed test that did not run (skipped, deselected, not collected) is
reported and never fails the gate.

``update`` rewrites the baseline from the junit files, keeping the leading
comment block.

Baseline: one test id per line, ``<classname>::<name>`` as junit records
them (``tests.test_x.TestY::test_z[param]``); ``#`` starts a comment.
"""
import argparse
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Set, Tuple

FAILED, PASSED, SKIPPED = "failed", "passed", "skipped"
_RANK = {SKIPPED: 0, PASSED: 1, FAILED: 2}


def read_junit(paths: Iterable[str]) -> Dict[str, str]:
    """``{test id: failed|passed|skipped}`` over every file.  A test that
    failed in any file is failed."""
    out: Dict[str, str] = {}
    for path in paths:
        for case in ET.parse(path).getroot().iter("testcase"):
            cls, name = case.get("classname") or "", case.get("name") or ""
            tid = f"{cls}::{name}" if cls else name
            if case.find("failure") is not None or case.find("error") is not None:
                state = FAILED
            elif case.find("skipped") is not None:
                state = SKIPPED
            else:
                state = PASSED
            # Across files (shards, reruns): failed beats passed beats skipped.
            if _RANK[state] > _RANK.get(out.get(tid, ""), -1):
                out[tid] = state
    return out


def read_jest(paths: Iterable[str]) -> Dict[str, str]:
    """The same map from jest's ``--json`` output.  Ids are
    ``<file from src/>::<full test name>``; a suite that failed to run (no
    assertion results) is one failed id, the file itself."""
    import json
    out: Dict[str, str] = {}
    states = {"passed": PASSED, "failed": FAILED}
    for path in paths:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        for suite in data.get("testResults") or []:
            name = str(suite.get("name") or "").replace("\\", "/")
            rel = name.split("/src/", 1)[1] if "/src/" in name else name
            asserts = suite.get("assertionResults") or []
            if not asserts and suite.get("status") == "failed":
                out[rel] = FAILED
            for a in asserts:
                tid = f"{rel}::{a.get('fullName') or a.get('title')}"
                state = states.get(a.get("status"), SKIPPED)
                if _RANK[state] > _RANK.get(out.get(tid, ""), -1):
                    out[tid] = state
    return out


def _read(args) -> Dict[str, str]:
    results = read_junit(args.junit or [])
    results.update(read_jest(args.jest or []))
    return results


def read_baseline(path: str) -> Tuple[List[str], Set[str]]:
    """``(leading comment lines, ids)``.  A missing file is an empty baseline."""
    p = Path(path)
    if not p.is_file():
        return [], set()
    header: List[str] = []
    ids: Set[str] = set()
    in_header = True
    for line in p.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if in_header and (s.startswith("#") or not s):
            header.append(line)
            continue
        in_header = False
        if s and not s.startswith("#"):
            ids.add(s)
    return header, ids


def compare(results: Dict[str, str], known: Set[str]) -> Dict[str, List[str]]:
    failed = {t for t, s in results.items() if s == FAILED}
    return {
        "new": sorted(failed - known),
        "fixed": sorted(t for t in known if results.get(t) == PASSED),
        "not_run": sorted(t for t in known if results.get(t) in (None, SKIPPED)),
        "known": sorted(failed & known),
    }


def _show(title: str, ids: List[str], limit: int = 200) -> None:
    if not ids:
        return
    print(f"\n{title} ({len(ids)}):")
    for t in ids[:limit]:
        print(f"  {t}")
    if len(ids) > limit:
        print(f"  ... and {len(ids) - limit} more")


def cmd_check(args) -> int:
    results = _read(args)
    if not results:
        print("ci_gate: the result files hold no test. A run that collected nothing does not pass.")
        return 1
    _header, known = read_baseline(args.baseline)
    c = compare(results, known)
    n = {s: sum(1 for v in results.values() if v == s) for s in (PASSED, FAILED, SKIPPED)}
    print(f"ci_gate: {n[PASSED]} passed, {n[FAILED]} failed ({len(c['known'])} known), {n[SKIPPED]} skipped; "
          f"baseline lists {len(known)}")
    _show("NEW failures, not in the baseline", c["new"])
    _show("Listed in the baseline and now passing: remove these lines", c["fixed"])
    _show("Listed in the baseline and not run here", c["not_run"], limit=20)
    if c["new"]:
        print(f"\nci_gate: FAIL. {len(c['new'])} new failure(s). Fix them; do not add them to {args.baseline}.")
        return 1
    if args.strict and c["fixed"]:
        print(f"\nci_gate: FAIL (--strict). {len(c['fixed'])} baseline entr(ies) now pass; remove them "
              f"so they cannot regress unnoticed.")
        return 1
    print("\nci_gate: ok, no new failures.")
    return 0


def cmd_update(args) -> int:
    results = _read(args)
    if not results:
        print("ci_gate: the result files hold no test; baseline not changed.")
        return 1
    header, _known = read_baseline(args.baseline)
    failed = sorted(t for t, s in results.items() if s == FAILED)
    Path(args.baseline).write_text("\n".join(header + failed) + "\n", encoding="utf-8")
    print(f"ci_gate: wrote {len(failed)} known failure(s) to {args.baseline}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("check", cmd_check), ("update", cmd_update)):
        p = sub.add_parser(name)
        p.add_argument("--junit", nargs="+", help="pytest --junitxml files")
        p.add_argument("--jest", nargs="+", help="jest --json --outputFile files")
        p.add_argument("--baseline", required=True)
        if name == "check":
            p.add_argument("--strict", action="store_true",
                           help="also fail when a baseline entry now passes")
        p.set_defaults(fn=fn)
    args = ap.parse_args(argv)
    if not args.junit and not args.jest:
        ap.error("give --junit and/or --jest")
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
