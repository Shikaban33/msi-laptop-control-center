"""User profiles: storage, apply through the Controller, AC/battery auto-switch, Profiles card."""
import time
from dataclasses import replace

import pytest

from msi_laptop_control_center import ui
from msi_laptop_control_center.hw.base import FanMode, ShiftMode
from msi_laptop_control_center.hw.ec_map import KATANA_FACTORY_CURVE
from msi_laptop_control_center.hw.mock import MockBackend
from msi_laptop_control_center.profiles import Profile, ProfileManager, sanitize_profiles
from msi_laptop_control_center.telemetry import BatteryStats, Snapshot

from fakes import safe_collector


def wait(app, cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return False


@pytest.fixture
def env(_qt_application):
    app = _qt_application
    made = []

    def make(writes=True):
        b = MockBackend(seed=1, auto_advance=False)
        b.open()
        h = ui.build(b, {"hw_writes_enabled": writes}, collector_factory=safe_collector, poll=False)
        m = ProfileManager(h.controller, stable_s=0)   # debounce is tested separately
        h.controller.profiles = m
        assert wait(app, lambda: h.controller.state_loaded)
        errors = []
        h.controller.error.connect(errors.append)
        made.append((h, b))
        return h, m, b, errors

    yield make
    for h, b in made:
        h.controller.shutdown()
        h.window._quitting = True  # noqa: SLF001
        h.window.deleteLater()
        b.close()
    app.processEvents()


def settle(app, h):
    h.controller.wait_idle()
    app.processEvents()
    assert wait(app, lambda: not h.controller.busy)


def test_profile_dict_roundtrip():
    p = Profile("Game", ShiftMode.PERFORMANCE, FanMode.ADVANCED, True, KATANA_FACTORY_CURVE)
    assert Profile.from_dict("Game", p.to_dict()) == p
    with pytest.raises(ValueError):
        Profile.from_dict("x", {"fan_mode": "turbo"})
    with pytest.raises(ValueError):
        Profile.from_dict("  ", {})
    assert sanitize_profiles({"ok": {}, "bad": {"cooler_boost": "on"}, "worse": 3}) == {
        "ok": {"shift_mode": None, "fan_mode": None, "cooler_boost": None, "curve": None}}


def test_save_and_apply(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env()
    c = h.controller
    c.set_shift_mode(ShiftMode.SILENT)
    c.set_cooler_boost(False)
    settle(app, h)
    saved = m.save_current("Quiet")
    assert saved.shift_mode is ShiftMode.SILENT
    assert m.names() == ["Quiet"]
    assert "Quiet" in c.settings["profiles"]

    c.set_shift_mode(ShiftMode.PERFORMANCE)
    c.set_cooler_boost(True)
    settle(app, h)
    assert b.get_state().cooler_boost is True
    assert m.apply("Quiet") is True
    settle(app, h)
    st = b.get_state()
    assert st.shift_mode is ShiftMode.SILENT and st.cooler_boost is False
    assert not errors


def test_apply_advanced_profile_writes_curve(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env()
    n = h.controller.capabilities.curve_points
    curve = h.controller.factory_curve()
    assert curve is not None and len(curve.cpu) == n
    m.save(Profile("Custom", ShiftMode.BALANCED, FanMode.ADVANCED, False, curve))
    m.apply("Custom")
    settle(app, h)
    st = b.get_state()
    assert st.fan_mode is FanMode.ADVANCED and st.fan_curve == curve
    assert not errors


def test_apply_refused_without_writes(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env(writes=False)
    m.save(Profile("Turbo", ShiftMode.PERFORMANCE, None, None))
    before = b.get_state().shift_mode
    assert m.apply("Turbo") is False
    settle(app, h)
    assert b.get_state().shift_mode == before
    assert errors and "disabled" in errors[-1]


def _snap(plugged):
    return Snapshot(timestamp=time.time(), battery=BatteryStats(percent=50, plugged=plugged))


def test_auto_switch_on_power_edge(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env()
    c = h.controller
    m.save(Profile("AC", ShiftMode.PERFORMANCE, None, None))
    m.save(Profile("Batt", ShiftMode.ECO, None, None))
    m.set_auto("AC", "Batt")
    assert c.settings["auto_profile_ac"] == "AC"
    c.set_shift_mode(ShiftMode.BALANCED)
    settle(app, h)

    c.inject_snapshot(_snap(False))          # first reading: baseline only, no switch
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.BALANCED
    c.inject_snapshot(_snap(False))
    c.inject_snapshot(_snap(None))           # unknown: ignored
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.BALANCED
    c.inject_snapshot(_snap(True))           # plugged in
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.PERFORMANCE
    c.inject_snapshot(_snap(False))          # unplugged
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.ECO
    assert not errors


def test_auto_switch_inactive_without_writes(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env()
    c = h.controller
    m.save(Profile("AC", ShiftMode.PERFORMANCE, None, None))
    m.set_auto("AC", "")
    c.set_shift_mode(ShiftMode.SILENT)
    settle(app, h)
    c.set_setting("hw_writes_enabled", False)
    c.inject_snapshot(_snap(False))
    c.inject_snapshot(_snap(True))
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.SILENT
    assert not errors                        # silently skipped (logged), no toast


def test_delete_clears_auto_targets(env):
    h, m, b, _ = env()
    m.save(Profile("A", ShiftMode.ECO, None, None))
    m.set_auto("A", "A")
    m.delete("A")
    s = h.controller.settings
    assert s["profiles"] == {} and s["auto_profile_ac"] == "" and s["auto_profile_battery"] == ""


def test_profiles_card_on_performance_page(_qt_application, env):
    app = _qt_application
    h, m, b, errors = env()
    page = h.window.page("performance")
    card = page.profiles_card
    assert card is not None
    assert card.combo.count() == 0 and not card.apply_btn.isEnabled()
    card.ask_name = lambda *_: "Night"
    card.save_btn.click()
    assert m.names() == ["Night"]
    assert card.combo.currentData() == "Night" and card.apply_btn.isEnabled()
    assert card.auto_ac.count() == 2          # (none) + Night
    card.auto_bat.setCurrentIndex(card.auto_bat.findData("Night"))
    assert h.controller.settings["auto_profile_battery"] == "Night"
    card.apply_btn.click()
    settle(app, h)
    h.controller.set_setting("hw_writes_enabled", False)
    assert not card.apply_btn.isEnabled()
    card.delete_btn.click()
    assert m.names() == [] and card.combo.count() == 0
    assert not errors


def test_profile_from_state_drops_curve_unless_advanced():
    from msi_laptop_control_center.hw.base import HwState
    st = HwState(shift_mode=ShiftMode.ECO, fan_mode=FanMode.AUTO, fan_curve=KATANA_FACTORY_CURVE)
    assert Profile.from_state("x", st).curve is None
    assert Profile.from_state("x", replace(st, fan_mode=FanMode.ADVANCED)).curve == KATANA_FACTORY_CURVE


def test_review_auto_switch_is_debounced(_qt_application, env):
    """A flapping "plugged" signal must not turn into a stream of EC writes."""
    from fakes import FakeClock
    app = _qt_application
    h, m, b, errors = env()
    c = h.controller
    clock = FakeClock()
    m.stable_s, m._clock = 3.0, clock                  # the production default, on a fake clock
    m.save(Profile("AC", ShiftMode.PERFORMANCE, None, None))
    m.save(Profile("Batt", ShiftMode.ECO, None, None))
    m.set_auto("AC", "Batt")
    c.set_shift_mode(ShiftMode.BALANCED)
    settle(app, h)
    writes = len(b.write_log)

    c.inject_snapshot(_snap(False))                    # baseline
    for _ in range(20):                                # flaps every second: never stable for 3 s
        clock.advance(1.0)
        c.inject_snapshot(_snap(True))
        clock.advance(1.0)
        c.inject_snapshot(_snap(False))
    settle(app, h)
    assert len(b.write_log) == writes and b.get_state().shift_mode is ShiftMode.BALANCED

    c.inject_snapshot(_snap(True))                     # now it stays plugged
    clock.advance(1.0)
    c.inject_snapshot(_snap(True))
    settle(app, h)
    assert len(b.write_log) == writes                  # 1 s: not yet
    clock.advance(2.5)
    c.inject_snapshot(_snap(True))
    settle(app, h)
    assert b.get_state().shift_mode is ShiftMode.PERFORMANCE and len(b.write_log) == writes + 1
    clock.advance(10)
    c.inject_snapshot(_snap(True))                     # no repeat while the state is unchanged
    settle(app, h)
    assert len(b.write_log) == writes + 1 and not errors


def test_review_auto_switch_never_applies_at_startup(_qt_application, env):
    app = _qt_application
    h, m, b, _errors = env()
    m.save(Profile("AC", ShiftMode.PERFORMANCE, None, None))
    m.set_auto("AC", "")
    writes = len(b.write_log)
    for _ in range(5):
        h.controller.inject_snapshot(_snap(True))      # plugged from the first reading on
    settle(app, h)
    assert len(b.write_log) == writes
