import logging
from types import SimpleNamespace

import pytest

from msi_laptop_control_center.telemetry.sensors import (
    BatterySensor,
    CpuSensor,
    DiskSensor,
    ErrorGate,
    MemorySensor,
    NetSensor,
    Tier,
    TopProcessSensor,
)

from fakes import FakeClock, make_fake_psutil


def test_cpu_primes_once_and_is_non_blocking():
    ps = make_fake_psutil()
    cpu = CpuSensor(ps)
    assert ps.state.cpu_calls == 1  # primed in constructor
    s = cpu.read(temp_c=70.0)
    assert s.usage_pct == pytest.approx(25.0)
    assert s.per_core_pct == (10.0, 20.0, 30.0, 40.0)
    assert s.freq_mhz == 2400.0 and s.temp_c == 70.0


def test_cpu_freq_is_tiered():
    calls = []
    clock = FakeClock()
    ps = make_fake_psutil(cpu_freq=lambda: calls.append(1) or SimpleNamespace(current=1000.0))
    cpu = CpuSensor(ps, freq_period_s=5.0, clock=clock)
    cpu.read(); cpu.read()
    assert len(calls) == 1
    clock.advance(5.0)
    cpu.read()
    assert len(calls) == 2


def test_memory_and_disk():
    ps = make_fake_psutil()
    m = MemorySensor(ps).read()
    assert m.total_mb == 16384 and m.used_mb == 10240
    d = DiskSensor(ps, mount="C:\\").read()
    assert d.mount == "C:\\" and d.total_gb == pytest.approx(512) and d.used_gb == pytest.approx(200)


def test_net_rates_from_deltas_and_counter_reset():
    ps = make_fake_psutil()
    clock = FakeClock()
    net = NetSensor(ps, clock=clock)
    ps.state.sent += 2000
    ps.state.recv += 10_000
    clock.advance(2.0)
    r = net.read()
    assert r.up_bps == 1000 and r.down_bps == 5000
    ps.state.sent = 0  # adapter reset
    clock.advance(1.0)
    assert net.read().up_bps is None


def test_battery_with_rate_and_without_battery():
    ps = make_fake_psutil()
    b = BatterySensor(ps, rate_reader=lambda: -12.5).read()
    assert b.percent == 80 and b.plugged is False and b.rate_w == -12.5 and b.time_left_s == 3600

    calls = []
    ps2 = make_fake_psutil(sensors_battery=lambda: calls.append(1))
    sensor = BatterySensor(ps2)
    assert sensor.read().percent is None
    sensor.read()
    assert len(calls) == 1  # no battery -> stop asking

    ps3 = make_fake_psutil(sensors_battery=lambda: SimpleNamespace(percent=100, secsleft=-2, power_plugged=True))
    b3 = BatterySensor(ps3, rate_reader=lambda: 1 / 0).read()
    assert b3.time_left_s is None and b3.rate_w is None and b3.plugged is True


def test_top_process_skips_idle_and_normalises():
    p = TopProcessSensor(make_fake_psutil()).read()
    assert p is not None and p.name == "game.exe" and p.pid == 42 and p.cpu_pct == pytest.approx(50.0)


def test_tier_does_not_retry_failures_every_tick():
    clock = FakeClock()
    n = []

    def boom():
        n.append(1)
        raise OSError("x")

    t = Tier(boom, 10.0, clock)
    gate = ErrorGate(clock=clock)
    gate.call("t", t.get, None)
    gate.call("t", t.get, None)
    assert len(n) == 1


def test_error_gate_rate_limits_logging(caplog):
    clock = FakeClock()
    gate = ErrorGate(period_s=60.0, clock=clock)
    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            assert gate.call("bad", lambda: 1 / 0, "fallback") == "fallback"
        clock.advance(61)
        gate.call("bad", lambda: 1 / 0, None)
    assert gate.errors["bad"] == 6
    assert len([r for r in caplog.records if "bad" in r.getMessage()]) == 2


def test_review_disk_failure_never_yields_none_and_net_prime_failure_is_tolerated():
    from msi_laptop_control_center.telemetry import Collector
    from msi_laptop_control_center.telemetry.snapshot import DiskStats, NetStats

    from fakes import FakeBackend, FakeClock, make_fake_psutil

    def boom(*a, **k):
        raise OSError("nope")

    clock = FakeClock()
    c = Collector(FakeBackend(), ps=make_fake_psutil(disk_usage=boom), net_counters=boom, top_process=False,
                  clock=clock)
    for _ in range(3):  # 1st tick raises inside the gate, later ticks hit the tier cache
        s = c.collect()
        assert isinstance(s.disk, DiskStats) and s.disk.used_gb is None
        assert isinstance(s.net, NetStats) and s.net.up_bps is None
        clock.advance(1)


def test_review_collector_close_runs_extra_closers():
    from msi_laptop_control_center.telemetry import Collector

    from fakes import FakeBackend, make_fake_psutil

    c = Collector(FakeBackend(), ps=make_fake_psutil(), top_process=False)
    closed = []
    c._closers.append(lambda: closed.append(1))
    c.close()
    assert closed == [1]
