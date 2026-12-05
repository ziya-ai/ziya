"""A folder scan is reported partial only when a time limit stopped it.

The scan compared its total run time to ZIYA_SCAN_TIMEOUT after the walk, so
a scan that finished after the limit was returned as ``_timeout`` /
``_partial``, and the log said "timed out after 120s" for a scan that ran
246 s (reported 2026-12-04).

The clock is moved forward once the scan has processed its first directory,
so the scan's start time is real and its elapsed time is the jump.
"""
import os
import re
import time

import app.utils.directory_util as du


def _scan(monkeypatch, tmp_path, jump_seconds):
    for i in range(3):
        sub = tmp_path / f"d{i}"
        sub.mkdir()
        (sub / "a.py").write_text("x = 1\n")
    (tmp_path / "top.py").write_text("y = 2\n")
    directory = os.path.realpath(str(tmp_path))
    monkeypatch.setenv("ZIYA_SCAN_TIMEOUT", "1")   # stall limit 1 s, hard limit 2 s
    slot = du._progress_slot(directory)
    slot["progress"] = {}
    real_time = time.time

    def clock():
        started = (slot.get("progress") or {}).get("directories", 0) >= 1
        return real_time() + (jump_seconds if started else 0)

    monkeypatch.setattr(du.time, "time", clock)
    try:
        return du.get_folder_structure(directory, du.get_ignored_patterns(directory), 5)
    finally:
        monkeypatch.setattr(du.time, "time", real_time)


def _reported_seconds(capsys):
    out = capsys.readouterr().out
    match = re.search(r"Folder scan completed: .* in ([0-9.]+)s", out)
    assert match, out
    return float(match.group(1))


def test_a_scan_that_finishes_after_the_limit_is_not_partial(monkeypatch, tmp_path, capsys):
    # 1.5 s: past the 1 s limit, short of the 2 s hard stop, and progressing.
    result = _scan(monkeypatch, tmp_path, 1.5)
    assert _reported_seconds(capsys) >= 1.0          # it did run past the limit
    assert "top.py" in result
    assert {"d0", "d1", "d2"} <= set(result)
    assert "a.py" in result["d2"]["children"]         # walked to the end
    assert "_timeout" not in result and "_partial" not in result


def test_a_scan_stopped_by_the_hard_limit_is_partial(monkeypatch, tmp_path, capsys):
    result = _scan(monkeypatch, tmp_path, 5.0)
    assert _reported_seconds(capsys) >= 2.0
    assert result.get("_timeout") is True and result.get("_partial") is True
