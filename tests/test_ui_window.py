"""Main window / controller tests: offscreen Qt + MockBackend + fake psutil. Never touches hardware."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import dataclasses  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center import ui  # noqa: E402
from msi_laptop_control_center.hw.base import BackendError, FanMode, ShiftMode  # noqa: E402
from msi_laptop_control_center.hw.ec_map import KATANA_FACTORY_CURVE  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy, NvmlLib  # noqa: E402
from msi_laptop_control_center.ui.pages.battery import BatteryPage  # noqa: E402
from msi_laptop_control_center.ui.pages.dashboard import DashboardPage  # noqa: E402
from msi_laptop_control_center.ui.pages.fans import FansPage  # noqa: E402
from msi_laptop_control_center.ui.pages.performance import PerformancePage  # noqa: E402
from msi_laptop_control_center.ui.pages.settings import SettingsPage  # noqa: E402
from msi_laptop_control_center.ui.widgets.fan_curve import make_preset  # noqa: E402

from fakes import make_fake_psutil  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _collector(backend, _policy=None) -> Collector:
    # No NVML DLL, no PnP probe, fake psutil: nothing real is queried.
    gpu = GpuMonitor(policy=GpuPolicy.OFF, nvml=NvmlLib(loader=lambda: None), probe=lambda: None)
    return Collector(backend, ps=make_fake_psutil(), gpu=gpu, top_process=False)


class ReadOnlyMock(MockBackend):
    def capabilities(self):
        return dataclasses.replace(super().capabilities(), can_write=False)


class NoCurveMock(MockBackend):
    def capabilities(self):
        return dataclasses.replace(super().capabilities(), curve_points=0)


class FailingMock(MockBackend):
    def set_shift_mode(self, mode):
        raise BackendError("simulated EC write failure")


def wait(app, cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return False


@pytest.fixture
def make_ui(app):
    created = []

    def factory(backend_cls=MockBackend, settings=None, poll=False, show=True):
        backend = backend_cls(seed=3, auto_advance=False)
        backend.open()
        s = {"hw_writes_enabled": True} if settings is None else settings
        h = ui.build(backend, s, collector_factory=_collector, poll=poll)
        h.backend = backend
        if show:
            h.window.show()
        created.append(h)
        assert wait(app, lambda: h.controller.state_loaded)
        return h

    yield factory
    for h in created:
        h.controller.shutdown()
        h.window._quitting = True  # noqa: SLF001 - close for real, not to tray
        h.window.hide()
        h.window.deleteLater()
        h.backend.close()
    app.processEvents()


def feed(h, n=1):
    col = _collector(h.backend)
    snap = None
    for _ in range(n):
        h.backend.advance(1.0)
        snap = col.collect()
        h.controller.inject_snapshot(snap)
    return snap


def test_visit_every_page(app, make_ui):
    h = make_ui()
    w = h.window
    assert list(w.pages) == ["dashboard"]  # lazily built
    expected = {"dashboard": DashboardPage, "performance": PerformancePage, "fans": FansPage,
                "battery": BatteryPage, "settings": SettingsPage}
    for key, cls in expected.items():
        w.goto(key)
        feed(h)
        app.processEvents()
        assert isinstance(w.current_page(), cls)
        assert w.nav_buttons[key].isChecked()
        w.grab()  # full paint of the page
    assert set(w.pages) == set(expected)


def test_dashboard_updates_from_snapshots(app, make_ui):
    h = make_ui()
    snap = feed(h, 3)
    dash = h.window.pages["dashboard"]
    assert dash.g_cpu_t.text() == f"{snap.cpu.temp_c:.0f}°C"
    assert dash.s_cpu_use.value.text() == "25%"
    assert len(h.controller.history) == 3
    assert h.tray.tooltip().startswith("MSI Laptop Control Center\nCPU ")
    h.controller.set_setting("temp_unit", "F")
    feed(h)
    assert dash.g_cpu_t.text().endswith("°F")


def test_end_to_end_with_poller(app, make_ui):
    h = make_ui(poll=True)
    dash = h.window.pages["dashboard"]
    assert wait(app, lambda: dash.update_count >= 1)
    assert h.controller.latest is not None


def test_no_updates_while_hidden_or_minimized(app, make_ui):
    h = make_ui()
    dash = h.window.pages["dashboard"]
    feed(h)
    n = dash.update_count
    assert n >= 1
    h.window.showMinimized()
    app.processEvents()
    assert not h.window.is_active()
    assert not h.controller.ui_visible
    feed(h, 5)
    assert dash.update_count == n
    assert len(h.controller.history) >= 6  # history keeps recording for the graphs
    h.window.showNormal()
    app.processEvents()
    assert h.window.is_active() and h.controller.ui_visible
    assert dash.update_count > n  # refreshed on restore
    h.window.hide()
    app.processEvents()
    m = dash.update_count
    feed(h, 3)
    assert dash.update_count == m


def test_drag_curve_and_apply_updates_mock(app, make_ui):
    h = make_ui()
    h.window.goto("fans")
    page: FansPage = h.window.pages["fans"]
    app.processEvents()
    ed = page.cpu_editor
    assert not page.apply_btn.isEnabled()  # nothing staged yet
    start = ed.point_pos(3)
    target = ed._map(65, 62)  # noqa: SLF001
    QTest.mousePress(ed, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start.toPoint())
    QTest.mouseMove(ed, target.toPoint())
    QTest.mouseRelease(ed, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, target.toPoint())
    assert page.is_dirty()
    assert page.error_label.text() == ""
    assert page.apply_btn.isEnabled()
    assert h.backend.write_log == []  # nothing written before Apply
    page._mode_picked(FanMode.ADVANCED)  # noqa: SLF001 - same as clicking the segment
    staged = page.staged_curve()
    page.apply_btn.click()
    assert wait(app, lambda: h.backend.get_state().fan_curve == staged and not h.controller.busy)
    assert h.backend.get_state().fan_mode is FanMode.ADVANCED
    assert [w[0] for w in h.backend.write_log] == ["fan_curve", "fan_mode"]
    assert wait(app, lambda: not page.is_dirty())
    assert not page.apply_btn.isEnabled()


def test_invalid_curve_shows_inline_error_and_blocks_apply(app, make_ui):
    h = make_ui()
    h.window.goto("fans")
    page: FansPage = h.window.pages["fans"]
    ed = page.gpu_editor
    last = len(ed.points()) - 1
    ed.move_point(last, ed.points()[last].temp_c, 20)  # below the 70 % floor at high temperature
    assert "at least" in page.error_label.text()
    assert not page.apply_btn.isEnabled()
    page.apply()  # direct call must also refuse
    app.processEvents()
    assert h.backend.write_log == []
    page.revert()
    assert page.error_label.text() == "" and not page.is_dirty()


def test_presets_and_revert(app, make_ui):
    h = make_ui()
    page: FansPage = h.window.page("fans")
    caps = h.controller.capabilities
    for name in ("silent", "balanced", "aggressive"):
        page.apply_preset(name)
        assert page.cpu_editor.points() == make_preset(name, caps.curve_points, caps.max_fan_pct)
        assert page.validation_error() is None
    page.apply_preset("factory")
    assert page.staged_curve() == KATANA_FACTORY_CURVE
    page.apply_preset("aggressive")
    page.revert()
    assert page.staged_curve() == h.backend.get_state().fan_curve


def test_curve_editor_unavailable_when_no_curve_points(app, make_ui):
    h = make_ui(NoCurveMock)
    page: FansPage = h.window.page("fans")
    h.window.goto("fans")
    app.processEvents()
    assert not page.curves_supported
    assert page.cpu_editor.isHidden() and page.gpu_editor.isHidden()
    assert page.unavailable.isVisible()
    assert page.validation_error() is None


def test_performance_mode_and_cooler_boost(app, make_ui):
    h = make_ui()
    h.window.goto("performance")
    page: PerformancePage = h.window.pages["performance"]
    assert set(page.mode_cards) == set(h.controller.capabilities.shift_modes)
    page.mode_cards[ShiftMode.PERFORMANCE].click()
    assert wait(app, lambda: h.controller.state.shift_mode is ShiftMode.PERFORMANCE)
    assert h.backend.get_state().shift_mode is ShiftMode.PERFORMANCE
    assert page.mode_cards[ShiftMode.PERFORMANCE].isChecked()
    page.boost.click()
    assert wait(app, lambda: h.controller.state.cooler_boost is True)
    assert h.tray.boost_action.isChecked()
    assert h.tray.mode_actions[ShiftMode.PERFORMANCE].isChecked()
    assert "Cooler Boost" in page.boost.toolTip()


def test_tray_quick_actions(app, make_ui):
    h = make_ui()
    h.tray.mode_actions[ShiftMode.ECO].trigger()
    assert wait(app, lambda: h.controller.state.shift_mode is ShiftMode.ECO)


def test_battery_page(app, make_ui):
    h = make_ui()
    page: BatteryPage = h.window.page("battery")
    page.preset_buttons[80].click()
    assert wait(app, lambda: h.backend.get_state().battery_threshold_pct == 80)
    page.slider.setValue(67)
    page.apply_btn.click()
    assert wait(app, lambda: h.controller.state.battery_threshold_pct == 67)
    assert page.preset_buttons[80].isChecked() is False
    page.webcam.click()
    assert wait(app, lambda: h.backend.get_state().webcam_enabled is False)
    page.fnwin.click()
    assert wait(app, lambda: h.backend.get_state().fn_win_swapped is True)


def test_read_only_backend_disables_controls(app, make_ui):
    h = make_ui(ReadOnlyMock)
    c = h.controller
    assert not c.can_write
    for key in ("performance", "fans", "battery"):
        page = h.window.page(key)
        h.window.goto(key)
        app.processEvents()
        assert page.banner is not None and page.banner.isVisible()
        assert "read-only" in page.banner.text.text()
    perf = h.window.pages["performance"]
    assert all(not card.isEnabled() for card in perf.mode_cards.values())
    assert not perf.boost.isEnabled()
    fans = h.window.pages["fans"]
    assert not fans.cpu_editor.is_editable() and not fans.apply_btn.isEnabled()
    bat = h.window.pages["battery"]
    assert not bat.slider.isEnabled() and not bat.webcam.isEnabled()
    assert not any(a.isEnabled() for a in h.tray.mode_actions.values())
    errors = []
    c.error.connect(errors.append)
    c.set_shift_mode(ShiftMode.ECO)
    app.processEvents()
    assert errors and "read-only" in errors[0]
    assert h.backend.write_log == []
    assert h.window.toast.isVisible()


def test_writes_enabled_by_default(app, make_ui):
    h = make_ui(settings={})
    assert h.controller.can_write


def test_writes_disabled_then_confirmation(app, make_ui):
    h = make_ui(settings={"hw_writes_enabled": False})
    c = h.controller
    assert c.backend_can_write and not c.writes_enabled and not c.can_write
    perf = h.window.page("performance")
    h.window.goto("performance")
    app.processEvents()
    assert perf.banner.isVisible() and "disabled" in perf.banner.text.text()
    emitted = []
    c.settings_changed.connect(emitted.append)
    sp: SettingsPage = h.window.page("settings")
    sp.confirm = lambda title, text: False  # user cancels
    sp.writes.click()
    assert not sp.writes.isChecked() and not c.writes_enabled and emitted == []
    sp.confirm = lambda title, text: True   # user confirms
    sp.writes.click()
    assert c.can_write and emitted[-1]["hw_writes_enabled"] is True
    assert perf.banner.isHidden()
    assert all(card.isEnabled() for card in perf.mode_cards.values())


def test_settings_page_emits_changes(app, make_ui):
    h = make_ui()
    c = h.controller
    emitted = []
    c.settings_changed.connect(emitted.append)
    sp: SettingsPage = h.window.page("settings")
    sp.refresh.setCurrentIndex(sp.refresh.findData(2000))
    assert c.settings["refresh_ms"] == 2000 and c.history.capacity == 60
    sp.units.setCurrentIndex(sp.units.findData("F"))
    sp.to_tray.click()
    sp.start_min.click()
    sp.gpu_policy.setCurrentIndex(sp.gpu_policy.findData("off"))
    sp.confirm = lambda title, text: True
    sp.curve_writes.click()
    s = emitted[-1]
    assert s["temp_unit"] == "F" and s["minimize_to_tray"] is False and s["start_minimized"] is True
    assert s["gpu_policy"] == "off" and s["experimental_curve_writes"] is True
    assert sp.about_backend.text() == "mock" and "simulated" in sp.about_fw.text()


def test_backend_error_shows_toast(app, make_ui):
    h = make_ui(FailingMock)
    errors = []
    h.controller.error.connect(errors.append)
    results = []
    h.controller.write_finished.connect(lambda op, ok: results.append(ok))
    h.controller.set_shift_mode(ShiftMode.ECO)
    assert wait(app, lambda: results == [False])
    assert "simulated EC write failure" in errors[0]
    assert h.window.toast.isVisible()
    assert h.controller.state.shift_mode is ShiftMode.BALANCED


def test_dashboard_200_updates_are_fast(app, make_ui):
    h = make_ui()
    h.window.goto("dashboard")
    col = _collector(h.backend)
    snaps = []
    for _ in range(200):
        h.backend.advance(1.0)
        snaps.append(col.collect())
    app.processEvents()
    t0 = time.perf_counter()
    for s in snaps:
        h.controller.inject_snapshot(s)
        app.processEvents()  # includes the repaint of changed widgets
    ms = (time.perf_counter() - t0) * 1000
    assert h.window.pages["dashboard"].update_count >= 200
    print(f"200 dashboard updates: {ms:.0f} ms")
    assert ms < 2000, f"200 dashboard updates took {ms:.0f} ms"


# ---------------------------------------------------------------- reviewer additions
def test_review_tray_quit_works_while_hidden_in_tray(app, make_ui, monkeypatch):
    h = make_ui()
    quits = []
    monkeypatch.setattr(QApplication, "quit", staticmethod(lambda: quits.append(1)))
    h.window.hide()                 # as if minimised to the tray
    app.processEvents()
    h.tray.quit_action.trigger()
    assert quits, "Quit from the tray menu must quit even when the window is hidden"


def test_review_no_backend_setter_runs_while_writes_are_disabled(app, make_ui):
    """Every write entry point of the controller is refused when the user switch is off."""
    h = make_ui(settings={"hw_writes_enabled": False})
    c = h.controller
    results, errors = [], []
    c.write_finished.connect(lambda label, ok: results.append(ok))
    c.error.connect(errors.append)
    curve = KATANA_FACTORY_CURVE
    c.set_shift_mode(ShiftMode.PERFORMANCE)
    c.set_cooler_boost(True)
    c.set_fan_mode(FanMode.ADVANCED)
    c.set_fan_curve(curve)
    c.apply_fan_settings(FanMode.ADVANCED, curve)
    c.set_battery_threshold(60)
    c.set_webcam(False)
    c.set_fn_win_swap(True)
    h.tray.boost_action.trigger()
    for a in h.tray.mode_actions.values():
        a.trigger()
    c.wait_idle()
    app.processEvents()
    assert results and not any(results) and len(errors) == len(results)
    assert h.backend.write_log == []


def test_review_unsafe_curve_never_reaches_backend(app, make_ui):
    """Even if a caller skips the page's validation, hw.safety refuses the curve in the backend."""
    from msi_laptop_control_center.hw.base import FanCurve, FanCurvePoint
    h = make_ui()
    c = h.controller
    hole = tuple(FanCurvePoint(t, s) for t, s in
                 ((0, 0), (40, 0), (50, 0), (60, 0), (70, 0), (84, 0), (100, 70)))
    bad = FanCurve(cpu=hole, gpu=hole)
    assert c.validate_curve(bad) is not None
    results = []
    c.write_finished.connect(lambda label, ok: results.append(ok))
    c.apply_fan_settings(FanMode.ADVANCED, bad)
    assert wait(app, lambda: results == [False])
    assert h.backend.write_log == [] and h.controller.state.fan_mode is FanMode.AUTO


