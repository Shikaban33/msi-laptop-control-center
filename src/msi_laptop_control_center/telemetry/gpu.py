"""NVIDIA GPU telemetry via NVML (ctypes), Optimus-aware.

Design
------
* `nvml.dll` is loaded lazily from absolute paths only (System32, then the legacy NVSMI folder),
  never from the CWD. No `nvidia-smi` subprocess, ever.
* Every NVML getter is optional: a function that is missing from the DLL or returns
  NVML_ERROR_NOT_SUPPORTED is disabled for the rest of the session (laptop GPUs often lack e.g.
  power readings). All results are `None` when unavailable. Output structs are preallocated.
* Optimus / hybrid graphics: NVML talks to the driver, and querying a GPU that is in runtime D3
  (powered off) brings it back to D0. `nvidia-smi` (an NVML client) is widely reported to wake the
  dGPU and, when looped at 1 Hz, keep it awake (~10 W on a laptop). So by default
  (`GpuPolicy.WHEN_ACTIVE`) we:
    1. ask Windows' PnP manager for the adapter's most recent device power state
       (`CM_Get_DevNode_PropertyW(DEVPKEY_Device_PowerData)`), which reads PnP bookkeeping and sends
       no request to the device; if it is D1..D3 we do not touch NVML at all;
    2. defer `nvmlInit` and device-handle acquisition until the dGPU is first seen awake;
    3. when the dGPU is awake but idle (<= 3 % utilisation for N polls), back off to a slow poll
       interval and release NVML (`nvmlShutdown`), so our own polling does not hold it in D0
       and the driver's idle timer can power it down.
  `GpuPolicy.ALWAYS` polls every tick (desktop-like behaviour); `GpuPolicy.OFF` never loads NVML.
  If the PnP probe is unavailable the power state is unknown. Because an NVML call would wake a
  sleeping dGPU, WHEN_ACTIVE then does NOT touch NVML at all (GPU temperature still comes from the
  EC). Pass `poll_when_unknown=True` to poll at most every `unknown_interval_s` instead.
"""
from __future__ import annotations

import ctypes
import enum
import logging
import os
import time
from collections.abc import Callable
from typing import Any

from .. import winpaths
from .snapshot import GpuStats

log = logging.getLogger(__name__)

NVML_SUCCESS = 0
NVML_ERROR_UNINITIALIZED = 1
NVML_ERROR_NOT_SUPPORTED = 3
NVML_ERROR_FUNCTION_NOT_FOUND = 13
NVML_ERROR_GPU_IS_LOST = 15
NVML_TEMPERATURE_GPU = 0
NVML_CLOCK_GRAPHICS = 0
NVML_CLOCK_MEM = 2
_MB = 1024.0 * 1024.0


class GpuPolicy(enum.Enum):
    OFF = "off"                  # never touch NVML
    WHEN_ACTIVE = "when_active"  # default: only query when the dGPU is already awake (Optimus-safe)
    ALWAYS = "always"            # query every tick (may keep an Optimus dGPU awake)


class _Utilization(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


class _Memory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]


def nvml_candidate_paths() -> list[str]:
    """System32\\nvml.dll, then Program Files\\NVIDIA Corporation\\NVSMI\\nvml.dll.

    The folders come from the OS (GetSystemDirectoryW / SHGetKnownFolderPath), never from environment
    variables: the elevated process inherits those from the user-writable HKCU\\Environment.
    """
    sysdir = winpaths.system_dir() or winpaths.DEFAULT_SYSTEM_DIR
    pf = winpaths.program_files_dir() or winpaths.DEFAULT_PROGRAM_FILES_DIR
    return [os.path.join(sysdir, "nvml.dll"), os.path.join(pf, "NVIDIA Corporation", "NVSMI", "nvml.dll")]


def _default_loader() -> Any | None:
    if os.name != "nt":
        return None
    for path in nvml_candidate_paths():
        if os.path.isfile(path):
            return ctypes.CDLL(path)
    return None


