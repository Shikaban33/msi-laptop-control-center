import pytest

from msi_laptop_control_center.hw import safety
from msi_laptop_control_center.hw.base import (
    Backend,
    BackendError,
    Capabilities,
    FanCurve,
    FanCurvePoint,
    FanMode,
    ShiftMode,
)
from msi_laptop_control_center.hw.ec_map import KATANA_15_B13V, capabilities_from_map
from msi_laptop_control_center.hw.safety import SafetyError

CAPS = capabilities_from_map(KATANA_15_B13V, can_write=True)
GOOD = KATANA_15_B13V.factory_curve


def pts(*pairs):
    return tuple(FanCurvePoint(t, s) for t, s in pairs)


def test_factory_curve_is_valid():
    assert safety.validate_curve(CAPS, GOOD) == GOOD


@pytest.mark.parametrize("cpu, msg", [
    (pts((0, 40), (50, 45), (60, 50), (70, 55), (80, 60), (90, 80)), "exactly 7"),
    (pts((0, 40), (50, 45), (50, 50), (70, 55), (75, 60), (80, 70), (90, 80)), "strictly increase"),
    (pts((0, 40), (50, 45), (60, 30), (70, 55), (75, 60), (80, 70), (90, 80)), "not decrease"),
    (pts((0, 40), (50, 45), (60, 50), (70, 55), (75, 60), (80, 70), (101, 80)), "outside"),
    (pts((0, 40), (50, 45), (60, 50), (70, 55), (75, 60), (80, 70), (90, 101)), "outside"),
    (pts((0, 40), (50, 45), (60, 50), (70, 55), (75, 60), (80, 65), (86, 69)), "at least 70"),
    (pts((0, 10), (20, 10), (30, 10), (40, 10), (50, 10), (60, 10), (70, 10)), "last point"),
    (pts((-1, 40), (50, 45), (60, 50), (70, 55), (75, 60), (80, 70), (90, 80)), "outside"),
])
def test_bad_curves_rejected(cpu, msg):
    with pytest.raises(SafetyError, match=msg):
        safety.validate_curve(CAPS, FanCurve(cpu=cpu, gpu=GOOD.gpu))


def test_curve_rejects_bool_and_float():
    bad = list(GOOD.cpu)
    bad[1] = FanCurvePoint(55, True)  # type: ignore[arg-type]
    with pytest.raises(SafetyError, match="int"):
        safety.validate_curve(CAPS, FanCurve(cpu=tuple(bad), gpu=GOOD.gpu))
    bad[1] = FanCurvePoint(55.5, 43)  # type: ignore[arg-type]
    with pytest.raises(SafetyError, match="int"):
        safety.validate_curve(CAPS, FanCurve(cpu=tuple(bad), gpu=GOOD.gpu))


def test_curve_type_checked():
    with pytest.raises(SafetyError):
        safety.validate_curve(CAPS, "nope")


@pytest.mark.parametrize("pct", [50, 60, 80, 100])
def test_battery_ok(pct):
    assert safety.validate_battery_threshold(CAPS, pct) == pct


@pytest.mark.parametrize("pct", [49, 101, 0, -5, True, 80.0, "80"])
def test_battery_bad(pct):
    with pytest.raises(SafetyError):
        safety.validate_battery_threshold(CAPS, pct)


def test_enum_membership():
    assert safety.validate_shift_mode(CAPS, ShiftMode.ECO) is ShiftMode.ECO
    with pytest.raises(SafetyError):
        safety.validate_shift_mode(CAPS, "eco")
    with pytest.raises(SafetyError, match="not supported"):
        safety.validate_fan_mode(CAPS, FanMode.BASIC)  # Katana map does not offer BASIC
    with pytest.raises(SafetyError):
        safety.validate_fan_mode(CAPS, ShiftMode.ECO)


def test_bool_validators():
    assert safety.validate_cooler_boost(CAPS, True) is True
    with pytest.raises(SafetyError):
        safety.validate_cooler_boost(CAPS, 1)
    with pytest.raises(SafetyError):
        safety.validate_webcam(CAPS, "on")


def test_unsupported_features_refused():
    caps = Capabilities(model="x", shift_modes=(), fan_modes=(), has_cooler_boost=False,
                        has_battery_threshold=False, has_webcam_toggle=False, has_fn_win_swap=False,
                        curve_points=0, can_write=True)
    with pytest.raises(SafetyError):
        safety.validate_cooler_boost(caps, True)
    with pytest.raises(SafetyError):
        safety.validate_battery_threshold(caps, 80)
    with pytest.raises(SafetyError):
        safety.validate_fn_win_swap(caps, True)
    with pytest.raises(SafetyError):
        safety.validate_curve(caps, GOOD)