def test_review_static_layers_follow_device_pixel_ratio(app):
    from msi_laptop_control_center.ui.widgets.gauge import CircularGauge
    g = CircularGauge("CPU", 0, 100)
    g.resize(200, 200)
    g.show()
    app.processEvents()
    g.grab()
    first = g._static
    g.grab()
    assert g._static is first                  # cached while nothing changed
    stale = first.copy()
    stale.setDevicePixelRatio(first.devicePixelRatio() * 2)   # as if the screen scale changed
    g._static = stale
    g.grab()
    assert g._static is not stale and g._static.devicePixelRatio() == g.devicePixelRatioF()


def test_review_graph_handles_gaps_and_single_samples(app):
    """The polyline fast path must cope with NaN runs, a lone sample and an empty history."""
    from msi_laptop_control_center.telemetry import History, Snapshot
    from msi_laptop_control_center.telemetry.snapshot import CpuStats
    from msi_laptop_control_center.ui import theme
    from msi_laptop_control_center.ui.widgets.sparkline import LiveGraph, Series
    hist = History(capacity=30)
    g = LiveGraph(lambda: hist, (Series("cpu_temp", "CPU", theme.CPU),), y_min=20, y_max=100)
    g.resize(420, 180)
    g.grab()                                   # empty
    for t in (50.0, None, None, 61.0, 62.0, None, 150.0, -5.0, 70.0):
        hist.push(Snapshot(timestamp=0.0, cpu=CpuStats(temp_c=t)))
        assert not g.grab().isNull()


