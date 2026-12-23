#!/usr/bin/env python3
"""Index the ``## [Unreleased]`` changelog entries against the dirty tree.

This is the deterministic half of release planning.  It is release-agnostic:
nothing here names a version, a file, or an entry.  Everything is derived
from two inputs that already exist at sweep time:

  * the ``- `` entries under ``## [Unreleased]`` in CHANGELOG.md, which ARE
    the enumeration of the release's logical changes, and
  * ``git status --porcelain``, which is the set of paths that can ship.

Each entry gets a stable ``entry_id`` (a slug of its bolded lead sentence),
and every changed path is placed in exactly one bucket:

  claimed    named by exactly one entry   -> that entry stages the whole file
  contended  named by two or more entries -> hunks must be split between them
                                              (see release_hunks.py)
  unclaimed  named by no entry            -> needs triage (assign / new entry /
                                              exclude as in-progress work)

Paths an entry cites that are NOT changed are reported as
``dropped_citations``: a few are normal (the work already shipped), a large
count means the changelog is describing a different tree.

Usage:
  release_plan.py index [--root DIR] [--ledger PATH] [--json]

  --ledger PATH  merge the result into PATH under the key ``entry_index``
                 (the file is created if missing; other keys are preserved)
  --json         print the full index as JSON instead of the summary

Exit status is 0 whenever the index was built; the caller decides what an
unclaimed or contended path means for its stage.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import defaultdict

# A cited path is a backticked token with a directory separator and a file
# extension and no whitespace.  Brace groups (``a/{b,c}.ts``) are expanded.
_CITE = re.compile(r"`([^`\s]+)`")
_EXT = re.compile(r"\.[A-Za-z0-9]+$")
_BRACE = re.compile(r"\{([^{}]*)\}")

SLUG_MAX = 60


def git(args, root):
    return subprocess.run(["git", *args], cwd=root, capture_output=True,
                          text=True, check=False).stdout


def repo_root(explicit=None):
    if explicit:
        return os.path.abspath(explicit)
    top = git(["rev-parse", "--show-toplevel"], os.getcwd()).strip()
    return top or os.getcwd()


# ---------------------------------------------------------------- changelog

def unreleased_section(text):
    """Return the body of ``## [Unreleased]`` up to the next ``## [`` header."""
    m = re.search(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[|\Z)", text,
                  re.S | re.M)
    return m.group(1) if m else ""


def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    if len(s) > SLUG_MAX:
        s = s[:SLUG_MAX].rsplit("-", 1)[0] or s[:SLUG_MAX]
    return s or "entry"


def expand_braces(token):
    m = _BRACE.search(token)
    if not m:
        return [token]
    out = []
    for alt in m.group(1).split(","):
        out.extend(expand_braces(token[:m.start()] + alt.strip() + token[m.end():]))
    return out


def cited_paths(entry_text):
    paths = []
    for raw in _CITE.findall(entry_text):
        for tok in expand_braces(raw):
            tok = tok.strip().lstrip("./")
            if "/" in tok and _EXT.search(tok):
                paths.append(tok)
    # preserve order, drop duplicates
    seen, out = set(), []
    for p in paths:
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out


def parse_entries(changelog_text):
    """One record per ``- `` item under [Unreleased].

    Indented continuation lines are folded into the preceding entry.  The
    ``### `` heading in force is recorded on each entry.
    """
    heading, items = None, []
    for line in unreleased_section(changelog_text).split("\n"):
        if line.startswith("### "):
            heading = line[4:].strip()
        elif line.startswith("- "):
            items.append([heading, line])
        elif items and line.startswith("  ") and line.strip():
            items[-1][1] += " " + line.strip()

    entries, used = [], defaultdict(int)
    for i, (head, text) in enumerate(items):
        b = re.match(r"- \*\*(.+?)\*\*", text)
        lead = b.group(1) if b else text[2:].strip()
        base = slugify(lead)
        used[base] += 1
        entry_id = base if used[base] == 1 else f"{base}-{used[base]}"
        entries.append({
            "i": i,
            "entry_id": entry_id,
            "heading": head,
            "title": lead[:120],
            "paths": cited_paths(text),
            "text": text,
        })
    return entries


# -------------------------------------------------------------------- tree

