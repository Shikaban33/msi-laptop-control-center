"""One-tick telemetry collection: Backend (EC/WMI) + psutil + NVML -> `Snapshot`.

Each source is called through an `ErrorGate`, so a failing source yields `None` fields for that
tick (and a rate-limited log line) instead of breaking the poll loop.

The GPU (NVML) read is additionally time-boxed (`TimeBoxed`): an NVML call can block for a long time
while the NVIDIA driver is being updated or reset, and it must not freeze the EC / CPU telemetry that
shares the poll thread. While such a call is still running the last GPU stats are reused and no new
NVML call is started.
"""
from __future__ import annotations

import logging
import os
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import replace
from types import ModuleType
from typing import Any

from ..hw.base import Backend, HwReadings
from .gpu import GpuMonitor, GpuPolicy
from .sensors import BatterySensor, CpuSensor, DiskSensor, ErrorGate, MemorySensor, NetSensor, Tier, TopProcessSensor
from .snapshot import BatteryStats, CpuStats, DiskStats, FanStats, GpuStats, MemoryStats, NetStats, ProcStats, Snapshot

log = logging.getLogger(__name__)

_EMPTY_HW = HwReadings()
_EMPTY_CPU, _EMPTY_GPU, _EMPTY_MEM = CpuStats(), GpuStats(), MemoryStats()
_EMPTY_BAT, _EMPTY_DISK, _EMPTY_NET = BatteryStats(), DiskStats(), NetStats()
#: How long one GPU read may take before the tick goes on without it.
GPU_TIMEOUT_S = 1.0


class TimeBoxed:
    """Runs `fn` on its own daemon thread and waits at most `timeout_s` for it.

    Calls stay strictly sequential (one worker thread), so a not-thread-safe `fn` (GpuMonitor) is still
    only ever used by one thread at a time. When a call is still running, `__call__` returns the last
    result immediately without starting another one; when it finishes, its result is picked up on the
    next call. Exceptions from `fn` propagate to the caller (the ErrorGate)."""

    def __init__(self, fn: Callable[[], Any], timeout_s: float, initial: Any = None, name: str = "gpu") -> None:
        self._fn = fn
        self.timeout_s = timeout_s
        self._last = initial
        self._name = name
        self._q: queue.SimpleQueue[tuple[Callable[[], Any], Future[Any]] | None] = queue.SimpleQueue()
        self._thread: threading.Thread | None = None
        self._pending: Future[Any] | None = None
        self._warned = False

    def _loop(self) -> None:
        while (item := self._q.get()) is not None:
            fn, fut = item
            if fut.set_running_or_notify_cancel():
                try:
                    fut.set_result(fn())
                except BaseException as e:  # noqa: BLE001 - delivered to the caller
                    fut.set_exception(e)

    def _submit(self, fn: Callable[[], Any]) -> Future[Any]:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name=f"telemetry-{self._name}", daemon=True)
            self._thread.start()
        fut: Future[Any] = Future()
        self._q.put((fn, fut))
        return fut

    @property
    def busy(self) -> bool:
        return self._pending is not None and not self._pending.done()

    def __call__(self) -> Any:
        fut = self._pending
        if fut is not None:
            if not fut.done():
                return self._last              # still hung: never queue a second call behind it
            self._pending = None
            try:
                self._last = fut.result()      # a late result is still the freshest we have
            except Exception:  # noqa: BLE001 - superseded by the new call below
                pass
        fut = self._submit(self._fn)
        try:
            self._last = fut.result(self.timeout_s)
        except TimeoutError:
            self._pending = fut
            if not self._warned:
                self._warned = True
                log.warning("telemetry: %s read is taking longer than %.1f s (driver busy?); reusing the last "
                            "values until it returns", self._name, self.timeout_s)
            return self._last
        self._warned = False
        return self._last

    def run_if_idle(self, fn: Callable[[], Any]) -> bool:
        """Run `fn` on the worker (e.g. close) unless a call is still hung. Returns True if it ran."""
        if self.busy:
            return False
        try:
            self._submit(fn).result(self.timeout_s)
        except TimeoutError:
            return False
        return True

    def stop(self) -> None:
        if self._thread is not None:
            self._q.put(None)
            self._thread = None


