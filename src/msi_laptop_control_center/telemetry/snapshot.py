"""Immutable telemetry snapshot plus a fixed-size history ring for sparklines.

`Snapshot` is created once per poll tick in the worker thread and handed to the GUI thread
through a Qt signal. It is frozen, so it can be shared across threads without copying.
Every value that may be unavailable is `None` (never 0) so the UI can show "n/a".
"""
from __future__ import annotations

import math
from array import array
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class CpuStats:
    usage_pct: float | None = None
    per_core_pct: tuple[float, ...] = ()
    freq_mhz: float | None = None
    temp_c: float | None = None


@dataclass(frozen=True, slots=True)
class GpuStats:
    name: str | None = None
    active: bool | None = None          # None = unknown, False = dGPU asleep (D3), True = awake (D0)
    usage_pct: float | None = None
    temp_c: float | None = None
    core_clock_mhz: int | None = None
    mem_clock_mhz: int | None = None
    vram_used_mb: float | None = None
    vram_total_mb: float | None = None
    power_w: float | None = None
    power_limit_w: float | None = None


@dataclass(frozen=True, slots=True)
class FanStats:
    cpu_rpm: int | None = None
    gpu_rpm: int | None = None
    cpu_pct: int | None = None
    gpu_pct: int | None = None


@dataclass(frozen=True, slots=True)
class MemoryStats:
    used_mb: float | None = None
    total_mb: float | None = None

    @property
    def used_pct(self) -> float | None:
        if self.used_mb is None or not self.total_mb:
            return None
        return 100.0 * self.used_mb / self.total_mb


@dataclass(frozen=True, slots=True)
class BatteryStats:
    percent: float | None = None
    plugged: bool | None = None
    rate_w: float | None = None          # >0 charging, <0 discharging
    time_left_s: int | None = None       # None = unknown or unlimited (on AC)


@dataclass(frozen=True, slots=True)
class DiskStats:
    mount: str | None = None
    used_gb: float | None = None
    total_gb: float | None = None


@dataclass(frozen=True, slots=True)
class NetStats:
    up_bps: float | None = None          # bytes per second
    down_bps: float | None = None


@dataclass(frozen=True, slots=True)
class ProcStats:
    name: str
    pid: int
    cpu_pct: float                       # normalised to 0..100 of the whole machine


@dataclass(frozen=True, slots=True)
class Snapshot:
    timestamp: float                     # time.time() of the tick
    cpu: CpuStats = field(default_factory=CpuStats)
    gpu: GpuStats = field(default_factory=GpuStats)
    fans: FanStats = field(default_factory=FanStats)
    memory: MemoryStats = field(default_factory=MemoryStats)
    battery: BatteryStats = field(default_factory=BatteryStats)
    disk: DiskStats = field(default_factory=DiskStats)
    net: NetStats = field(default_factory=NetStats)
    top_process: ProcStats | None = None
    tick_ms: float | None = None         # cost of collecting this snapshot


# --- History -----------------------------------------------------------------------------------

#: Metric key -> extractor. Keys are what `History.series()` accepts.
METRICS: dict[str, object] = {
    "cpu_usage": lambda s: s.cpu.usage_pct,
    "cpu_temp": lambda s: s.cpu.temp_c,
    "gpu_usage": lambda s: s.gpu.usage_pct,
    "gpu_temp": lambda s: s.gpu.temp_c,
    "gpu_power": lambda s: s.gpu.power_w,
    "cpu_fan_rpm": lambda s: s.fans.cpu_rpm,
    "gpu_fan_rpm": lambda s: s.fans.gpu_rpm,
    "ram_pct": lambda s: s.memory.used_pct,
    "net_up": lambda s: s.net.up_bps,
    "net_down": lambda s: s.net.down_bps,
    "battery_rate": lambda s: s.battery.rate_w,
}

_NAN = math.nan


class History:
    """Fixed-capacity ring of the last N samples per metric.

    Storage is preallocated `array('d')` per metric (NaN = missing), so `push` allocates nothing.
    Not thread-safe: push and read from the same thread (normally the GUI thread, in the
    `snapshot_ready` slot).
    """

    __slots__ = ("capacity", "_keys", "_getters", "_data", "_times", "_head", "_count")

    def __init__(self, capacity: int = 120, keys: tuple[str, ...] | None = None) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        self.capacity = capacity
        self._keys = tuple(keys) if keys is not None else tuple(METRICS)
        unknown = [k for k in self._keys if k not in METRICS]
        if unknown:
            raise KeyError(f"unknown metrics: {unknown}")
        self._getters = tuple(METRICS[k] for k in self._keys)
        self._data = {k: array("d", [_NAN]) * capacity for k in self._keys}
        self._times = array("d", [_NAN]) * capacity
        self._head = 0      # next write index
        self._count = 0

    @property
    def keys(self) -> tuple[str, ...]:
        return self._keys

    def __len__(self) -> int:
        return self._count

    def clear(self) -> None:
        for arr in self._data.values():
            for i in range(self.capacity):
                arr[i] = _NAN
        self._head = self._count = 0

    def push(self, snap: Snapshot) -> None:
        i = self._head
        self._times[i] = snap.timestamp
        data = self._data
        for key, getter in zip(self._keys, self._getters):
            v = getter(snap)  # type: ignore[operator]
            data[key][i] = _NAN if v is None else float(v)
        self._head = (i + 1) % self.capacity
        if self._count < self.capacity:
            self._count += 1

    def series(self, key: str) -> list[float]:
        """Values oldest -> newest (length == len(self)); NaN marks missing samples."""
        return self._ordered(self._data[key])

    def timestamps(self) -> list[float]:
        return self._ordered(self._times)

    def latest(self, key: str) -> float | None:
        if not self._count:
            return None
        v = self._data[key][(self._head - 1) % self.capacity]
        return None if math.isnan(v) else v

    def _ordered(self, arr: array) -> list[float]:
        n, h, cap = self._count, self._head, self.capacity
        if n < cap:
            return arr[:n].tolist()
        return arr[h:].tolist() + arr[:h].tolist()
