"""Custom presets: storage/validation, save/apply/update/rename/delete, None = unchanged, dropping of
the old profiles, AC/battery auto-switch, Presets card and tray submenu.

Mock stack only: MockBackend, MockPowerPlans, MockProcessorTuning, fake clock. Nothing real is touched."""
import json
import logging
import time

import pytest

from msi_laptop_control_center import app as appmod
from msi_laptop_control_center import config, ui
from msi_laptop_control_center.cputune import MockProcessorTuning, mock_topology
from msi_laptop_control_center.hw.base import FanMode, ShiftMode
from msi_laptop_control_center.hw.ec_map import KATANA_FACTORY_CURVE
from msi_laptop_control_center.hw.mock import MockBackend
from msi_laptop_control_center.powerplan import (
    BALANCED,
    HIGH_PERFORMANCE,
    OVERLAY_BEST_EFFICIENCY,
    OVERLAY_BEST_PERFORMANCE,
    POWER_SAVER,
    MockPowerPlans,
)
from msi_laptop_control_center.presets import (
    MAX_CUSTOM_PRESETS,
    PresetManager,
    SystemPreset,
    apply_preset,
    custom_presets,
    delete_preset,
    drop_legacy_profiles,
    rename_preset,
    sanitize_custom_presets,
    save_current_preset,
    update_preset_from_current,
)
from msi_laptop_control_center.telemetry import BatteryStats, Snapshot
from msi_laptop_control_center.ui.controller import DEFAULT_SETTINGS, _sanitize

from fakes import FakeClock, safe_collector


