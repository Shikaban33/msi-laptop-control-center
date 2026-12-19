"""Windows power plan provider + UI tests. Fakes only: the real powrprof API is never called."""
import ctypes
import os
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center import ui  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.powerplan import (  # noqa: E402
    BALANCED,
    ERROR_NO_MORE_ITEMS,
    HIGH_PERFORMANCE,
    OVERLAY_BALANCED,
    OVERLAY_BEST_EFFICIENCY,
    OVERLAY_BEST_PERFORMANCE,
    OVERLAY_NAMES,
    MockPowerPlans,
    PowerPlan,
    PowerPlanError,
    WindowsPowerPlans,
    create_power_plans,
    normalize_guid,
)
from msi_laptop_control_center.ui.pages.performance import PerformancePage  # noqa: E402

from fakes import safe_collector  # noqa: E402

MEDIUM = "11111111-2222-3333-4444-555555555555"


# ------------------------------------------------------------------ provider
def test_normalize_guid():
    assert normalize_guid("{381B4222-F694-41F0-9685-FF5BB260DF2E}") == BALANCED
    with pytest.raises(PowerPlanError):
        normalize_guid("nope")


def test_mock_provider_switches_and_rejects_unknown():
    pp = MockPowerPlans()
    assert pp.active() == BALANCED
    pp.set_active(HIGH_PERFORMANCE.upper())
    assert pp.active() == HIGH_PERFORMANCE
    with pytest.raises(PowerPlanError):
        pp.set_active(MEDIUM)
    assert pp.active() == HIGH_PERFORMANCE


def test_create_power_plans_never_real_for_test_backends():
    assert isinstance(create_power_plans("mock"), MockPowerPlans)
    assert create_power_plans("fake") is None


class FakePowrProf:
    """Mimics powrprof.dll's out-parameter behaviour through the ctypes byref() objects it receives."""

    def __init__(self, plans: dict[str, str], active: str) -> None:
        self.plans = plans
        self.active = active
        self.set_calls: list[str] = []
        self._keep: list[object] = []

    @staticmethod
    def _guid(ref) -> str:
        return str(uuid.UUID(bytes_le=ctypes.string_at(ref, 16)))

    def PowerEnumerate(self, root, scheme, sub, flags, index, buf, size):  # noqa: N802
        guids = list(self.plans)
        if index >= len(guids):
            return ERROR_NO_MORE_ITEMS
        ctypes.memmove(buf, uuid.UUID(guids[index]).bytes_le, 16)
        return 0

    def PowerReadFriendlyName(self, root, scheme, sub, setting, buf, size):  # noqa: N802
        data = (self.plans[self._guid(scheme)] + "\0").encode("utf-16-le")
        if buf is None:
            size._obj.value = len(data)
            return 0
        ctypes.memmove(buf, data, len(data))
        size._obj.value = len(data)
        return 0

    def PowerGetActiveScheme(self, root, out):  # noqa: N802
        ptr = out._obj
        g = ptr._type_()
        ctypes.memmove(ctypes.byref(g), uuid.UUID(self.active).bytes_le, 16)
        self._keep.append(g)
        ptr.contents = g
        return 0

    def PowerSetActiveScheme(self, root, scheme):  # noqa: N802
        guid = self._guid(scheme)
        self.set_calls.append(guid)
        self.active = guid
        return 0


class FakeKernel32:
    def __init__(self) -> None:
        self.freed = 0

    def LocalFree(self, ptr):  # noqa: N802
        self.freed += 1


def test_windows_provider_with_fake_dll():
    dll = FakePowrProf({BALANCED: "Balanced", HIGH_PERFORMANCE: "Performance", MEDIUM: "Medium"}, BALANCED)
    k32 = FakeKernel32()
    pp = WindowsPowerPlans(powrprof=dll, kernel32=k32)
    assert pp.list() == (PowerPlan(BALANCED, "Balanced"), PowerPlan(HIGH_PERFORMANCE, "Performance"),
                         PowerPlan(MEDIUM, "Medium"))
    assert pp.active() == BALANCED
    assert k32.freed == 1
    pp.set_active(MEDIUM)
    assert dll.set_calls == [MEDIUM]
    assert pp.active() == MEDIUM
    with pytest.raises(PowerPlanError):
        pp.set_active("aaaaaaaa-0000-0000-0000-000000000000")
    assert dll.set_calls == [MEDIUM]