def dirty_paths(root):
    """All paths that could ship: tracked modifications/deletions/renames and
    untracked files (untracked directories expanded to their files).

    Returns ``(tracked, untracked)`` as sorted lists.  Gitignored paths never
    appear in porcelain output, so nothing here can name one.
    """
    tracked, untracked = set(), set()
    for line in git(["status", "--porcelain"], root).splitlines():
        if len(line) < 4:
            continue
        code, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1]
        if code == "??":
            if path.endswith("/"):
                out = git(["ls-files", "--others", "--exclude-standard", "--", path], root)
                untracked.update(p for p in out.splitlines() if p.strip())
            else:
                untracked.add(path)
        else:
            tracked.add(path)
    return sorted(tracked), sorted(untracked)


# ------------------------------------------------------------------- index

def build_index(root, committed=None):
    """``committed``: entry ids an earlier pass already committed (the
    ledger's ``groups_done``).  Such an entry's citation no longer claims a
    path: a file it names that is dirty again carries a later change the
    entry does not describe, so the path is unclaimed and goes to triage.
    Counting the claim left the path owned by an entry the commit plan
    defers as already committed, and nothing re-triaged it (run
    cli-97476739fd29, 2026-11-18: plotlyPlugin.ts)."""
    changelog = os.path.join(root, "CHANGELOG.md")
    with open(changelog, encoding="utf-8") as fh:
        entries = parse_entries(fh.read())
    tracked, untracked = dirty_paths(root)
    dirty = set(tracked) | set(untracked)
    done = set(committed or ())

    claims = defaultdict(list)
    dropped = []
    for e in entries:
        live = []
        for p in e["paths"]:
            if p in dirty:
                live.append(p)
                if e["entry_id"] not in done:
                    claims[p].append(e["entry_id"])
            else:
                dropped.append({"entry_id": e["entry_id"], "path": p})
        e["live_paths"] = live

    claimed = {p: ids[0] for p, ids in claims.items() if len(ids) == 1}
    contended = {p: ids for p, ids in claims.items() if len(ids) > 1}
    unclaimed = sorted(p for p in dirty if p not in claims)

    # Entries whose cited files are all absent from the tree: the work shipped
    # already (a stale entry) or the citations are wrong.  Either way they
    # have nothing to stage and the commit loop must not expect a commit.
    no_live = [e["entry_id"] for e in entries if e["paths"] and not e["live_paths"]]
    no_paths = [e["entry_id"] for e in entries if not e["paths"]]

    return {
        "entries": [{k: v for k, v in e.items() if k != "text"} for e in entries],
        "claimed": claimed,
        "contended": contended,
        "unclaimed": unclaimed,
        "untracked": untracked,
        "dropped_citations": dropped,
        "entries_without_live_paths": no_live,
        "entries_without_cited_paths": no_paths,
        "counts": {
            "entries": len(entries),
            "dirty": len(dirty),
            "tracked": len(tracked),
            "untracked": len(untracked),
            "claimed": len(claimed),
            "contended": len(contended),
            "unclaimed": len(unclaimed),
            "dropped_citations": len(dropped),
        },
    }


def merge_into_ledger(ledger_path, index):
    data = {}
    if os.path.exists(ledger_path):
        with open(ledger_path, encoding="utf-8") as fh:
            try:
                data = json.load(fh) or {}
            except json.JSONDecodeError:
                data = {}
    data["entry_index"] = index
    os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
    with open(ledger_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=1)


def print_summary(index):
    c = index["counts"]
    print(f"entries:            {c['entries']}")
    print(f"dirty paths:        {c['dirty']}  (tracked {c['tracked']}, untracked {c['untracked']})")
    print(f"claimed (1 entry):  {c['claimed']}")
    print(f"contended (>1):     {c['contended']}")
    print(f"unclaimed (0):      {c['unclaimed']}")
    print(f"dropped citations:  {c['dropped_citations']}")
    print(f"entries w/o live paths (already shipped?): {len(index['entries_without_live_paths'])}")
    print(f"entries citing no paths:                  {len(index['entries_without_cited_paths'])}")
    if index["contended"]:
        print("\ncontended files:")
        for p, ids in sorted(index["contended"].items(), key=lambda kv: -len(kv[1])):
            print(f"  {len(ids):2d}  {p}")
    if index["unclaimed"]:
        print("\nunclaimed paths:")
        for p in index["unclaimed"]:
            print(f"      {p}")


