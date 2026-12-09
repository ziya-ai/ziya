"""H6 cache hygiene (design/data-reuse-spec.md §6.2, §6.3): scan and prune
over <project>/.ziya/cache/<owner_path>; never job dirs, never run caches."""
import os
import time
from pathlib import Path

import pytest

from app.utils import cache_hygiene as ch

DAY = 86400


def _owner(root: Path, rel: str, size: int, age_s: float, now: float) -> Path:
    d = root / ".ziya" / "cache" / rel
    d.mkdir(parents=True, exist_ok=True)
    f = d / "data.bin"
    f.write_bytes(b"x" * size)
    t = now - age_s
    os.utime(f, (t, t))
    os.utime(d, (t, t))
    return d


@pytest.fixture
def tree(tmp_path):
    now = time.time()
    root = tmp_path / "proj"
    dirs = {
        "conv:old": _owner(root, "conv/old", 100, 10 * DAY, now),
        "conv:new": _owner(root, "conv/new", 200, 1 * DAY, now),
        "run:r1": _owner(root, "run/r1", 300, 30 * DAY, now),
        "adhoc": _owner(root, "adhoc", 50, 30 * DAY, now),
    }
    job = root / ".ziya" / "jobs" / "job_abc"
    job.mkdir(parents=True)
    (job / "job.json").write_text("{}")
    os.utime(job / "job.json", (now - 60 * DAY, now - 60 * DAY))
    return root, dirs, job, now


def test_scan_sizes_per_owner(tree):
    root, dirs, job, now = tree
    st = ch.scan(str(root))
    by = {o["owner"]: o for o in st["owners"]}
    assert set(by) == {"conv:old", "conv:new", "run:r1", "adhoc"}
    assert {k: v["bytes"] for k, v in by.items()} == {"conv:old": 100, "conv:new": 200,
                                                      "run:r1": 300, "adhoc": 50}
    assert all(v["files"] == 1 for v in by.values())
    assert {k for k, v in by.items() if v["purgeable"]} == {"conv:old", "conv:new", "adhoc"}
    assert st["total_bytes"] == 650
    assert [o["owner"] for o in ch.scan(str(root), owner_glob="conv:*")["owners"]] == ["conv:new", "conv:old"]


def test_prune_dry_run_changes_nothing(tree):
    root, dirs, job, now = tree
    out = ch.prune(str(root), dry_run=True, now=now)
    assert [r["owner"] for r in out["removed"]] == ["conv:old"]   # the plan is reported
    assert out["dry_run"] is True and out["freed_bytes"] == 100
    assert all(d.is_dir() for d in dirs.values())                  # ...and nothing removed
    assert (job / "job.json").is_file()


def test_prune_removes_only_purgeable_owners_past_age(tree):
    root, dirs, job, now = tree
    out = ch.prune(str(root), now=now)
    assert [r["owner"] for r in out["removed"]] == ["conv:old"]
    assert not dirs["conv:old"].exists()
    assert dirs["conv:new"].is_dir() and dirs["run:r1"].is_dir() and dirs["adhoc"].is_dir()
    assert (job / "job.json").is_file()
    # A wider glob reaches adhoc too, but never a run cache or a job dir.
    out2 = ch.prune(str(root), owner_glob="*", now=now)
    assert [r["owner"] for r in out2["removed"]] == ["adhoc"]
    assert dirs["run:r1"].is_dir() and (job / "job.json").is_file() and dirs["conv:new"].is_dir()


def test_prune_over_size_removes_least_recently_used_purgeable(tree):
    root, dirs, job, now = tree
    out = ch.prune(str(root), older_than_s=365 * DAY, max_bytes=500, owner_glob="*", now=now)
    # 650 bytes; run:r1 (300) is not purgeable. adhoc (oldest) then conv:old go first.
    assert [(r["owner"], r["reason"]) for r in out["removed"]] == [("adhoc", "size"), ("conv:old", "size")]
    assert dirs["conv:new"].is_dir() and dirs["run:r1"].is_dir()


def test_symlinked_owner_is_not_followed(tree, tmp_path):
    root, dirs, job, now = tree
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    os.symlink(outside, root / ".ziya" / "cache" / "conv" / "evil")
    owners = [o["owner"] for o in ch.scan(str(root))["owners"]]
    assert "conv:evil" not in owners and "conv:old" in owners
    ch.prune(str(root), older_than_s=0, owner_glob="*", now=now + DAY)
    assert (outside / "keep.txt").read_text() == "keep"
    assert not dirs["conv:old"].exists()


def test_scan_of_project_without_cache_is_empty(tmp_path):
    assert ch.scan(str(tmp_path))["owners"] == []
    assert ch.prune(str(tmp_path))["removed"] == []