def test_windows_provider_list_cache_merges_bursts_only():
    """Listing scans every scheme key (slow with hundreds of leftover plans): bursts reuse one listing."""
    dll = FakePowrProf({BALANCED: "Balanced"}, BALANCED)
    scans = []
    enumerate_ = dll.PowerEnumerate
    dll.PowerEnumerate = lambda *a: (scans.append(a[4]) if a[4] == 0 else None, enumerate_(*a))[1]
    pp = WindowsPowerPlans(powrprof=dll, kernel32=FakeKernel32())
    assert pp.list() == pp.list() == (PowerPlan(BALANCED, "Balanced"),)
    assert len(scans) == 1
    # A plan created outside the app moments ago is still accepted: set_active re-lists before rejecting.
    dll.plans[MEDIUM] = "Medium"
    pp.set_active(MEDIUM)
    assert dll.set_calls == [MEDIUM] and len(scans) == 2
    assert PowerPlan(MEDIUM, "Medium") in pp.list() and len(scans) == 2
    # The cache expires: an old listing is never reused for long.
    pp._list_cache = (pp._list_cache[0] - pp.LIST_CACHE_S, pp._list_cache[1])
    pp.list()
    assert len(scans) == 3


class FakeOverlayPowrProf(FakePowrProf):
    """Adds the undocumented overlay exports. The setter receives the GUID struct by value."""

    def __init__(self, *a, overlay: str = OVERLAY_BEST_PERFORMANCE) -> None:
        super().__init__(*a)
        self.overlay = overlay
        self.overlay_calls: list[str] = []
        self.set_rc = 0

    def PowerGetEffectiveOverlayScheme(self, out):  # noqa: N802
        ctypes.memmove(out, uuid.UUID(self.overlay).bytes_le, 16)
        return 0

    def PowerSetActiveOverlayScheme(self, g):  # noqa: N802
        assert isinstance(g, ctypes.Structure)   # by value, not byref()
        guid = str(uuid.UUID(bytes_le=bytes(g)))
        self.overlay_calls.append(guid)
        if self.set_rc == 0:
            self.overlay = guid
        return self.set_rc


def test_windows_provider_overlay_with_fake_dll():
    dll = FakeOverlayPowrProf({BALANCED: "Balanced"}, BALANCED)
    pp = WindowsPowerPlans(powrprof=dll, kernel32=FakeKernel32())
    assert pp.supports_overlay
    assert pp.overlay() == OVERLAY_BEST_PERFORMANCE
    pp.set_overlay("{" + OVERLAY_BALANCED + "}")
    assert dll.overlay_calls == [OVERLAY_BALANCED]
    assert pp.overlay() == OVERLAY_BALANCED
    with pytest.raises(PowerPlanError, match="unknown power mode"):
        pp.set_overlay(MEDIUM)
    dll.set_rc = 87
    with pytest.raises(PowerPlanError, match="error 87"):
        pp.set_overlay(OVERLAY_BEST_EFFICIENCY)
    assert pp.overlay() == OVERLAY_BALANCED


def test_windows_provider_without_overlay_exports():
    pp = WindowsPowerPlans(powrprof=FakePowrProf({BALANCED: "Balanced"}, BALANCED), kernel32=FakeKernel32())
    assert not pp.supports_overlay
    assert pp.overlay() is None
    with pytest.raises(PowerPlanError):
        pp.set_overlay(OVERLAY_BALANCED)


def test_mock_provider_overlay():
    pp = MockPowerPlans()
    assert pp.supports_overlay and pp.overlay() == OVERLAY_BALANCED
    pp.set_overlay(OVERLAY_BEST_EFFICIENCY.upper())
    assert pp.overlay() == OVERLAY_BEST_EFFICIENCY and pp.overlay_set_calls == [OVERLAY_BEST_EFFICIENCY]
    with pytest.raises(PowerPlanError):
        pp.set_overlay(MEDIUM)
    assert set(OVERLAY_NAMES) == {OVERLAY_BEST_EFFICIENCY, OVERLAY_BALANCED, OVERLAY_BEST_PERFORMANCE}


def test_windows_provider_reports_api_errors():
    dll = FakePowrProf({BALANCED: "Balanced"}, BALANCED)
    dll.PowerSetActiveScheme = lambda root, scheme: 5
    pp = WindowsPowerPlans(powrprof=dll, kernel32=FakeKernel32())
    with pytest.raises(PowerPlanError, match="error 5"):
        pp.set_active(BALANCED)


# ------------------------------------------------------------------ UI
@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _build(app, settings, plans):
    backend = MockBackend(seed=3, auto_advance=False)
    backend.open()
    h = ui.build(backend, settings, collector_factory=safe_collector, power_plans=plans, poll=False)
    app.processEvents()
    return h


def _close(h):
    h.controller.shutdown()
    h.window.deleteLater()
    h.tray.hide()


