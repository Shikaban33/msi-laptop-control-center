"""Windows power plans (Control Panel > Power Options): list, read the active one, switch.

`WindowsPowerPlans` uses the documented powrprof.dll API through ctypes (no ``powercfg`` subprocess):
``PowerEnumerate`` / ``PowerReadFriendlyName`` / ``PowerGetActiveScheme`` / ``PowerSetActiveScheme``.
Switching the active plan is a normal per-user operation in Windows and needs no elevation.

Windows 11 "Power mode" (Settings > System > Power, the old battery slider) is a separate layer: an
*overlay* scheme applied on top of Balanced (or a plan derived from it). Overlays override EPP, the
heterogeneous (P/E-core) scheduling policies, core parking etc., but not boost mode or max processor
state. They are read/set with the undocumented powrprof exports ``PowerGetEffectiveOverlayScheme(GUID*)``
/ ``PowerGetActualOverlayScheme(GUID*)`` / ``PowerSetActiveOverlayScheme(GUID)`` (GUID passed *by value*,
as in the community tool AaronKelley/PowerMode: ``uint PowerSetActiveOverlayScheme(Guid)``).
``PowerSetActiveOverlayScheme`` sets the mode for the *current* power source only (like the Settings
page): the per-source choices are stored in the HKLM key
``SYSTEM/CurrentControlSet/Control/Power/User/PowerSchemes`` (values ``ActiveOverlayAcPowerScheme`` /
``ActiveOverlayDcPowerScheme``). Setting the other
source would mean writing that value (admin) or calling again after the source changes; this module
does neither.

`MockPowerPlans` keeps the plans in memory; it is used with the mock backend so demo runs and tests
never change the real system.
"""
from __future__ import annotations

import logging
import os
import sys
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

# Well-known plan GUIDs (Windows built-ins).
BALANCED = "381b4222-f694-41f0-9685-ff5bb260df2e"
HIGH_PERFORMANCE = "8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c"
POWER_SAVER = "a1841308-3540-4fab-bc81-82c43e8d0f3c"

# Windows 11 power mode overlay GUIDs (Settings > System > Power > Power mode).
OVERLAY_BEST_EFFICIENCY = "961cc777-2547-4f9d-8174-7d86181b8a7a"
OVERLAY_BALANCED = "00000000-0000-0000-0000-000000000000"
OVERLAY_BEST_PERFORMANCE = "ded574b5-45a0-4f42-8737-46345c09c238"
OVERLAY_NAMES: dict[str, str] = {
    OVERLAY_BEST_EFFICIENCY: "Best power efficiency",
    OVERLAY_BALANCED: "Balanced",
    OVERLAY_BEST_PERFORMANCE: "Best performance",
}


# Power plan names are chosen by any user (powercfg /changename): cap what the UI shows.
MAX_PLAN_NAME = 64


def elide_plan_name(name: str, limit: int = MAX_PLAN_NAME) -> str:
    """`name` cut to `limit` characters (ending in "…") when longer; unchanged otherwise."""
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


@dataclass(frozen=True, slots=True)
class PowerPlan:
    guid: str   # lower-case canonical form, e.g. "381b4222-f694-41f0-9685-ff5bb260df2e"
    name: str   # display name (Windows plans: elided to MAX_PLAN_NAME characters)
    full_name: str = field(default="", compare=False)   # untruncated name when `name` was elided

    @property
    def tooltip(self) -> str:
        """The untruncated name, for a tooltip next to the (possibly elided) display name."""
        return self.full_name or self.name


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

    #: True when the Windows 11 power mode overlay can be read and set.
    supports_overlay: bool = False
    #: True when `create_high_performance()` can (try to) add the High performance plan.
    can_create_plans: bool = False

    def create_high_performance(self) -> str:
        """Add Windows' built-in High performance plan (hidden on many laptops) to the plan list and
        return its GUID; raises PowerPlanError on failure or when unsupported."""
        raise PowerPlanError("creating power plans is not supported")

    def open_settings(self) -> None:
        raise PowerPlanError("opening Power Options is not available")

    def overlay(self) -> str | None:
        """GUID of the effective power mode overlay (see OVERLAY_NAMES), None if unknown/unsupported."""
        return None

    def set_overlay(self, guid: str) -> None:
        """Set the power mode overlay for the *current* power source (AC or battery); raises
        PowerPlanError on failure, an unknown GUID or when unsupported."""
        raise PowerPlanError("power mode is not supported")


