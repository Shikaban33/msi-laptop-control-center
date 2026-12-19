"""Fault injection: the app must keep running (and degrade visibly) when Windows, drivers or other
components change underneath it.

Covers: MSI WMI (class missing, access denied, failing / hanging calls, EC firmware changed by a BIOS
update), NVML (DLL missing, init failing, entry points missing, device lost, calls raising), powrprof
(overlay exports missing, other exports missing, empty plan list, active plan not listed, saved preset
plan gone), processor power settings (each alias missing, unexpected error codes, out-of-range values),
CPU topology, psutil / iphlpapi / NtQuerySystemInformation / battery APIs, Task Scheduler, settings
written by a newer app version, an overlay saved on a display that no longer exists, and startup
failures that would end in the "could not start" dialog.

Everything is faked: no EC/WMI, NVML, powrprof, scheduler, registry or psutil call reaches the system.
Some tests are EXPECTED to fail until the robustness fixes land (see the phase-1 report); none is xfail.
"""
from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
import uuid
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication

from msi_laptop_control_center import app as appmod
from msi_laptop_control_center import autostart as autostart_mod
from msi_laptop_control_center import config, cputune, powerplan, presets, ui
from msi_laptop_control_center.cputune import (
    SETTINGS,
    MockProcessorTuning,
    WindowsProcessorTuning,
    fallback_topology,
    mock_topology,
    read_topology,
)
from msi_laptop_control_center.hw.base import BackendError, ShiftMode
from msi_laptop_control_center.hw.mock import MockBackend
from msi_laptop_control_center.hw.msi_wmi import ComEcTransport, MsiWmiBackend
from msi_laptop_control_center.powerplan import (
    BALANCED,
    HIGH_PERFORMANCE,
    MockPowerPlans,
    PowerPlanError,
    WindowsPowerPlans,
)
from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy, NvmlLib, winbattery, winsys
from msi_laptop_control_center.telemetry import collector as collector_mod
from msi_laptop_control_center.telemetry.poller import TelemetryPoller
from msi_laptop_control_center.telemetry.sensors import BatterySensor
from msi_laptop_control_center.telemetry.snapshot import (
    BatteryStats,
    CpuStats,
    DiskStats,
    FanStats,
    GpuStats,
    MemoryStats,
    NetStats,
    ProcStats,
    Snapshot,
)
from msi_laptop_control_center.ui.controller import Controller
from msi_laptop_control_center.ui.overlay_config import OVERLAY_METRICS
from test_cputune import FakeKernel32 as TuneKernel32
from test_cputune import FakePowrProf as TunePowrProf
from test_cputune import FakeTopoKernel32, _hybrid_buffer
from test_hw_wmi_fake import FakeEc, FakeServices
from test_powerplan import FakeKernel32 as PlanKernel32
from test_powerplan import FakePowrProf as PlanPowrProf

from fakes import FakeBackend, FakeNvmlDll, make_fake_psutil, safe_collector

MISSING_PLAN = "deadbeef-0000-4000-8000-000000000001"
MEDIUM = "11111111-2222-3333-4444-555555555555"
ALL_TUNING = {"PERFBOOSTMODE": (2, 2), "PROCTHROTTLEMAX": (100, 100), "PROCTHROTTLEMAX1": (100, 100),
              "PERFEPP": (33, 50), "PERFEPP1": (33, 50), "SCHEDPOLICY": (5, 5), "SHORTSCHEDPOLICY": (5, 5)}


# =============================================================================================== helpers
class Without:
    """Proxy for a fake DLL whose `missing` exports are absent (AttributeError, like ctypes)."""

    def __init__(self, inner: object, *missing: str) -> None:
        self._inner, self._missing = inner, set(missing)

    def __getattr__(self, name: str):
        if name in self._missing:
            raise AttributeError(f"function '{name}' not found")
        return getattr(self._inner, name)


class FakeAutostart:
    supported = True

    def __init__(self) -> None:
        self.calls: list[str] = []

    def is_enabled(self) -> bool:
        self.calls.append("query")
        return False

    def enable(self) -> None:
        self.calls.append("enable")

    def disable(self) -> None:
        self.calls.append("disable")


@pytest.fixture(autouse=True)
def _teardown_logging():
    yield
    appmod.teardown_logging()


@pytest.fixture
def isolated(monkeypatch):
    """Never reach the real powrprof / scheduler, whatever backend name main() ends up with."""
    monkeypatch.setattr(powerplan, "create_power_plans", lambda _name: MockPowerPlans())
    monkeypatch.setattr(cputune, "create_cpu_tuning", lambda _name: MockProcessorTuning())
    monkeypatch.setattr(cputune, "create_cpu_topology", lambda _name: mock_topology())
    monkeypatch.setattr(autostart_mod, "Autostart", FakeAutostart)


@pytest.fixture
def slot_errors(monkeypatch):
    """Exceptions raised in Qt slots / virtual overrides end up in sys.excepthook (the app's CrashHandler
    closes the app there). Collect them instead."""
    errs: list[BaseException] = []
    monkeypatch.setattr(sys, "excepthook", lambda _t, ev, _tb: errs.append(ev))
    return errs


def mock_factory(name, allow, curves):
    return MockBackend(seed=4, auto_advance=False)


def wmi_factory(ec, has_class=True, **kw):
    svc = FakeServices(ec, has_class)
    made: list[MsiWmiBackend] = []

    def make(name, allow, curves):
        if name == "mock":
            return MockBackend(seed=4, auto_advance=False)
        b = MsiWmiBackend(allow_writes=allow, transport_factory=lambda: ComEcTransport(svc),
                          register_atexit=False, experimental_curve_writes=curves, **kw)
        made.append(b)
        return b
    make.made = made   # type: ignore[attr-defined]
    return make