def wait(app, cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return False


@pytest.fixture
def app(_qt_application):
    return _qt_application


@pytest.fixture
def make_ui(app):
    created = []

    def factory(settings=None, *, windows=True):
        backend = MockBackend(seed=3, auto_advance=False)
        backend.open()
        plans = MockPowerPlans(active=POWER_SAVER) if windows else None
        if plans is not None and plans.supports_overlay:
            plans.set_overlay(OVERLAY_BEST_EFFICIENCY)
        tuning = MockProcessorTuning() if windows else None
        s = {"hw_writes_enabled": True, **(settings or {})}
        h = ui.build(backend, s, collector_factory=safe_collector, power_plans=plans, cpu_tuning=tuning,
                     cpu_topology=mock_topology(), poll=False)
        h.backend, h.plans, h.tuning = backend, plans, tuning
        h.errors = []
        h.controller.error.connect(h.errors.append)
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
    c.wait_idle()
    assert wait(app, lambda: not c.busy)
    app.processEvents()


def only_shift(mode: ShiftMode) -> dict:
    return {"shift_mode": mode.value}


# ------------------------------------------------------------------------------------------ storage
def test_dict_roundtrip_and_none_fields():
    p = SystemPreset("custom:Game", "Game", "", ShiftMode.PERFORMANCE, True, KATANA_FACTORY_CURVE, 2, 80, 100,
                     20, 5, 2, power_plan=HIGH_PERFORMANCE, overlay=OVERLAY_BEST_PERFORMANCE,
                     fan_mode=FanMode.ADVANCED)
    assert SystemPreset.from_dict("Game", p.to_dict()) == p
    empty = SystemPreset.from_dict("Nothing", {})
    assert empty.key == "custom:Nothing" and empty.is_custom
    assert (empty.shift_mode, empty.fan_mode, empty.cooler_boost, empty.power_plan, empty.overlay) == (None,) * 5
    assert empty.cpu_values() == {} and not empty.has_msi_parts
    assert "MSI mode: unchanged" in empty.details() and "Windows power plan: unchanged" in empty.details()
    assert SystemPreset.from_dict("x", {"max_p": 30}).cpu_values() == {"PROCTHROTTLEMAX1": 30}
    # GUIDs are normalised
    assert SystemPreset.from_dict("x", {"power_plan": "{" + BALANCED.upper() + "}"}).power_plan == BALANCED


@pytest.mark.parametrize("bad", [
    {"shift_mode": "warp"}, {"fan_mode": "turbo"}, {"cooler_boost": "on"}, {"max_p": 101}, {"max_e": -1},
    {"epp": True}, {"sched": 6}, {"boost_mode": "2"}, {"power_plan": "not-a-guid"},
    {"overlay": HIGH_PERFORMANCE}, {"curve": {"cpu": [[50, 999]], "gpu": [[50, 50]]}}, [1, 2],
])
def test_from_dict_rejects_malformed(bad):
    with pytest.raises(ValueError):
        SystemPreset.from_dict("x", bad)


def test_sanitize_limits_and_names(caplog):
    many = {f"P{i}": {} for i in range(MAX_CUSTOM_PRESETS + 3)}
    assert len(sanitize_custom_presets(many)) == MAX_CUSTOM_PRESETS
    raw = {"Mine": {}, "mine": {}, "ECO": {}, "x" * 41: {}, "  ": {}, "Bad": {"max_p": 500}}
    with caplog.at_level(logging.WARNING):
        clean = sanitize_custom_presets(raw)
    assert list(clean) == ["Mine"]
    assert "dropping" in caplog.text
    assert sanitize_custom_presets([1]) == {}


def test_settings_keys_and_sanitize():
    keys = list(DEFAULT_SETTINGS)
    assert keys[keys.index("custom_presets"):keys.index("active_preset") + 1] == [
        "custom_presets", "auto_preset_ac", "auto_preset_battery", "active_preset"]
    assert not any(k in DEFAULT_SETTINGS for k in ("profiles", "auto_profile_ac", "auto_profile_battery"))
    s = _sanitize({"custom_presets": {"A": {}}, "active_preset": "custom:A", "auto_preset_ac": "high",
                   "auto_preset_battery": "custom:B"})
    assert (s["active_preset"], s["auto_preset_ac"], s["auto_preset_battery"]) == ("custom:A", "high", "")
    assert config.validate({"custom_presets": {"A": {}}, "active_preset": "custom:A"})["active_preset"] == "custom:A"
    assert config.validate({"active_preset": "custom:A"})["active_preset"] == ""


# ------------------------------------------------------------------------------------------ save / apply
def test_save_current_captures_everything_and_applies_back(app, make_ui):
    h = make_ui()
    c = h.controller
    apply_preset(c, "high", notify=False)
    settle(app, c)
    c.set_shift_mode(ShiftMode.SILENT)
    assert c.apply_cpu_tuning({"PROCTHROTTLEMAX1": 40, "PROCTHROTTLEMAX": 60, "PERFEPP": 70})
    settle(app, c)
    p = save_current_preset(c, "  Night   mode ")
    assert p.name == "Night mode" and p.key == "custom:Night mode"
    assert p.shift_mode is ShiftMode.SILENT
    assert (p.max_p, p.max_e, p.epp, p.boost_mode) == (40, 60, 70, 2)
    assert p.power_plan == BALANCED
    assert p.overlay == h.plans.overlay()
    assert c.settings["custom_presets"]["Night mode"] == p.to_dict()

    apply_preset(c, "extreme", notify=False)
    settle(app, c)
    res = apply_preset(c, p.key)
    settle(app, c)
    st = h.backend.get_state()
    assert st.shift_mode is ShiftMode.SILENT
    assert h.tuning.values["PROCTHROTTLEMAX1"] == (40, 40) and h.tuning.values["PROCTHROTTLEMAX"] == (60, 60)
    assert c.settings["active_preset"] == "custom:Night mode"
    assert res.summary.startswith("Night mode preset applied") and not res.skipped
    assert not h.errors


def test_save_without_windows_parts_stores_unchanged(app, make_ui):
    h = make_ui(windows=False)
    p = save_current_preset(h.controller, "Hw only")
    assert p.cpu_values() == {} and p.power_plan is None and p.overlay is None
    assert p.shift_mode is not None
    assert "P-core max: unchanged" in p.details()


def test_none_fields_are_left_unchanged_quietly(app, make_ui, caplog):
    h = make_ui({"custom_presets": {"Turbo": only_shift(ShiftMode.PERFORMANCE)}})
    c = h.controller
    before_cpu = dict(h.tuning.values)
    h.backend.write_log.clear()
    with caplog.at_level(logging.INFO, logger="msi_laptop_control_center.presets"):
        res = apply_preset(c, "custom:Turbo")
    settle(app, c)
    assert [w for w, _v in h.backend.write_log] == ["shift_mode"]
    assert h.tuning.values == before_cpu
    assert h.plans.active() == POWER_SAVER and h.plans.set_calls == []
    assert not res.skipped and not res.notes
    assert res.applied == ("performance mode",)
    assert "Skipped" not in res.summary and "unchanged" not in res.summary
    assert "leaves unchanged" in caplog.text
    assert c.settings["active_preset"] == "custom:Turbo"


def test_windows_only_custom_preset_marked_active_with_writes_off(app, make_ui):
    h = make_ui({"hw_writes_enabled": False, "custom_presets": {"Cool": {"max_p": 25, "max_e": 50}}})
    c = h.controller
    res = apply_preset(c, "custom:Cool")
    assert h.tuning.values["PROCTHROTTLEMAX1"] == (25, 25)
    assert not res.skipped and c.settings["active_preset"] == "custom:Cool"


def test_custom_power_plan_missing_is_skipped(app, make_ui):
    h = make_ui({"custom_presets": {"Odd": {"power_plan": "11111111-2222-3333-4444-555555555555"}}})
    res = apply_preset(h.controller, "custom:Odd")
    assert any("saved plan not found" in s for s in res.skipped)


def test_update_rename_delete(app, make_ui):
    h = make_ui()
    c = h.controller
    c.set_shift_mode(ShiftMode.SILENT)
    settle(app, c)
    save_current_preset(c, "Quiet")
    apply_preset(c, "custom:Quiet", notify=False)
    settle(app, c)
    c.update_settings({"auto_preset_ac": "custom:Quiet", "auto_preset_battery": "custom:Quiet"})

    c.set_shift_mode(ShiftMode.PERFORMANCE)
    settle(app, c)
    assert update_preset_from_current(c, "custom:Quiet").shift_mode is ShiftMode.PERFORMANCE
    assert c.settings["custom_presets"]["Quiet"]["shift_mode"] == "performance"

    renamed = rename_preset(c, "custom:Quiet", "Loud")
    assert renamed.key == "custom:Loud" and list(c.settings["custom_presets"]) == ["Loud"]
    s = c.settings
    assert s["active_preset"] == s["auto_preset_ac"] == s["auto_preset_battery"] == "custom:Loud"
    rename_preset(c, "custom:Loud", "loud")          # case-only rename of itself is allowed
    assert list(c.settings["custom_presets"]) == ["loud"]

    assert delete_preset(c, "custom:loud") is True
    s = c.settings
    assert s["custom_presets"] == {} and s["active_preset"] == s["auto_preset_ac"] == s["auto_preset_battery"] == ""
    assert delete_preset(c, "custom:loud") is False
    assert delete_preset(c, "eco") is False          # built-ins cannot be deleted
    with pytest.raises(KeyError):
        rename_preset(c, "eco", "Mine")


@pytest.mark.parametrize("name", ["", "   ", "Eco", "eco plus", "EXTREME", "normal", "x" * 41, "taken", "TAKEN"])
def test_invalid_names_rejected(app, make_ui, name):
    h = make_ui({"custom_presets": {"Taken": {}}})
    with pytest.raises(ValueError):
        save_current_preset(h.controller, name)


def test_limit_of_custom_presets(app, make_ui):
    h = make_ui({"custom_presets": {f"P{i}": {} for i in range(MAX_CUSTOM_PRESETS)}})
    with pytest.raises(ValueError, match="at most"):
        save_current_preset(h.controller, "One more")
    with pytest.raises(ValueError):
        rename_preset(h.controller, "custom:P1", "p2")


# ------------------------------------------------------------------------------------------ old profiles
OLD_ECO = {"shift_mode": "silent", "fan_mode": "silent", "cooler_boost": False, "curve": None}


def test_old_profiles_are_dropped_not_migrated(caplog):
    raw = {"profiles": {"Eco": OLD_ECO}, "auto_profile_ac": "Eco", "auto_profile_battery": "Eco",
           "temp_unit": "F"}
    with caplog.at_level(logging.INFO, logger="msi_laptop_control_center.presets"):
        out, dropped = drop_legacy_profiles(raw)
    assert out == {"temp_unit": "F"}
    assert dropped == ["profiles", "auto_profile_ac", "auto_profile_battery"]
    assert "not migrated" in caplog.text
    assert raw["profiles"] == {"Eco": OLD_ECO}                 # input untouched
    assert drop_legacy_profiles(out) == (out, [])
    s = _sanitize(raw)
    assert s["custom_presets"] == {} and s["auto_preset_ac"] == s["auto_preset_battery"] == ""
    assert "profiles" not in s and "auto_profile_ac" not in s


def test_settings_file_with_old_profiles_is_cleaned(config_dir, caplog):
    """Real user data: an old profile "Eco" used for both charger and battery."""
    config_dir.mkdir()
    path = config_dir / "settings.json"
    path.write_text(json.dumps({"profiles": {"Eco": OLD_ECO, "Game": {"shift_mode": "performance"}},
                                "auto_profile_ac": "Eco", "auto_profile_battery": "Eco",
                                "active_preset": "eco", "temp_unit": "F"}), encoding="utf-8")
    store = config.SettingsStore()
    with caplog.at_level(logging.INFO):
        s = store.load()
    assert "unknown key" not in caplog.text
    assert store.dropped_legacy == ["profiles", "auto_profile_ac", "auto_profile_battery"]
    assert s["custom_presets"] == {}
    assert s["auto_preset_ac"] == s["auto_preset_battery"] == ""
    assert (s["active_preset"], s["temp_unit"]) == ("eco", "F")
    on_disk = json.loads(path.read_text(encoding="utf-8"))       # rewritten right away without the old keys
    assert not any(k in on_disk for k in ("profiles", "auto_profile_ac", "auto_profile_battery"))
    again = config.SettingsStore()
    assert again.load() == s and again.dropped_legacy == []


def test_app_starts_with_old_profiles_and_shows_no_presets(config_dir):
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(json.dumps({"profiles": {"Eco": OLD_ECO},
                                                          "auto_profile_ac": "Eco"}), encoding="utf-8")
    seen = {}

    def on_ready(h):
        card = h.window.page("performance").presets_card
        seen["buttons"] = list(card.custom_buttons)
        seen["tray"] = [a.text() for a in h.tray.preset_menu.actions() if a.isVisible()]
        seen["auto"] = (h.controller.settings["auto_preset_ac"], h.controller.settings["auto_preset_battery"])

    assert appmod.main(["--mock", "--exit-after-ms", "150"], collector_factory=safe_collector,
                       show_error=lambda *a: pytest.fail(f"unexpected error dialog {a}"), on_ready=on_ready) == 0
    assert seen == {"buttons": [], "tray": ["Eco Plus", "Normal", "High", "Extreme"], "auto": ("", "")}


# ------------------------------------------------------------------------------------------ auto-switch
def _snap(plugged):
    return Snapshot(timestamp=time.time(), battery=BatteryStats(percent=50, plugged=plugged))


AUTO = {"custom_presets": {"AC": only_shift(ShiftMode.PERFORMANCE), "Batt": only_shift(ShiftMode.ECO)},
        "auto_preset_ac": "custom:AC", "auto_preset_battery": "custom:Batt"}


def test_auto_switch_on_power_edge(app, make_ui):
    h = make_ui(AUTO, windows=False)
    c = h.controller
    m = PresetManager(c, stable_s=0)
    c.set_shift_mode(ShiftMode.BALANCED)
    settle(app, c)
    c.inject_snapshot(_snap(False))          # first reading: baseline only
    c.inject_snapshot(_snap(None))           # unknown: ignored
    settle(app, c)
    assert h.backend.get_state().shift_mode is ShiftMode.BALANCED
    c.inject_snapshot(_snap(True))
    settle(app, c)
    assert h.backend.get_state().shift_mode is ShiftMode.PERFORMANCE
    assert c.settings["active_preset"] == "custom:AC"
    c.inject_snapshot(_snap(False))
    settle(app, c)
    assert h.backend.get_state().shift_mode is ShiftMode.ECO
    m.set_auto("high", "custom:nope")
    assert (c.settings["auto_preset_ac"], c.settings["auto_preset_battery"]) == ("high", "")
    assert not h.errors


def test_auto_switch_inactive_without_writes(app, make_ui):
    h = make_ui(AUTO)
    c = h.controller
    m = PresetManager(c, stable_s=0)   # keep a reference: the signal connection does not
    c.set_shift_mode(ShiftMode.SILENT)
    settle(app, c)
    c.set_setting("hw_writes_enabled", False)
    before = dict(h.tuning.values)
    c.inject_snapshot(_snap(False))
    c.inject_snapshot(_snap(True))
    settle(app, c)
    assert h.backend.get_state().shift_mode is ShiftMode.SILENT
    assert h.tuning.values == before and not h.errors and m.c is c


def test_auto_switch_is_debounced_and_never_at_startup(app, make_ui):
    h = make_ui(AUTO, windows=False)
    c = h.controller
    clock = FakeClock()
    m = PresetManager(c, stable_s=3.0, clock=clock)
    c.set_shift_mode(ShiftMode.BALANCED)
    settle(app, c)
    writes = len(h.backend.write_log)
    for _ in range(3):
        c.inject_snapshot(_snap(False))      # plugged state from the first reading on: baseline
    for _ in range(20):                      # flaps every second: never stable for 3 s
        clock.advance(1.0)
        c.inject_snapshot(_snap(True))
        clock.advance(1.0)
        c.inject_snapshot(_snap(False))
    settle(app, c)
    assert len(h.backend.write_log) == writes
    c.inject_snapshot(_snap(True))
    clock.advance(1.0)
    c.inject_snapshot(_snap(True))
    settle(app, c)
    assert len(h.backend.write_log) == writes
    clock.advance(2.5)
    c.inject_snapshot(_snap(True))
    settle(app, c)
    assert h.backend.get_state().shift_mode is ShiftMode.PERFORMANCE and len(h.backend.write_log) == writes + 1
    clock.advance(10)
    c.inject_snapshot(_snap(True))           # no repeat while the state is unchanged
    settle(app, c)
    assert len(h.backend.write_log) == writes + 1 and m.c is c


# ------------------------------------------------------------------------------------------ UI
def test_card_save_apply_menu_and_auto(app, make_ui):
    h = make_ui()
    c = h.controller
    card = h.window.page("performance").presets_card
    assert not card.custom_buttons and card.empty_label.isVisibleTo(card)
    assert not hasattr(h.window.page("performance"), "profiles_card")
    c.set_shift_mode(ShiftMode.SILENT)
    settle(app, c)

    card.ask_name = lambda *_: "Night"
    card.save_btn.click()
    assert list(card.custom_buttons) == ["custom:Night"]
    b = card.custom_buttons["custom:Night"]
    assert not card.empty_label.isVisibleTo(card)
    assert "MSI mode: Silent" in b.toolTip() and "Windows power plan:" in b.toolTip()
    assert b.menu_button is not None
    card.resize(900, 500)
    card.grab()                              # paints offscreen
    # Same name again is refused with an error toast
    card.save_btn.click()
    assert h.errors and "already exists" in h.errors[-1]
    h.errors.clear()

    apply_preset(c, "extreme", notify=False)
    settle(app, c)
    b.click()
    settle(app, c)
    assert c.settings["active_preset"] == "custom:Night" and b.isChecked()
    assert not card.buttons["extreme"].isChecked()
    assert h.backend.get_state().shift_mode is ShiftMode.SILENT
    assert "Last applied: Night" in card.status.text()

    # auto-switch combos list Off, built-ins, then custom presets
    assert [card.auto_ac.itemText(i) for i in range(card.auto_ac.count())] == [
        "Off", "Eco Plus", "Normal", "High", "Extreme", "Night"]
    card.auto_bat.setCurrentIndex(card.auto_bat.findData("custom:Night"))
    card.auto_ac.setCurrentIndex(card.auto_ac.findData("normal"))
    assert (c.settings["auto_preset_ac"], c.settings["auto_preset_battery"]) == ("normal", "custom:Night")

    menu = card.preset_menu("custom:Night")
    texts = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert texts == ["Apply", "Update from current", "Rename…", "Delete"]
    act = {a.text(): a for a in menu.actions()}

    card.ask_name = lambda *_: "Late night"
    act["Rename…"].trigger()
    assert list(card.custom_buttons) == ["custom:Late night"]
    assert c.settings["active_preset"] == c.settings["auto_preset_battery"] == "custom:Late night"
    assert card.auto_bat.currentData() == "custom:Late night"

    c.set_shift_mode(ShiftMode.PERFORMANCE)
    settle(app, c)
    card.confirm = lambda *_: True
    card.update_from_current("custom:Late night")
    assert c.settings["custom_presets"]["Late night"]["shift_mode"] == "performance"

    card.confirm = lambda *_: False
    card.delete("custom:Late night")         # cancelled
    assert "Late night" in c.settings["custom_presets"]
    card.confirm = lambda *_: True
    card.delete("custom:Late night")
    assert c.settings["custom_presets"] == {} and not card.custom_buttons
    assert c.settings["auto_preset_battery"] == "" and card.auto_bat.currentData() == ""
    assert "No preset applied yet." in card.status.text()
    assert not h.errors


def test_tray_lists_builtins_then_custom(app, make_ui):
    h = make_ui({"custom_presets": {"b-side": only_shift(ShiftMode.SILENT), "A-side": {}}})
    t = h.tray
    acts = t.preset_menu.actions()
    labels = ["---" if a.isSeparator() else a.text() for a in acts]
    assert labels == ["Eco Plus", "Normal", "High", "Extreme", "---", "A-side", "b-side"]
    t.preset_actions["custom:b-side"].trigger()
    settle(app, h.controller)
    assert h.controller.settings["active_preset"] == "custom:b-side"
    assert t.preset_actions["custom:b-side"].isChecked()
    assert h.backend.get_state().shift_mode is ShiftMode.SILENT
    save_current_preset(h.controller, "C-side")
    assert [a.text() for a in t.preset_menu.actions()][-1] == "C-side"
    delete_preset(h.controller, "custom:b-side")
    assert "custom:b-side" not in t.preset_actions
    assert [p.name for p in custom_presets(h.controller)] == ["A-side", "C-side"]


def test_tray_hides_separator_without_custom_presets(app, make_ui):
    h = make_ui()
    visible = [a.text() for a in h.tray.preset_menu.actions() if a.isVisible()]
    assert visible == ["Eco Plus", "Normal", "High", "Extreme"]
