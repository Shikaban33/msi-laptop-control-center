"""Built-in system presets (Eco / Normal / High / Extreme): values, apply order, fallbacks, UI.

Mock stack only: MockBackend, MockPowerPlans, MockProcessorTuning. Nothing real is touched."""
import dataclasses
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center import config, ui  # noqa: E402
from msi_laptop_control_center.cputune import MockProcessorTuning, mock_topology  # noqa: E402
from msi_laptop_control_center.hw import safety  # noqa: E402
from msi_laptop_control_center.hw.base import FanMode, ShiftMode  # noqa: E402
from msi_laptop_control_center.hw.ec_map import KATANA_15_B13V, capabilities_from_map  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.powerplan import (  # noqa: E402
    BALANCED,
    HIGH_PERFORMANCE,
    OVERLAY_BALANCED,
    OVERLAY_BEST_EFFICIENCY,
    OVERLAY_BEST_PERFORMANCE,
    POWER_SAVER,
    MockPowerPlans,
    PowerPlan,
)
from msi_laptop_control_center.presets import BUILTIN_PRESETS, PRESETS_BY_KEY, apply_preset  # noqa: E402
from msi_laptop_control_center.ui.controller import DEFAULT_SETTINGS, _sanitize  # noqa: E402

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

    def factory(settings=None, backend=None, plans=None):
        backend = backend or MockBackend(seed=3, auto_advance=False)
        backend.open()
        plans = plans or MockPowerPlans(active=POWER_SAVER)
        if plans.supports_overlay:
            plans.set_overlay(OVERLAY_BEST_EFFICIENCY)
        tuning = MockProcessorTuning()
        s = {"hw_writes_enabled": True, **(settings or {})}
        h = ui.build(backend, s, collector_factory=safe_collector, power_plans=plans, cpu_tuning=tuning,
                     cpu_topology=mock_topology(), poll=False)
        h.backend, h.plans, h.tuning = backend, plans, tuning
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


def settle(app, c) -> None:
    assert wait(app, lambda: not c.busy)
    app.processEvents()


# ------------------------------------------------------------------------------------------ values
KATANA_CAPS = capabilities_from_map(KATANA_15_B13V, can_write=True)


def test_katana_caps_are_the_real_ones():
    assert KATANA_CAPS.curve_points == 7
    assert KATANA_CAPS.max_fan_pct == 130


@pytest.mark.parametrize("preset", BUILTIN_PRESETS, ids=lambda p: p.key)
def test_every_curve_passes_safety_with_katana_caps(preset):
    assert safety.validate_curve(KATANA_CAPS, preset.curve) == preset.curve


def test_presets_table():
    assert [p.key for p in BUILTIN_PRESETS] == ["eco", "normal", "high", "extreme"]
    eco, normal, high, extreme = BUILTIN_PRESETS
    assert (eco.shift_mode, normal.shift_mode, high.shift_mode, extreme.shift_mode) == (
        ShiftMode.BALANCED, ShiftMode.BALANCED, ShiftMode.PERFORMANCE, ShiftMode.PERFORMANCE)
    assert [p.cooler_boost for p in BUILTIN_PRESETS] == [False, False, False, False]
    assert [p.boost_mode for p in BUILTIN_PRESETS] == [0, 1, 2, 2]
    assert [p.epp for p in BUILTIN_PRESETS] == [80, 50, 30, 0]
    assert [(p.sched, p.short_sched) for p in BUILTIN_PRESETS] == [(4, 4), (4, 4), (5, 5), (2, 2)]
    assert [(p.max_p, p.max_e) for p in BUILTIN_PRESETS] == [(30, 50), (50, 70), (100, 100), (100, 100)]
    assert all(p.max_e >= p.max_p for p in BUILTIN_PRESETS)   # never cap E-cores harder than P-cores
    assert [p.power_plan for p in BUILTIN_PRESETS] == [BALANCED] * 3 + [HIGH_PERFORMANCE]
    assert [p.overlay for p in BUILTIN_PRESETS] == [OVERLAY_BALANCED] * 3 + [OVERLAY_BEST_PERFORMANCE]
    assert extreme.curve.cpu == extreme.curve.gpu
    assert "Cooler Boost: off" in extreme.details()


