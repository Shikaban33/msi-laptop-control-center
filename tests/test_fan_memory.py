"""Fan settings are remembered: stored after a fan write, restored at startup and after leaving Silent.

Mock backend only (no real EC)."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center import config, ui  # noqa: E402
from msi_laptop_control_center.hw.base import FanCurve, FanCurvePoint, FanMode, ShiftMode  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.ui.controller import curve_from_json, curve_to_json  # noqa: E402

from fakes import safe_collector  # noqa: E402


@pytest.fixture
def app():
    return QApplication.instance()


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

    def factory(settings=None, backend=None):
        backend = backend or MockBackend(seed=3, auto_advance=False)
        backend.open()
        s = {"hw_writes_enabled": True, **(settings or {})}
        h = ui.build(backend, s, collector_factory=safe_collector, power_plans=None, poll=False)
        h.backend = backend
        created.append(h)
        assert wait(app, lambda: h.controller.state_loaded)
        return h

    yield factory
    for h in created:
        h.controller.shutdown()
        h.window._quitting = True  # noqa: SLF001
        h.window.deleteLater()
        h.tray.hide()
        h.backend.close()
    app.processEvents()


def idle(app, c) -> bool:
    return wait(app, lambda: not c.busy)


def _curve(c) -> FanCurve:
    base = c.state.fan_curve
    assert base is not None
    bump = lambda pts: tuple(FanCurvePoint(p.temp_c, min(p.speed_pct + 5, 100)) for p in pts)  # noqa: E731
    return FanCurve(cpu=bump(base.cpu), gpu=bump(base.gpu))


def test_fan_mode_and_curve_are_remembered(app, make_ui):
    h = make_ui()
    c = h.controller
    curve = _curve(c)
    assert c.validate_curve(curve) is None
    c.apply_fan_settings(FanMode.ADVANCED, curve)
    assert wait(app, lambda: c.settings["last_fan_mode"] == "advanced")
    assert curve_from_json(c.settings["last_fan_curve"]) == curve


def test_fan_settings_restored_at_startup(app, make_ui):
    probe = make_ui()
    curve = _curve(probe.controller)
    h = make_ui({"last_fan_mode": "advanced", "last_fan_curve": curve_to_json(curve)})
    c = h.controller
    assert wait(app, lambda: c.state.fan_mode is FanMode.ADVANCED and c.state.fan_curve == curve)


def test_fan_restored_after_shift_mode_restore(app, make_ui):
    h = make_ui({"last_shift_mode": "performance", "last_fan_mode": "advanced"})
    c = h.controller
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.PERFORMANCE and c.state.fan_mode is FanMode.ADVANCED)


def test_leaving_silent_brings_back_the_chosen_fan_mode(app, make_ui):
    h = make_ui()
    c = h.controller
    c.set_fan_mode(FanMode.ADVANCED)
    assert wait(app, lambda: c.settings["last_fan_mode"] == "advanced")
    c.set_shift_mode(ShiftMode.SILENT)
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.SILENT and c.state.fan_mode is FanMode.SILENT)
    assert idle(app, c)
    assert c.settings["last_fan_mode"] == "advanced"        # the Silent scenario's fan mode is not remembered
    c.set_shift_mode(ShiftMode.PERFORMANCE)
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.PERFORMANCE and c.state.fan_mode is FanMode.ADVANCED)


def test_fan_restore_can_be_disabled(app, make_ui):
    h = make_ui({"last_fan_mode": "advanced", "restore_fan_settings": False})
    c = h.controller
    assert idle(app, c)
    assert c.state.fan_mode is FanMode.AUTO


def test_fan_not_restored_when_writes_off(app, make_ui):
    h = make_ui({"hw_writes_enabled": False, "last_fan_mode": "advanced"})
    c = h.controller
    assert idle(app, c)
    assert c.state.fan_mode is FanMode.AUTO


def test_config_validates_fan_memory():
    s = config.validate({"last_fan_mode": "turbo", "last_fan_curve": {"cpu": "x"}, "restore_fan_settings": True})
    assert s["last_fan_mode"] == "" and s["last_fan_curve"] == {}
    good = {"cpu": [[50, 40], [70, 60]], "gpu": [[50, 40], [70, 60]]}
    s = config.validate({"last_fan_mode": "advanced", "last_fan_curve": good})
    assert s["last_fan_mode"] == "advanced" and curve_from_json(s["last_fan_curve"]) is not None


# ------------------------------------------------------------------ review regressions
def test_silent_fan_mode_is_never_remembered(app, make_ui):
    """Balanced + silent fans reads back as the Silent performance mode on this firmware."""
    h = make_ui()
    c = h.controller
    c.set_fan_mode(FanMode.ADVANCED)
    assert wait(app, lambda: c.settings["last_fan_mode"] == "advanced")
    c.set_fan_mode(FanMode.SILENT)
    assert wait(app, lambda: c.state.fan_mode is FanMode.SILENT)
    assert idle(app, c)
    assert c.settings["last_fan_mode"] == "advanced"


def test_old_silent_fan_memory_does_not_trap_silent_mode(app, make_ui):
    h = make_ui({"last_fan_mode": "silent"})
    c = h.controller
    c.set_shift_mode(ShiftMode.SILENT)
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.SILENT)
    c.set_shift_mode(ShiftMode.BALANCED)
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.BALANCED)
    assert idle(app, c)
    app.processEvents()
    assert c.state.shift_mode is ShiftMode.BALANCED and c.state.fan_mode is FanMode.AUTO


def test_fan_restore_survives_other_queued_jobs(app, make_ui):
    """Leaving Silent while another job is queued (Cooler Boost, a state read) still restores the fans."""
    h = make_ui()
    c = h.controller
    c.set_fan_mode(FanMode.ADVANCED)
    assert wait(app, lambda: c.settings["last_fan_mode"] == "advanced")
    c.set_shift_mode(ShiftMode.SILENT)
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.SILENT)
    assert idle(app, c)
    c.set_shift_mode(ShiftMode.PERFORMANCE)
    c.set_cooler_boost(True)
    c.refresh_state()
    assert wait(app, lambda: c.state.shift_mode is ShiftMode.PERFORMANCE and c.state.fan_mode is FanMode.ADVANCED)


def test_profile_fan_settings_win_over_restore(app, make_ui):
    h = make_ui()
    c = h.controller
    c.set_fan_mode(FanMode.ADVANCED)
    assert wait(app, lambda: c.settings["last_fan_mode"] == "advanced")
    c.set_shift_mode(ShiftMode.PERFORMANCE)
    c.apply_fan_settings(FanMode.AUTO, None)       # what a profile queues after its mode
    assert wait(app, lambda: c.state.fan_mode is FanMode.AUTO and not c.busy)
    app.processEvents()
    assert c.state.fan_mode is FanMode.AUTO
    assert c.settings["last_fan_mode"] == "auto"


def test_curve_only_write_keeps_remembered_mode(app, make_ui):
    h = make_ui()
    c = h.controller
    assert idle(app, c)
    curve = _curve(c)
    c.set_fan_curve(curve)
    assert idle(app, c)
    app.processEvents()
    assert c.settings["last_fan_mode"] == ""
