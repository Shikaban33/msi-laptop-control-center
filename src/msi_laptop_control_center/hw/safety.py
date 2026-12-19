"""Validation for every hardware write, plus the `guarded_write` decorator used by backends.

Every setter of every backend is wrapped with `guarded_write(validator)`: it refuses the call
when the backend is read-only, validates (and normalises) the value against the backend's
`Capabilities`, and turns any unexpected exception into a `BackendError`.
"""
from __future__ import annotations

import functools
from collections.abc import Callable
from typing import Any, TypeVar

from .base import Backend, BackendError, Capabilities, FanCurve, FanCurvePoint, FanMode, ShiftMode

TEMP_MIN_C = 0
TEMP_MAX_C = 100
HIGH_TEMP_C = 85          # at or above this temperature ...
HIGH_TEMP_MIN_PCT = 70    # ... the fan must run at least this fast
BATTERY_MIN_PCT = 50
BATTERY_MAX_PCT = 100     # 100 = threshold disabled


class SafetyError(BackendError):
    """A write was refused because the value is unsafe or unsupported."""


T = TypeVar("T")
Validator = Callable[[Capabilities, Any], Any]


def _int(value: object, what: str) -> int:
    # bool is an int subclass; refuse it so True never becomes "1 %".
    if isinstance(value, bool) or not isinstance(value, int):
        raise SafetyError(f"{what} must be an int, got {type(value).__name__}")
    return value


def validate_shift_mode(caps: Capabilities, mode: object) -> ShiftMode:
    if not isinstance(mode, ShiftMode):
        raise SafetyError(f"not a ShiftMode: {mode!r}")
    if mode not in caps.shift_modes:
        raise SafetyError(f"shift mode {mode.value} not supported on {caps.model}")
    return mode


def validate_fan_mode(caps: Capabilities, mode: object) -> FanMode:
    if not isinstance(mode, FanMode):
        raise SafetyError(f"not a FanMode: {mode!r}")
    if mode not in caps.fan_modes:
        raise SafetyError(f"fan mode {mode.value} not supported on {caps.model}")
    return mode


def validate_curve_points(caps: Capabilities, points: object, fan: str) -> tuple[FanCurvePoint, ...]:
    if not isinstance(points, (tuple, list)):
        raise SafetyError(f"{fan} curve must be a sequence of FanCurvePoint")
    pts = tuple(points)
    if len(pts) != caps.curve_points:
        raise SafetyError(f"{fan} curve needs exactly {caps.curve_points} points, got {len(pts)}")
    max_pct = caps.max_fan_pct
    floor = min(HIGH_TEMP_MIN_PCT, max_pct)
    prev: FanCurvePoint | None = None
    for i, p in enumerate(pts):
        if not isinstance(p, FanCurvePoint):
            raise SafetyError(f"{fan} point {i} is not a FanCurvePoint")
        t = _int(p.temp_c, f"{fan} point {i} temperature")
        s = _int(p.speed_pct, f"{fan} point {i} speed")
        if not TEMP_MIN_C <= t <= TEMP_MAX_C:
            raise SafetyError(f"{fan} point {i}: temperature {t} C outside {TEMP_MIN_C}..{TEMP_MAX_C}")
        if not 0 <= s <= max_pct:
            raise SafetyError(f"{fan} point {i}: speed {s}% outside 0..{max_pct}")
        if prev is not None:
            if t <= prev.temp_c:
                raise SafetyError(f"{fan} curve temperatures must strictly increase (point {i})")
            if s < prev.speed_pct:
                raise SafetyError(f"{fan} curve speeds must not decrease (point {i})")
        if t >= HIGH_TEMP_C and s < floor:
            raise SafetyError(f"{fan} point {i}: at {t} C the fan must run at least {floor}%")
        prev = p
    # Above the last threshold the EC holds the last speed, so it must cover high temperatures.
    if pts and pts[-1].speed_pct < floor:
        raise SafetyError(f"{fan} curve: last point must be at least {floor}% (covers >= {HIGH_TEMP_C} C)")
    # The EC steps (no interpolation): between two thresholds the lower point's speed applies. A
    # curve like (84 C, 0 %), (100 C, 70 %) passes every per-point check above but would leave the
    # fan off up to 99 C, so check the speed that is actually in effect at HIGH_TEMP_C.
    # (Point 0 has no threshold register on MSI ECs: its speed applies from 0 C.)
    effective = _effective_at_high_temp(pts)
    if pts and effective < floor:
        raise SafetyError(f"{fan} curve: only {effective}% in effect at {HIGH_TEMP_C} C, "
                          f"the fan must run at least {floor}% from {HIGH_TEMP_C} C up")
    # The last curve point is not verified to be used by the EC (the factory table's last point looks
    # unused, see hw/ec_map.py). Until it is, the floor must also hold without it: otherwise a curve
    # that is 0 % everywhere except its last point would pass, and the fans could stay off when hot.
    if len(pts) >= 2:
        if pts[-2].speed_pct < floor:
            raise SafetyError(f"{fan} curve: the second-to-last point must be at least {floor}% "
                              f"(the last point may be ignored by the EC)")
        effective = _effective_at_high_temp(pts[:-1])
        if effective < floor:
            raise SafetyError(f"{fan} curve: without the last point only {effective}% is in effect at "
                              f"{HIGH_TEMP_C} C; the fan must run at least {floor}% from {HIGH_TEMP_C} C up "
                              f"even if the EC ignores the last point")
    return pts


