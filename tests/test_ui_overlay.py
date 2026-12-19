"""Stats overlay tests: offscreen Qt + MockBackend + fake psutil. Never touches hardware."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import json  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtGui import QGuiApplication  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from msi_laptop_control_center import config, ui  # noqa: E402
from msi_laptop_control_center.hw.base import ShiftMode  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy, NvmlLib  # noqa: E402
from msi_laptop_control_center.telemetry.poller import HIDDEN_INTERVAL_MS  # noqa: E402
from msi_laptop_control_center.telemetry.snapshot import (  # noqa: E402
    CpuStats,
    FanStats,
    GpuStats,
    Snapshot,
)
from msi_laptop_control_center.ui.controller import DEFAULT_SETTINGS, _sanitize  # noqa: E402
from msi_laptop_control_center.ui.overlay import (  # noqa: E402
    OverlaySettingsDialog,
    SaveLayoutDialog,
    StatsOverlay,
    apply_overlay_layout,
    delete_overlay_layout,
    metric_values,
    rename_overlay_layout,
    save_overlay_layout,
    update_overlay,
    update_overlay_layout,
)
from msi_laptop_control_center.ui.overlay_config import (  # noqa: E402
    BUILTIN_LAYOUTS,
    DEFAULT_METRICS,
    MAX_LAYOUTS,
    OVERLAY_METRICS,
    default_overlay,
    layout_modified,
    sanitize_overlay,
)

from fakes import make_fake_psutil  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _collector(backend, _policy=None) -> Collector:
    gpu = GpuMonitor(policy=GpuPolicy.OFF, nvml=NvmlLib(loader=lambda: None), probe=lambda: None)
    return Collector(backend, ps=make_fake_psutil(), gpu=gpu, top_process=False)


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

    def factory(settings=None, poll=False, show=True):
        backend = MockBackend(seed=3, auto_advance=False)
        backend.open()
        h = ui.build(backend, {"hw_writes_enabled": True, **(settings or {})}, collector_factory=_collector,
                     poll=poll)
        h.backend = backend
        if show:
            h.window.show()
        created.append(h)
        assert wait(app, lambda: h.controller.state_loaded)
        return h

    yield factory
    for h in created:
        h.overlay.shutdown()
        if h.overlay.widget is not None:
            h.overlay.widget.deleteLater()
        if h.overlay.dialog is not None:
            h.overlay.dialog.deleteLater()
        h.controller.shutdown()
        h.window._quitting = True  # noqa: SLF001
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


def overlay_cfg(h):
    return h.controller.settings["overlay"]


# --- settings schema -------------------------------------------------------------------------------

def test_defaults():
    d = DEFAULT_SETTINGS["overlay"]
    assert d["enabled"] is False
    assert d["metrics"] == list(DEFAULT_METRICS)
    assert (d["font_size"], d["opacity"], d["position"]) == (11, 85, None)
    assert (d["locked"], d["click_through"], d["show_headers"]) == (False, False, True)
    keys = list(DEFAULT_SETTINGS)
    assert keys.index("overlay") == keys.index("custom_presets") - 1


@pytest.mark.parametrize("bad", [None, 3, "x", [], {"enabled": "yes"}])
def test_sanitize_bad_top_level_or_types(bad):
    assert sanitize_overlay(bad) == default_overlay()


def test_sanitize_fields():
    raw = {"enabled": True, "metrics": ["gpu_temp", "nope", 3, "gpu_temp", "cpu_load"], "font_size": 30,
           "opacity": 10, "position": [100, 200], "locked": 1, "click_through": True, "show_headers": False}
    s = sanitize_overlay(raw)
    assert s["enabled"] is True
    assert s["metrics"] == ["gpu_temp", "cpu_load"]
    assert s["font_size"] == 11 and s["opacity"] == 85         # out of range -> defaults
    assert s["position"] == [100, 200]
    assert s["locked"] is False                                # int is not a bool
    assert s["click_through"] is True and s["show_headers"] is False
    assert sanitize_overlay({"metrics": "cpu_temp"})["metrics"] == list(DEFAULT_METRICS)
    assert sanitize_overlay({"metrics": []})["metrics"] == []
    for pos in ([1], [1, 2, 3], ["1", 2], [True, 2], [1.5, 2], [10**9, 0], "1,2"):
        assert sanitize_overlay({"position": pos})["position"] is None
    assert sanitize_overlay({"font_size": 20, "opacity": 30})["font_size"] == 20
    assert sanitize_overlay({"font_size": True})["font_size"] == 11


def test_controller_sanitize_and_config_validate():
    s = _sanitize({"overlay": {"font_size": "big", "enabled": True, "metrics": ["ram"]}})
    assert s["overlay"]["font_size"] == 11 and s["overlay"]["enabled"] is True and s["overlay"]["metrics"] == ["ram"]
    assert _sanitize({"overlay": 5})["overlay"] == default_overlay()
    v = config.validate({"overlay": {"opacity": 50, "position": [5, 6], "metrics": ["x", "gpu_fan"]}})
    assert v["overlay"]["opacity"] == 50 and v["overlay"]["position"] == [5, 6]
    assert v["overlay"]["metrics"] == ["gpu_fan"]
    assert config.validate({"overlay": "on"})["overlay"] == default_overlay()
    assert config.validate({})["overlay"] == default_overlay()


def test_settings_round_trip(tmp_path):
    s = config.default_settings()
    s["overlay"] = {**s["overlay"], "enabled": True, "position": [10, 20]}
    p = tmp_path / "settings.json"
    config.save(s, p)
    assert json.loads(p.read_text("utf-8"))["overlay"]["position"] == [10, 20]
    assert config.load(p)["overlay"] == s["overlay"]


# --- formatting ------------------------------------------------------------------------------------

def test_metric_values():
    snap = Snapshot(timestamp=1.0, cpu=CpuStats(usage_pct=42.4, per_core_pct=(10.0, 97.0), freq_mhz=3450.0,
                                                temp_c=71.6),
                    gpu=GpuStats(active=False), fans=FanStats(cpu_rpm=3200, cpu_pct=45, gpu_rpm=None))
    assert metric_values("cpu_temp", snap) == ("72", "°C")
    assert metric_values("cpu_temp", snap, "F") == ("161", "°F")
    assert metric_values("cpu_load", snap) == ("42", "%")
    assert metric_values("cpu_clock", snap) == ("3.45", "GHz")
    assert metric_values("cpu_core_max", snap) == ("97", "%")
    assert metric_values("gpu_temp", snap) == ("asleep", "")
    assert metric_values("gpu_power", snap) == ("asleep", "")
    assert metric_values("cpu_fan", snap) == ("3200", "rpm 45%")
    assert metric_values("gpu_fan", snap) == ("–", "")
    assert metric_values("top_process", snap) == ("–", "")
    assert metric_values("perf_mode", snap, "C", ShiftMode.BALANCED) == ("Balanced", "")
    assert metric_values("perf_mode", snap) == ("–", "")
    awake = Snapshot(timestamp=1.0, gpu=GpuStats(active=True, power_w=55.04, vram_used_mb=2048, mem_clock_mhz=8001))
    assert metric_values("gpu_power", awake) == ("55.0", "W")
    assert metric_values("gpu_vram", awake) == ("2.0", "GB")
    assert metric_values("gpu_mem_clock", awake) == ("8.00", "GHz")
    assert metric_values("gpu_load", awake) == ("–", "")
    for key in OVERLAY_METRICS:   # every metric formats an empty snapshot without raising
        assert isinstance(metric_values(key, Snapshot(timestamp=0.0)), tuple)


# --- widget ----------------------------------------------------------------------------------------

def test_hidden_by_default_and_toggle_from_dashboard(app, make_ui):
    h = make_ui()
    assert h.overlay is not None and h.controller.overlay is h.overlay
    assert not h.overlay.visible
    dash = h.window.pages["dashboard"]
    dash.overlay_button.click()
    assert overlay_cfg(h)["enabled"] is True
    assert h.overlay.visible
    w = h.overlay.widget
    assert isinstance(w, StatsOverlay)
    flags = w.windowFlags()
    for f in (Qt.WindowType.FramelessWindowHint, Qt.WindowType.WindowStaysOnTopHint, Qt.WindowType.Tool):
        assert flags & f
    assert not w.testAttribute(Qt.WidgetAttribute.WA_QuitOnClose)
    assert h.tray.overlay_action.isChecked()
    dash.overlay_button.click()
    assert overlay_cfg(h)["enabled"] is False and not h.overlay.visible
    assert not h.tray.overlay_action.isChecked()


def test_toggle_via_tray_and_settings_page(app, make_ui):
    h = make_ui()
    h.tray.overlay_action.trigger()
    assert h.overlay.visible and overlay_cfg(h)["enabled"]
    h.window.goto("settings")
    page = h.window.pages["settings"]
    assert page.overlay_toggle.isChecked()
    page.overlay_toggle.setChecked(False)
    assert not h.overlay.visible
    assert not h.tray.overlay_action.isChecked()
    assert not h.window.pages["dashboard"].overlay_button.isChecked()
    dlg = page.open_overlay_settings()
    assert isinstance(dlg, OverlaySettingsDialog) and dlg is h.overlay.dialog


def test_updates_from_snapshot_only_when_visible(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    w = h.overlay.widget
    assert w is not None and w.isVisible()
    assert w.metrics == list(DEFAULT_METRICS)
    snap = feed(h)
    assert w.row_texts("cpu_temp") == (f"{snap.cpu.temp_c:.0f}", "°C")
    assert w.row_texts("cpu_load")[1] == "%"
    n = w.update_count
    h.controller.set_setting("temp_unit", "F")
    assert w.row_texts("cpu_temp")[1] == "°F"
    w.hide()
    feed(h)
    assert w.update_count == n + 1     # only the unit-change refresh, nothing while hidden
    # header labels present
    headers = [lab.text() for lab in w.findChildren(QLabel)
               if lab.objectName() == "OvHeader"]
    assert headers == ["CPU", "GPU", "FANS", "SYSTEM"]


def test_metric_selection_order_font_opacity_apply(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    w = h.overlay.widget
    feed(h)
    update_overlay(h.controller, metrics=["gpu_fan", "cpu_temp", "perf_mode"], show_headers=False, font_size=16,
                   opacity=40)
    app.processEvents()
    assert w.metrics == ["gpu_fan", "cpu_temp", "perf_mode"]
    assert w.background_alpha == round(255 * 0.40)
    assert "font-size: 16pt" in w.styleSheet()
    labels = [lab.text() for lab in w.findChildren(QLabel) if lab.objectName() == "OvLabel"]
    assert labels == ["GPU fan", "CPU Temp", "Mode"]
    assert w.row_texts("cpu_temp")[0] != "–"     # filled immediately from the latest snapshot
    size_before = w.size()
    feed(h, 3)
    assert w.size() == size_before                # value changes never resize the window
    w.grab()


def test_settings_dialog_live(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    dlg = h.overlay.open_settings()
    assert dlg.checked_metrics() == list(DEFAULT_METRICS)
    # uncheck the first metric
    dlg.list.item(0).setCheckState(Qt.CheckState.Unchecked)
    assert overlay_cfg(h)["metrics"] == list(DEFAULT_METRICS[1:])
    # the unchecked item stays where it was; move cpu_clock (row 2) up
    assert dlg.list.item(2).data(Qt.ItemDataRole.UserRole) == "cpu_clock"
    dlg.list.setCurrentRow(2)
    dlg.move_current(-1)
    assert overlay_cfg(h)["metrics"][:2] == ["cpu_clock", "cpu_load"]
    assert h.overlay.widget.metrics[:2] == ["cpu_clock", "cpu_load"]
    dlg.font_size.setValue(14)
    dlg.opacity.setValue(60)
    dlg.headers.setChecked(False)
    dlg.locked.setChecked(True)
    cfg = overlay_cfg(h)
    assert (cfg["font_size"], cfg["opacity"], cfg["show_headers"], cfg["locked"]) == (14, 60, False, True)
    dlg.click_through.setChecked(True)
    assert h.overlay.widget.click_through and h.overlay.visible
    dlg.click_through.setChecked(False)
    assert not h.overlay.widget.click_through and h.overlay.visible
    # changes made elsewhere show up in the open dialog
    update_overlay(h.controller, font_size=18)
    assert dlg.font_size.value() == 18
    dlg.enabled.setChecked(False)
    assert not h.overlay.visible


def test_drag_moves_and_saves_position_and_reset(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    w = h.overlay.widget
    avail = QGuiApplication.primaryScreen().availableGeometry()
    assert w.pos() == avail.topLeft() + QPoint(20, 20)
    start = w.pos()
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(5, 5))
    QTest.mouseMove(w, QPoint(45, 35))
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(45, 35))
    app.processEvents()
    moved = w.pos()
    assert moved != start
    assert overlay_cfg(h)["position"] == [moved.x(), moved.y()]
    # locked: no dragging
    update_overlay(h.controller, locked=True)
    QTest.mousePress(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(5, 5))
    QTest.mouseMove(w, QPoint(60, 60))
    QTest.mouseRelease(w, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, QPoint(60, 60))
    assert w.pos() == moved
    # reset position
    update_overlay(h.controller, position=None)
    assert w.pos() == start


def test_position_clamped_to_screen(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True, "position": [-5000, 90000]}})
    w = h.overlay.widget
    avail = QGuiApplication.primaryScreen().availableGeometry()
    assert avail.contains(w.geometry())
    assert overlay_cfg(h)["position"] == [-5000, 90000]   # saved value is kept (monitor may come back)


def test_context_menu_actions(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    w = h.overlay.widget
    menu = w.build_menu()
    acts = {a.text().split(" (")[0]: a for a in menu.actions() if a.text()}
    assert set(acts) == {"Settings…", "Layouts", "Lock position", "Click-through", "Close"}
    acts["Lock position"].trigger()
    assert overlay_cfg(h)["locked"] is True
    acts["Settings…"].trigger()
    assert h.overlay.dialog is not None and h.overlay.dialog.isVisible()
    acts["Close"].trigger()
    assert overlay_cfg(h)["enabled"] is False and not h.overlay.visible
    menu.deleteLater()


def test_polling_stays_fast_while_only_overlay_visible(app, make_ui):
    h = make_ui(poll=True, settings={"refresh_ms": 1000})
    c = h.controller
    assert c.poller.interval_ms == 1000
    h.window.hide()
    app.processEvents()
    assert not c.ui_visible
    assert c.poller.interval_ms == HIDDEN_INTERVAL_MS
    h.tray.overlay_action.trigger()
    assert c.overlay_visible
    assert c.poller.interval_ms == 1000
    h.tray.overlay_action.trigger()
    assert not c.overlay_visible
    assert c.poller.interval_ms == HIDDEN_INTERVAL_MS
    # overlay on + window hidden: snapshots still reach the overlay
    h.tray.overlay_action.trigger()
    w = h.overlay.widget
    n = w.update_count
    assert wait(app, lambda: w.update_count > n, timeout=5.0)


def test_restored_on_startup_and_hidden_on_shutdown(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}}, show=False)
    assert h.overlay.visible             # restored even with the main window hidden (start minimised)
    h.overlay.shutdown()
    assert not h.overlay.visible
    assert overlay_cfg(h)["enabled"] is True   # shutdown does not forget the choice
    h.controller.set_setting("temp_unit", "F")
    assert not h.overlay.visible          # no re-show after shutdown


# --- named layouts ---------------------------------------------------------------------------------

def test_builtin_layouts_use_known_metrics():
    assert list(BUILTIN_LAYOUTS) == ["Full", "Gaming", "Minimal"]
    assert BUILTIN_LAYOUTS["Full"]["metrics"] == list(OVERLAY_METRICS)
    assert BUILTIN_LAYOUTS["Minimal"]["metrics"] == ["cpu_temp", "gpu_temp", "cpu_fan", "gpu_fan"]
    for layout in BUILTIN_LAYOUTS.values():
        assert sanitize_overlay({**layout})["metrics"] == layout["metrics"]
    d = default_overlay()
    assert d["layouts"] == {} and d["active_layout"] == ""
    assert d["layouts"] is not default_overlay()["layouts"]


def test_sanitize_layouts(caplog):
    good = {"metrics": ["gpu_temp", "bogus", "gpu_temp"], "font_size": 99, "opacity": 50, "show_headers": False,
            "position": [1, 2], "extra": 1}
    many = {f"L{i}": {"metrics": ["ram"]} for i in range(MAX_LAYOUTS + 3)}
    raw = {"layouts": {"  Mine ": good, "mine": {}, "full": {}, "": {}, "x" * 41: {}, 5: {}, "Bad": "nope",
                       "NoPos": {"metrics": ["ram"], "position": [1.5, 2]}, **many},
           "active_layout": "Mine"}
    with caplog.at_level("WARNING"):
        s = sanitize_overlay(raw)
    lay = s["layouts"]
    assert lay["Mine"] == {"metrics": ["gpu_temp"], "font_size": 11, "opacity": 50, "show_headers": False,
                           "position": [1, 2]}
    assert "mine" not in lay and "full" not in lay and "Bad" not in lay and "" not in lay
    assert "position" not in lay["NoPos"]
    assert len(lay) == MAX_LAYOUTS
    assert s["active_layout"] == "Mine"
    assert "dropping" in caplog.text
    assert sanitize_overlay({"active_layout": "Gone"})["active_layout"] == ""
    assert sanitize_overlay({"active_layout": "Gaming"})["active_layout"] == "Gaming"
    assert sanitize_overlay({"layouts": [1, 2]})["layouts"] == {}
    v = config.validate({"overlay": {"layouts": {"A": {"metrics": ["ram"]}, "B": 3}, "active_layout": "B"}})
    assert list(v["overlay"]["layouts"]) == ["A"] and v["overlay"]["active_layout"] == ""


def test_layout_save_apply_update_rename_delete(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True, "position": [100, 120]}})
    c, w = h.controller, h.overlay.widget
    update_overlay(c, metrics=["ram", "cpu_temp"], font_size=15, opacity=40, show_headers=False)
    assert save_overlay_layout(c, "  Work ") == "Work"
    cfg = overlay_cfg(h)
    assert cfg["active_layout"] == "Work"
    assert cfg["layouts"]["Work"] == {"metrics": ["ram", "cpu_temp"], "font_size": 15, "opacity": 40,
                                      "show_headers": False}
    for bad in ("work", "Gaming", "", " " * 3, "x" * 41):
        with pytest.raises(ValueError):
            save_overlay_layout(c, bad)
    # apply a built-in: live overlay follows, position kept (no saved position)
    apply_overlay_layout(c, "Minimal")
    app.processEvents()
    cfg = overlay_cfg(h)
    assert cfg["active_layout"] == "Minimal" and w.metrics == BUILTIN_LAYOUTS["Minimal"]["metrics"]
    assert cfg["position"] == [100, 120] and cfg["enabled"] is True
    apply_overlay_layout(c, "Work")
    assert w.metrics == ["ram", "cpu_temp"] and "font-size: 15pt" in w.styleSheet()
    # update
    update_overlay(c, font_size=12)
    assert layout_modified(overlay_cfg(h))
    update_overlay_layout(c, "Work")
    assert overlay_cfg(h)["layouts"]["Work"]["font_size"] == 12 and not layout_modified(overlay_cfg(h))
    # rename keeps order and the active marker
    save_overlay_layout(c, "Other")
    apply_overlay_layout(c, "Work")
    assert rename_overlay_layout(c, "Work", "Desk") == "Desk"
    cfg = overlay_cfg(h)
    assert list(cfg["layouts"]) == ["Desk", "Other"] and cfg["active_layout"] == "Desk"
    with pytest.raises(ValueError):
        rename_overlay_layout(c, "Desk", "other")
    rename_overlay_layout(c, "Desk", "desk")          # case-only rename of itself is fine
    # delete
    delete_overlay_layout(c, "desk")
    cfg = overlay_cfg(h)
    assert list(cfg["layouts"]) == ["Other"] and cfg["active_layout"] == ""
    assert apply_overlay_layout(c, "nope") is False
    # persisted through config
    assert config.validate(json.loads(json.dumps(c.settings)))["overlay"]["layouts"] == cfg["layouts"]


def test_builtin_layouts_protected(app, make_ui):
    h = make_ui()
    c = h.controller
    for fn, args in ((update_overlay_layout, ("Full",)), (delete_overlay_layout, ("Gaming",)),
                     (rename_overlay_layout, ("Minimal", "Tiny"))):
        with pytest.raises(ValueError, match="Built-in"):
            fn(c, *args)
    dlg = h.overlay.open_settings()
    dlg.layout_combo.setCurrentIndex(dlg.layout_combo.findData("Full"))
    assert dlg.layout_apply.isEnabled()
    assert not (dlg.layout_update.isEnabled() or dlg.layout_rename.isEnabled() or dlg.layout_delete.isEnabled())
    assert dlg.delete_selected_layout() is False
    assert dlg.rename_selected_layout() is None


def test_layout_include_position(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True, "position": [200, 150]}})
    c, w = h.controller, h.overlay.widget
    save_overlay_layout(c, "Pinned", include_position=True)
    save_overlay_layout(c, "Floating", include_position=False)
    assert overlay_cfg(h)["layouts"]["Pinned"]["position"] == [200, 150]
    assert "position" not in overlay_cfg(h)["layouts"]["Floating"]
    update_overlay(c, position=[300, 260])
    assert layout_modified({**overlay_cfg(h), "active_layout": "Pinned"})
    apply_overlay_layout(c, "Floating")
    assert overlay_cfg(h)["position"] == [300, 260]
    apply_overlay_layout(c, "Pinned")
    assert overlay_cfg(h)["position"] == [200, 150]
    assert w.pos() == w.clamped(QPoint(200, 150))
    # update keeps "has a position" and refreshes it
    update_overlay(c, position=[210, 160])
    update_overlay_layout(c, "Pinned")
    update_overlay_layout(c, "Floating")
    lay = overlay_cfg(h)["layouts"]
    assert lay["Pinned"]["position"] == [210, 160] and "position" not in lay["Floating"]
    # save dialog: checkbox only enabled with a known position
    assert not SaveLayoutDialog(default_overlay()).include_position.isEnabled()
    sd = SaveLayoutDialog(overlay_cfg(h))
    assert sd.include_position.isEnabled()
    sd.name.setText("pinned")
    assert not sd.buttons.button(sd.buttons.StandardButton.Save).isEnabled() and "exists" in sd.error.text()
    sd.name.setText("New one")
    assert sd.buttons.button(sd.buttons.StandardButton.Save).isEnabled()
    sd.deleteLater()


def test_dialog_layouts_row(app, make_ui, monkeypatch):
    h = make_ui(settings={"overlay": {"enabled": True}})
    c = h.controller
    dlg = h.overlay.open_settings()
    combo = dlg.layout_combo
    assert [combo.itemText(i) for i in range(combo.count())] == ["Full", "Gaming", "Minimal"]
    # apply a built-in from the combo
    combo.setCurrentIndex(combo.findData("Gaming"))
    dlg.layout_apply.click()
    assert overlay_cfg(h)["active_layout"] == "Gaming"
    assert h.overlay.widget.metrics == BUILTIN_LAYOUTS["Gaming"]["metrics"]
    assert dlg.checked_metrics() == BUILTIN_LAYOUTS["Gaming"]["metrics"]
    # modified indicator
    dlg.font_size.setValue(16)
    assert combo.currentText() == "Gaming (modified)" and combo.currentData() == "Gaming"
    dlg.font_size.setValue(BUILTIN_LAYOUTS["Gaming"]["font_size"])
    assert combo.currentText() == "Gaming"
    # save as (prompt replaced)
    monkeypatch.setattr(dlg, "ask_new_layout", lambda: ("My game", True))
    dlg.font_size.setValue(13)
    assert dlg.layout_save.isEnabled()
    dlg.layout_save.click()
    cfg = overlay_cfg(h)
    assert cfg["active_layout"] == "My game" and cfg["layouts"]["My game"]["font_size"] == 13
    assert combo.currentData() == "My game"
    assert combo.count() == 5    # 3 built-ins + separator + 1
    assert dlg.layout_update.isEnabled() and dlg.layout_delete.isEnabled() and dlg.layout_rename.isEnabled()
    # duplicate name: error shown, nothing saved
    monkeypatch.setattr(dlg, "ask_new_layout", lambda: ("MY GAME", False))
    dlg.layout_save.click()
    assert dlg.layout_error.isVisibleTo(dlg) and "already exists" in dlg.layout_error.text()
    assert list(overlay_cfg(h)["layouts"]) == ["My game"]
    # update
    dlg.opacity.setValue(55)
    assert combo.currentText() == "My game (modified)"
    dlg.layout_update.click()
    assert overlay_cfg(h)["layouts"]["My game"]["opacity"] == 55 and combo.currentText() == "My game"
    assert not dlg.layout_error.isVisibleTo(dlg)
    # rename
    monkeypatch.setattr(dlg, "ask_rename", lambda old: "Racing")
    assert dlg.rename_selected_layout() == "Racing"
    assert list(overlay_cfg(h)["layouts"]) == ["Racing"] and combo.currentData() == "Racing"
    # delete: cancelled, then confirmed
    monkeypatch.setattr(dlg, "confirm_delete", lambda name: False)
    dlg.layout_delete.click()
    assert "Racing" in overlay_cfg(h)["layouts"]
    monkeypatch.setattr(dlg, "confirm_delete", lambda name: True)
    dlg.layout_delete.click()
    assert overlay_cfg(h)["layouts"] == {} and overlay_cfg(h)["active_layout"] == ""
    assert combo.count() == 3
    # changes from elsewhere show up in the combo
    save_overlay_layout(c, "Elsewhere")
    assert combo.findData("Elsewhere") >= 0 and combo.currentData() == "Elsewhere"


def test_context_menu_and_tray_layouts(app, make_ui):
    h = make_ui(settings={"overlay": {"enabled": True}})
    c = h.controller
    save_overlay_layout(c, "Mine")
    w = h.overlay.widget
    menu = w.build_menu()
    sub = w.layouts_menu
    acts = {a.text(): a for a in sub.actions() if not a.isSeparator()}
    assert list(acts) == ["Full", "Gaming", "Minimal", "Mine"]
    assert sum(a.isSeparator() for a in sub.actions()) == 1
    assert acts["Mine"].isChecked() and not acts["Full"].isChecked()
    acts["Minimal"].trigger()
    assert overlay_cfg(h)["active_layout"] == "Minimal" and w.metrics == BUILTIN_LAYOUTS["Minimal"]["metrics"]
    menu.deleteLater()
    # tray submenu follows the settings and turns the overlay on
    tray = h.tray
    assert list(tray.overlay_layout_actions) == ["Full", "Gaming", "Minimal", "Mine"]
    assert tray.overlay_layout_actions["Minimal"].isChecked()
    update_overlay(c, font_size=17)
    assert tray.overlay_layout_actions["Minimal"].text() == "Minimal (modified)"
    update_overlay(c, enabled=False)
    tray.overlay_layout_actions["Mine"].trigger()
    cfg = overlay_cfg(h)
    assert cfg["active_layout"] == "Mine" and cfg["enabled"] is True and h.overlay.visible
    assert tray.overlay_layout_actions["Mine"].isChecked()
    assert not tray.overlay_layout_actions["Minimal"].isChecked()
    delete_overlay_layout(c, "Mine")
    assert list(tray.overlay_layout_actions) == ["Full", "Gaming", "Minimal"]
