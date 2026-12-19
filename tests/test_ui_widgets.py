"""UI widget tests (offscreen Qt, no backend)."""
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint, Qt  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center.hw import safety  # noqa: E402
from msi_laptop_control_center.hw.base import Capabilities, FanCurve, FanCurvePoint  # noqa: E402
from msi_laptop_control_center.hw.ec_map import KATANA_FACTORY_CURVE  # noqa: E402
from msi_laptop_control_center.ui import fmt  # noqa: E402
from msi_laptop_control_center.ui.widgets.fan_curve import PRESET_NAMES, FanCurveEditor, make_preset  # noqa: E402
from msi_laptop_control_center.ui.widgets.gauge import CircularGauge  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _caps(n: int, max_pct: int = 100) -> Capabilities:
    return Capabilities(model="t", shift_modes=(), fan_modes=(), has_cooler_boost=False, has_battery_threshold=False,
                        has_webcam_toggle=False, has_fn_win_swap=False, curve_points=n, max_fan_pct=max_pct,
                        can_write=True)


@pytest.mark.parametrize("n", range(1, 12))
@pytest.mark.parametrize("max_pct", [100, 150])
@pytest.mark.parametrize("name", PRESET_NAMES)
def test_presets_pass_safety(name, n, max_pct):
    pts = make_preset(name, n, max_pct)
    assert len(pts) == n
    safety.validate_curve(_caps(n, max_pct), FanCurve(pts, pts))


def test_factory_curve_passes_safety():
    safety.validate_curve(_caps(7), KATANA_FACTORY_CURVE)


def _editor(app, pts=KATANA_FACTORY_CURVE.cpu):
    e = FanCurveEditor("CPU", max_pct=100)
    e.resize(520, 320)
    e.set_points(pts)
    e.show()
    app.processEvents()
    return e


def test_move_point_snaps_and_keeps_shape(app):
    e = _editor(app)
    changes = []
    e.changed.connect(lambda: changes.append(1))
    assert e.move_point(3, 70.6, 90.4)
    pts = e.points()
    assert pts[3] == FanCurvePoint(71, 90)          # snapped to integers
    assert all(p.speed_pct >= 90 for p in pts[3:])  # later points were lifted
    temps = [p.temp_c for p in pts]
    assert temps == sorted(set(temps))              # strictly increasing
    # cannot pass the right neighbour
    e.move_point(3, 99, 90)
    assert e.points()[3].temp_c == e.points()[4].temp_c - 1
    # lowering pushes earlier points down
    e.move_point(2, e.points()[2].temp_c, 10)
    assert e.points()[0].speed_pct <= 10 and e.points()[1].speed_pct <= 10
    # first point's temperature is fixed
    e.move_point(0, 30, 5)
    assert e.points()[0].temp_c == 0
    assert len(changes) == 4
    assert not e.move_point(0, 0, 5)  # no-op -> no signal
    assert len(changes) == 4
    e.close()


def test_mouse_drag_point(app):
    e = _editor(app)
    start = e.point_pos(4)
    target_t, target_s = 78, 75
    target = e._map(target_t, target_s)  # noqa: SLF001 - data -> pixel mapping
    QTest.mousePress(e, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start.toPoint())
    QTest.mouseMove(e, target.toPoint())
    QTest.mouseRelease(e, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, target.toPoint())
    p = e.points()[4]
    assert abs(p.temp_c - target_t) <= 1 and abs(p.speed_pct - target_s) <= 1
    assert p.temp_c < e.points()[5].temp_c
    e.close()


def test_keyboard_nudge(app):
    e = _editor(app)
    e.setFocus()
    QTest.keyClick(e, Qt.Key.Key_Right)  # select point 1
    before = e.points()[1]
    QTest.keyClick(e, Qt.Key.Key_Up)
    assert e.points()[1].speed_pct == before.speed_pct + 1
    e.close()


def test_read_only_editor_ignores_mouse(app):
    e = _editor(app)
    e.set_editable(False)
    before = e.points()
    start = e.point_pos(4)
    QTest.mousePress(e, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start.toPoint())
    QTest.mouseMove(e, start.toPoint() + QPoint(0, -60))
    QTest.mouseRelease(e, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, start.toPoint())
    assert e.points() == before
    e.close()


def test_live_marker_only_repaints_on_change(app):
    e = _editor(app)
    e.set_live(55.2, 43)
    assert e.live() == (55, 43)
    e.set_live(54.9, 43.1)  # same after rounding
    assert e.live() == (55, 43)
    e.grab()  # paints without error, incl. live marker
    e.close()


def test_gauge_skips_redundant_updates(app):
    g = CircularGauge("CPU", 20, 100)
    g.resize(180, 180)
    assert g.set_value(60.0, "60 C")
    assert not g.set_value(60.0, "60 C")
    assert not g.set_value(60.01, "60 C")  # same arc quantum, same text
    assert g.set_value(None, fmt.NA)
    g.grab()


def test_fmt():
    assert fmt.temp(None) == fmt.NA
    assert fmt.temp(100, "F") == "212°F"
    assert fmt.rate(2048) == "2.0 KB/s"
    assert fmt.duration(3720) == "1 h 02 min"
    assert fmt.watts(-12.34, signed=True) == "-12.3 W"