class NvmlLib:
    """Thin, failure-tolerant NVML wrapper for a single device (index 0 = the NVIDIA dGPU)."""

    def __init__(self, loader: Callable[[], Any | None] = _default_loader,
                 clock: Callable[[], float] = time.monotonic, retry_s: float = 60.0) -> None:
        self._loader = loader
        self._dll: Any | None = None
        self._load_failed = False      # permanent: DLL or mandatory entry point missing
        self._clock = clock
        self.retry_s = retry_s
        self._retry_at: float | None = None  # transient init failure (driver update/reset): retry later
        self._handle: ctypes.c_void_p | None = None
        self._disabled: set[str] = set()
        # preallocated outputs
        self._u = ctypes.c_uint(0)
        self._util = _Utilization()
        self._mem = _Memory()
        self._name = ctypes.create_string_buffer(96)

    @property
    def available(self) -> bool:
        return not self._load_failed

    @property
    def initialized(self) -> bool:
        return self._handle is not None

    def _fn(self, name: str) -> Any | None:
        if name in self._disabled or self._dll is None:
            return None
        fn = getattr(self._dll, name, None)
        if fn is None:
            self._disabled.add(name)
        return fn

    def init(self) -> bool:
        """Load the DLL (once), nvmlInit_v2 and get device 0. Returns True when a handle is ready."""
        if self._handle is not None:
            return True
        if self._load_failed:
            return False
        if self._dll is None:
            try:
                self._dll = self._loader()
            except Exception as exc:  # noqa: BLE001 - OSError, or anything a half-installed driver throws
                log.info("NVML not loadable: %r", exc)
                self._dll = None
            if self._dll is None:
                self._load_failed = True
                return False
        init = self._fn("nvmlInit_v2")
        get = self._fn("nvmlDeviceGetHandleByIndex_v2")
        if init is None or get is None:
            self._load_failed = True
            return False
        if self._retry_at is not None:
            if self._clock() < self._retry_at:
                return False
            self._retry_at = None
        # Runtime failures (driver being updated/reset, GPU lost) are transient: back off and retry
        # instead of disabling GPU telemetry for the rest of the session.
        if init() != NVML_SUCCESS:
            self._retry_at = self._clock() + self.retry_s
            return False
        handle = ctypes.c_void_p()
        if get(ctypes.c_uint(0), ctypes.byref(handle)) != NVML_SUCCESS:
            self._shutdown_raw()
            self._retry_at = self._clock() + self.retry_s
            return False
        self._handle = handle
        return True

    def shutdown(self) -> None:
        if self._handle is not None:
            self._handle = None
            self._shutdown_raw()

    def _shutdown_raw(self) -> None:
        fn = self._fn("nvmlShutdown")
        if fn is not None:
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass

    def _check(self, name: str, rc: int) -> bool:
        if rc == NVML_SUCCESS:
            return True
        if rc in (NVML_ERROR_NOT_SUPPORTED, NVML_ERROR_FUNCTION_NOT_FOUND):
            self._disabled.add(name)
        elif rc in (NVML_ERROR_GPU_IS_LOST, NVML_ERROR_UNINITIALIZED):
            self.shutdown()  # re-init on next poll
        return False

    def _uint(self, name: str, *args: Any) -> int | None:
        fn = self._fn(name)
        if fn is None or self._handle is None:
            return None
        if not self._check(name, fn(self._handle, *args, ctypes.byref(self._u))):
            return None
        return self._u.value

    # -- getters -------------------------------------------------------------------------------
    def name(self) -> str | None:
        fn = self._fn("nvmlDeviceGetName")
        if fn is None or self._handle is None:
            return None
        if not self._check("nvmlDeviceGetName", fn(self._handle, self._name, ctypes.c_uint(96))):
            return None
        return self._name.value.decode("utf-8", "replace") or None

    def utilization(self) -> int | None:
        fn = self._fn("nvmlDeviceGetUtilizationRates")
        if fn is None or self._handle is None:
            return None
        if not self._check("nvmlDeviceGetUtilizationRates", fn(self._handle, ctypes.byref(self._util))):
            return None
        return self._util.gpu

    def temperature(self) -> int | None:
        return self._uint("nvmlDeviceGetTemperature", ctypes.c_int(NVML_TEMPERATURE_GPU))

    def clock(self, kind: int) -> int | None:
        return self._uint("nvmlDeviceGetClockInfo", ctypes.c_int(kind))

    def memory(self) -> tuple[float, float] | None:
        """(used_mb, total_mb)"""
        fn = self._fn("nvmlDeviceGetMemoryInfo")
        if fn is None or self._handle is None:
            return None
        if not self._check("nvmlDeviceGetMemoryInfo", fn(self._handle, ctypes.byref(self._mem))):
            return None
        return self._mem.used / _MB, self._mem.total / _MB

    def power_w(self) -> float | None:
        mw = self._uint("nvmlDeviceGetPowerUsage")
        return None if mw is None else mw / 1000.0

    def power_limit_w(self) -> float | None:
        mw = self._uint("nvmlDeviceGetEnforcedPowerLimit")
        return None if mw is None else mw / 1000.0


# --- Windows PnP power-state probe ---------------------------------------------------------------

