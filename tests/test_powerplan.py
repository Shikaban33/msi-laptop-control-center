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
