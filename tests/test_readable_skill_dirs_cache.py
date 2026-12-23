"""The read tools' skill allowlist is walked once for many reads.

Stall reports of 2026-12-21: up to eleven default-executor workers at once
in ``fileio._validate_readable -> _get_all_readable_prefixes ->
readable_skill_dirs`` (``realpath``, ``iterdir``, ``stat``), one per file
read in flight, in reports where no ``to_thread`` job could start for 3 to
7 s.  Every read tool call walked every user skills root.

What must hold:
  - reads inside the window share one walk, and so do reads that arrive
    while a walk is running;
  - the walk is repeated after the window, after ``invalidate``, and when
    the home the roots are derived from changes;
  - a caller cannot change what the next caller gets.
"""
import threading
import time

import pytest

from app.services import skill_discovery as sd
from app.utils import skill_resources as sr


def _skill(root, name):
    d = root / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\nbody\n")
    return d


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A user skills root holding one skill symlinked to a store outside
    it; counts walks."""
    store = _skill(tmp_path / "store", "linked")
    root = tmp_path / "user-skills"
    root.mkdir()
    (root / "linked").symlink_to(store, target_is_directory=True)
    walks = []

    def roots():
        walks.append(threading.current_thread().name)
        return [(root, True)]

    monkeypatch.setattr(sd, "user_skill_roots", roots)
    import app.recipes.layout as layout
    monkeypatch.setattr(layout, "user_recipe_roots", lambda: [])
    sr.invalidate_readable_skill_dirs()
    return root, store, walks


def test_reads_inside_the_window_share_one_walk(world):
    root, store, walks = world
    first = sr.readable_skill_dirs()
    assert str(root) in first and str(store.resolve()) in first   # the walk's result
    for _ in range(20):
        assert sr.readable_skill_dirs() == first
    assert len(walks) == 1                                         # 21 without the cache


def test_the_file_tools_allowlist_goes_through_it(world):
    """The seam: what every read tool calls."""
    import app.mcp.tools.fileio as fileio
    root, store, walks = world
    a = fileio._get_all_readable_prefixes()
    b = fileio._get_all_readable_prefixes()
    assert str(store.resolve()) in a and a == b
    assert len(walks) == 1


def test_readers_arriving_during_a_walk_wait_for_it(world, monkeypatch):
    root, store, walks = world
    real = sr._walk_readable_skill_dirs

    def slow():
        out = real()
        time.sleep(0.2)
        return out

    monkeypatch.setattr(sr, "_walk_readable_skill_dirs", slow)
    gate = threading.Barrier(6)
    got = []

    def read():
        gate.wait(5)
        got.append(sr.readable_skill_dirs())

    threads = [threading.Thread(target=read) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(got) == 6 and all(str(store.resolve()) in g for g in got)
    assert len(walks) == 1                                         # 6 without the fix


def test_the_walk_is_repeated_after_the_window(world, monkeypatch):
    root, store, walks = world
    sr.readable_skill_dirs()
    now = time.monotonic()
    monkeypatch.setattr(sr.time, "monotonic", lambda: now + sr.READABLE_DIRS_TTL_S + 0.1)
    other = _skill(root.parent / "store2", "later")
    (root / "later").symlink_to(other, target_is_directory=True)
    assert str(other.resolve()) in sr.readable_skill_dirs()
    assert len(walks) == 2


def test_a_skill_linked_in_since_the_walk_waits_at_most_the_window(world):
    """The stated cost: its resolved target is not in the list until the
    window ends.  The root is, so files under the root itself read at once."""
    root, store, walks = world
    sr.readable_skill_dirs()
    other = _skill(root.parent / "store2", "later")
    (root / "later").symlink_to(other, target_is_directory=True)
    again = sr.readable_skill_dirs()
    assert str(root) in again and str(other.resolve()) not in again
    sr.invalidate_readable_skill_dirs()
    assert str(other.resolve()) in sr.readable_skill_dirs()
    assert len(walks) == 2


def test_another_home_is_not_answered_from_this_ones_walk(world, monkeypatch, tmp_path):
    root, store, walks = world
    sr.readable_skill_dirs()
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "another-home"))
    sr.readable_skill_dirs()
    assert len(walks) == 2


def test_a_caller_cannot_change_what_the_next_one_gets(world):
    root, store, walks = world
    first = sr.readable_skill_dirs()
    first.append("/somewhere/else")
    assert "/somewhere/else" not in sr.readable_skill_dirs()
    assert len(walks) == 1