def run_main(factory=mock_factory, *, exit_ms=300, on_ready=None, fallback="readonly"):
    """Run the real app entry point on fakes. Returns (exit code, error dialogs, fallback questions)."""
    dialogs: list[tuple[str, str]] = []
    asked: list[tuple[str, bool]] = []

    def ask(err, denied):
        asked.append((err, denied))
        return fallback

    code = appmod.main(["--exit-after-ms", str(exit_ms), "--log-level", "DEBUG"],
                       backend_factory=factory, collector_factory=safe_collector,
                       show_error=lambda title, text: dialogs.append((title, text)),
                       ask_fallback=ask, on_ready=on_ready)
    return code, dialogs, asked


def visit_pages(h):
    for key in ("dashboard", "performance", "fans", "battery", "settings"):
        h.window.goto(key)


def wait_autostart(page, timeout=2.0):
    """The Start-with-Windows switch talks to the scheduler off the GUI thread: wait for the answer."""
    deadline = time.monotonic() + timeout
    while page.autostart_busy and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    QApplication.processEvents()
    assert not page.autostart_busy, "scheduler job did not finish"


def build_ui(settings=None, backend=None, **kw):
    backend = backend or MockBackend(seed=3, auto_advance=False)
    backend.open()
    kw.setdefault("power_plans", MockPowerPlans())
    kw.setdefault("cpu_tuning", MockProcessorTuning())
    kw.setdefault("cpu_topology", mock_topology())
    h = ui.build(backend, settings, collector_factory=safe_collector, poll=False, **kw)
    QApplication.processEvents()
    return h


def close_ui(h):
    if h.overlay is not None:
        h.overlay.shutdown()
    h.controller.shutdown()
    h.tray.hide()
    h.window.deleteLater()
    QApplication.processEvents()


def controller(**kw):
    backend = kw.pop("backend", None) or MockBackend(seed=3, auto_advance=False)
    backend.open()
    return Controller(backend, kw.pop("settings", None), collector_factory=safe_collector, **kw)


# =============================================================================================== MSI WMI
def test_wmi_class_missing_at_startup_falls_back_to_readonly(isolated):
    ec = FakeEc()
    code, dialogs, asked = run_main(wmi_factory(ec, has_class=False))
    assert code == 0 and dialogs == []
    assert len(asked) == 1 and "MSI_ACPI" in asked[0][0] and asked[0][1] is False


def test_wmi_access_denied_at_startup_offers_admin_then_readonly(isolated):
    def make(name, allow, curves):
        def denied():
            raise PermissionError("(-2147217405, 'SWbemLocator', 'Access denied')")
        return MsiWmiBackend(transport_factory=denied, register_atexit=False)
    code, dialogs, asked = run_main(make)
    assert code == 0 and dialogs == []
    assert asked and asked[0][1] is True


def test_wmi_every_call_raising_at_startup(isolated):
    ec = FakeEc()
    ec.fail = True
    code, dialogs, asked = run_main(wmi_factory(ec))
    assert code == 0 and dialogs == [] and len(asked) == 1


def test_wmi_hanging_at_startup_times_out_to_fallback(isolated):
    gate = threading.Event()

    class HangingEc(FakeEc):
        def exec(self, method, in_params):
            gate.wait(10)
            return super().exec(method, in_params)
    t0 = time.monotonic()
    try:
        code, dialogs, asked = run_main(wmi_factory(HangingEc(), call_timeout_s=0.3, stuck_wait_s=0.3))
    finally:
        gate.set()
    assert code == 0 and dialogs == [] and len(asked) == 1
    assert time.monotonic() - t0 < 8


def test_wmi_every_call_raising_mid_run_keeps_app_running(isolated):
    ec = FakeEc()
    factory = wmi_factory(ec)
    errors: list[str] = []

    def ready(h):
        h.controller.error.connect(errors.append)
        QTimer.singleShot(30, lambda: setattr(ec, "fail", True))
        QTimer.singleShot(60, h.controller.refresh_state)
        QTimer.singleShot(80, lambda: h.controller.set_shift_mode(ShiftMode.PERFORMANCE))
        QTimer.singleShot(100, lambda: visit_pages(h))
    code, dialogs, _ = run_main(factory, on_ready=ready, exit_ms=400)
    assert code == 0 and dialogs == []
    assert errors, "the failing WMI calls should be reported to the user (toast)"


def test_wmi_hanging_mid_run_never_blocks_gui_or_exit(isolated):
    gate = threading.Event()

    class HangingEc(FakeEc):
        hang = False

        def exec(self, method, in_params):
            if self.hang:
                gate.wait(15)
            return super().exec(method, in_params)
    ec = HangingEc()
    ticks: list[float] = []

    def ready(h):
        QTimer.singleShot(30, lambda: setattr(ec, "hang", True))
        QTimer.singleShot(50, h.controller.refresh_state)
        timer = QTimer(h.window)
        timer.timeout.connect(lambda: ticks.append(time.monotonic()))
        timer.start(20)
    t0 = time.monotonic()
    try:
        code, dialogs, _ = run_main(wmi_factory(ec, call_timeout_s=0.3, stuck_wait_s=0.3), on_ready=ready,
                                    exit_ms=600)
    finally:
        gate.set()
    assert code == 0 and dialogs == []
    gaps = [b - a for a, b in zip(ticks, ticks[1:])]
    assert gaps and max(gaps) < 0.25, f"GUI thread blocked for {max(gaps):.2f} s"
    assert time.monotonic() - t0 < 10


def test_ec_firmware_changed_by_bios_update_starts_read_only(isolated, config_dir):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_text(json.dumps({"last_shift_mode": "performance",
                                                          "last_fan_mode": "advanced"}))
    ec = FakeEc(fw="1585EMS1.209")   # newer BIOS: not covered by the known EC map
    factory = wmi_factory(ec)
    seen: dict[str, object] = {}

    def ready(h):
        seen["reason"] = h.controller.read_only_reason()
        QTimer.singleShot(50, lambda: visit_pages(h))
    code, dialogs, asked = run_main(factory, on_ready=ready)
    assert code == 0 and dialogs == [] and asked == []
    assert seen["reason"], "the read-only state must be explained in the UI"
    assert ec.writes == [], "nothing may be written to an EC with an unknown firmware"


