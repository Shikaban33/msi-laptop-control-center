import time

from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy, History, NvmlLib

from fakes import FakeBackend, FakeNvmlDll, make_fake_psutil


def _collector(backend=None, gpu_awake=True, **kw) -> Collector:
    gpu = GpuMonitor(policy=GpuPolicy.WHEN_ACTIVE, nvml=NvmlLib(loader=lambda: FakeNvmlDll()),
                     probe=lambda: gpu_awake)
    return Collector(backend or FakeBackend(), ps=make_fake_psutil(), gpu=gpu, battery_rate=lambda: -20.0, **kw)


def test_collect_builds_full_snapshot():
    s = _collector().collect()
    assert s.cpu.usage_pct == 25.0 and s.cpu.temp_c == 55.0 and len(s.cpu.per_core_pct) == 4
    assert s.gpu.usage_pct == 37.0 and s.gpu.temp_c == 61.0  # NVML temp wins over EC
    assert s.fans.cpu_rpm == 2600 and s.fans.gpu_pct == 35
    assert s.memory.total_mb == 16384 and s.battery.rate_w == -20.0 and s.disk.total_gb is not None
    assert s.top_process is not None and s.top_process.name == "game.exe"
    assert s.tick_ms is not None and s.tick_ms >= 0
    h = History(capacity=10)
    h.push(s)
    assert h.latest("cpu_temp") == 55.0 and h.latest("gpu_power") == 45.5


def test_sleeping_dgpu_uses_ec_temperature():
    s = _collector(gpu_awake=False).collect()
    assert s.gpu.active is False and s.gpu.usage_pct is None and s.gpu.temp_c == 48.0


def test_failing_backend_does_not_break_collection():
    backend = FakeBackend(fail=True)
    c = _collector(backend)
    s = c.collect()
    assert s.cpu.temp_c is None and s.fans.cpu_rpm is None and s.cpu.usage_pct == 25.0
    assert c.gate.errors["backend"] == 1


def test_failing_psutil_sensor_is_isolated():
    c = _collector()
    c.mem._ps = make_fake_psutil(virtual_memory=lambda: 1 / 0)
    s = c.collect()
    assert s.memory.used_mb is None and s.cpu.usage_pct == 25.0


def test_collect_tick_is_fast():
    """Micro-benchmark: one tick with fakes (all Python overhead of the hot path) stays well under budget."""
    c = _collector()
    for _ in range(20):  # warm-up
        c.collect()
    n = 500
    t0 = time.perf_counter()
    for _ in range(n):
        c.collect()
    per_tick_ms = (time.perf_counter() - t0) * 1000 / n
    print(f"collect tick with fakes: {per_tick_ms:.4f} ms")
    assert per_tick_ms < 2.0
