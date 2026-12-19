import pytest

from msi_laptop_control_center.telemetry.gpu import GpuMonitor, GpuPolicy, NvmlLib, PnpPowerProbe, nvml_candidate_paths

from fakes import FakeClock, FakeNvmlDll


def _monitor(dll: FakeNvmlDll, probe, policy=GpuPolicy.WHEN_ACTIVE, clock=None, **kw) -> GpuMonitor:
    return GpuMonitor(policy=policy, nvml=NvmlLib(loader=lambda: dll), probe=probe, clock=clock or FakeClock(), **kw)


def test_nvml_paths_are_absolute():
    assert all(p.lower().endswith("nvml.dll") and (":" in p or p.startswith("/")) for p in nvml_candidate_paths())


def test_nvml_lib_reads_all_fields():
    dll = FakeNvmlDll()
    nv = NvmlLib(loader=lambda: dll)
    assert nv.init() and nv.initialized
    assert nv.name() == "NVIDIA GeForce RTX 4070 Laptop GPU"
    assert nv.utilization() == 37 and nv.temperature() == 61
    assert nv.clock(0) == 2100 and nv.clock(2) == 8000
    assert nv.memory() == (2048.0, 8192.0)
    assert nv.power_w() == 45.5 and nv.power_limit_w() == 105.0
    nv.shutdown()
    assert not nv.initialized and dll.calls["nvmlShutdown"] == 1


def test_nvml_missing_dll_or_init_failure_is_graceful():
    nv = NvmlLib(loader=lambda: None)
    assert not nv.init() and not nv.available and nv.temperature() is None
    nv2 = NvmlLib(loader=lambda: (_ for _ in ()).throw(OSError("no dll")))
    assert not nv2.init()
    nv3 = NvmlLib(loader=lambda: FakeNvmlDll(init_rc=9))
    assert not nv3.init()


def test_not_supported_disables_function_permanently():
    dll = FakeNvmlDll(unsupported=("nvmlDeviceGetPowerUsage",))
    nv = NvmlLib(loader=lambda: dll)
    nv.init()
    assert nv.power_w() is None and nv.power_w() is None
    assert dll.calls["nvmlDeviceGetPowerUsage"] == 1


def test_policy_off_never_loads_nvml():
    loaded = []
    m = GpuMonitor(policy=GpuPolicy.OFF, nvml=NvmlLib(loader=lambda: loaded.append(1)), probe=lambda: True)
    assert m.read().usage_pct is None and not loaded


def test_when_active_does_not_touch_sleeping_dgpu():
    dll = FakeNvmlDll()
    m = _monitor(dll, probe=lambda: False)
    for _ in range(5):
        s = m.read()
    assert s.active is False and s.usage_pct is None
    assert dll.calls == {}  # not even nvmlInit


def test_when_active_polls_awake_dgpu():
    dll = FakeNvmlDll()
    m = _monitor(dll, probe=lambda: True)
    s = m.read()
    assert s.active is True and s.usage_pct == 37.0 and s.temp_c == 61.0 and s.power_w == 45.5
    assert s.vram_total_mb == 8192.0 and s.core_clock_mhz == 2100 and s.name.startswith("NVIDIA")


def test_idle_backoff_and_release():
    dll = FakeNvmlDll(util=0)
    clock = FakeClock()
    m = _monitor(dll, probe=lambda: True, clock=clock, idle_polls_before_backoff=3, idle_interval_s=15.0)
    for _ in range(3):
        m.read(); clock.advance(1)
    assert m.nvml_polls == 3 and dll.calls["nvmlShutdown"] == 1  # released after going idle
    for _ in range(10):
        m.read(); clock.advance(1)
    assert m.nvml_polls == 3  # backed off
    clock.advance(5)
    m.read()
    assert m.nvml_polls == 4
    dll.util = 80  # load appears -> back to every tick
    clock.advance(15)
    m.read(); clock.advance(1); m.read()
    assert m.nvml_polls == 6