def test_ec_firmware_changed_while_running_disables_writes():
    ec = FakeEc()
    svc = FakeServices(ec)
    b = MsiWmiBackend(allow_writes=True, transport_factory=lambda: ComEcTransport(svc), register_atexit=False)
    b.open()
    try:
        assert b.capabilities().can_write
        ec.fail = True
        with pytest.raises(BackendError):
            b.read()                      # drops the COM session
        ec.fail = False
        ec.fw = "1585EMS1.209"            # BIOS updated (e.g. after resume / provider restart)
        b.read()                          # reconnects and notices
        assert not b.capabilities().can_write
        with pytest.raises(BackendError):
            b.set_cooler_boost(True)
    finally:
        b.close()


def test_ec_garbage_register_values_do_not_break_the_ui(isolated):
    ec = FakeEc()
    ec.mem[:] = b"\xff" * 256
    ec.mem[0xA0:0xAC] = b"1585EMS1.109"

    def ready(h):
        QTimer.singleShot(50, lambda: visit_pages(h))
    code, dialogs, _ = run_main(wmi_factory(ec), on_ready=ready, exit_ms=400)
    assert code == 0 and dialogs == []


# =============================================================================================== NVML
def _gpu(dll_or_loader, policy=GpuPolicy.ALWAYS, **kw):
    loader = dll_or_loader if callable(dll_or_loader) and not isinstance(dll_or_loader, FakeNvmlDll) \
        else (lambda: dll_or_loader)
    return GpuMonitor(policy=policy, nvml=NvmlLib(loader=loader, **kw), probe=lambda: True)


def test_nvml_dll_missing():
    g = _gpu(lambda: None)
    assert g.read().usage_pct is None
    assert not g._nvml.available


def test_nvml_dll_load_raises_oserror():
    def boom():
        raise OSError("[WinError 126] The specified module could not be found")
    g = _gpu(boom)
    assert g.read().usage_pct is None


def test_nvml_dll_load_raises_unexpected_error_does_not_stop_telemetry():
    def boom():
        raise RuntimeError("half-installed driver")
    c = Collector(FakeBackend(), ps=make_fake_psutil(), gpu=_gpu(boom), top_process=False)
    snap = c.collect()
    assert snap.cpu.usage_pct is not None and snap.gpu.usage_pct is None


def test_nvml_init_failing_retries_later():
    clock = SimpleNamespace(t=0.0)
    dll = FakeNvmlDll(init_rc=9)   # NVML_ERROR_DRIVER_NOT_LOADED (driver being updated)
    g = _gpu(dll, clock=lambda: clock.t, retry_s=60.0)
    assert g.read().usage_pct is None
    dll.init_rc = 0
    assert g.read().usage_pct is None      # still backing off
    clock.t = 61.0
    assert g.read().usage_pct == 37.0


@pytest.mark.parametrize("missing", ["nvmlDeviceGetPowerUsage", "nvmlDeviceGetUtilizationRates",
                                     "nvmlDeviceGetMemoryInfo", "nvmlDeviceGetName"])
def test_nvml_optional_functions_missing(missing):
    dll = FakeNvmlDll()
    delattr(dll, missing)
    s = _gpu(dll).read()
    assert s.active is True and s.temp_c == 61.0


def test_nvml_mandatory_functions_missing():
    dll = Without(FakeNvmlDll(), "nvmlInit_v2")
    g = _gpu(lambda: dll)
    assert g.read().usage_pct is None and not g._nvml.available


def test_nvml_device_lost_mid_run_reinitialises():
    dll = FakeNvmlDll()
    g = _gpu(dll, retry_s=0.0)
    assert g.read().usage_pct == 37.0
    lost = dll.nvmlDeviceGetUtilizationRates
    dll.nvmlDeviceGetUtilizationRates = lambda *a: 15   # NVML_ERROR_GPU_IS_LOST
    assert g.read().usage_pct is None
    assert not g._nvml.initialized
    dll.nvmlDeviceGetUtilizationRates = lost
    assert g.read().usage_pct == 37.0


def test_nvml_call_raising_mid_run_keeps_other_telemetry():
    dll = FakeNvmlDll()
    c = Collector(FakeBackend(), ps=make_fake_psutil(), gpu=_gpu(dll), top_process=False)
    assert c.collect().gpu.usage_pct == 37.0

    def av(*_a):
        raise OSError("exception: access violation reading 0x0000000000000000")
    dll.nvmlDeviceGetTemperature = av
    snap = c.collect()
    assert snap.cpu.usage_pct is not None and snap.fans.cpu_rpm == 2600


def test_hung_gpu_query_does_not_freeze_other_telemetry():
    """A driver update can make an NVML call block for a long time. EC / CPU telemetry must go on."""
    gate = threading.Event()

    class HungGpu(GpuMonitor):
        def read(self):
            gate.wait(5)
            return GpuStats()
    c = Collector(FakeBackend(), ps=make_fake_psutil(), gpu=HungGpu(policy=GpuPolicy.ALWAYS, nvml=NvmlLib(
        loader=lambda: None), probe=lambda: True), top_process=False, gpu_timeout_s=0.2)
    p = TelemetryPoller(FakeBackend(), interval_ms=100, collector=c)
    p.start()
    try:
        deadline = time.monotonic() + 1.5
        while p.tick_count < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert p.tick_count >= 3, "telemetry froze behind a hung GPU query"
    finally:
        gate.set()
        p.stop()