# ------------------------------------------------------------------------------------------ apply
@pytest.mark.parametrize("key", list(PRESETS_BY_KEY))
def test_apply_each_preset_on_mock_stack(app, make_ui, key):
    p = PRESETS_BY_KEY[key]
    h = make_ui()
    c = h.controller
    infos = []
    c.info.connect(infos.append)
    res = apply_preset(c, key)
    settle(app, c)
    st = h.backend.get_state()
    assert st.shift_mode is p.shift_mode
    assert st.fan_mode is FanMode.ADVANCED
    assert st.fan_curve == p.curve
    assert st.cooler_boost is p.cooler_boost
    v = h.tuning.values
    assert v["PERFBOOSTMODE"] == (p.boost_mode,) * 2
    assert v["PROCTHROTTLEMAX1"] == (p.max_p,) * 2 and v["PROCTHROTTLEMAX"] == (p.max_e,) * 2
    assert v["PERFEPP"] == v["PERFEPP1"] == (p.epp, p.epp)
    assert v["SCHEDPOLICY"] == (p.sched,) * 2
    assert v["SHORTSCHEDPOLICY"] == (p.short_sched,) * 2
    assert h.plans.active() == p.power_plan
    assert h.plans.overlay() == p.overlay
    assert c.settings["active_preset"] == key
    assert not res.skipped and not res.notes
    assert infos == [res.summary] and res.summary.startswith(f"{p.name} preset applied")
    # the originals of the plan were saved before the first change, and the fan memory was updated
    assert c.cpu_tuning_backup[h.tuning.active_scheme()]["PROCTHROTTLEMAX"] == [30, 30]
    assert c.settings["last_fan_mode"] == "advanced"
    assert c.settings["last_shift_mode"] == p.shift_mode.value


def test_apply_order_windows_parts_before_msi_writes(app, make_ui):
    h = make_ui()
    c = h.controller
    calls = []
    c.power_plans_changed.connect(lambda *_a: calls.append("plan"))
    c.power_overlay_changed.connect(lambda *_a: calls.append("overlay"))
    c.cpu_tuning_changed.connect(lambda *_a: calls.append("cpu"))
    h.backend.write_log.clear()
    apply_preset(c, "extreme")
    settle(app, c)
    assert calls.index("plan") < calls.index("overlay") < calls.index("cpu")
    assert [w for w, _v in h.backend.write_log] == ["shift_mode", "fan_curve", "fan_mode", "cooler_boost"]


def test_writes_off_applies_only_windows_parts(app, make_ui):
    h = make_ui({"hw_writes_enabled": False})
    c = h.controller
    errors = []
    c.error.connect(errors.append)
    before = h.backend.get_state()
    h.backend.write_log.clear()
    res = apply_preset(c, "extreme")
    settle(app, c)
    assert h.backend.write_log == []
    assert h.backend.get_state().shift_mode is before.shift_mode
    assert h.plans.active() == HIGH_PERFORMANCE
    assert h.plans.overlay() == OVERLAY_BEST_PERFORMANCE
    assert h.tuning.values["PERFEPP"] == (0, 0)
    assert any("hardware writes are off" in s for s in res.skipped)
    assert "Skipped" in res.summary
    assert errors == []          # no error toasts for the parts that were deliberately skipped
    assert c.settings["active_preset"] == ""     # only partly applied: not marked as the active preset


def test_curve_writes_unavailable_falls_back_to_auto(app, make_ui):
    backend = MockBackend(seed=3, auto_advance=False)
    backend._caps = dataclasses.replace(backend._caps, curve_points=0)  # noqa: SLF001
    h = make_ui(backend=backend)
    c = h.controller
    h.backend.write_log.clear()
    res = apply_preset(c, "high")
    settle(app, c)
    st = h.backend.get_state()
    assert st.fan_mode is FanMode.AUTO
    assert st.shift_mode is ShiftMode.PERFORMANCE
    assert "fan_curve" not in [w for w, _v in h.backend.write_log]
    assert "fans: firmware auto curve (custom curves off)" in res.summary


def test_missing_balanced_plan_skips_plan_step(app, make_ui):
    plans = MockPowerPlans(plans=(PowerPlan(HIGH_PERFORMANCE, "High performance"),
                                  PowerPlan(POWER_SAVER, "Power saver")), active=POWER_SAVER)
    h = make_ui(plans=plans)
    res = apply_preset(h.controller, "normal")
    settle(app, h.controller)
    assert plans.set_calls == []
    assert plans.active() == POWER_SAVER
    assert any("power plan" in s for s in res.skipped)
    assert h.tuning.values["PERFEPP"] == (50, 50)


def test_extreme_uses_performance_plan_by_name_when_high_performance_missing(app, make_ui):
    custom = "500c836a-cef1-4259-a369-720ff2dd62b5"
    plans = MockPowerPlans(plans=(PowerPlan(BALANCED, "Balanced"), PowerPlan(custom, "Performance")),
                           active=BALANCED, can_create=False)
    h = make_ui(plans=plans)
    res = apply_preset(h.controller, "extreme")
    settle(app, h.controller)
    assert plans.active() == custom
    assert not any("power plan" in s for s in res.skipped)


def test_extreme_creates_missing_high_performance_plan(app, make_ui):
    plans = MockPowerPlans(plans=(PowerPlan(BALANCED, "Balanced"),
                                  PowerPlan("500c836a-cef1-4259-a369-720ff2dd62b5", "Performance")),
                           active=BALANCED)
    h = make_ui(plans=plans)
    res = apply_preset(h.controller, "extreme")
    settle(app, h.controller)
    assert plans.create_calls == 1
    assert plans.active() == HIGH_PERFORMANCE
    assert any(p.guid == HIGH_PERFORMANCE for p in h.controller.power_plans)
    assert "power plan (High performance plan created)" in res.applied
    apply_preset(h.controller, "extreme")          # second time: already there, not created again
    settle(app, h.controller)
    assert plans.create_calls == 1