class _Dummy(Backend):
    name = "dummy"

    def __init__(self, can_write: bool, boom: Exception | None = None):
        self.caps = capabilities_from_map(KATANA_15_B13V, can_write=can_write)
        self.boom = boom
        self.got = None

    def open(self): ...
    def close(self): ...
    def capabilities(self): return self.caps
    def read(self): ...
    def get_state(self): ...
    def set_shift_mode(self, mode): ...
    def set_fan_mode(self, mode): ...
    def set_fan_curve(self, curve): ...
    def set_cooler_boost(self, on): ...

    @safety.guarded_write(safety.validate_battery_threshold)
    def set_battery_threshold(self, pct):
        if self.boom:
            raise self.boom
        self.got = pct


def test_guarded_write_readonly():
    b = _Dummy(can_write=False)
    with pytest.raises(SafetyError, match="read-only"):
        b.set_battery_threshold(80)
    assert b.got is None


def test_guarded_write_validates_before_calling():
    b = _Dummy(can_write=True)
    with pytest.raises(SafetyError):
        b.set_battery_threshold(20)
    assert b.got is None
    b.set_battery_threshold(80)
    assert b.got == 80


def test_guarded_write_wraps_foreign_exceptions():
    b = _Dummy(can_write=True, boom=OSError("com died"))
    with pytest.raises(BackendError, match="com died"):
        b.set_battery_threshold(80)


def test_review_curve_with_fan_off_between_thresholds_is_rejected():
    """(84 C, 0 %) -> (100 C, 70 %) passed every per-point rule but leaves the fan off up to 99 C."""
    hole = pts((0, 0), (40, 0), (50, 0), (60, 0), (70, 0), (84, 0), (100, 70))
    with pytest.raises(SafetyError, match="in effect at 85"):
        safety.validate_curve(CAPS, FanCurve(cpu=hole, gpu=GOOD.gpu))
    ok = pts((0, 0), (40, 0), (50, 0), (60, 0), (70, 0), (85, 70), (100, 100))
    assert safety.validate_curve(CAPS, FanCurve(cpu=ok, gpu=GOOD.gpu)).cpu == ok


def test_floor_must_not_depend_on_the_unverified_last_point():
    """Security review: the last point may be ignored by the EC (factory table: "point 6 looks unused"),
    so 0 % everywhere except the last point must be refused even though the 85 C point says 70 %."""
    hostile = pts((0, 0), (20, 0), (30, 0), (40, 0), (50, 0), (60, 0), (85, 70))
    with pytest.raises(SafetyError, match="last point"):
        safety.validate_curve(CAPS, FanCurve(cpu=hostile, gpu=GOOD.gpu))
    with pytest.raises(SafetyError, match="last point"):
        safety.validate_curve(CAPS, FanCurve(cpu=GOOD.cpu, gpu=hostile))


def test_second_to_last_point_must_meet_the_floor():
    """The last point alone may not carry the floor, whether it sits at 85 C or above."""
    for curve in (pts((0, 30), (40, 35), (50, 40), (60, 45), (70, 50), (80, 60), (85, 100)),
                  pts((0, 30), (40, 35), (50, 40), (60, 45), (84, 50), (90, 70), (95, 100))):
        with pytest.raises(SafetyError, match="at least 70"):
            safety.validate_curve(CAPS, FanCurve(cpu=curve, gpu=GOOD.gpu))


def test_floor_without_last_point_accepts_normal_and_builtin_curves():
    from msi_laptop_control_center.presets import BUILTIN_PRESETS
    ok = pts((0, 40), (50, 45), (58, 52), (66, 62), (74, 75), (80, 88), (85, 100))
    assert safety.validate_curve(CAPS, FanCurve(cpu=ok, gpu=ok)).cpu == ok
    for p in BUILTIN_PRESETS:
        if p.curve is not None:
            safety.validate_curve(CAPS, p.curve)


def test_fan_editor_presets_still_pass_the_stricter_floor():
    import dataclasses

    from msi_laptop_control_center.ui.widgets.fan_curve import _PRESET_SPEEDS, make_preset
    for name in _PRESET_SPEEDS:
        for n in range(1, 12):
            for max_pct in (70, 100, 150):
                caps = dataclasses.replace(CAPS, curve_points=n, max_fan_pct=max_pct)
                safety.validate_curve_points(caps, make_preset(name, n, max_pct), "cpu")