def test_sidebar_footer_never_overflows(app):
    """Review: footer text was cut off at the default width. Lines are elided to the sidebar width."""
    from PySide6.QtWidgets import QLabel

    from msi_laptop_control_center.hw.null import NullBackend
    from msi_laptop_control_center.ui.main_window import SIDEBAR_TEXT_WIDTH, set_footer_text

    b = NullBackend()
    h = ui.build(b, {}, collector_factory=_collector, poll=False)
    try:
        w = h.window
        w.show()
        app.processEvents()
        for label in (w.status, w.model_label):
            fm = label.fontMetrics()
            lines = label.text().split("\n")
            assert len(lines) == 2
            assert all(fm.horizontalAdvance(t) <= SIDEBAR_TEXT_WIDTH for t in lines)
            assert label.width() >= max(fm.horizontalAdvance(t) for t in lines)
        assert w.status.text().startswith("Backend: none")
        lbl = QLabel()
        set_footer_text(lbl, ["x" * 300])
        assert lbl.text().endswith("…") and lbl.toolTip() == "x" * 300
    finally:
        h.controller.shutdown()
        w._quitting = True  # noqa: SLF001
        w.deleteLater()


def test_top_process_marks_own_process(app, make_ui):
    import dataclasses
    import os

    from msi_laptop_control_center.telemetry import ProcStats
    h = make_ui()
    snap = feed(h)
    dash = h.window.pages["dashboard"]
    h.controller.inject_snapshot(dataclasses.replace(snap, top_process=ProcStats("python.exe", os.getpid(), 3.4)))
    assert dash.s_cpu_top.value.text() == "this app 3%"
    h.controller.inject_snapshot(dataclasses.replace(snap, top_process=ProcStats("game.exe", 1, 12.0)))
    assert dash.s_cpu_top.value.text() == "game.exe 12%"


