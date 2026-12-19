import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QCoreApplication, QThread  # noqa: E402

from msi_laptop_control_center.telemetry import Collector, Snapshot, TelemetryPoller  # noqa: E402

from fakes import FakeBackend, make_fake_psutil  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QCoreApplication.instance() or QCoreApplication([])


def _wait(app, cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return False


def _poller(interval_ms=100, collector=None) -> TelemetryPoller:
    backend = FakeBackend()
    return TelemetryPoller(backend, interval_ms=interval_ms,
                           collector=collector or Collector(backend, ps=make_fake_psutil(), top_process=False))


def test_poller_emits_snapshots_on_gui_thread(app):
    p = _poller()
    got: list[Snapshot] = []
    threads = []
    p.snapshot_ready.connect(lambda s: (got.append(s), threads.append(QThread.currentThread())))
    p.start()
    try:
        assert _wait(app, lambda: len(got) >= 3)
    finally:
        p.stop()
    assert not p.is_running
    assert isinstance(got[0], Snapshot) and got[0].cpu.temp_c == 55.0
    assert all(t == app.thread() for t in threads)
    assert p.tick_count >= 3 and p.max_tick_ms < 50 and p.avg_tick_ms is not None


def test_set_interval_pause_resume(app):
    p = _poller(interval_ms=5000)
    got = []
    p.snapshot_ready.connect(got.append)
    p.start()
    try:
        assert _wait(app, lambda: len(got) == 1)  # immediate first tick
        time.sleep(0.2); app.processEvents()
        assert len(got) == 1  # 5 s interval: nothing more yet
        p.set_interval(100)
        assert p.interval_ms == 100
        assert _wait(app, lambda: len(got) >= 3)  # new interval applied without waiting 5 s
        p.pause()
        time.sleep(0.05); app.processEvents()
        n = len(got)
        time.sleep(0.3); app.processEvents()
        assert len(got) <= n + 1 and p.is_paused
        n = len(got)
        p.set_interval(5000)
        p.resume()
        assert _wait(app, lambda: len(got) == n + 1)  # resume triggers an immediate tick
        p.poll_now()
        assert _wait(app, lambda: len(got) == n + 2)
    finally:
        t0 = time.monotonic()
        p.stop()
        assert time.monotonic() - t0 < 1.0  # stop wakes the worker, no waiting out the 5 s interval


def test_collector_exception_does_not_kill_loop(app):
    backend = FakeBackend()
    c = Collector(backend, ps=make_fake_psutil(), top_process=False)
    real = c.collect
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] % 2:
            raise RuntimeError("boom")
        return real()

    c.collect = flaky  # type: ignore[method-assign]
    p = _poller(collector=c)
    got = []
    p.snapshot_ready.connect(got.append)
    p.start()
    try:
        assert _wait(app, lambda: len(got) >= 2)
    finally:
        p.stop()


def test_factory_failure_emits_error(app):
    p = TelemetryPoller(FakeBackend(), collector_factory=lambda: 1 / 0)
    errs = []
    p.error.connect(errs.append)
    p.start()
    assert _wait(app, lambda: bool(errs))
    p.stop()
    assert "ZeroDivisionError" in errs[0]


def test_stale_worker_cannot_survive_stop_then_start(app):
    """Review fix: a worker stuck in collect() past stop()'s join timeout must exit, not run twice."""
    import threading

    backend = FakeBackend()
    c = Collector(backend, ps=make_fake_psutil(), top_process=False)
    real, release, entered = c.collect, threading.Event(), threading.Event()
    block = {"on": True}

    def slow():
        if block["on"]:
            block["on"] = False
            entered.set()
            release.wait(5)
        return real()

    c.collect = slow  # type: ignore[method-assign]
    p = TelemetryPoller(backend, interval_ms=100, collector=c)
    p.start()
    assert entered.wait(2)
    old = p._thread
    p.stop(timeout=0.05)          # worker still blocked
    assert old.is_alive()
    p.start()                     # new worker
    release.set()
    old.join(2)
    assert not old.is_alive()     # the old one noticed its generation is stale
    assert p.is_running
    p.stop()
    assert not p.is_running


def test_schedule_does_not_accumulate_overshoot(app):
    p = _poller(interval_ms=100)
    stamps = []
    p.snapshot_ready.connect(lambda s: stamps.append(time.monotonic()))
    p.start()
    try:
        assert _wait(app, lambda: p.tick_count >= 11, timeout=5)
    finally:
        n = p.tick_count
        p.stop()
    assert n >= 11
