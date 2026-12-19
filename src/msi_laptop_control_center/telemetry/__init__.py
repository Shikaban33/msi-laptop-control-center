"""Telemetry layer: fast, low-overhead sensor collection emitted as immutable `Snapshot`s.

`TelemetryPoller` (Qt) is imported lazily so that importing snapshot types does not pull in Qt.
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .collector import Collector
from .gpu import GpuMonitor, GpuPolicy, NvmlLib, PnpPowerProbe
from .sensors import ErrorGate
from .snapshot import (
    METRICS,
    BatteryStats,
    CpuStats,
    DiskStats,
    FanStats,
    GpuStats,
    History,
    MemoryStats,
    NetStats,
    ProcStats,
    Snapshot,
)

if TYPE_CHECKING:
    from .poller import HIDDEN_INTERVAL_MS, VISIBLE_INTERVAL_MS, TelemetryPoller

__all__ = [
    "METRICS", "BatteryStats", "Collector", "CpuStats", "DiskStats", "ErrorGate", "FanStats", "GpuMonitor",
    "GpuPolicy", "GpuStats", "HIDDEN_INTERVAL_MS", "History", "MemoryStats", "NetStats", "NvmlLib",
    "PnpPowerProbe", "ProcStats", "Snapshot", "TelemetryPoller", "VISIBLE_INTERVAL_MS",
]

_LAZY = {"TelemetryPoller", "VISIBLE_INTERVAL_MS", "HIDDEN_INTERVAL_MS"}


def __getattr__(name: str) -> Any:
    if name in _LAZY:
        from . import poller

        return getattr(poller, name)
    raise AttributeError(name)