# =============================================================================================== powrprof
def _plans(plans=None, active=BALANCED, *missing):
    dll = PlanPowrProf(plans if plans is not None else {BALANCED: "Balanced", HIGH_PERFORMANCE: "High"}, active)
    return WindowsPowerPlans(powrprof=Without(dll, *missing) if missing else dll, kernel32=PlanKernel32()), dll


def test_overlay_exports_missing_hide_power_mode():
    pp, _ = _plans(None, BALANCED, "PowerGetEffectiveOverlayScheme", "PowerSetActiveOverlayScheme")
    assert not pp.supports_overlay
    h = build_ui(power_plans=pp)
    try:
        assert not h.controller.has_power_overlay
        visit_pages(h)
        with pytest.raises(PowerPlanError):
            pp.set_overlay(BALANCED)
    finally:
        close_ui(h)


def test_overlay_call_failing_mid_run():
    class BrokenOverlay(PlanPowrProf):
        def PowerGetEffectiveOverlayScheme(self, out):  # noqa: N802
            raise OSError("exception: access violation")

        def PowerSetActiveOverlayScheme(self, g):  # noqa: N802
            return 87
    dll = BrokenOverlay({BALANCED: "Balanced"}, BALANCED)
    pp = WindowsPowerPlans(powrprof=dll, kernel32=PlanKernel32())
    c = controller(power_plans=pp)
    errors: list[str] = []
    c.error.connect(errors.append)
    c.start(poll=False)
    c.set_power_overlay(powerplan.OVERLAY_BEST_PERFORMANCE)
    assert c.power_overlay is None and errors
    c.shutdown()


def test_power_plan_list_empty():
    pp, _ = _plans({}, BALANCED)
    h = build_ui(power_plans=pp)
    try:
        assert h.controller.power_plans == ()
        visit_pages(h)
        r = presets.apply_preset(h.controller, "normal", notify=False)
        assert any("power plan" in s for s in r.skipped)
    finally:
        close_ui(h)


def test_power_enumerate_error_and_active_scheme_failing():
    class Broken(PlanPowrProf):
        def PowerEnumerate(self, *a):  # noqa: N802
            return 5

        def PowerGetActiveScheme(self, root, out):  # noqa: N802
            return 2
    pp = WindowsPowerPlans(powrprof=Broken({BALANCED: "Balanced"}, BALANCED), kernel32=PlanKernel32())
    h = build_ui(power_plans=pp)
    try:
        visit_pages(h)
        assert h.controller.power_plans == ()
    finally:
        close_ui(h)


def test_active_plan_not_in_list():
    pp, _ = _plans({BALANCED: "Balanced", HIGH_PERFORMANCE: "High"}, MISSING_PLAN)
    h = build_ui(power_plans=pp)
    try:
        assert h.controller.active_power_plan == MISSING_PLAN
        visit_pages(h)
        card = h.window.page("performance").power_plan_card
        assert card.group.checkedButton() is None and len(card.buttons) == 2
    finally:
        close_ui(h)


def test_plan_deleted_between_listing_and_click():
    pp, dll = _plans({BALANCED: "Balanced", MEDIUM: "Medium"}, BALANCED)
    c = controller(power_plans=pp)
    errors: list[str] = []
    c.error.connect(errors.append)
    c.start(poll=False)
    del dll.plans[MEDIUM]
    pp._list_cache = None
    c.set_power_plan(MEDIUM)
    assert errors and c.active_power_plan == BALANCED
    c.shutdown()


def test_saved_preset_power_plan_guid_missing():
    custom = {"Mine": {"power_plan": MISSING_PLAN, "shift_mode": "balanced"}}
    pp, dll = _plans()
    c = controller(power_plans=pp, settings={"custom_presets": custom})
    c.start(poll=False)
    r = presets.apply_preset(c, "custom:Mine", notify=False)
    assert any("not found" in s for s in r.skipped)
    assert dll.set_calls == []
    c.shutdown()


def test_power_plan_export_missing_does_not_prevent_startup():
    """A powrprof export vanishing (or any unexpected error type from the provider) must only hide
    the power plan controls, not stop the app from starting."""
    pp, _ = _plans(None, BALANCED, "PowerReadFriendlyName")
    c = controller(power_plans=pp)
    c.start(poll=False)      # must not raise
    c.shutdown()


def test_power_plan_provider_unexpected_error_at_startup(isolated, monkeypatch):
    class Exploding(MockPowerPlans):
        def list(self):
            raise AttributeError("function 'PowerEnumerate' not found")
    monkeypatch.setattr(powerplan, "create_power_plans", lambda _n: Exploding())
    code, dialogs, _ = run_main()
    assert dialogs == [] and code == 0, dialogs


def test_power_plan_provider_unexpected_error_when_window_shown(slot_errors):
    class Flaky(MockPowerPlans):
        broken = False

        def active(self):
            if self.broken:
                raise ValueError("unexpected GUID layout")
            return super().active()
    pp = Flaky()
    h = build_ui(power_plans=pp)
    try:
        pp.broken = True
        h.window.show()
        QApplication.processEvents()
        h.window.hide()
        h.window.show()
        QApplication.processEvents()
        assert slot_errors == []
    finally:
        close_ui(h)


# =============================================================================================== processor settings
def _tuning(values=None, powrprof=None):
    return WindowsProcessorTuning(powrprof=powrprof or TunePowrProf(values or dict(ALL_TUNING)),
                                  kernel32=TuneKernel32())


@pytest.mark.parametrize("alias", sorted(SETTINGS))
def test_each_processor_setting_missing(alias):
    values = {k: v for k, v in ALL_TUNING.items() if k != alias}
    t = _tuning(values)
    assert alias not in t.read()
    h = build_ui(cpu_tuning=t)
    try:
        h.window.goto("performance")
        assert h.controller.cpu_tuning_values and alias not in h.controller.cpu_tuning_values
        r = presets.apply_preset(h.controller, "high", notify=False)
        assert "processor settings" in r.applied
    finally:
        close_ui(h)