class Collector:
    def __init__(
        self,
        backend: Backend,
        *,
        ps: ModuleType | None = None,
        gpu: GpuMonitor | None = None,
        battery_rate: Callable[[], float | None] | None = None,
        net_counters: Callable[[], tuple[int, int]] | None = None,
        top_process: bool = True,
        top_source: Callable[[], ProcStats | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        wallclock: Callable[[], float] = time.time,
        gate: ErrorGate | None = None,
        gpu_timeout_s: float = GPU_TIMEOUT_S,
    ) -> None:
        if ps is None:
            import psutil as ps  # noqa: PLC0415 - lazy import
        self.backend = backend
        self.gate = gate or ErrorGate(clock=clock)
        self._wall = wallclock
        self._perf = time.perf_counter
        self.cpu = CpuSensor(ps, clock=clock)
        self.mem = MemorySensor(ps)
        self.disk = DiskSensor(ps, clock=clock)
        self.net = NetSensor(ps, clock=clock, counters=net_counters)
        self.battery = BatterySensor(ps, rate_reader=battery_rate)
        self.top = TopProcessSensor(ps, clock=clock, source=top_source) if top_process else None
        self.gpu = gpu if gpu is not None else GpuMonitor(policy=GpuPolicy.OFF)
        self._gpu_boxed = TimeBoxed(self.gpu.read, gpu_timeout_s, initial=_EMPTY_GPU)
        self.last_tick_ms: float | None = None
        self._closers: list[Callable[[], None]] = []  # extra resources released by close()

    @classmethod
    def create_default(cls, backend: Backend, gpu_policy: GpuPolicy = GpuPolicy.WHEN_ACTIVE,
                       top_process: bool = True) -> Collector:
        """Real-system collector (psutil + NVML + cheap Windows APIs). Used by the app, not by tests."""
        import psutil  # noqa: PLC0415

        kw: dict[str, object] = {}
        closers: list[Callable[[], None]] = []
        if os.name == "nt":
            from .winbattery import WinBatteryRate  # noqa: PLC0415
            from .winsys import IfCounters, ProcessCpuTop  # noqa: PLC0415

            try:
                rate = WinBatteryRate()
            except Exception as exc:  # noqa: BLE001 - optional: no charge/discharge rate
                log.info("telemetry: battery rate unavailable (%r)", exc)
            else:
                closers.append(rate.close)  # battery device handle
                kw["battery_rate"] = Tier(rate, period_s=5.0).get  # driver may hit ACPI/EC: slow tier
            for key, make in (("net_counters", IfCounters),
                              ("top_source", lambda: ProcessCpuTop(psutil.cpu_count() or 1))):
                if key == "top_source" and not top_process:
                    continue
                try:
                    kw[key] = make()
                except Exception as exc:  # noqa: BLE001 - DLL/export missing or changed: fall back to psutil
                    log.info("telemetry: %s unavailable (%r), using psutil", key, exc)
        c = cls(backend, gpu=GpuMonitor(policy=gpu_policy), top_process=top_process, **kw)  # type: ignore[arg-type]
        c._closers.extend(closers)
        return c

    def collect(self) -> Snapshot:
        t0 = self._perf()
        g = self.gate
        hw = g.call("backend", self.backend.read, _EMPTY_HW)
        cpu = g.call("cpu", lambda: self.cpu.read(hw.cpu_temp_c), _EMPTY_CPU)
        gpu = g.call("gpu", self._read_gpu, _EMPTY_GPU)
        if gpu.temp_c is None and hw.gpu_temp_c is not None:
            # EC temperature costs nothing and never wakes the dGPU
            gpu = replace(gpu, temp_c=hw.gpu_temp_c)
        snap = Snapshot(
            timestamp=self._wall(),
            cpu=cpu,
            gpu=gpu,
            fans=FanStats(cpu_rpm=hw.cpu_fan_rpm, gpu_rpm=hw.gpu_fan_rpm, cpu_pct=hw.cpu_fan_pct,
                          gpu_pct=hw.gpu_fan_pct),
            memory=g.call("memory", self.mem.read, _EMPTY_MEM),
            battery=g.call("battery", self.battery.read, _EMPTY_BAT),
            disk=g.call("disk", self.disk.read, _EMPTY_DISK),
            net=g.call("net", self.net.read, _EMPTY_NET),
            top_process=g.call("top_process", self.top.read, None) if self.top is not None else None,
            tick_ms=(self._perf() - t0) * 1000.0,
        )
        self.last_tick_ms = snap.tick_ms
        return snap

    def _read_gpu(self) -> GpuStats:
        # OFF never touches NVML: no thread hand-off needed (unless an earlier call is still hung)
        if getattr(self.gpu, "policy", None) is GpuPolicy.OFF and not self._gpu_boxed.busy:
            return self.gpu.read()
        return self._gpu_boxed()

    def close(self) -> None:
        boxed = self._gpu_boxed
        if boxed.busy or boxed._thread is not None:
            # NVML is not used from two threads at once: close on the GPU worker, or skip when it is hung
            if boxed.busy:
                log.warning("telemetry: GPU read still running at close; NVML not shut down")
            else:
                self.gate.call("gpu_close", lambda: boxed.run_if_idle(self.gpu.close), None)
            boxed.stop()
        else:
            self.gate.call("gpu_close", self.gpu.close, None)
        for fn in self._closers:  # handles are reopened lazily if the collector is used again
            self.gate.call("close", fn, None)