@pytest.mark.parametrize(("util", "backs_off"), [(2, True), (3, True), (4, False), (37, False)])
def test_low_utilisation_counts_as_idle(util, backs_off):
    # The awake dGPU idles at ~2 %, never exactly 0 %: up to 3 % still counts as idle.
    dll = FakeNvmlDll(util=util)
    clock = FakeClock()
    m = _monitor(dll, probe=lambda: True, clock=clock, idle_polls_before_backoff=3, idle_interval_s=15.0)
    for _ in range(6):
        m.read(); clock.advance(1)
    assert m.nvml_polls == (3 if backs_off else 6)
    assert dll.calls.get("nvmlShutdown", 0) == (1 if backs_off else 0)


def test_unknown_probe_state_polls_slowly():
    dll = FakeNvmlDll()
    clock = FakeClock()
    m = _monitor(dll, probe=lambda: None, clock=clock, unknown_interval_s=10.0, poll_when_unknown=True)
    for _ in range(10):
        m.read(); clock.advance(1)
    assert m.nvml_polls == 1
    m.read()
    assert m.nvml_polls == 2


def test_always_policy_polls_every_tick_ignoring_probe():
    dll = FakeNvmlDll(util=0)
    probe_calls = []
    m = _monitor(dll, probe=lambda: probe_calls.append(1), policy=GpuPolicy.ALWAYS)
    for _ in range(5):
        m.read()
    assert m.nvml_polls == 5 and not probe_calls


def test_pnp_probe_is_inert_off_windows(monkeypatch):
    import msi_laptop_control_center.telemetry.gpu as gpu
    monkeypatch.setattr(gpu.os, "name", "posix")
    assert PnpPowerProbe()() is None


@pytest.mark.parametrize("state,expected", [(1, True), (4, False), (2, False), (0, None)])
def test_pnp_probe_decodes_power_data(state, expected):
    probe = PnpPowerProbe()

    class FakeCfg:
        def CM_Get_DevNode_PropertyW(self, devinst, key, ptype, buf, size, flags):
            data = (56).to_bytes(4, "little") + state.to_bytes(4, "little")
            for i, b in enumerate(data):
                buf[i] = b
            size._obj.value = 56
            return 0

    probe._failed = False
    probe._cfg = FakeCfg()  # skip real cfgmgr32 setup
    assert probe() is expected


def test_unknown_probe_state_never_touches_nvml_by_default():
    """Review fix: with an unknown power state an NVML call could wake a sleeping Optimus dGPU."""
    dll = FakeNvmlDll()
    clock = FakeClock()
    m = _monitor(dll, probe=lambda: None, clock=clock)
    for _ in range(30):
        s = m.read(); clock.advance(1)
    assert dll.calls == {} and m.nvml_polls == 0 and s.active is None and s.usage_pct is None


def test_nvml_init_failure_is_retried_after_cooldown():
    """Review fix: a transient nvmlInit failure (driver update/reset) used to disable NVML forever."""
    dll = FakeNvmlDll(init_rc=9)
    clock = FakeClock()
    nv = NvmlLib(loader=lambda: dll, clock=clock, retry_s=60.0)
    assert not nv.init() and nv.available
    assert not nv.init() and dll.calls["nvmlInit_v2"] == 1  # no retry storm inside the cooldown
    dll.init_rc = 0
    clock.advance(61)
    assert nv.init() and nv.utilization() == 37


def test_set_policy_defers_nvml_shutdown_to_reader_thread():
    """Review fix: set_policy() (GUI thread) must not call into NVML concurrently with read()."""
    dll = FakeNvmlDll()
    m = _monitor(dll, probe=lambda: True)
    m.read()
    m.set_policy(GpuPolicy.OFF)
    assert "nvmlShutdown" not in dll.calls
    assert m.read().usage_pct is None and dll.calls["nvmlShutdown"] == 1
    polls = m.nvml_polls
    m.read()
    assert m.nvml_polls == polls


def test_pnp_probe_gives_up_after_repeated_failures():
    probe = PnpPowerProbe()
    setups = []

    class BadCfg:
        def CM_Get_DevNode_PropertyW(self, *a):
            return 0x25  # CR_NO_SUCH_VALUE

    def fake_setup():
        setups.append(1)
        probe._cfg = BadCfg()
        return True

    probe._failed = False
    probe._setup = fake_setup
    for _ in range(20):
        assert probe() is None
    assert len(setups) == 5 and probe._failed