def test_unexpected_error_code_for_one_setting_keeps_the_others():
    """Windows may answer one setting with an unexpected code (e.g. 87 for a setting removed from the
    plan's schema); the remaining settings must still be shown and writable."""
    class OneBad(TunePowrProf):
        def _read(self, i, scheme, sub, setting, out):
            if self._guid(setting) == SETTINGS["PERFEPP1"]:
                return 87
            return super()._read(i, scheme, sub, setting, out)
    t = _tuning(powrprof=OneBad(dict(ALL_TUNING)))
    values = t.read()
    assert "PERFBOOSTMODE" in values and "PERFEPP1" not in values


def test_processor_setting_out_of_range_value_does_not_crash_card(slot_errors):
    values = dict(ALL_TUNING)
    values["PROCTHROTTLEMAX1"] = (0xFFFFFFFF, 0xFFFFFFFF)   # garbage from a broken plan
    values["PERFBOOSTMODE"] = (9, 9)                        # a value a newer Windows may add
    h = build_ui(cpu_tuning=_tuning(values))
    try:
        h.window.goto("performance")
        QApplication.processEvents()
        assert slot_errors == []
    finally:
        close_ui(h)


def test_processor_tuning_unexpected_error_type_at_startup(isolated, monkeypatch):
    class Exploding(MockProcessorTuning):
        def read(self, scheme=None):
            raise AttributeError("function 'PowerReadACValueIndex' not found")
    monkeypatch.setattr(cputune, "create_cpu_tuning", lambda _n: Exploding())
    code, dialogs, _ = run_main()
    assert dialogs == [] and code == 0, dialogs


def test_active_scheme_failing_for_tuning():
    class NoActive(TunePowrProf):
        def PowerGetActiveScheme(self, root, out):  # noqa: N802
            return 5
    t = _tuning(powrprof=NoActive(dict(ALL_TUNING)))
    c = controller(cpu_tuning=t)
    errors: list[str] = []
    c.error.connect(errors.append)
    c.start(poll=False)
    assert c.cpu_tuning_values == {}
    assert not c.apply_cpu_tuning({"PERFBOOSTMODE": 0}) and errors
    c.shutdown()


# =============================================================================================== topology
def test_topology_export_missing():
    assert read_topology(Without(FakeTopoKernel32(_hybrid_buffer()), "GetLogicalProcessorInformationEx")) is None


def test_topology_call_failing_and_garbage_buffer():
    assert read_topology(FakeTopoKernel32(_hybrid_buffer(), fail=True)) is None
    assert read_topology(FakeTopoKernel32(b"\x00\x00\x00\x00\x03\x00\x00\x00" * 8)) is None


def test_topology_without_efficiency_classes_is_flat():
    data = bytearray(_hybrid_buffer())
    off = 0
    while off + 8 <= len(data):
        size = int.from_bytes(data[off + 4:off + 8], "little")
        data[off + 9] = 0                 # every core reports efficiency class 0
        off += size
    t = read_topology(FakeTopoKernel32(bytes(data)))
    assert t is not None and not t.hybrid
    h = build_ui(cpu_topology=t)
    try:
        visit_pages(h)
    finally:
        close_ui(h)


def test_topology_unavailable_ui_uses_fallback():
    h = build_ui(cpu_topology=None)
    try:
        visit_pages(h)
        h.controller.inject_snapshot(Snapshot(timestamp=1.0, cpu=CpuStats(usage_pct=5.0, per_core_pct=(1.0,) * 12)))
    finally:
        close_ui(h)
    assert fallback_topology(0).cores == ()


# ===================================================================== psutil & Windows telemetry
@pytest.mark.parametrize("attr", ["cpu_percent", "cpu_count"])
def test_collector_survives_psutil_failing_at_construction(attr):
    def boom(*_a, **_k):
        raise OSError("PDH counters unavailable")
    ps = make_fake_psutil(**{attr: boom})
    c = Collector(FakeBackend(), ps=ps, gpu=_gpu(lambda: None, policy=GpuPolicy.OFF))
    snap = c.collect()
    assert snap.fans.cpu_rpm == 2600 and snap.memory.total_mb


@pytest.mark.parametrize("name", ["sensors_battery", "net_io_counters", "virtual_memory", "disk_usage",
                                  "cpu_freq", "process_iter"])
def test_collector_survives_psutil_failing_each_tick(name):
    def boom(*_a, **_k):
        raise RuntimeError(f"{name} failed")
    c = Collector(FakeBackend(), ps=make_fake_psutil(**{name: boom}), gpu=_gpu(lambda: None, policy=GpuPolicy.OFF))
    for _ in range(3):
        snap = c.collect()
    assert snap.fans.cpu_rpm == 2600


def test_battery_removed_and_reinserted_mid_run():
    state = {"bat": SimpleNamespace(percent=80, secsleft=3600, power_plugged=False)}
    clock = SimpleNamespace(t=0.0)
    s = BatterySensor(make_fake_psutil(sensors_battery=lambda: state["bat"]), clock=lambda: clock.t)
    assert s.read().percent == 80
    state["bat"] = None
    assert s.read().percent is None
    state["bat"] = SimpleNamespace(percent=60, secsleft=100, power_plugged=True)
    assert s.read().percent is None                 # not asked again on every tick
    clock.t += BatterySensor.RECHECK_S
    assert s.read().percent == 60, "a re-inserted battery should be picked up again"


def test_battery_rate_dll_failure_is_tolerated(monkeypatch):
    def no_setupapi(*_a, **_k):
        raise OSError("setupapi.dll missing")
    monkeypatch.setattr(winbattery, "load_system_dll", no_setupapi)
    rate = winbattery.WinBatteryRate()
    s = BatterySensor(make_fake_psutil(), rate_reader=rate)
    assert s.read().percent == 80 and s.read().rate_w is None