def test_review_enabling_writes_in_settings_reaches_the_real_backend(app):
    """End to end with the real backend class on a fake EC: started read-only (the default), the
    Settings switch must enable writes for this session, and switching it off must restore AUTO."""
    from test_hw_wmi_fake import make as make_wmi

    backend, ec, _ = make_wmi(allow_writes=False, curves=False)
    backend.open()
    h = ui.build(backend, {"hw_writes_enabled": False}, collector_factory=_collector, poll=False)
    c = h.controller
    try:
        assert wait(app, lambda: c.state_loaded)
        assert c.backend_can_write and not c.can_write
        assert "Enable them in Settings" in c.read_only_reason()
        c.set_cooler_boost(True)                      # refused by the UI gate
        c.wait_idle(); app.processEvents()
        assert ec.writes == []

        c.set_setting("hw_writes_enabled", True)
        assert wait(app, lambda: c.can_write)
        assert c.read_only_reason() is None
        c.set_shift_mode(ShiftMode.PERFORMANCE)
        c.set_fan_mode(FanMode.ADVANCED)
        assert wait(app, lambda: not c.busy and c.state.shift_mode is ShiftMode.PERFORMANCE)
        assert ec.mem[0xD2] == 0xC4 and ec.mem[0xD4] == 0x8D

        c.set_setting("hw_writes_enabled", False)
        assert wait(app, lambda: not c.busy and not c.capabilities.can_write)
        assert ec.mem[0xD4] == 0x0D                   # firmware fan control restored
        n = len(ec.writes)
        c.set_cooler_boost(True)
        c.wait_idle(); app.processEvents()
        assert len(ec.writes) == n
    finally:
        c.shutdown()
        h.window._quitting = True  # noqa: SLF001
        h.window.deleteLater()
        backend.close()
        app.processEvents()


def test_shift_mode_is_remembered(app, make_ui):
    h = make_ui()
    h.controller.set_shift_mode(ShiftMode.SILENT)
    assert wait(app, lambda: h.controller.settings["last_shift_mode"] == "silent")


def test_shift_mode_not_restored_when_writes_off(app, make_ui):
    h = make_ui(settings={"hw_writes_enabled": False, "last_shift_mode": "eco"})
    app.processEvents()
    assert h.controller.state.shift_mode is not ShiftMode.ECO


def test_shift_mode_restore_can_be_disabled(app, make_ui):
    h = make_ui(settings={"hw_writes_enabled": True, "last_shift_mode": "eco", "restore_shift_mode": False})
    h.controller.wait_idle()
    app.processEvents()
    assert h.controller.state.shift_mode is not ShiftMode.ECO
