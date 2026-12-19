"""Shared test fakes (no real hardware, NVML or psutil calls). Contains no tests.

Imported by test modules as `fakes` (pytest puts tests/ on sys.path via rootdir conftest)."""
from __future__ import annotations

from types import SimpleNamespace

from msi_laptop_control_center.hw.base import Backend, Capabilities, FanCurve, FanMode, HwReadings, HwState, ShiftMode


class FakeBackend(Backend):
    name = "fake"

    def __init__(self, readings: HwReadings | None = None, fail: bool = False) -> None:
        self.readings = readings or HwReadings(cpu_temp_c=55.0, gpu_temp_c=48.0, cpu_fan_rpm=2600,
                                               gpu_fan_rpm=2400, cpu_fan_pct=40, gpu_fan_pct=35)
        self.fail = fail
        self.reads = 0

    def open(self) -> None: ...
    def close(self) -> None: ...

    def capabilities(self) -> Capabilities:
        return Capabilities(model="fake", shift_modes=(ShiftMode.BALANCED,), fan_modes=(FanMode.AUTO,),
                            has_cooler_boost=False, has_battery_threshold=False, has_webcam_toggle=False,
                            has_fn_win_swap=False)

    def read(self) -> HwReadings:
        self.reads += 1
        if self.fail:
            raise RuntimeError("EC read failed")
        return self.readings

    def get_state(self) -> HwState:
        return HwState()

    def set_shift_mode(self, mode: ShiftMode) -> None: ...
    def set_fan_mode(self, mode: FanMode) -> None: ...
    def set_fan_curve(self, curve: FanCurve) -> None: ...
    def set_cooler_boost(self, on: bool) -> None: ...
    def set_battery_threshold(self, pct: int) -> None: ...


class FakeClock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class FakeProc:
    def __init__(self, pid: int, name: str, pct: float) -> None:
        self.pid, self.info, self.pct = pid, {"name": name}, pct

    def cpu_percent(self, interval: float | None = None) -> float:
        return self.pct


def make_fake_psutil(**over: object) -> SimpleNamespace:
    """Deterministic stand-in for the psutil functions the sensors use."""
    state = SimpleNamespace(sent=1_000, recv=5_000, cpu_calls=0)

    def cpu_percent(interval: float | None = None, percpu: bool = False):
        assert interval is None, "must be non-blocking"
        state.cpu_calls += 1
        return [10.0, 20.0, 30.0, 40.0] if percpu else 25.0

    def net_io_counters(pernic: bool = False):
        return SimpleNamespace(bytes_sent=state.sent, bytes_recv=state.recv)

    ps = SimpleNamespace(
        state=state,
        cpu_percent=cpu_percent,
        cpu_freq=lambda: SimpleNamespace(current=2400.0, min=0.0, max=4900.0),
        cpu_count=lambda logical=True: 4,
        virtual_memory=lambda: SimpleNamespace(total=16 * 1024**3, available=6 * 1024**3),
        disk_usage=lambda path: SimpleNamespace(total=512 * 1024**3, used=200 * 1024**3, free=312 * 1024**3),
        net_io_counters=net_io_counters,
        sensors_battery=lambda: SimpleNamespace(percent=80, secsleft=3600, power_plugged=False),
        process_iter=lambda attrs=None: [FakeProc(0, "Idle", 300.0), FakeProc(42, "game.exe", 200.0),
                                         FakeProc(7, "svc.exe", 5.0)],
    )
    for k, v in over.items():
        setattr(ps, k, v)
    return ps


# --- fake NVML ------------------------------------------------------------------------------------

class FakeNvmlDll:
    """Mimics nvml.dll entry points; writes results through ctypes byref() arguments."""

    def __init__(self, util: int = 37, unsupported: tuple[str, ...] = (), init_rc: int = 0) -> None:
        self.util = util
        self.unsupported = set(unsupported)
        self.init_rc = init_rc
        self.calls: dict[str, int] = {}
        for name in ("nvmlDeviceGetName", "nvmlDeviceGetUtilizationRates", "nvmlDeviceGetTemperature",
                     "nvmlDeviceGetClockInfo", "nvmlDeviceGetMemoryInfo", "nvmlDeviceGetPowerUsage",
                     "nvmlDeviceGetEnforcedPowerLimit"):
            setattr(self, name, self._wrap(name, getattr(self, "_" + name)))

    def _count(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1

    def _wrap(self, name, fn):
        def call(*args):
            self._count(name)
            if name in self.unsupported:
                return 3  # NVML_ERROR_NOT_SUPPORTED
            return fn(*args)
        return call

    def nvmlInit_v2(self) -> int:
        self._count("nvmlInit_v2")
        return self.init_rc

    def nvmlShutdown(self) -> int:
        self._count("nvmlShutdown")
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, idx, handle_ref) -> int:
        self._count("nvmlDeviceGetHandleByIndex_v2")
        handle_ref._obj.value = 0x1234
        return 0

    def _nvmlDeviceGetName(self, handle, buf, length) -> int:
        buf.value = b"NVIDIA GeForce RTX 4070 Laptop GPU"
        return 0

    def _nvmlDeviceGetUtilizationRates(self, handle, ref) -> int:
        ref._obj.gpu, ref._obj.memory = self.util, 10
        return 0

    def _nvmlDeviceGetTemperature(self, handle, sensor, ref) -> int:
        ref._obj.value = 61
        return 0

    def _nvmlDeviceGetClockInfo(self, handle, kind, ref) -> int:
        ref._obj.value = 2100 if kind.value == 0 else 8000
        return 0

    def _nvmlDeviceGetMemoryInfo(self, handle, ref) -> int:
        ref._obj.total, ref._obj.used, ref._obj.free = 8 * 1024**3, 2 * 1024**3, 6 * 1024**3
        return 0

    def _nvmlDeviceGetPowerUsage(self, handle, ref) -> int:
        ref._obj.value = 45_500
        return 0

    def _nvmlDeviceGetEnforcedPowerLimit(self, handle, ref) -> int:
        ref._obj.value = 105_000
        return 0


# --- app / UI helpers -----------------------------------------------------------------------------

def safe_collector(backend: Backend, _policy: object = None):
    """Collector for UI/app tests: fake psutil, no NVML DLL, no PnP probe. Touches nothing real."""
    from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy, NvmlLib
    gpu = GpuMonitor(policy=GpuPolicy.OFF, nvml=NvmlLib(loader=lambda: None), probe=lambda: None)
    return Collector(backend, ps=make_fake_psutil(), gpu=gpu, top_process=False)
