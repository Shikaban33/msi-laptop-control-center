"""Background telemetry poller.

`TelemetryPoller` lives in the GUI thread (it is a plain QObject there) but does all collection on a
dedicated daemon `threading.Thread`. Results are delivered with `snapshot_ready.emit(snapshot)`;
Qt queues cross-thread emissions to receivers living in the GUI thread (AutoConnection), so slots
run on the GUI thread and never block the poller. `Snapshot` is frozen, so no copying is needed.

Scheduling is fixed-rate from the *scheduled* tick start (timer overshoot does not accumulate);
missed ticks are skipped, not bursted.
Control calls (`set_interval`, `pause`, `resume`, `poll_now`, `stop`) are thread-safe and wake the
worker immediately through an Event, so e.g. switching 1000 ms -> 5000 ms takes effect at once.

The real collector (psutil, NVML) is created lazily *inside the worker thread*, keeping those
imports and DLL loads off the GUI thread at startup.

Usage::

    poller = TelemetryPoller(backend, interval_ms=1000)
    poller.snapshot_ready.connect(window.on_snapshot)
    app.aboutToQuit.connect(poller.stop)
    poller.start()
    # window hidden -> poller.set_interval(5000); shown -> poller.set_interval(1000); poller.poll_now()
"""
from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable

from PySide6.QtCore import QObject, Signal

from ..hw.base import Backend
from .collector import Collector
from .gpu import GpuPolicy
from .sensors import ErrorGate

log = logging.getLogger(__name__)

VISIBLE_INTERVAL_MS = 1000
HIDDEN_INTERVAL_MS = 5000
MIN_INTERVAL_MS = 100


class TelemetryPoller(QObject):
    snapshot_ready = Signal(object)   # Snapshot
    error = Signal(str)               # fatal worker error (collector could not be created)

    def __init__(
        self,
        backend: Backend,
        interval_ms: int = VISIBLE_INTERVAL_MS,
        collector: Collector | None = None,
        collector_factory: Callable[[], Collector] | None = None,
        gpu_policy: GpuPolicy = GpuPolicy.WHEN_ACTIVE,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend = backend
        self._collector = collector
        self._factory = collector_factory or (lambda: Collector.create_default(backend, gpu_policy=gpu_policy))
        self._interval_s = max(interval_ms, MIN_INTERVAL_MS) / 1000.0
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._paused = False
        self._kick = False
        self._gen = 0  # bumped by start()/stop(): a worker that outlives stop() can never resume
        self._thread: threading.Thread | None = None
        self._gate = ErrorGate()
        # per-tick cost statistics (written by worker, read anywhere; floats/ints are atomic in CPython)
        self.tick_count = 0
        self.last_tick_ms: float | None = None
        self.max_tick_ms = 0.0
        self.avg_tick_ms: float | None = None   # exponential moving average

    # -- control (any thread) -------------------------------------------------------------------
    @property
    def interval_ms(self) -> int:
        return round(self._interval_s * 1000)

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def collector(self) -> Collector | None:
        return self._collector

    def start(self) -> None:
        if self.is_running:
            return
        with self._lock:
            self._stop = False
            self._gen += 1
            gen = self._gen
        self._wake.clear()
        self._thread = threading.Thread(target=self._run, args=(gen,), name="TelemetryPoller", daemon=True)
        self._thread.start()

    def set_interval(self, ms: int) -> None:
        with self._lock:
            self._interval_s = max(int(ms), MIN_INTERVAL_MS) / 1000.0
        self._wake.set()

    def pause(self) -> None:
        with self._lock:
            self._paused = True
        self._wake.set()

    def resume(self) -> None:
        with self._lock:
            self._paused = False
            self._kick = True
        self._wake.set()

    def poll_now(self) -> None:
        """Request an immediate tick (e.g. when the window becomes visible)."""
        with self._lock:
            self._kick = True
        self._wake.set()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lock:
            self._stop = True
            self._gen += 1
        self._wake.set()
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout)
            if t.is_alive():
                log.warning("telemetry thread did not stop within %.1fs", timeout)
        self._thread = None

    # -- worker ---------------------------------------------------------------------------------
    def _run(self, gen: int) -> None:
        if self._collector is None:
            try:
                self._collector = self._factory()
            except Exception as exc:  # noqa: BLE001
                log.exception("telemetry collector could not be created")
                self.error.emit(repr(exc))
                return
        collector = self._collector
        last_start: float | None = None
        clock = time.monotonic
        try:
            while True:
                with self._lock:
                    stop, paused, interval, kick = self._stop, self._paused, self._interval_s, self._kick
                    stop = stop or self._gen != gen
                if stop:
                    break
                if paused:
                    self._wake.wait()
                    self._wake.clear()
                    continue
                now = clock()
                if kick or last_start is None or now - last_start >= interval:
                    with self._lock:
                        self._kick = False
                    if kick or last_start is None or now - last_start >= 2 * interval:
                        last_start = now               # first/forced tick, or we fell behind: re-anchor
                    else:
                        last_start += interval         # on schedule: wait() overshoot does not accumulate
                    if not self._tick(collector, gen):
                        break
                    continue
                self._wake.wait(interval - (now - last_start))
                self._wake.clear()
        finally:
            self._gate.call("collector_close", collector.close, None)

    def _tick(self, collector: Collector, gen: int) -> bool:
        t0 = time.perf_counter()
        snap = self._gate.call("collect", collector.collect, None)
        ms = (time.perf_counter() - t0) * 1000.0
        self.tick_count += 1
        self.last_tick_ms = ms
        if ms > self.max_tick_ms:
            self.max_tick_ms = ms
        self.avg_tick_ms = ms if self.avg_tick_ms is None else self.avg_tick_ms * 0.9 + ms * 0.1
        if snap is not None and not self._stop and self._gen == gen:
            try:
                self.snapshot_ready.emit(snap)
            except RuntimeError:  # the C++ QObject was deleted without stop(): end the worker quietly
                log.warning("telemetry poller object deleted while running; worker exiting")
                return False
        return True
