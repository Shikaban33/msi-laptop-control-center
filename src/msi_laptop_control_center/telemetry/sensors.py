"""psutil-based system collectors, built for ~1 Hz polling with minimal overhead.

Rules followed here:
* every psutil call is non-blocking (`cpu_percent(interval=None)`, primed once at construction);
* rates (network) come from counter deltas between ticks, using a monotonic clock;
* slow-changing data (disk usage, CPU frequency, top process) is cached and refreshed on its own
  tier interval, so most ticks only do a handful of cheap syscalls;
* the psutil module is injectable (`ps=`) so tests can feed deterministic fakes.

Note on Windows: `psutil.cpu_freq().current` is often the nominal (base/max) clock rather than the
live boost clock; it is reported as-is and refreshed on a slow tier.
"""
from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable
from types import ModuleType
from typing import Any, TypeVar

from .snapshot import BatteryStats, CpuStats, DiskStats, MemoryStats, NetStats, ProcStats

log = logging.getLogger(__name__)

T = TypeVar("T")
_MB = 1024.0 * 1024.0
_GB = _MB * 1024.0


def _psutil() -> ModuleType:
    import psutil  # local import: keeps module import cheap and lets tests inject a fake

    return psutil


class ErrorGate:
    """Runs a collector; on failure returns a fallback and logs at most once per `period_s` per name.

    A failing collector never propagates its exception to the poll loop.
    """

    __slots__ = ("period_s", "_last", "_clock", "errors")

    def __init__(self, period_s: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.period_s = period_s
        self._last: dict[str, float] = {}
        self._clock = clock
        self.errors: dict[str, int] = {}

    def call(self, name: str, fn: Callable[[], T], fallback: T) -> T:
        try:
            return fn()
        except Exception as exc:  # noqa: BLE001 - deliberately broad: one sensor must not kill the loop
            self.errors[name] = self.errors.get(name, 0) + 1
            now = self._clock()
            last = self._last.get(name)
            if last is None or now - last >= self.period_s:
                self._last[name] = now
                log.warning("telemetry collector %r failed (%d so far): %r", name, self.errors[name], exc)
            return fallback


class Tier:
    """Caches a value and recomputes it only when `period_s` has elapsed (or on first use)."""

    __slots__ = ("period_s", "_fn", "_value", "_at", "_clock")

    def __init__(self, fn: Callable[[], T], period_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self._fn = fn
        self.period_s = period_s
        self._value: Any = None
        self._at: float | None = None
        self._clock = clock

    def get(self) -> Any:
        now = self._clock()
        if self._at is None or now - self._at >= self.period_s:
            self._at = now  # set before calling: a failing fn is not retried every tick
            self._value = self._fn()
        return self._value

    def invalidate(self) -> None:
        self._at = None


class CpuSensor:
    def __init__(self, ps: ModuleType | None = None, freq_period_s: float = 5.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ps = ps or _psutil()
        try:
            self._ps.cpu_percent(interval=None, percpu=True)  # prime: first non-blocking call returns 0s
        except Exception:  # noqa: BLE001 - a failing source must not prevent construction (read() is gated)
            log.info("telemetry: CPU load not available yet", exc_info=True)
        self._freq = Tier(self._read_freq, freq_period_s, clock)

    def _read_freq(self) -> float | None:
        f = self._ps.cpu_freq()
        return float(f.current) if f and f.current else None

    def read(self, temp_c: float | None = None) -> CpuStats:
        cores = self._ps.cpu_percent(interval=None, percpu=True)
        per_core = tuple(cores)
        total = sum(per_core) / len(per_core) if per_core else None  # == system-wide value, one syscall
        try:
            freq = self._freq.get()
        except Exception:  # noqa: BLE001 - frequency is optional
            freq = None
        return CpuStats(usage_pct=total, per_core_pct=per_core, freq_mhz=freq, temp_c=temp_c)


class MemorySensor:
    def __init__(self, ps: ModuleType | None = None) -> None:
        self._ps = ps or _psutil()

    def read(self) -> MemoryStats:
        vm = self._ps.virtual_memory()  # GlobalMemoryStatusEx on Windows: microseconds
        return MemoryStats(used_mb=(vm.total - vm.available) / _MB, total_mb=vm.total / _MB)


class DiskSensor:
    """System drive usage; refreshed on a slow tier (default 30 s)."""

    def __init__(self, ps: ModuleType | None = None, mount: str | None = None, period_s: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ps = ps or _psutil()
        self.mount = mount or (os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/")
        self._tier = Tier(self._read, period_s, clock)

    def _read(self) -> DiskStats:
        du = self._ps.disk_usage(self.mount)
        return DiskStats(mount=self.mount, used_gb=du.used / _GB, total_gb=du.total / _GB)

    def read(self) -> DiskStats:
        # Tier keeps returning its previous value (None before the first success) while a failing
        # read is rate-limited; never hand None to the Snapshot.
        return self._tier.get() or DiskStats(mount=self.mount)


class NetSensor:
    """Up/down throughput from total byte-counter deltas.

    `counters` returns (bytes_sent, bytes_recv); defaults to psutil.net_io_counters (all NICs).
    On Windows the app passes `winsys.IfCounters` (physical NICs only, ~100x cheaper).
    """

    def __init__(self, ps: ModuleType | None = None, clock: Callable[[], float] = time.monotonic,
                 counters: Callable[[], tuple[int, int]] | None = None) -> None:
        self._ps = ps or _psutil()
        self._counters = counters or self._psutil_counters
        self._clock = clock
        self._prev: tuple[float, int, int] | None = None
        try:
            self.read()  # prime
        except Exception:  # noqa: BLE001 - a failing counter source must not prevent construction
            log.info("telemetry: network counters not available yet", exc_info=True)

    def _psutil_counters(self) -> tuple[int, int]:
        c = self._ps.net_io_counters(pernic=False)
        return c.bytes_sent, c.bytes_recv

    def read(self) -> NetStats:
        sent_total, recv_total = self._counters()
        now = self._clock()
        prev, self._prev = self._prev, (now, sent_total, recv_total)
        if prev is None:
            return NetStats()
        dt = now - prev[0]
        sent, recv = sent_total - prev[1], recv_total - prev[2]
        if dt <= 0 or sent < 0 or recv < 0:  # clock glitch or counter reset (adapter re-plugged)
            return NetStats()
        return NetStats(up_bps=sent / dt, down_bps=recv / dt)


class BatterySensor:
    """psutil battery (GetSystemPowerStatus on Windows) + optional charge/discharge rate reader.

    `rate_reader` returns watts (+ charging / - discharging) or None; see `winbattery.py`.
    """

    #: Without a battery, ask again only this often (a removed battery may be put back).
    RECHECK_S = 30.0

    def __init__(self, ps: ModuleType | None = None, rate_reader: Callable[[], float | None] | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._ps = ps or _psutil()
        self._rate_reader = rate_reader
        self._clock = clock
        self._no_battery_at: float | None = None   # when sensors_battery() last reported no battery

    def read(self) -> BatteryStats:
        if self._no_battery_at is not None and self._clock() - self._no_battery_at < self.RECHECK_S:
            return BatteryStats()
        b = self._ps.sensors_battery()
        if b is None:
            self._no_battery_at = self._clock()  # desktop / battery removed: ask again later
            return BatteryStats()
        self._no_battery_at = None
        secs = b.secsleft
        time_left = int(secs) if isinstance(secs, (int, float)) and secs >= 0 else None  # psutil sentinels are <0
        rate = None
        if self._rate_reader is not None:
            try:
                rate = self._rate_reader()
            except Exception:  # noqa: BLE001 - rate is optional
                rate = None
        return BatteryStats(percent=float(b.percent), plugged=b.power_plugged, rate_w=rate, time_left_s=time_left)


class TopProcessSensor:
    """Process using the most CPU, refreshed on a slow tier (default 5 s).

    `source` returns the top `ProcStats` (or None). On Windows the app passes
    `winsys.ProcessCpuTop` (one NtQuerySystemInformation call, a few ms). The psutil fallback opens
    every process and is slow on Windows (~650 ms for ~340 processes measured), so it is only meant
    for other platforms/tests.
    """

    _SKIP = frozenset({0, 4})  # System Idle Process, System

    def __init__(self, ps: ModuleType | None = None, period_s: float = 5.0,
                 clock: Callable[[], float] = time.monotonic,
                 source: Callable[[], ProcStats | None] | None = None) -> None:
        self._ps = ps or _psutil()
        try:
            self._ncpu = self._ps.cpu_count() or 1
        except Exception:  # noqa: BLE001 - only scales the percentage
            self._ncpu = os.cpu_count() or 1
        self._tier = Tier(source or self._read_psutil, period_s, clock)

    def _read_psutil(self) -> ProcStats | None:
        best: tuple[float, int, str] | None = None
        for p in self._ps.process_iter(["name"]):
            if p.pid in self._SKIP:
                continue
            try:
                pct = p.cpu_percent(None)
            except Exception:  # noqa: BLE001 - process vanished or access denied
                continue
            if best is None or pct > best[0]:
                best = (pct, p.pid, p.info.get("name") or "?")
        if best is None or best[0] <= 0.0:
            return None
        return ProcStats(name=best[2], pid=best[1], cpu_pct=best[0] / self._ncpu)

    def read(self) -> ProcStats | None:
        return self._tier.get()
