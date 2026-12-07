"""Stall reports are appended to a log file, not only the console
(app/utils/stall_watchdog.py, append_report)."""
import asyncio
import os
import threading
import time

from app.utils import stall_watchdog as sw


def test_a_real_stall_is_appended_to_the_log_and_still_logged(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "stalls.log"
    logged = []
    monkeypatch.setattr(sw.logger, "warning", lambda text, *a, **k: logged.append(text))

    async def main():
        wd = sw.StallWatchdog(asyncio.get_running_loop(), 0.2, ping_interval_s=0.05,
                              main_ident=threading.get_ident(), log_path=path).start()
        try:
            await asyncio.sleep(0.2)
            time.sleep(0.8)                                 # park the loop
            await asyncio.sleep(0.3)
        finally:
            wd.stop()

    asyncio.run(main())
    text = path.read_text()
    assert text.startswith("===== ") and f"pid={os.getpid()}" in text
    assert "event loop did not run a callback" in text and "--- thread" in text
    assert len(logged) == 1 and f"(appended to {path})" in logged[0]   # control: still logged
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_reports_accumulate_one_entry_each(tmp_path):
    path = tmp_path / "stalls.log"
    sw.append_report("first report", path)
    sw.append_report("second report", path)
    text = path.read_text()
    assert text.count("===== ") == 2
    assert text.index("first report") < text.index("second report")


def test_the_log_is_rotated_at_its_size_limit(tmp_path):
    path = tmp_path / "stalls.log"
    sw.append_report("x" * 200, path, max_bytes=100)
    sw.append_report("new one", path, max_bytes=100)
    assert "new one" in path.read_text() and "x" * 200 not in path.read_text()
    assert "x" * 200 in (tmp_path / "stalls.log.1").read_text()


def test_the_default_path_is_under_the_ziya_home(tmp_path, monkeypatch):
    import app.utils.paths as paths
    monkeypatch.setattr(paths, "get_ziya_home", lambda: tmp_path)
    assert sw.stall_log_path() == tmp_path / "logs" / "stalls.log"
    assert sw.append_report("r") == tmp_path / "logs" / "stalls.log"


def test_an_unwritable_log_never_raises(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    assert sw.append_report("r", blocker / "stalls.log") is None
    logged = []
    monkeypatch.setattr(sw.logger, "warning", lambda text, *a, **k: logged.append(text))
    wd = sw.StallWatchdog(object(), 1, log_path=blocker / "stalls.log")
    wd.emit("report text")
    assert logged == ["report text"]
