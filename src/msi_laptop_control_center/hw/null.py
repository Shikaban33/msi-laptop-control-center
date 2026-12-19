"""`NullBackend`: telemetry-only fallback used when the real backend cannot be opened.

It touches nothing: no EC/WMI readings (fans/EC temperatures show as n/a), no controls, every
setter refuses. psutil/NVML telemetry still works through the collector.
"""
from __future__ import annotations

from .base import Backend, BackendError, Capabilities, FanCurve, FanMode, HwReadings, HwState, ShiftMode

_EMPTY = HwReadings()


class NullBackend(Backend):
    name = "none"

    def __init__(self, reason: str = "") -> None:
        self.reason = reason
        self._caps = Capabilities(model="Telemetry only (hardware interface unavailable)", shift_modes=(),
                                  fan_modes=(), has_cooler_boost=False, has_battery_threshold=False,
                                  has_webcam_toggle=False, has_fn_win_swap=False, curve_points=0,
                                  can_write=False)

    def open(self) -> None: ...

    def close(self) -> None: ...

    def capabilities(self) -> Capabilities:
        return self._caps

    def read(self) -> HwReadings:
        return _EMPTY

    def get_state(self) -> HwState:
        return HwState()

    def _refuse(self) -> None:
        raise BackendError("no hardware backend (telemetry-only mode)")

    def set_shift_mode(self, mode: ShiftMode) -> None:
        self._refuse()

    def set_fan_mode(self, mode: FanMode) -> None:
        self._refuse()

    def set_fan_curve(self, curve: FanCurve) -> None:
        self._refuse()

    def set_cooler_boost(self, on: bool) -> None:
        self._refuse()

    def set_battery_threshold(self, pct: int) -> None:
        self._refuse()
