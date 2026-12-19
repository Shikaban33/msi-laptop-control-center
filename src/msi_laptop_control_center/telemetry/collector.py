"""One-tick telemetry collection: Backend (EC/WMI) + psutil + NVML -> `Snapshot`.

Each source is called through an `ErrorGate`, so a failing source yields `None` fields for that
tick (and a rate-limited log line) instead of breaking the poll loop.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from dataclasses import replace
from types import ModuleType

from ..hw.base import Backend, HwReadings
from .gpu import GpuMonitor, GpuPolicy
from .sensors import BatterySensor, CpuSensor, DiskSensor, ErrorGate, MemorySensor, NetSensor, Tier, TopProcessSensor
from .snapshot import BatteryStats, CpuStats, DiskStats, FanStats, GpuStats, MemoryStats, NetStats, ProcStats, Snapshot

log = logging.getLogger(__name__)

_EMPTY_HW = HwReadings()
_EMPTY_CPU, _EMPTY_GPU, _EMPTY_MEM = CpuStats(), GpuStats(), MemoryStats()
_EMPTY_BAT, _EMPTY_DISK, _EMPTY_NET = BatteryStats(), DiskStats(), NetStats()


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

            rate = WinBatteryRate()
            closers.append(rate.close)  # battery device handle
            kw["battery_rate"] = Tier(rate, period_s=5.0).get  # driver may hit ACPI/EC: slow tier
            for key, make in (("net_counters", IfCounters),
                              ("top_source", lambda: ProcessCpuTop(psutil.cpu_count() or 1))):
                if key == "top_source" and not top_process:
                    continue
                try:
                    kw[key] = make()
                except OSError as exc:  # fall back to psutil
                    log.info("telemetry: %s unavailable (%r), using psutil", key, exc)
        c = cls(backend, gpu=GpuMonitor(policy=gpu_policy), top_process=top_process, **kw)  # type: ignore[arg-type]
        c._closers.extend(closers)
        return c

    def collect(self) -> Snapshot:
        t0 = self._perf()
        g = self.gate
        hw = g.call("backend", self.backend.read, _EMPTY_HW)
        cpu = g.call("cpu", lambda: self.cpu.read(hw.cpu_temp_c), _EMPTY_CPU)
        gpu = g.call("gpu", self.gpu.read, _EMPTY_GPU)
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

    def close(self) -> None:
        self.gate.call("gpu_close", self.gpu.close, None)
        for fn in self._closers:  # handles are reopened lazily if the collector is used again
            self.gate.call("close", fn, None)