_DISPLAY_CLASS_GUID = "{4d36e968-e325-11ce-bfc1-08002be10318}"
_CM_GETIDLIST_FILTER_PRESENT = 0x100
_CM_GETIDLIST_FILTER_CLASS = 0x200
# DEVPKEY_Device_PowerData fmtid {a45c254e-df1c-4efd-8020-67d146a850e0} in GUID (bytes_le) layout; kept as a
# literal so this module does not need to import `uuid`.
_DEVPKEY_POWERDATA_FMTID_LE = bytes.fromhex("4e255ca41cdffd4e802067d146a850e0")
_DEVPKEY_POWERDATA_PID = 32
_POWER_DEVICE_D0 = 1


class _DEVPROPKEY(ctypes.Structure):
    _fields_ = [("fmtid", ctypes.c_ubyte * 16), ("pid", ctypes.c_ulong)]


class PnpPowerProbe:
    """Reports whether the NVIDIA display adapter is in D0 using PnP data (does not wake the GPU).

    Returns True (D0 / awake), False (D1..D3 / asleep) or None (unknown / unsupported).

    After a failure (no NVIDIA adapter present, e.g. disabled in Device Manager or mid driver update)
    it stays quiet and tries again every `retry_s` seconds, so a re-enabled dGPU is picked up.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic, retry_s: float = 60.0) -> None:
        self._cfg: Any | None = None
        self._devinst = ctypes.c_ulong(0)
        self._failed = os.name != "nt"
        self._clock = clock
        self.retry_s = retry_s
        self._retry_at: float | None = None   # None while _failed: permanent (off Windows)
        self._key = _DEVPROPKEY()
        ctypes.memmove(self._key.fmtid, _DEVPKEY_POWERDATA_FMTID_LE, 16)
        self._key.pid = _DEVPKEY_POWERDATA_PID
        self._ptype = ctypes.c_ulong(0)
        self._buf = (ctypes.c_ubyte * 64)()
        # CM_POWER_DATA.PD_MostRecentPowerState: little-endian DWORD at offset 4, read in place (no copy)
        self._state = ctypes.c_uint32.from_buffer(self._buf, 4)
        self._size = ctypes.c_ulong(0)
        self._misses = 0  # consecutive failed queries; give up after a few (setup enumerates devices)

    def _setup(self) -> bool:
        cfg = winpaths.load_system_dll("cfgmgr32.dll")
        flags = _CM_GETIDLIST_FILTER_CLASS | _CM_GETIDLIST_FILTER_PRESENT
        n = ctypes.c_ulong(0)
        if cfg.CM_Get_Device_ID_List_SizeW(ctypes.byref(n), _DISPLAY_CLASS_GUID, flags) != 0 or n.value == 0:
            return False
        buf = ctypes.create_unicode_buffer(n.value)
        if cfg.CM_Get_Device_ID_ListW(_DISPLAY_CLASS_GUID, buf, n, flags) != 0:
            return False
        ids = [s for s in buf[: n.value].split("\0") if s.upper().startswith("PCI\\VEN_10DE")]
        if not ids:
            return False
        if cfg.CM_Locate_DevNodeW(ctypes.byref(self._devinst), ids[0], 0) != 0:
            return False
        self._cfg = cfg
        return True

    def _give_up(self) -> None:
        self._failed = True
        self._cfg = None
        self._retry_at = self._clock() + self.retry_s

    def __call__(self) -> bool | None:
        if self._failed:
            if self._retry_at is None or self._clock() < self._retry_at:
                return None
            self._failed, self._retry_at, self._misses = False, None, 0
        try:
            if self._cfg is None and not self._setup():
                self._give_up()
                return None
            self._size.value = ctypes.sizeof(self._buf)
            rc = self._cfg.CM_Get_DevNode_PropertyW(self._devinst, ctypes.byref(self._key), ctypes.byref(self._ptype),
                                                    self._buf, ctypes.byref(self._size), 0)
            if rc != 0 or self._size.value < 8:
                self._cfg = None  # devnode may have been re-enumerated: locate again next time
                self._misses += 1
                if self._misses >= 5:
                    self._give_up()  # do not re-enumerate display devices on every tick
                return None
            self._misses = 0
            state = self._state.value  # CM_POWER_DATA.PD_MostRecentPowerState
            return None if state == 0 else state == _POWER_DEVICE_D0
        except Exception as exc:  # noqa: BLE001 - probe is optional
            log.info("PnP power probe unavailable: %r", exc)
            self._give_up()
            return None


# --- monitor -------------------------------------------------------------------------------------

class GpuMonitor:
    """Produces `GpuStats` per tick according to `GpuPolicy`. Not thread-safe; poller thread only."""

    def __init__(
        self,
        policy: GpuPolicy = GpuPolicy.WHEN_ACTIVE,
        nvml: NvmlLib | None = None,
        probe: Callable[[], bool | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
        idle_polls_before_backoff: int = 3,
        idle_interval_s: float = 15.0,
        unknown_interval_s: float = 10.0,
        static_period_s: float = 30.0,
        release_when_idle: bool = True,
        poll_when_unknown: bool = False,
        idle_usage_pct: float = 3.0,  # the awake dGPU idles at ~2 %, not 0 %
    ) -> None:
        self.policy = policy
        self.poll_when_unknown = poll_when_unknown
        self._policy_dirty = False
        self._nvml = nvml if nvml is not None else NvmlLib()
        self._probe = probe if probe is not None else PnpPowerProbe()
        self._clock = clock
        self.idle_polls_before_backoff = idle_polls_before_backoff
        self.idle_interval_s = idle_interval_s
        self.unknown_interval_s = unknown_interval_s
        self.static_period_s = static_period_s
        self.release_when_idle = release_when_idle
        self.idle_usage_pct = idle_usage_pct
        self._idle_streak = 0
        self._last_poll: float | None = None
        self._last: GpuStats = GpuStats()
        self._name: str | None = None
        self._vram_total: float | None = None
        self._limit: float | None = None
        self._limit_at: float | None = None
        self.nvml_polls = 0  # for diagnostics/tests

    def set_policy(self, policy: GpuPolicy) -> None:
        """Safe to call from any thread: NVML state is only touched by the poller thread in `read()`."""
        self.policy = policy
        self._policy_dirty = True

    def close(self) -> None:
        self._nvml.shutdown()

    def read(self) -> GpuStats:
        policy = self.policy  # read once: set_policy() may run on another thread
        if self._policy_dirty:
            self._policy_dirty = False
            self._idle_streak = 0
            self._last_poll = None
            if policy is GpuPolicy.OFF:
                self._nvml.shutdown()
        if policy is GpuPolicy.OFF:
            return GpuStats(name=self._name)
        now = self._clock()
        active: bool | None = None
        if policy is GpuPolicy.WHEN_ACTIVE:
            active = self._probe()
            if active is None and not self.poll_when_unknown:
                # Power state unknown: an NVML call could wake a sleeping dGPU, so stay away.
                self._idle_streak = 0
                self._last_poll = None
                return GpuStats(name=self._name, active=None, vram_total_mb=self._vram_total,
                                power_limit_w=self._limit)
            if active is False:
                self._idle_streak = 0
                self._last_poll = None
                return GpuStats(name=self._name, active=False, vram_total_mb=self._vram_total,
                                power_limit_w=self._limit)
            min_gap = 0.0
            if active is None:
                min_gap = self.unknown_interval_s
            if self._idle_streak >= self.idle_polls_before_backoff:
                min_gap = max(min_gap, self.idle_interval_s)
            if min_gap and self._last_poll is not None and now - self._last_poll < min_gap:
                return self._last
        stats = self._poll(now)
        if stats is None:
            return GpuStats(name=self._name, active=active)
        self._last = stats
        self._last_poll = now
        if policy is GpuPolicy.WHEN_ACTIVE:
            idle = stats.usage_pct is None or stats.usage_pct <= self.idle_usage_pct
            self._idle_streak = self._idle_streak + 1 if idle else 0
            if self.release_when_idle and self._idle_streak >= self.idle_polls_before_backoff:
                self._nvml.shutdown()  # let the driver power the dGPU down; re-init on next poll
        return stats

    def _poll(self, now: float) -> GpuStats | None:
        nv = self._nvml
        if not nv.init():
            return None
        self.nvml_polls += 1
        if self._name is None:
            self._name = nv.name()
        if self._limit_at is None or now - self._limit_at >= self.static_period_s:
            self._limit_at = now
            self._limit = nv.power_limit_w()
        mem = nv.memory()
        if mem is not None:
            self._vram_total = mem[1]
        util = nv.utilization()
        temp = nv.temperature()
        core = nv.clock(NVML_CLOCK_GRAPHICS)
        memclk = nv.clock(NVML_CLOCK_MEM)
        return GpuStats(
            name=self._name,
            active=True,  # NVML answered, so the dGPU is powered (D0)
            usage_pct=None if util is None else float(util),
            temp_c=None if temp is None else float(temp),
            core_clock_mhz=core,
            mem_clock_mhz=memclk,
            vram_used_mb=None if mem is None else mem[0],
            vram_total_mb=self._vram_total,
            power_w=nv.power_w(),
            power_limit_w=self._limit,
        )