def referenced_by_tracked(path, root):
    """Whether a tracked file names this path, the way an import or a
    script reference would.

    The needle is the file name without its extension -- distinctive enough
    on its own when it carries a ``_`` or ``-`` or is long -- and otherwise
    the parent directory plus that stem, so ``frontend/src/utils/references.ts``
    is looked up as ``utils/references`` (what ``../utils/references`` imports
    contain) instead of the word "references".  Searches the work tree's
    tracked files, which is what the next commit will hold."""
    stem = os.path.splitext(os.path.basename(path.rstrip("/")))[0]
    if not stem:
        return False
    parent = os.path.basename(os.path.dirname(path.rstrip("/")))
    if not parent:
        # A top-level file is named with its extension: its bare stem is
        # often an ordinary word that any file could contain.
        needle = os.path.basename(path.rstrip("/"))
    elif "_" in stem or "-" in stem or len(stem) >= 15:
        needle = stem
    else:
        needle = f"{parent}/{stem}"
    # A tracked file with the same name elsewhere (the real
    # ``__tests__/diffSupersedeParity.test.ts`` beside a scratch copy under
    # ``tmpPatched/``) is what a bare-stem hit names; require the parent too.
    base = os.path.basename(path.rstrip("/"))
    twins = [p for p in git(["ls-files", "--", f"*{base}"], root).splitlines()
             if p.strip() and p != path and os.path.basename(p) == base]
    if twins and parent:
        needle = f"{parent}/{stem}"
    out = git(["grep", "-l", "-F", "-e", needle], root)
    # Prose (CHANGELOG, design notes) citing a path is not code that needs it.
    return any(line.strip() and line.strip() != path and not line.strip().endswith(".md")
               for line in out.splitlines())