def _create_default(monkeypatch, **broken):
    monkeypatch.setitem(sys.modules, "psutil", make_fake_psutil())
    monkeypatch.setattr(collector_mod, "GpuMonitor",
                        lambda policy=None: GpuMonitor(policy=GpuPolicy.OFF, nvml=NvmlLib(loader=lambda: None),
                                                       probe=lambda: None))

    class Rate:
        def __call__(self):
            return None

        def close(self):
            pass
    defaults = {"WinBatteryRate": lambda: Rate(), "IfCounters": lambda: (lambda: (1, 2)),
                "ProcessCpuTop": lambda n: (lambda: None)}
    defaults.update(broken)
    monkeypatch.setattr(winbattery, "WinBatteryRate", defaults["WinBatteryRate"])
    monkeypatch.setattr(winsys, "IfCounters", defaults["IfCounters"])
    monkeypatch.setattr(winsys, "ProcessCpuTop", defaults["ProcessCpuTop"])
    return Collector.create_default(FakeBackend(), gpu_policy=GpuPolicy.OFF)


def _raiser(exc):
    def f(*_a, **_k):
        raise exc
    return f


@pytest.mark.skipif(sys.platform != "win32", reason="Windows sources")
@pytest.mark.parametrize("which,exc", [
    ("IfCounters", OSError("iphlpapi unavailable")),                         # handled today (control)
    ("IfCounters", AttributeError("function 'GetIfEntry2' not found")),
    ("ProcessCpuTop", ValueError("unexpected layout")),
    ("WinBatteryRate", OSError("kernel32 unavailable")),
])
def test_create_default_survives_windows_source_failures(monkeypatch, which, exc):
    c = _create_default(monkeypatch, **{which: _raiser(exc)})
    assert c.collect().fans.cpu_rpm == 2600


def test_iphlpapi_and_ntquery_failures_are_per_tick():
    class FailingIp:
        def GetIfTable2(self, ptr):  # noqa: N802
            return 5

        def FreeMibTable(self, ptr):  # noqa: N802
            pass
    nets = winsys.IfCounters(ip=FailingIp())

    class FailingNt:
        def __init__(self, rc):
            self.rc = rc

        def NtQuerySystemInformation(self, *a):  # noqa: N802
            return self.rc
    tops = [winsys.ProcessCpuTop(4, nt=FailingNt(0xC0000001), bufsize=4096),
            winsys.ProcessCpuTop(4, nt=FailingNt(0), bufsize=4096)]   # "success" with 0 bytes: garbage
    for top in tops:
        c = Collector(FakeBackend(), ps=make_fake_psutil(), gpu=_gpu(lambda: None, policy=GpuPolicy.OFF),
                      net_counters=nets, top_source=top)
        snap = c.collect()
        assert snap.fans.cpu_rpm == 2600 and snap.top_process is None


def test_collector_factory_failure_reports_instead_of_crashing():
    def bad():
        raise RuntimeError("psutil import failed")
    p = TelemetryPoller(FakeBackend(), collector_factory=bad)
    msgs: list[str] = []
    p.error.connect(msgs.append)
    p.start()
    deadline = time.monotonic() + 2
    while not msgs and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    p.stop()
    assert msgs


def test_implausible_snapshot_values_do_not_crash_pages(slot_errors):
    snap = Snapshot(
        timestamp=1.0,
        cpu=CpuStats(usage_pct=250.0, per_core_pct=tuple(float(i % 300 - 20) for i in range(200)),
                     freq_mhz=-1.0, temp_c=-40.0),
        gpu=GpuStats(name="", active=True, usage_pct=-3.0, temp_c=300.0, core_clock_mhz=0, mem_clock_mhz=10**9,
                     vram_used_mb=10.0, vram_total_mb=0.0, power_w=-5.0, power_limit_w=0.0),
        fans=FanStats(cpu_rpm=0, gpu_rpm=10**6, cpu_pct=150, gpu_pct=0),
        memory=MemoryStats(used_mb=10.0, total_mb=0.0),
        battery=BatteryStats(percent=255.0, plugged=None, rate_w=-10**6, time_left_s=-1),
        disk=DiskStats(mount="C:\\", used_gb=-1.0, total_gb=0.0),
        net=NetStats(up_bps=-1.0, down_bps=1e15),
        top_process=ProcStats(name="", pid=0, cpu_pct=400.0),
    )
    settings = {"overlay": {"enabled": True, "metrics": list(OVERLAY_METRICS)}}
    h = build_ui(settings)
    try:
        h.window.show()
        for key in ("dashboard", "performance", "fans", "battery", "settings"):
            h.window.goto(key)
            h.window.page(key).on_snapshot(snap)
        h.controller.inject_snapshot(snap)
        h.tray._on_snapshot(snap)
        QApplication.processEvents()
        assert slot_errors == []
    finally:
        close_ui(h)


# =============================================================================================== Task Scheduler
def test_schtasks_unavailable_settings_page_still_builds():
    from msi_laptop_control_center.ui.pages.settings import SettingsPage

    def runner(argv):
        raise FileNotFoundError("schtasks.exe")
    c = controller()
    c.autostart = autostart_mod.Autostart(runner=runner, registrar=_raiser(ImportError("no pywin32")),
                                          location_check=lambda p: None)
    errors: list[str] = []
    c.error.connect(errors.append)
    page = SettingsPage(c)
    wait_autostart(page)
    page.autostart.click()
    wait_autostart(page)
    assert errors and errors[0].startswith("Start with Windows: ") and not page.autostart.isChecked()
    assert page.autostart.isEnabled()
    page.deleteLater()
    c.shutdown()