def _effective_at_high_temp(pts: tuple[FanCurvePoint, ...]) -> int:
    """Speed the EC applies at HIGH_TEMP_C: that of the last point whose threshold is <= HIGH_TEMP_C
    (point 0 has no threshold: it applies from 0 C)."""
    effective = pts[0].speed_pct if pts else 0
    for p in pts[1:]:
        if p.temp_c <= HIGH_TEMP_C:
            effective = p.speed_pct
    return effective


def validate_curve(caps: Capabilities, curve: object) -> FanCurve:
    if not isinstance(curve, FanCurve):
        raise SafetyError(f"not a FanCurve: {curve!r}")
    if caps.curve_points <= 0:
        raise SafetyError(f"fan curves not supported on {caps.model}")
    return FanCurve(
        cpu=validate_curve_points(caps, curve.cpu, "cpu"),
        gpu=validate_curve_points(caps, curve.gpu, "gpu"),
    )


def validate_battery_threshold(caps: Capabilities, pct: object) -> int:
    if not caps.has_battery_threshold:
        raise SafetyError(f"battery threshold not supported on {caps.model}")
    v = _int(pct, "battery threshold")
    if not BATTERY_MIN_PCT <= v <= BATTERY_MAX_PCT:
        raise SafetyError(f"battery threshold {v}% outside {BATTERY_MIN_PCT}..{BATTERY_MAX_PCT}")
    return v


def _bool(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise SafetyError(f"{what} must be a bool, got {type(value).__name__}")
    return value


def validate_cooler_boost(caps: Capabilities, on: object) -> bool:
    if not caps.has_cooler_boost:
        raise SafetyError(f"cooler boost not supported on {caps.model}")
    return _bool(on, "cooler boost")


def validate_webcam(caps: Capabilities, on: object) -> bool:
    if not caps.has_webcam_toggle:
        raise SafetyError(f"webcam toggle not supported on {caps.model}")
    return _bool(on, "webcam")


def validate_fn_win_swap(caps: Capabilities, on: object) -> bool:
    if not caps.has_fn_win_swap:
        raise SafetyError(f"Fn/Win swap not supported on {caps.model}")
    return _bool(on, "Fn/Win swap")


def guarded_write(validator: Validator) -> Callable[[Callable[[Any, Any], None]], Callable[[Any, Any], None]]:
    """Decorate a `Backend` setter `(self, value) -> None`.

    Order: refuse if `capabilities().can_write` is False -> validate/normalise the value ->
    call the setter. Any non-BackendError exception is wrapped in BackendError, so callers
    only ever need to catch BackendError.
    """
    def deco(fn: Callable[[Any, Any], None]) -> Callable[[Any, Any], None]:
        @functools.wraps(fn)
        def wrapper(self: Backend, value: Any) -> None:
            try:
                caps = self.capabilities()
            except BackendError:
                raise
            except Exception as e:  # noqa: BLE001 - never leak foreign exceptions
                raise BackendError(f"{fn.__name__}: cannot read capabilities: {e}") from e
            if not caps.can_write:
                raise SafetyError(f"{fn.__name__}: backend '{self.name}' is read-only")
            checked = validator(caps, value)
            try:
                fn(self, checked)
            except BackendError:
                raise
            except Exception as e:  # noqa: BLE001
                raise BackendError(f"{fn.__name__} failed: {e}") from e
        wrapper.__guarded_write__ = True  # type: ignore[attr-defined]
        return wrapper
    return deco
