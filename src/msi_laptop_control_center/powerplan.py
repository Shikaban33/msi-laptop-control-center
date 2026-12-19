"""Windows power plans (Control Panel > Power Options): list, read the active one, switch.

`WindowsPowerPlans` uses the documented powrprof.dll API through ctypes (no ``powercfg`` subprocess):
``PowerEnumerate`` / ``PowerReadFriendlyName`` / ``PowerGetActiveScheme`` / ``PowerSetActiveScheme``.
Switching the active plan is a normal per-user operation in Windows and needs no elevation.

`MockPowerPlans` keeps the plans in memory; it is used with the mock backend so demo runs and tests
never change the real system.
"""
from __future__ import annotations

import logging
import os
import sys
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# Well-known plan GUIDs (Windows built-ins).
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
HIGH_PERFORMANCE = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
POWER_SAVER = "a1841308-3540-4fab-bc81-82c43e8d0f3c"


@dataclass(frozen=True, slots=True)
class PowerPlan:
    guid: str   # lower-case canonical form, e.g. "381b4222-f694-41f0-9685-ff5bb260df2e"
    name: str


class PowerPlanError(RuntimeError):
    pass


class PowerPlans(ABC):
    """Power plan provider. Calls are fast local API calls; they run on the GUI thread."""

    name: str = "abstract"
    #: True when `open_settings()` can open the Windows Power Options window.
    can_open_settings: bool = False

    @abstractmethod
    def list(self) -> tuple[PowerPlan, ...]: ...

    @abstractmethod
    def active(self) -> str | None:
        """GUID of the active plan, or None if unknown."""

    @abstractmethod
    def set_active(self, guid: str) -> None:
        """Activate the plan; raises PowerPlanError on failure or an unknown GUID."""

    def open_settings(self) -> None:
        raise PowerPlanError("opening Power Options is not available")


class MockPowerPlans(PowerPlans):
    name = "mock"

    def __init__(self, plans: tuple[PowerPlan, ...] | None = None, active: str | None = None) -> None:
        self._plans = plans or (
            PowerPlan(BALANCED, "Balanced"),
            PowerPlan(HIGH_PERFORMANCE, "High performance"),
            PowerPlan(POWER_SAVER, "Power saver"),
        )
        self._active = active or self._plans[0].guid
        self.set_calls: list[str] = []

    def list(self) -> tuple[PowerPlan, ...]:
        return self._plans

    def active(self) -> str | None:
        return self._active

    def set_active(self, guid: str) -> None:
        guid = normalize_guid(guid)
        if guid not in {p.guid for p in self._plans}:
            raise PowerPlanError(f"unknown power plan {guid}")
        self.set_calls.append(guid)
        self._active = guid


def normalize_guid(guid: str) -> str:
    try:
        return str(uuid.UUID(str(guid).strip("{} ")))
    except ValueError as e:
        raise PowerPlanError(f"invalid power plan id {guid!r}") from e


# ---------------------------------------------------------------------------------------------- Windows
ERROR_SUCCESS = 0
ERROR_MORE_DATA = 234
ERROR_NO_MORE_ITEMS = 259
ACCESS_SCHEME = 16


def _guid_type() -> Any:
    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8)]

    return GUID


class WindowsPowerPlans(PowerPlans):
    name = "windows"
    can_open_settings = True

    def __init__(self, powrprof: Any = None, kernel32: Any = None) -> None:
        """`powrprof` / `kernel32` can be injected (tests); by default they are loaded lazily."""
        import ctypes
        self._ct = ctypes
        self._GUID = _guid_type()
        if powrprof is None:
            powrprof = ctypes.WinDLL("powrprof.dll")
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32.dll")
        self._pp = powrprof
        self._k32 = kernel32

    # -- GUID helpers
    def _to_guid(self, guid: str) -> Any:
        g = self._GUID()
        self._ct.memmove(self._ct.byref(g), uuid.UUID(normalize_guid(guid)).bytes_le, 16)
        return g

    def _from_guid(self, g: Any) -> str:
        return str(uuid.UUID(bytes_le=bytes(self._ct.string_at(self._ct.byref(g), 16))))

    # -- API
    def list(self) -> tuple[PowerPlan, ...]:
        ct = self._ct
        plans: list[PowerPlan] = []
        index = 0
        while index < 64:   # sanity bound
            g = self._GUID()
            size = ct.c_ulong(ct.sizeof(g))
            rc = self._pp.PowerEnumerate(None, None, None, ACCESS_SCHEME, index, ct.byref(g), ct.byref(size))
            if rc == ERROR_NO_MORE_ITEMS:
                break
            if rc != ERROR_SUCCESS:
                raise PowerPlanError(f"PowerEnumerate failed (error {rc})")
            guid = self._from_guid(g)
            plans.append(PowerPlan(guid, self._friendly_name(g) or guid))
            index += 1
        return tuple(plans)

    def _friendly_name(self, g: Any) -> str:
        ct = self._ct
        size = ct.c_ulong(0)
        rc = self._pp.PowerReadFriendlyName(None, ct.byref(g), None, None, None, ct.byref(size))
        if rc not in (ERROR_SUCCESS, ERROR_MORE_DATA) or size.value == 0:
            return ""
        buf = ct.create_string_buffer(size.value)
        rc = self._pp.PowerReadFriendlyName(None, ct.byref(g), None, None, buf, ct.byref(size))
        if rc != ERROR_SUCCESS:
            return ""
        return buf.raw[: size.value].decode("utf-16-le", errors="replace").rstrip("\x00")

    def active(self) -> str | None:
        ct = self._ct
        ptr = ct.POINTER(self._GUID)()
        rc = self._pp.PowerGetActiveScheme(None, ct.byref(ptr))
        if rc != ERROR_SUCCESS or not ptr:
            log.warning("PowerGetActiveScheme failed (error %s)", rc)
            return None
        try:
            return self._from_guid(ptr.contents)
        finally:
            self._k32.LocalFree(ptr)

    def set_active(self, guid: str) -> None:
        guid = normalize_guid(guid)
        if guid not in {p.guid for p in self.list()}:
            raise PowerPlanError(f"unknown power plan {guid}")
        g = self._to_guid(guid)
        rc = self._pp.PowerSetActiveScheme(None, self._ct.byref(g))
        if rc != ERROR_SUCCESS:
            raise PowerPlanError(f"PowerSetActiveScheme failed (error {rc})")
        log.info("Windows power plan set to %s", guid)

    def open_settings(self) -> None:
        import subprocess
        control = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "control.exe")
        try:
            subprocess.Popen([control, "/name", "Microsoft.PowerOptions"], close_fds=True)
        except OSError as e:
            raise PowerPlanError(f"could not open Power Options: {e}") from e


def create_power_plans(backend_name: str) -> PowerPlans | None:
    """Mock provider for the mock backend, the real Windows provider for the real backends ("msi", and
    "none" = telemetry-only fallback), None for anything else (test fakes) or when unavailable."""
    if backend_name == "mock":
        return MockPowerPlans()
    if backend_name not in ("msi", "none") or sys.platform != "win32":
        return None
    try:
        return WindowsPowerPlans()
    except OSError as e:
        log.warning("Windows power plan API unavailable: %s", e)
        return None