def test_hung_task_scheduler_does_not_block_gui():
    from msi_laptop_control_center.ui.pages.settings import SettingsPage

    def slow(argv):
        time.sleep(1.0)       # schtasks waiting on a stuck Task Scheduler service (real timeout: 15 s)
        return 1, ""
    c = controller()
    c.autostart = autostart_mod.Autostart(runner=slow)
    t0 = time.monotonic()
    page = SettingsPage(c)
    elapsed = time.monotonic() - t0
    try:
        assert elapsed < 0.5, f"Settings page blocked the GUI thread for {elapsed:.1f} s on schtasks"
        assert page.autostart_busy and not page.autostart.isEnabled()   # "checking…" meanwhile
        wait_autostart(page, 5)
        assert page.autostart.isEnabled() and not page.autostart.isChecked()
    finally:
        page.deleteLater()
        c.shutdown()


def test_task_scheduler_never_answering_frees_the_switch(monkeypatch):
    from msi_laptop_control_center.ui.pages import settings as settings_mod
    monkeypatch.setattr(settings_mod, "AUTOSTART_TIMEOUT_MS", 200)
    gate = threading.Event()

    class Stuck(FakeAutostart):
        def enable(self):
            gate.wait(5)          # COM RegisterTask has no timeout of its own
    c = controller()
    c.autostart = Stuck()
    errors: list[str] = []
    c.error.connect(errors.append)
    page = settings_mod.SettingsPage(c)
    try:
        wait_autostart(page)
        page.autostart.click()
        assert page.autostart_busy
        wait_autostart(page, 3)
        assert page.autostart.isEnabled() and not page.autostart.isChecked()
        assert errors and "did not respond" in errors[-1]
    finally:
        gate.set()
        page.deleteLater()
        c.shutdown()


# =============================================================================================== settings versions
NEWER_SETTINGS = {
    "refresh_ms": 1000,
    "gpu_policy": "smart",                    # value a newer version added
    "last_shift_mode": "turbo",
    "last_fan_mode": "custom2",
    "future_feature": {"enabled": True},      # key a newer version added
    "temp_unit": "K",
    "overlay": {"enabled": True, "metrics": ["cpu_temp", "npu_load"], "position": [40000, -30000],
                "theme": "glass", "layouts": {"New": {"metrics": ["npu_load"], "blur": 3}}},
    "custom_presets": {
        "Old": {"shift_mode": "balanced", "fan_mode": "auto"},
        "Newer": {"shift_mode": "turbo", "fan_mode": "auto", "max_p": 80, "npu_limit": 50},
    },
    "auto_preset_ac": "custom:Newer",
    "cpu_tuning_backup": {BALANCED: {"PERFBOOSTMODE": [2, 2], "NEWALIAS": [1, 1]}},
}


def test_settings_from_newer_version_start(isolated, config_dir):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_text(json.dumps(NEWER_SETTINGS))

    def ready(h):
        QTimer.singleShot(30, lambda: visit_pages(h))
    code, dialogs, _ = run_main(on_ready=ready)
    assert code == 0 and dialogs == []


def test_settings_from_newer_version_unknown_keys_survive_a_save(config_dir):
    path = config_dir / "settings.json"
    config_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(NEWER_SETTINGS))
    store = config.SettingsStore(path, hash_store=None)
    s = store.load()
    s["temp_unit"] = "F"
    store.schedule(s)
    store.flush()
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "future_feature" in saved, "running an older build must not erase a newer build's settings"


def test_settings_from_older_version_with_wrong_types(isolated, config_dir):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_text(json.dumps({
        "refresh_ms": "fast", "overlay": "on", "custom_presets": ["a", "b"], "cpu_tuning_backup": [1, 2],
        "last_fan_curve": {"cpu": [[0, 40]]}, "profiles": {"x": {}}, "auto_profile_ac": "x"}))
    code, dialogs, _ = run_main()
    assert code == 0 and dialogs == []


# =============================================================================================== displays
def test_overlay_saved_on_a_display_that_no_longer_exists():
    settings = {"overlay": {"enabled": True, "position": [60000, 60000]}}
    h = build_ui(settings)
    try:
        w = h.overlay.widget
        assert w is not None
        avail = QGuiApplication.primaryScreen().availableGeometry()
        assert avail.contains(w.pos()), (w.pos(), avail)
    finally:
        close_ui(h)


def test_overlay_saved_at_negative_coordinates_of_a_removed_left_monitor():
    settings = {"overlay": {"enabled": True, "position": [-2560, -400]}}
    h = build_ui(settings)
    try:
        avail = QGuiApplication.primaryScreen().availableGeometry()
        assert avail.contains(h.overlay.widget.pos())
    finally:
        close_ui(h)


# =============================================================================================== startup
def test_config_folder_unresolvable_does_not_escape_main(monkeypatch):
    """No usable profile folder (e.g. %APPDATA% / known-folder lookup failing at an early logon)."""
    def broken():
        raise RuntimeError("Could not determine home directory.")
    monkeypatch.setattr(config, "config_dir", broken)
    try:
        code, dialogs, _ = run_main()
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"main() raised instead of reporting: {e!r}")
    assert code != 0 and dialogs


def test_settings_store_creation_failure_is_reported(isolated, monkeypatch):
    class Broken(config.SettingsStore):
        def __init__(self, *a, **k):
            raise OSError("profile not loaded")
    monkeypatch.setattr(config, "SettingsStore", Broken)
    try:
        code, dialogs, _ = run_main()
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"main() raised instead of reporting: {e!r}")
    assert code == 0 or dialogs