def _check_overlay(guid: str) -> str:
    guid = normalize_guid(guid)
    if guid not in OVERLAY_NAMES:
        raise PowerPlanError(f"unknown power mode {guid}")
    return guid


class MockPowerPlans(PowerPlans):
    name = "mock"

    def __init__(self, plans: tuple[PowerPlan, ...] | None = None, active: str | None = None,
                 can_create: bool = True) -> None:
        self.can_create_plans = can_create
        self.create_calls = 0
        self._plans = plans or (
            PowerPlan(BALANCED, "Balanced"),
            PowerPlan(HIGH_PERFORMANCE, "High performance"),
            PowerPlan(POWER_SAVER, "Power saver"),
        )
        self._active = active or self._plans[0].guid
        self.set_calls: list[str] = []
        self._overlay = OVERLAY_BALANCED
        self.overlay_set_calls: list[str] = []

    supports_overlay = True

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

    def create_high_performance(self) -> str:
        if not self.can_create_plans:
            raise PowerPlanError("creating power plans is not supported")
        self.create_calls += 1
        if HIGH_PERFORMANCE not in {p.guid for p in self._plans}:
            self._plans = (*self._plans, PowerPlan(HIGH_PERFORMANCE, "High performance"))
        return HIGH_PERFORMANCE

    def overlay(self) -> str | None:
        return self._overlay

    def set_overlay(self, guid: str) -> None:
        guid = _check_overlay(guid)
        self.overlay_set_calls.append(guid)
        self._overlay = guid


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


def declare_local_free(kernel32: Any) -> None:
    """Pointer-sized prototype for ``LocalFree`` (the ctypes default int would truncate a 64-bit pointer)."""
    import ctypes
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p


def _guid_type() -> Any:
    import ctypes

    class GUID(ctypes.Structure):
        _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                    ("Data4", ctypes.c_ubyte * 8)]

    return GUID