def test_extreme_reuses_high_performance_copy_with_other_guid(app, make_ui):
    copy = "11111111-2222-3333-4444-555555555555"
    plans = MockPowerPlans(plans=(PowerPlan(BALANCED, "Balanced"), PowerPlan(copy, "High performance")),
                           active=BALANCED)
    h = make_ui(plans=plans)
    apply_preset(h.controller, "extreme")
    settle(app, h.controller)
    assert plans.create_calls == 0
    assert plans.active() == copy


def test_extreme_prefers_builtin_high_performance_plan(app, make_ui):
    plans = MockPowerPlans(plans=(PowerPlan(BALANCED, "Balanced"), PowerPlan(HIGH_PERFORMANCE, "High performance"),
                                  PowerPlan("500c836a-cef1-4259-a369-720ff2dd62b5", "Performance")),
                           active=BALANCED)
    h = make_ui(plans=plans)
    apply_preset(h.controller, "extreme")
    settle(app, h.controller)
    assert plans.active() == HIGH_PERFORMANCE


def test_unknown_preset_raises(app, make_ui):
    h = make_ui()
    with pytest.raises(KeyError):
        apply_preset(h.controller, "turbo9000")


# ------------------------------------------------------------------------------------------ settings
def test_active_preset_setting_validation():
    keys = list(DEFAULT_SETTINGS)
    assert keys.index("active_preset") == keys.index("auto_preset_battery") + 1
    assert DEFAULT_SETTINGS["active_preset"] == ""
    assert _sanitize({"active_preset": "high"})["active_preset"] == "high"
    assert _sanitize({"active_preset": "bogus"})["active_preset"] == ""
    assert _sanitize({"active_preset": 3})["active_preset"] == ""
    assert config.validate({"active_preset": "eco"})["active_preset"] == "eco"
    assert config.validate({"active_preset": "nope"})["active_preset"] == ""
    assert config.validate({"active_preset": 1})["active_preset"] == ""


# ------------------------------------------------------------------------------------------ UI
def test_card_renders_and_click_applies(app, make_ui):
    h = make_ui({"active_preset": "normal"})
    c = h.controller
    perf = h.window.page("performance")
    card = perf.presets_card
    assert list(card.buttons) == ["eco", "normal", "high", "extreme"]
    assert card.buttons["normal"].isChecked()
    assert "Last applied: Normal" in card.status.text()
    assert "Energy preference: 80" in card.buttons["eco"].toolTip()
    card.resize(900, 220)
    card.grab()   # paints offscreen
    card.buttons["eco"].click()
    settle(app, c)
    assert c.settings["active_preset"] == "eco"
    assert card.buttons["eco"].isChecked() and not card.buttons["normal"].isChecked()
    assert h.backend.get_state().shift_mode is ShiftMode.BALANCED   # not Super Battery: it stops the GPU fan
    assert h.tuning.values["PERFBOOSTMODE"] == (0, 0)
    toast = h.window.toast   # window not shown in tests: check what the toast was given
    assert toast.property("kind") == "info" and toast.label.text().startswith("Eco Plus preset applied")
    # the presets card is the first card of the page (above the performance mode cards)
    modes = next(iter(perf.mode_cards.values())).parentWidget()
    assert 0 <= perf.layout_.indexOf(card) < perf.layout_.indexOf(modes)


def test_tray_presets_submenu(app, make_ui):
    h = make_ui()
    t = h.tray
    assert [a.text() for a in t.preset_menu.actions() if a.isVisible()] == ["Eco Plus", "Normal", "High", "Extreme"]
    t.preset_actions["high"].trigger()
    settle(app, h.controller)
    assert h.controller.settings["active_preset"] == "high"
    assert t.preset_actions["high"].isChecked()
    assert h.backend.get_state().shift_mode is ShiftMode.PERFORMANCE


def _effective(points, temp):
    """Speed the EC applies at `temp` (it steps: the highest point at or below temp wins)."""
    speed = points[0].speed_pct
    for p in points[1:]:
        if p.temp_c <= temp:
            speed = p.speed_pct
    return speed


def test_preset_fans_relative_to_the_real_factory_curve():
    from msi_laptop_control_center.hw.ec_map import KATANA_FACTORY_CURVE as F
    by = {p.key: p for p in BUILTIN_PRESETS}
    for fan in ("cpu", "gpu"):
        f = getattr(F, fan)
        for t in range(0, 101):
            factory = _effective(f, t)
            # High and Extreme never cool less than firmware AUTO.
            assert _effective(getattr(by["high"].curve, fan), t) >= factory, (fan, t)
            assert _effective(getattr(by["extreme"].curve, fan), t) >= factory, (fan, t)
            # Normal stays close to factory (at most 12 points quieter). Eco never below its 40 % floor.
            assert _effective(getattr(by["normal"].curve, fan), t) >= factory - 12, (fan, t)
            assert _effective(getattr(by["eco"].curve, fan), t) >= 40, (fan, t)