def test_power_plan_card_switches_plan_even_when_writes_are_off(app):
    plans = MockPowerPlans()
    h = _build(app, {"hw_writes_enabled": False}, plans)
    try:
        page = h.window.page("performance")
        assert isinstance(page, PerformancePage)
        card = page.power_plan_card
        assert card is not None
        assert [b.text() for b in card.buttons.values()] == ["Balanced", "High performance", "Power saver"]
        assert card.buttons[BALANCED].isChecked()
        card.buttons[HIGH_PERFORMANCE].click()
        assert plans.set_calls == [HIGH_PERFORMANCE]
        assert card.buttons[HIGH_PERFORMANCE].isChecked()
        assert h.controller.active_power_plan == HIGH_PERFORMANCE
        # clicking the active plan again does nothing
        card.buttons[HIGH_PERFORMANCE].click()
        assert plans.set_calls == [HIGH_PERFORMANCE]
    finally:
        _close(h)


def test_power_plan_card_follows_external_changes_and_errors(app):
    plans = MockPowerPlans()
    h = _build(app, None, plans)
    errors: list[str] = []
    h.controller.error.connect(errors.append)
    try:
        card = h.window.page("performance").power_plan_card
        plans._active = HIGH_PERFORMANCE          # changed outside the app (e.g. Control Panel)
        h.window.page("performance").on_shown()
        assert card.buttons[HIGH_PERFORMANCE].isChecked()

        def fail(guid):
            raise PowerPlanError("denied")
        plans.set_active = fail
        card.buttons[BALANCED].click()
        assert errors == ["Power plan: denied"]
        assert card.buttons[HIGH_PERFORMANCE].isChecked()   # snapped back to the real state
    finally:
        _close(h)


def test_no_power_plan_card_without_provider(app):
    h = _build(app, None, None)
    try:
        assert h.window.page("performance").power_plan_card is None
    finally:
        _close(h)


def test_tray_power_plan_submenu(app):
    plans = MockPowerPlans()
    h = _build(app, None, plans)
    try:
        tray = h.tray
        assert tray.plan_menu is not None
        assert [a.text() for a in tray.plan_actions.values()] == ["Balanced", "High performance", "Power saver"]
        assert tray.plan_actions[BALANCED].isChecked()
        tray.plan_actions[HIGH_PERFORMANCE].trigger()
        assert plans.active() == HIGH_PERFORMANCE
        assert tray.plan_actions[HIGH_PERFORMANCE].isChecked()
        # the Performance page card follows the tray
        assert h.window.page("performance").power_plan_card.buttons[HIGH_PERFORMANCE].isChecked()
    finally:
        _close(h)


def test_power_mode_row_and_tuning_hint(app):
    plans = MockPowerPlans()
    h = _build(app, {"hw_writes_enabled": False}, plans)
    seen: list[object] = []
    errors: list[str] = []
    h.controller.power_overlay_changed.connect(seen.append)
    h.controller.error.connect(errors.append)
    try:
        assert h.controller.has_power_overlay
        assert h.controller.power_overlay == OVERLAY_BALANCED
        card = h.window.page("performance").power_plan_card
        assert [b.text() for b in card.overlay_buttons.values()] == [
            "Best power efficiency", "Balanced", "Best performance"]
        assert card.overlay_buttons[OVERLAY_BALANCED].isChecked()
        card.overlay_buttons[OVERLAY_BEST_PERFORMANCE].click()
        assert plans.overlay_set_calls == [OVERLAY_BEST_PERFORMANCE]
        assert h.controller.power_overlay == OVERLAY_BEST_PERFORMANCE
        assert seen[-1] == OVERLAY_BEST_PERFORMANCE
        tuning = getattr(h.window.page("performance"), "cpu_tuning_card", None)
        if tuning is not None:
            assert not tuning.overlay_hint.isHidden()
            assert "Best performance" in tuning.overlay_hint.text()
        # external change picked up when the page is shown
        plans._overlay = OVERLAY_BALANCED
        h.window.page("performance").on_shown()
        assert card.overlay_buttons[OVERLAY_BALANCED].isChecked()
        if tuning is not None:
            assert tuning.overlay_hint.isHidden()

        def fail(guid):
            raise PowerPlanError("denied")
        plans.set_overlay = fail
        card.overlay_buttons[OVERLAY_BEST_EFFICIENCY].click()
        assert errors == ["Power mode: denied"]
        assert card.overlay_buttons[OVERLAY_BALANCED].isChecked()   # snapped back
    finally:
        _close(h)


def test_tuning_card_overlay_hint_direct(app):
    from msi_laptop_control_center.ui.widgets.cpu_tuning_card import ProcessorTuningCard
    h = _build(app, None, MockPowerPlans())
    try:
        card = ProcessorTuningCard(h.controller)
        assert card.overlay_hint.isHidden()
        card.set_overlay(OVERLAY_BEST_EFFICIENCY)
        assert not card.overlay_hint.isHidden()
        assert card.overlay_hint.text().startswith("Windows power mode 'Best power efficiency' overrides")
        card.set_overlay(None)
        assert card.overlay_hint.isHidden()
        card.deleteLater()
    finally:
        _close(h)