class WindowsPowerPlans(PowerPlans):
    name = "windows"
    can_open_settings = True
    can_create_plans = True

    def __init__(self, powrprof: Any = None, kernel32: Any = None) -> None:
        """`powrprof` / `kernel32` can be injected (tests); by default they are loaded lazily."""
        import ctypes

        from .winpaths import load_system_dll
        self._ct = ctypes
        self._GUID = _guid_type()
        if powrprof is None:
            powrprof = load_system_dll("powrprof.dll")
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32.dll")
            declare_local_free(kernel32)
        self._pp = powrprof
        self._k32 = kernel32
        self._list_cache: tuple[float, tuple[PowerPlan, ...]] | None = None   # (monotonic time, plans)
        self.supports_overlay = self._setup_overlay()

    def _setup_overlay(self) -> bool:
        """Look up the undocumented overlay exports (Windows 10 1709+); False when any is missing."""
        ct = self._ct
        try:
            get = self._pp.PowerGetEffectiveOverlayScheme
            set_ = self._pp.PowerSetActiveOverlayScheme
        except AttributeError:
            return False
        if isinstance(set_, ct._CFuncPtr):   # real DLL (not a test fake): declare the prototypes
            get.argtypes = [ct.POINTER(self._GUID)]
            get.restype = ct.c_ulong
            set_.argtypes = [self._GUID]     # GUID passed by value (x64: hidden pointer, ctypes handles it)
            set_.restype = ct.c_ulong
        return True

    # -- GUID helpers
    def _to_guid(self, guid: str) -> Any:
        g = self._GUID()
        self._ct.memmove(self._ct.byref(g), uuid.UUID(normalize_guid(guid)).bytes_le, 16)
        return g

    def _from_guid(self, g: Any) -> str:
        return str(uuid.UUID(bytes_le=bytes(self._ct.string_at(self._ct.byref(g), 16))))

    #: How long (seconds) a `list()` result is reused. ``PowerEnumerate`` re-scans every scheme key in
    #: the registry on *each* index, so one listing can take 100+ ms on a machine with many (even
    #: invalid) leftover plans. The app often asks several times in a row (startup, window shown, page
    #: shown, plan switch + re-read); this only merges such bursts. The active plan is never cached.
    LIST_CACHE_S: float = 2.0

    # -- API
    def list(self) -> tuple[PowerPlan, ...]:
        now = time.monotonic()
        cached = self._list_cache
        if cached is not None and 0 <= now - cached[0] < self.LIST_CACHE_S:
            return cached[1]
        plans = self._enumerate()
        self._list_cache = (time.monotonic(), plans)
        return plans

    def _enumerate(self) -> tuple[PowerPlan, ...]:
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
            full = self._friendly_name(g) or guid
            short = elide_plan_name(full)
            plans.append(PowerPlan(guid, short, full if short != full else ""))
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
            # Not in the (possibly cached) list: enumerate again before rejecting, so a plan created
            # moments ago outside the app is still accepted.
            self._list_cache = None
            if guid not in {p.guid for p in self.list()}:
                raise PowerPlanError(f"unknown power plan {guid}")
        g = self._to_guid(guid)
        rc = self._pp.PowerSetActiveScheme(None, self._ct.byref(g))
        if rc != ERROR_SUCCESS:
            raise PowerPlanError(f"PowerSetActiveScheme failed (error {rc})")
        log.info("Windows power plan set to %s", guid)

    def create_high_performance(self) -> str:
        """``PowerDuplicateScheme`` from the built-in High performance template (like ``powercfg
        -duplicatescheme``), first under its standard GUID; if Windows refuses that, under a new GUID
        (the copy keeps the name "High performance", so presets find it by name afterwards)."""
        ct = self._ct
        src = self._to_guid(HIGH_PERFORMANCE)
        dest = self._to_guid(HIGH_PERFORMANCE)
        dest_ptr = ct.pointer(dest)
        rc = self._pp.PowerDuplicateScheme(None, ct.byref(src), ct.byref(dest_ptr))
        self._list_cache = None
        if rc == ERROR_SUCCESS:
            log.info("created the High performance power plan (%s)", HIGH_PERFORMANCE)
            return HIGH_PERFORMANCE
        log.info("PowerDuplicateScheme to the standard GUID failed (error %s); trying a new GUID", rc)
        new_ptr = ct.POINTER(self._GUID)()
        rc = self._pp.PowerDuplicateScheme(None, ct.byref(src), ct.byref(new_ptr))
        if rc != ERROR_SUCCESS or not new_ptr:
            raise PowerPlanError(f"could not create the High performance plan (error {rc})")
        try:
            guid = self._from_guid(new_ptr.contents)
        finally:
            self._k32.LocalFree(new_ptr)
        log.info("created a High performance power plan (%s)", guid)
        return guid

    def overlay(self) -> str | None:
        if not self.supports_overlay:
            return None
        g = self._GUID()
        try:
            rc = self._pp.PowerGetEffectiveOverlayScheme(self._ct.byref(g))
        except OSError as e:
            log.warning("PowerGetEffectiveOverlayScheme failed: %s", e)
            return None
        if rc != ERROR_SUCCESS:
            log.warning("PowerGetEffectiveOverlayScheme failed (error %s)", rc)
            return None
        return self._from_guid(g)

    def set_overlay(self, guid: str) -> None:
        if not self.supports_overlay:
            raise PowerPlanError("power mode is not supported on this Windows version")
        guid = _check_overlay(guid)
        try:
            rc = self._pp.PowerSetActiveOverlayScheme(self._to_guid(guid))   # GUID by value
        except OSError as e:
            raise PowerPlanError(f"PowerSetActiveOverlayScheme failed: {e}") from e
        if rc != ERROR_SUCCESS:
            raise PowerPlanError(f"PowerSetActiveOverlayScheme failed (error {rc})")
        log.info("Windows power mode set to %s (%s)", OVERLAY_NAMES[guid], guid)

    def open_settings(self) -> None:
        import subprocess

        from .winpaths import DEFAULT_SYSTEM_DIR, system_dir
        # System32 from the OS, not %SystemRoot% (user-writable via HKCU\Environment; we run elevated)
        control = os.path.join(system_dir() or DEFAULT_SYSTEM_DIR, "control.exe")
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
    except Exception as e:  # noqa: BLE001 - DLL or export missing after a Windows update: hide the controls
        log.warning("Windows power plan API unavailable: %s", e)
        return None
