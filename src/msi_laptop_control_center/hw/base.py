"""Hardware backend contract. Every backend (mock, MSI WMI, ...) implements `Backend`.

This file is the shared contract between the backend, telemetry, UI and integration layers.
Change it only with care: all other layers depend on these names.
"""
from __future__ import annotations

import enum
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


class ShiftMode(enum.Enum):
    """Performance / power profile (MSI 'User Scenario')."""
    ECO = "eco"              # Super Battery
    SILENT = "silent"
    BALANCED = "balanced"
    PERFORMANCE = "performance"  # Extreme Performance / Turbo


class FanMode(enum.Enum):
    AUTO = "auto"
    SILENT = "silent"
    BASIC = "basic"          # offset on top of auto curve
    ADVANCED = "advanced"    # user-defined curve


@dataclass(frozen=True, slots=True)
class FanCurvePoint:
    temp_c: int   # temperature threshold in Celsius
    speed_pct: int  # fan duty 0..150 (MSI allows >100 on some models; clamp per capabilities)


@dataclass(frozen=True, slots=True)
class FanCurve:
    cpu: tuple[FanCurvePoint, ...]
    gpu: tuple[FanCurvePoint, ...]


@dataclass(frozen=True, slots=True)
class Capabilities:
    model: str
    shift_modes: tuple[ShiftMode, ...]
    fan_modes: tuple[FanMode, ...]
    has_cooler_boost: bool
    has_battery_threshold: bool
    has_webcam_toggle: bool
    has_fn_win_swap: bool
    curve_points: int = 6          # MSI EC curves have 6 (or 7) points
    max_fan_pct: int = 150
    can_write: bool = False        # False => read-only backend


@dataclass(frozen=True, slots=True)
class HwReadings:
    """One fast read of the values the backend itself provides (EC/WMI). None = unavailable."""
    cpu_temp_c: float | None = None
    gpu_temp_c: float | None = None
    cpu_fan_rpm: int | None = None
    gpu_fan_rpm: int | None = None
    cpu_fan_pct: int | None = None
    gpu_fan_pct: int | None = None


@dataclass(slots=True)
class HwState:
    """Current controllable state."""
    shift_mode: ShiftMode | None = None
    fan_mode: FanMode | None = None
    cooler_boost: bool | None = None
    battery_threshold_pct: int | None = None   # 50..100, 100 = disabled
    webcam_enabled: bool | None = None
    fn_win_swapped: bool | None = None
    fan_curve: FanCurve | None = None
    extra: dict[str, object] = field(default_factory=dict)


class BackendError(RuntimeError):
    pass


class BackendAccessDenied(BackendError):
    """The firmware interface exists but this process may not use it (WMI WBEM_E_ACCESS_DENIED).

    Reading MSI_ACPI in root\\WMI requires administrator rights on standard Windows installs."""


#: HRESULT/SCODE values meaning "access denied" (WBEM_E_ACCESS_DENIED, E_ACCESSDENIED), signed and unsigned.
ACCESS_DENIED_CODES = frozenset({-2147217405, 0x80041003, -2147024891, 0x80070005})


def is_access_denied(exc: BaseException | None) -> bool:
    """True if `exc` (or anything in its cause/context chain) is an access-denied COM/WMI error.

    pywin32's ``com_error.args`` is ``(hresult, text, excepinfo, argerr)`` with the WMI SCODE in
    ``excepinfo[5]``; both are searched recursively, so the check needs no pywin32 import.
    """
    def has_code(obj: object, depth: int = 0) -> bool:
        if isinstance(obj, bool):
            return False
        if isinstance(obj, int):
            return obj in ACCESS_DENIED_CODES
        if isinstance(obj, (tuple, list)) and depth < 4:
            return any(has_code(x, depth + 1) for x in obj)
        return False

    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, (BackendAccessDenied, PermissionError)) or has_code(exc.args):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


class Backend(ABC):
    """All methods must be cheap and thread-safe. Writes MUST go through hw.safety."""

    name: str = "abstract"

    @abstractmethod
    def open(self) -> None: ...

    @abstractmethod
    def close(self) -> None:
        """Release resources. Real backends must restore firmware auto fan control if they changed it."""

    @abstractmethod
    def capabilities(self) -> Capabilities: ...

    @abstractmethod
    def read(self) -> HwReadings:
        """Fast sensor read, called by the telemetry poller (~1 Hz). Must not block > 50 ms."""

    @abstractmethod
    def get_state(self) -> HwState: ...

    @abstractmethod
    def set_shift_mode(self, mode: ShiftMode) -> None: ...

    @abstractmethod
    def set_fan_mode(self, mode: FanMode) -> None: ...

    @abstractmethod
    def set_fan_curve(self, curve: FanCurve) -> None: ...

    @abstractmethod
    def set_cooler_boost(self, on: bool) -> None: ...

    @abstractmethod
    def set_battery_threshold(self, pct: int) -> None: ...

    def set_webcam(self, on: bool) -> None:
        raise BackendError("not supported")

    def set_fn_win_swap(self, on: bool) -> None:
        raise BackendError("not supported")