def test_auto_switch_preset_failure_does_not_crash(slot_errors):
    class Exploding(MockProcessorTuning):
        def write(self, values, scheme=None):
            raise AttributeError("function 'PowerWriteACValueIndex' not found")
    c = controller(cpu_tuning=Exploding(), power_plans=MockPowerPlans(),
                   settings={"auto_preset_battery": "eco"})
    c.presets = presets.PresetManager(c, stable_s=0)
    plugged = Snapshot(timestamp=1.0, battery=BatteryStats(percent=50.0, plugged=True))
    unplugged = Snapshot(timestamp=2.0, battery=BatteryStats(percent=50.0, plugged=False))
    try:
        c.inject_snapshot(plugged)
        c.inject_snapshot(unplugged)
    except Exception as e:  # noqa: BLE001
        pytest.fail(f"auto-switch raised into the snapshot slot (crashes the app): {e!r}")
    finally:
        c.shutdown()
    assert slot_errors == []


def test_uuid_helper_sanity():
    # guards the fakes above: GUIDs round-trip through the ctypes layout the providers use
    g = uuid.UUID(MISSING_PLAN)
    assert str(uuid.UUID(bytes_le=ctypes.create_string_buffer(g.bytes_le, 16).raw)) == MISSING_PLAN


# =============================================================================================== phase-2 additions
def test_minimized_autostart_never_shows_the_fallback_dialog(isolated, monkeypatch):
    """Autostart at logon (--minimized): MSI WMI gone (MSI Center uninstalled) -> read-only + a toast,
    not a modal question that blocks the session."""
    monkeypatch.setattr(appmod, "_ask_fallback_dialog", lambda *a: pytest.fail("modal fallback dialog shown"))
    toasts: list[str] = []

    def ready(h):
        h.controller.error.connect(toasts.append)
    dialogs: list[tuple[str, str]] = []
    code = appmod.main(["--minimized", "--exit-after-ms", "300"],
                       backend_factory=wmi_factory(FakeEc(), has_class=False), collector_factory=safe_collector,
                       show_error=lambda *a: dialogs.append(a), on_ready=ready)
    assert code == 0 and dialogs == []
    assert any("limited telemetry" in t for t in toasts), toasts


def test_pnp_probe_retries_after_backoff():
    from msi_laptop_control_center.telemetry.gpu import PnpPowerProbe
    clock = SimpleNamespace(t=0.0)
    probe = PnpPowerProbe(clock=lambda: clock.t, retry_s=60.0)
    probe._failed = False
    setups: list[int] = []
    present = {"gpu": False}

    class Cfg:
        def CM_Get_DevNode_PropertyW(self, devinst, key, ptype, buf, size, flags):  # noqa: N802
            for i, b in enumerate((56).to_bytes(4, "little") + (1).to_bytes(4, "little")):
                buf[i] = b
            size._obj.value = 56
            return 0

    def setup():
        setups.append(1)
        if not present["gpu"]:
            return False      # dGPU disabled in Device Manager
        probe._cfg = Cfg()
        return True
    probe._setup = setup
    assert probe() is None and probe() is None and len(setups) == 1
    present["gpu"] = True
    clock.t = 61.0
    assert probe() is True and len(setups) == 2


def test_nvml_loader_unexpected_error_is_not_retried_every_tick():
    calls: list[int] = []

    def boom():
        calls.append(1)
        raise RuntimeError("half-installed driver")
    nv = NvmlLib(loader=boom)
    assert not nv.init() and not nv.init()
    assert len(calls) == 1 and not nv.available


def test_topology_implausible_length_is_refused():
    class Huge:
        def GetLogicalProcessorInformationEx(self, rel, buf, length):  # noqa: N802
            length._obj.value = 0xFFFFFFF0
            return 0
    assert read_topology(Huge()) is None

    class Raising:
        def GetLogicalProcessorInformationEx(self, *a):  # noqa: N802
            raise ctypes.ArgumentError("argument 2: wrong type")
    assert read_topology(Raising()) is None


def test_overlay_is_put_back_when_a_screen_goes_away():
    h = build_ui({"overlay": {"enabled": True}})
    try:
        w = h.overlay.widget
        w.move(70000, 70000)                     # where a now-unplugged monitor used to be
        h.overlay._screens_changed(None)
        QApplication.processEvents()
        assert QGuiApplication.primaryScreen().availableGeometry().contains(w.pos())
    finally:
        close_ui(h)


def test_missing_qt_platform_plugin_shows_native_message(tmp_path, monkeypatch):
    from msi_laptop_control_center import __main__ as entry
    assert not entry.qt_platform_plugin_missing()                       # dev / tests: never checked
    assert entry.qt_platform_plugin_missing(frozen=True, base=str(tmp_path)) is (sys.platform == "win32")
    plug = tmp_path / "PySide6" / "plugins" / "platforms"
    plug.mkdir(parents=True)
    (plug / "qwindows.dll").write_bytes(b"")
    assert not entry.qt_platform_plugin_missing(frozen=True, base=str(tmp_path))
    if sys.platform == "win32":
        monkeypatch.setattr(entry, "qt_platform_plugin_missing", lambda: True)
        shown: list[tuple[str, str]] = []
        assert entry._run(message_box=lambda t, x: shown.append((t, x))) == 3
        assert shown and "qwindows.dll" in shown[0][1]


def test_tuning_read_access_denied_still_fails_cleanly():
    class Denied(TunePowrProf):
        def _read(self, i, scheme, sub, setting, out):
            return 5
    with pytest.raises(cputune.CpuTuningError, match="access denied"):
        _tuning(powrprof=Denied(dict(ALL_TUNING))).read()


def test_out_of_range_setting_can_still_be_written_back():
    values = dict(ALL_TUNING)
    values["PROCTHROTTLEMAX1"] = (0xFFFFFFFF, 0xFFFFFFFF)
    dll = TunePowrProf(values)
    t = _tuning(powrprof=dll)
    assert "PROCTHROTTLEMAX1" not in t.read()
    t.write({"PROCTHROTTLEMAX1": 100})
    assert t.read()["PROCTHROTTLEMAX1"] == (100, 100)
