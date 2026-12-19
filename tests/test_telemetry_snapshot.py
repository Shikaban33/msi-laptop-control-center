import dataclasses
import math

import pytest

from msi_laptop_control_center.telemetry import CpuStats, GpuStats, History, MemoryStats, Snapshot


def _snap(i: int, gpu_usage: float | None = None) -> Snapshot:
    return Snapshot(timestamp=float(i), cpu=CpuStats(usage_pct=float(i)), gpu=GpuStats(usage_pct=gpu_usage),
                    memory=MemoryStats(used_mb=4096, total_mb=16384))


def test_snapshot_is_frozen_and_defaults_to_none():
    s = Snapshot(timestamp=1.0)
    with pytest.raises(dataclasses.FrozenInstanceError):
        s.timestamp = 2.0  # type: ignore[misc]
    assert s.gpu.temp_c is None and s.battery.rate_w is None and s.top_process is None
    assert s.memory.used_pct is None
    assert _snap(1).memory.used_pct == pytest.approx(25.0)


def test_history_fills_then_wraps_in_order():
    h = History(capacity=3, keys=("cpu_usage", "gpu_usage", "ram_pct"))
    assert len(h) == 0 and h.latest("cpu_usage") is None and h.series("cpu_usage") == []
    for i in range(2):
        h.push(_snap(i))
    assert h.series("cpu_usage") == [0.0, 1.0]
    for i in range(2, 5):
        h.push(_snap(i, gpu_usage=50.0 if i == 4 else None))
    assert len(h) == 3
    assert h.series("cpu_usage") == [2.0, 3.0, 4.0]
    assert h.timestamps() == [2.0, 3.0, 4.0]
    g = h.series("gpu_usage")
    assert math.isnan(g[0]) and math.isnan(g[1]) and g[2] == 50.0
    assert h.latest("gpu_usage") == 50.0
    assert h.series("ram_pct") == [25.0, 25.0, 25.0]
    h.clear()
    assert len(h) == 0


def test_history_rejects_unknown_metric():
    with pytest.raises(KeyError):
        History(keys=("nope",))
    with pytest.raises(ValueError):
        History(capacity=0)