def triaged_paths(triage_dir, untracked=None, rejected=None,
                  entry_ids=None, stale=None, committed=None, root=None):
    """Paths that already carry a verdict in some ``batch-*.json``.

    With ``untracked`` (the index's untracked list), an ``exclude`` verdict on
    any other path -- a tracked modification -- does not count: tracked
    modifications are always in scope, and the commit-plan builder defers
    such a path as an invalid exclusion.  Counting it here left it with a
    verdict nothing would act on, so it was never re-batched and stayed dirty
    through every rerun (run cli-d1103758c5d8: 54 files).  Each such path is
    appended to ``rejected`` when given, so the caller can say why it is
    back.  ``untracked=None`` (an index without the list) skips the check.

    With ``entry_ids`` (the current index's entry ids), an ``assign`` verdict
    naming an entry that is not among them does not count either: it was
    written against an earlier Unreleased section (a prior release's batch,
    or a batch made before CHANGELOG.md was rewritten), and the commit-plan
    builder defers it.  Run cli-188224db41e6 (2026-10-31) deferred 69 paths
    this way because they were never re-batched.  Such paths go to
    ``stale`` when given.  ``entry_ids=None`` skips the check.

    A verdict is also CONSUMED once the change it judged has been committed,
    and then it does not count: the path is dirty again, so what is dirty now
    is a later change no verdict has seen.  Two signs, either sufficient --
    an 'assign' naming an entry in ``committed`` (the ledger's
    ``groups_done``), or, with ``root``, a commit touching the path that is
    newer than the batch file.  Counting consumed verdicts deadlocked the
    sweep: this function called the paths triaged, the commit plan deferred
    them as "verdict points at an already-committed entry", and every rerun
    stopped at the release gate with the same deferrals (runs
    cli-600cd44c2821 and cli-97476739fd29, 2026-11-18: 9 paths).  They go
    to ``stale`` as well.  So does an 'assign' or 'new_entry' on a path
    whose working file was modified after the batch file was written.

    With ``root``, an 'exclude' on an untracked file that tracked code names
    (``referenced_by_tracked``) is rejected like an exclude on a tracked
    modification: the commit plan defers it as an invalid exclusion, and the
    reference usually landed after the verdict was written."""
    done = set()
    bad = set()
    old = set()
    allowed_exclude = set(untracked) if untracked is not None else None
    current = set(entry_ids) if entry_ids is not None else None
    committed_ids = set(committed or ())
    last_commit = {}
    referenced = {}

    def committed_since(path, when):
        if root is None:
            return False
        if path not in last_commit:
            out = git(["log", "-1", "--format=%ct", "--", path], root).strip()
            last_commit[path] = int(out) if out.isdigit() else None
        t = last_commit[path]
        return t is not None and t > when

    def edited_since(path, when):
        # The working file is newer than the verdict: what is dirty now is
        # not what the verdict judged.  The commit plan defers such a path
        # as "stale verdict", so counting it as triaged left it deferred on
        # every rerun (runs cli-ab9df4d0d7fc and cli-468cd2389e18,
        # 2026-12-09: two test files edited after their batch).  A deleted
        # path has no mtime and keeps its verdict.
        if root is None:
            return False
        try:
            return os.path.getmtime(os.path.join(root, path)) > when
        except OSError:
            return False

    def is_referenced(path):
        if root is None:
            return False
        if path not in referenced:
            referenced[path] = referenced_by_tracked(path, root)
        return referenced[path]

    if not os.path.isdir(triage_dir):
        return done
    for name in os.listdir(triage_dir):
        if not (name.startswith("batch-") and name.endswith(".json")):
            continue
        batch_path = os.path.join(triage_dir, name)
        try:
            written = os.path.getmtime(batch_path)
            with open(batch_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        verdicts = data.get("verdicts") if isinstance(data, dict) else data
        for v in verdicts or []:
            if (isinstance(v, dict) and v.get("path")
                    and v.get("disposition") in ("assign", "new_entry", "exclude")):
                if v["disposition"] == "exclude":
                    if allowed_exclude is not None and v["path"] not in allowed_exclude:
                        bad.add(v["path"])
                        continue
                    if is_referenced(v["path"]):
                        bad.add(v["path"])
                        continue
                # An assign must name an entry: one with no entry_id (run
                # cli-a6a8a9537c96 wrote five) is not a verdict.
                if v["disposition"] == "assign" and (
                        not v.get("entry_id")
                        or (current is not None and v.get("entry_id") not in current)):
                    old.add(v["path"])
                    continue
                if v["disposition"] in ("assign", "new_entry") and (
                        (v["disposition"] == "assign" and v.get("entry_id") in committed_ids)
                        or committed_since(v["path"], written)
                        or edited_since(v["path"], written)):
                    old.add(v["path"])
                    continue
                done.add(v["path"])
    # A later valid verdict for the same path wins over a rejected one.
    if rejected is not None:
        rejected.extend(sorted(bad - done))
    if stale is not None:
        stale.extend(sorted(old - done))
    return done


# Release metadata the bump stage commits (the sweep card's P4a RESERVED
# list).  Never triaged: any verdict on one is superseded by that rule, so
# batching them only spends a triage call.
RESERVED = frozenset({"CHANGELOG.md", "CHANGELOG.1.md", "pyproject.toml",
                      "poetry.lock", "setup.py", "frontend/package.json"})


def build_batches(unclaimed, triaged, size=15, open_entries=None,
                  untracked=None, root=None):
    """Batch every unclaimed path that has no verdict yet, exactly once.

    Paths sort by directory so related files share a batch.  Each batch's
    ``id`` is a hash of its paths, so a rerun names the file it writes after
    what it holds rather than after its position, and cannot overwrite an
    earlier run's verdicts for different paths.

    Each batch also carries what its triage needs to give a VALID verdict:
    ``open_entries`` (the entries not yet committed -- the only ones an
    'assign' may name) and per-path ``facts`` (tracked, and for an untracked
    file whether tracked code names it -- either rules out 'exclude').
    Without them triage guessed: run cli-a6a8a9537c96 assigned 8 paths to
    committed entries, 5 to no entry at all, and excluded a referenced file,
    every one of which the commit plan deferred and the next run re-batched."""
    import hashlib
    pending = sorted({p for p in unclaimed if p not in triaged and p not in RESERVED},
                     key=lambda p: (os.path.dirname(p), p))
    untracked_set = set(untracked) if untracked is not None else None
    batches = []
    for i in range(0, len(pending), size):
        paths = pending[i:i + size]
        digest = hashlib.sha256("\n".join(paths).encode()).hexdigest()[:10]
        batch = {"id": digest, "paths": paths}
        if open_entries is not None:
            batch["open_entries"] = list(open_entries)
        if untracked_set is not None:
            facts = {}
            for p in paths:
                tracked = p not in untracked_set
                facts[p] = {"tracked": tracked,
                            "referenced": (not tracked and root is not None
                                           and referenced_by_tracked(p, root))}
                if not tracked and root is not None:
                    # An untracked file sharing a tracked file's name is
                    # usually a scratch copy of it (``tmpPatched/diffUtils.ts``).
                    base = os.path.basename(p)
                    twins = [t for t in git(["ls-files", "--", f"*{base}"], root).splitlines()
                             if t.strip() and os.path.basename(t) == base]
                    if twins:
                        facts[p]["copy_of"] = twins
            batch["facts"] = facts
        batches.append(batch)
    return batches


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    ix = sub.add_parser("index", help="build the entry/path index")
    ix.add_argument("--root", help="repository root (default: git toplevel of cwd)")
    ix.add_argument("--ledger", help="merge the index into this JSON file under 'entry_index'")
    ix.add_argument("--json", action="store_true", help="print the index as JSON")
    bt = sub.add_parser("batches",
                        help="batch the unclaimed paths that have no triage verdict yet")
    bt.add_argument("--root", help="repository root (default: git toplevel of cwd)")
    bt.add_argument("--ledger", required=True, help="ledger holding entry_index")
    bt.add_argument("--triage-dir", required=True)
    bt.add_argument("--size", type=int, default=15)
    bt.add_argument("--shared-open-entries", action="store_true",
                    help="put open_entries once at the top level instead of in "
                         "every batch (the list is identical per batch; 132 "
                         "entries x 14 batches was 373 KB of a 400 KB payload)")
    args = ap.parse_args(argv)

    root = repo_root(args.root)
    if args.cmd == "batches":
        absolute = lambda p: p if os.path.isabs(p) else os.path.join(root, p)
        try:
            with open(absolute(args.ledger), encoding="utf-8") as fh:
                ledger = json.load(fh) or {}
        except (OSError, ValueError):
            ledger = {}
        index = ledger.get("entry_index") if isinstance(ledger, dict) else None
        committed = ledger.get("groups_done") if isinstance(ledger, dict) else None
        if not isinstance(index, dict):
            print(f"PROBLEM: {args.ledger} has no entry_index; run index first")
            return 1
        unclaimed = list(index.get("unclaimed") or [])
        rejected = []
        stale = []
        entries = index.get("entries")
        entry_ids = ([e.get("entry_id") for e in entries if isinstance(e, dict)]
                     if isinstance(entries, list) else None)
        triaged = triaged_paths(absolute(args.triage_dir),
                                index.get("untracked"), rejected,
                                entry_ids=entry_ids, stale=stale,
                                committed=committed if isinstance(committed, list) else None,
                                root=root)
        done_ids = set(committed) if isinstance(committed, list) else set()
        open_entries = ([{"entry_id": e.get("entry_id"), "title": e.get("title", "")}
                         for e in entries
                         if isinstance(e, dict) and e.get("entry_id") not in done_ids]
                        if isinstance(entries, list) else None)
        shared = bool(args.shared_open_entries)
        batches = build_batches(unclaimed, triaged, max(1, args.size),
                                open_entries=None if shared else open_entries,
                                untracked=index.get("untracked"), root=root)
        out = {"batches": batches}
        if shared:
            out["open_entries"] = list(open_entries or [])
        json.dump({**out,
                   "pending": sum(len(b["paths"]) for b in batches),
                   "triaged": len([p for p in unclaimed if p in triaged]),
                   # Re-batched because their earlier verdict excluded a
                   # tracked modification, which is never a valid verdict.
                   "rejected_excludes": [p for p in rejected if p in set(unclaimed)],
                   # Re-batched because their earlier verdict assigned them
                   # to an entry the current Unreleased section lacks.
                   "stale_assigns": [p for p in stale if p in set(unclaimed)]},
                  sys.stdout, indent=1)
        print()
        return 0
    committed = None
    if args.ledger:
        try:
            with open(args.ledger if os.path.isabs(args.ledger)
                      else os.path.join(root, args.ledger), encoding="utf-8") as fh:
                committed = (json.load(fh) or {}).get("groups_done")
        except (OSError, ValueError, AttributeError):
            committed = None
    index = build_index(root, committed if isinstance(committed, list) else None)
    if args.ledger:
        merge_into_ledger(args.ledger if os.path.isabs(args.ledger)
                          else os.path.join(root, args.ledger), index)
    if args.json:
        json.dump(index, sys.stdout, indent=1)
        print()
    else:
        print_summary(index)
    return 0


if __name__ == "__main__":
    sys.exit(main())
