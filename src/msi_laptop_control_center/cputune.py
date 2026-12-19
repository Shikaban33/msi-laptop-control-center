"""CPU topology (P-cores / E-cores) and Windows processor power tuning.

Topology: `read_topology()` asks kernel32 ``GetLogicalProcessorInformationEx(RelationProcessorCore)`` and
parses the raw buffer with `struct` (`parse_core_buffer`). Each physical core reports its logical
processors and an *efficiency class*; on Intel hybrid CPUs the E-cores are class 0 and the P-cores the
highest class (1). `mock_topology()` mimics an i7-13620H (6 P-cores with 2 threads + 4 E-cores).

Processor tuning: a few documented settings of the active Windows power plan (Processor power management
subgroup), read with ``PowerReadACValueIndex``/``PowerReadDCValueIndex`` and written to both the charger
(AC) and battery (DC) values with ``PowerWrite*ValueIndex``, then applied with ``PowerSetActiveScheme``.
These are ordinary Windows power plan settings (like ``powercfg /setacvalueindex``), not firmware writes.

Setting keys are the powercfg aliases. ``PROCTHROTTLEMAX`` / ``PERFEPP`` are the base settings; on a hybrid
CPU the ``...1`` variants override them for efficiency class 1 (the P-cores), so the base values then
only apply to class 0 (the E-cores).
"""
from __future__ import annotations

import logging
import struct
import sys
import uuid
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

# ============================================================================================ topology
RELATION_PROCESSOR_CORE = 0
#: Largest GetLogicalProcessorInformationEx buffer accepted (a garbage size must not allocate gigabytes).
MAX_TOPOLOGY_BYTES = 1 << 20
LTP_PC_SMT = 0x1


@dataclass(frozen=True, slots=True)
class CpuCore:
    index: int                      # physical core number (in logical-processor order)
    efficiency_class: int           # higher = faster/hotter (P-cores); 0 = E-cores on hybrid CPUs
    logical: tuple[int, ...]        # logical processor numbers (psutil percpu order)


@dataclass(frozen=True, slots=True)
class CpuTopology:
    cores: tuple[CpuCore, ...]
    source: str = "windows"         # "windows" | "mock" | "fallback"

    @property
    def logical_count(self) -> int:
        return sum(len(c.logical) for c in self.cores)

    @property
    def classes(self) -> tuple[int, ...]:
        return tuple(sorted({c.efficiency_class for c in self.cores}))

    @property
    def hybrid(self) -> bool:
        return len(self.classes) > 1

    def is_performance(self, core: CpuCore) -> bool:
        """True for P-cores (the highest efficiency class). Always True on non-hybrid CPUs."""
        return core.efficiency_class == max(self.classes)

    def p_cores(self) -> tuple[CpuCore, ...]:
        return tuple(c for c in self.cores if self.is_performance(c))

    def e_cores(self) -> tuple[CpuCore, ...]:
        return tuple(c for c in self.cores if not self.is_performance(c))

    def describe(self) -> str:
        if not self.cores:
            return ""
        n = self.logical_count
        if self.hybrid:
            return f"{len(self.p_cores())}P + {len(self.e_cores())}E cores · {n} threads"
        return f"{len(self.cores)} cores · {n} threads"


def parse_core_buffer(buf: bytes, pointer_size: int | None = None) -> CpuTopology:
    """Parse a ``SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX`` array (RelationProcessorCore entries).

    Layout: DWORD Relationship, DWORD Size, then PROCESSOR_RELATIONSHIP: BYTE Flags, BYTE EfficiencyClass,
    BYTE Reserved[20], WORD GroupCount, GROUP_AFFINITY GroupMask[GroupCount] at offset 32
    (GROUP_AFFINITY = KAFFINITY Mask (pointer sized), WORD Group, WORD Reserved[3]).
    Logical numbers are ``group * 64 + bit`` (one group on any laptop CPU)."""
    ps = pointer_size or struct.calcsize("P")
    mask_fmt = "<Q" if ps == 8 else "<I"
    aff_size = ps + 8
    found: list[tuple[int, tuple[int, ...]]] = []
    off = 0
    while off + 8 <= len(buf):
        rel, size = struct.unpack_from("<II", buf, off)
        if size < 8 or off + size > len(buf):
            break
        if rel == RELATION_PROCESSOR_CORE and size >= 32:
            eff = buf[off + 9]
            (group_count,) = struct.unpack_from("<H", buf, off + 30)
            logical: list[int] = []
            for g in range(group_count):
                at = off + 32 + g * aff_size
                if at + aff_size > off + size:
                    break
                (mask,) = struct.unpack_from(mask_fmt, buf, at)
                (group,) = struct.unpack_from("<H", buf, at + ps)
                logical.extend(group * 64 + bit for bit in range(ps * 8) if mask >> bit & 1)
            if logical:
                found.append((eff, tuple(sorted(logical))))
        off += size
    found.sort(key=lambda t: t[1][0])
    return CpuTopology(tuple(CpuCore(i, eff, lp) for i, (eff, lp) in enumerate(found)))


def read_topology(kernel32: Any = None) -> CpuTopology | None:
    """Read the core topology from Windows (read-only). None if the API is unavailable or fails."""
    import ctypes
    try:
        k32 = kernel32 if kernel32 is not None else ctypes.WinDLL("kernel32.dll")
        length = ctypes.c_ulong(0)
        k32.GetLogicalProcessorInformationEx(RELATION_PROCESSOR_CORE, None, ctypes.byref(length))
        if length.value == 0 or length.value > MAX_TOPOLOGY_BYTES:
            if length.value:
                log.warning("CPU topology: implausible buffer size %d", length.value)
            return None
        buf = ctypes.create_string_buffer(length.value)
        if not k32.GetLogicalProcessorInformationEx(RELATION_PROCESSOR_CORE, buf, ctypes.byref(length)):
            return None
        topo = parse_core_buffer(buf.raw[: min(length.value, len(buf))])
    except Exception as e:  # noqa: BLE001 - optional (dashboard layout only): never stop the app
        log.warning("CPU topology unavailable: %s", e)
        return None
    return topo if topo.cores else None


def mock_topology() -> CpuTopology:
    """i7-13620H-like: 6 P-cores with Hyper-Threading (logical 0-11) + 4 E-cores (logical 12-15)."""
    cores = [CpuCore(i, 1, (2 * i, 2 * i + 1)) for i in range(6)]
    cores += [CpuCore(6 + i, 0, (12 + i,)) for i in range(4)]
    return CpuTopology(tuple(cores), source="mock")


def fallback_topology(logical_count: int) -> CpuTopology:
    """All logical processors as single-thread cores of one class (used when Windows can't tell)."""
    return CpuTopology(tuple(CpuCore(i, 0, (i,)) for i in range(max(0, logical_count))), source="fallback")


def create_cpu_topology(backend_name: str) -> CpuTopology | None:
    """Mock topology for the mock backend, the real one (or a flat fallback) for the real backends,
    None for anything else (test fakes)."""
    if backend_name == "mock":
        return mock_topology()
    if backend_name not in ("msi", "none"):
        return None
    topo = read_topology() if sys.platform == "win32" else None
    if topo is None:
        import os
        topo = fallback_topology(os.cpu_count() or 0)
    return topo


# ============================================================================== processor settings
SUB_PROCESSOR = "54533251-82be-4824-96c1-47b60b740d00"

#: powercfg alias -> setting GUID (all in SUB_PROCESSOR)
SETTINGS: dict[str, str] = {
    "PERFBOOSTMODE": "be337238-0d82-4146-a960-4f3749d470c7",
    "PROCTHROTTLEMAX": "bc5038f7-23e0-4960-96da-33abaf5935ec",     # class 0 (E-cores on hybrid CPUs)
    "PROCTHROTTLEMAX1": "bc5038f7-23e0-4960-96da-33abaf5935ed",    # class 1 (P-cores)
    "PERFEPP": "36687f9e-e3a5-4dbf-b1dc-15eb381c6863",
    "PERFEPP1": "36687f9e-e3a5-4dbf-b1dc-15eb381c6864",
    "SCHEDPOLICY": "93b8b6dc-0698-4d1c-9ee4-0644e900c85d",
    "SHORTSCHEDPOLICY": "bae08b81-2d5e-4688-ad6a-13243356654b",
}

# PERFBOOSTMODE values
BOOST_DISABLED, BOOST_ENABLED, BOOST_AGGRESSIVE, BOOST_EFFICIENT, BOOST_EFFICIENT_AGGRESSIVE = 0, 1, 2, 3, 4
# SCHEDPOLICY / SHORTSCHEDPOLICY values
SCHED_ALL, SCHED_PERFORMANT, SCHED_PREFER_PERFORMANT, SCHED_EFFICIENT, SCHED_PREFER_EFFICIENT, SCHED_AUTO = range(6)

#: Allowed range per setting (inclusive), used to validate writes and stored backups.
RANGES: dict[str, tuple[int, int]] = {
    "PERFBOOSTMODE": (0, 6),
    "PROCTHROTTLEMAX": (0, 100),
    "PROCTHROTTLEMAX1": (0, 100),
    "PERFEPP": (0, 100),
    "PERFEPP1": (0, 100),
    "SCHEDPOLICY": (0, 5),
    "SHORTSCHEDPOLICY": (0, 5),
}

#: alias -> (AC value, DC value)
Values = dict[str, tuple[int, int]]


class CpuTuningError(RuntimeError):
    pass


def _check_value(key: str, value: Any) -> int:
    if key not in SETTINGS:
        raise CpuTuningError(f"unknown processor setting {key!r}")
    lo, hi = RANGES[key]
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise CpuTuningError(f"{key}: value {value!r} out of range {lo}-{hi}")
    return value


def _normalize_writes(values: Mapping[str, int | tuple[int, int] | list[int]]) -> Values:
    """`int` -> same value for AC and DC; `(ac, dc)` tuples/lists are kept as is (restore)."""
    out: Values = {}
    for key, v in values.items():
        if isinstance(v, (tuple, list)):
            if len(v) != 2:
                raise CpuTuningError(f"{key}: expected (charger, battery) values, got {v!r}")
            out[key] = (_check_value(key, v[0]), _check_value(key, v[1]))
        else:
            iv = _check_value(key, v)
            out[key] = (iv, iv)
    return out


#: Saved original values per power plan: {scheme GUID (lower case): {alias: [ac, dc]}}
Backup = dict[str, dict[str, list[int]]]


def normalize_scheme(scheme: Any) -> str | None:
    """Canonical (lower case, hyphenated) form of a power scheme GUID string, None if it is not one."""
    if not isinstance(scheme, str):
        return None
    try:
        return str(uuid.UUID(scheme))
    except ValueError:
        return None


def _sanitize_entry(raw: Any) -> dict[str, list[int]]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[int]] = {}
    for key, v in raw.items():
        if key not in SETTINGS or not isinstance(v, (list, tuple)) or len(v) != 2:
            continue
        try:
            out[key] = [_check_value(key, v[0]), _check_value(key, v[1])]
        except CpuTuningError:
            continue
    return out


def sanitize_backup(raw: Any) -> Backup:
    """Keep only well-formed ``{scheme_guid: {alias: [ac, dc]}}`` entries (settings content is untrusted).

    The old flat ``{alias: [ac, dc]}`` format did not record which power plan it came from, so it cannot be
    restored safely: it is dropped (with a log line)."""
    if not isinstance(raw, dict):
        return {}
    out: Backup = {}
    legacy = False
    for scheme, entry in raw.items():
        if scheme in SETTINGS:
            legacy = True
            continue
        key = normalize_scheme(scheme)
        clean = _sanitize_entry(entry)
        if key is not None and clean:
            out[key] = clean
    if legacy:
        log.warning("cpu_tuning_backup: dropped an old-format backup that is not tied to a power plan")
    return out


class ProcessorTuning(ABC):
    """Processor settings of a power plan (the active one by default). Fast local calls; they run on the
    GUI thread. Callers that read and then write capture `active_scheme()` once and pass it to both calls,
    so a plan switch in between cannot redirect the writes to another plan."""

    name: str = "abstract"

    @abstractmethod
    def active_scheme(self) -> str:
        """GUID (lower case) of the active power plan. Raises CpuTuningError."""

    @abstractmethod
    def read(self, scheme: str | None = None) -> Values:
        """Current (AC, DC) values of the settings present on this system, of `scheme` (default: the
        active plan)."""

    @abstractmethod
    def write(self, values: Mapping[str, int | tuple[int, int] | list[int]], scheme: str | None = None) -> None:
        """Write the values (int = both AC and DC) to `scheme` (default: the active plan) and re-apply it
        if it is (still) the active plan. Settings that are not present are skipped. Raises CpuTuningError."""


MOCK_SCHEME = "381b4222-f694-41f0-9685-ff5bb260df2e"   # "Balanced"


class MockProcessorTuning(ProcessorTuning):
    """In-memory settings per plan, initialised like the target laptop (E-cores capped at 30 %)."""

    name = "mock"

    def __init__(self, values: Values | None = None, scheme: str = MOCK_SCHEME) -> None:
        self.active = scheme
        self.schemes: dict[str, Values] = {scheme: dict(values) if values is not None else {
            "PERFBOOSTMODE": (2, 2),
            "PROCTHROTTLEMAX": (30, 30),
            "PROCTHROTTLEMAX1": (100, 100),
            "PERFEPP": (45, 60),
            "PERFEPP1": (45, 60),
            "SCHEDPOLICY": (5, 5),
            "SHORTSCHEDPOLICY": (5, 5),
        }}
        self.write_calls: list[Values] = []

    @property
    def values(self) -> Values:
        """Settings of the active plan."""
        return self.schemes[self.active]

    def switch(self, scheme: str, values: Values | None = None) -> None:
        """Activate another plan (new plans start as a copy of the current values unless given)."""
        self.schemes.setdefault(scheme, dict(values) if values is not None else dict(self.values))
        self.active = scheme

    def active_scheme(self) -> str:
        return self.active

    def read(self, scheme: str | None = None) -> Values:
        return dict(self.schemes[scheme or self.active])

    def write(self, values: Mapping[str, int | tuple[int, int] | list[int]], scheme: str | None = None) -> None:
        target = self.schemes[scheme or self.active]
        w = {k: v for k, v in _normalize_writes(values).items() if k in target}
        self.write_calls.append(w)
        target.update(w)


# ---------------------------------------------------------------------------------------- Windows
ERROR_SUCCESS = 0
ERROR_FILE_NOT_FOUND = 2
ERROR_ACCESS_DENIED = 5


def _error_text(op: str, rc: int) -> str:
    if rc == ERROR_ACCESS_DENIED:
        return f"{op}: access denied. Administrator rights are needed to change processor power settings."
    return f"{op} failed (error {rc})"


class WindowsProcessorTuning(ProcessorTuning):
    name = "windows"

    def __init__(self, powrprof: Any = None, kernel32: Any = None) -> None:
        """`powrprof` / `kernel32` can be injected (tests); by default they are loaded lazily."""
        import ctypes

        from .powerplan import _guid_type, declare_local_free
        from .winpaths import load_system_dll
        self._ct = ctypes
        self._GUID = _guid_type()
        self._pp = powrprof if powrprof is not None else load_system_dll("powrprof.dll")
        if kernel32 is None:
            kernel32 = ctypes.WinDLL("kernel32.dll")
            declare_local_free(kernel32)
        self._k32 = kernel32
        self._sub = self._to_guid(SUB_PROCESSOR)
        self._guids = {k: self._to_guid(g) for k, g in SETTINGS.items()}

    def _to_guid(self, guid: str) -> Any:
        g = self._GUID()
        self._ct.memmove(self._ct.byref(g), uuid.UUID(guid).bytes_le, 16)
        return g

    def active_scheme(self) -> str:
        ct = self._ct
        ptr = ct.POINTER(self._GUID)()
        rc = self._pp.PowerGetActiveScheme(None, ct.byref(ptr))
        if rc != ERROR_SUCCESS or not ptr:
            raise CpuTuningError(_error_text("PowerGetActiveScheme", rc))
        try:
            return str(uuid.UUID(bytes_le=ct.string_at(ct.byref(ptr.contents), 16)))
        finally:
            self._k32.LocalFree(ptr)

    def _scheme_guid(self, scheme: str | None) -> tuple[str, Any]:
        name = normalize_scheme(scheme if scheme is not None else self.active_scheme())
        if name is None:
            raise CpuTuningError(f"invalid power scheme {scheme!r}")
        return name, self._to_guid(name)

    def read(self, scheme: str | None = None) -> Values:
        out: Values = {}
        for key, (ac, dc) in self._read_present(scheme).items():
            lo, hi = RANGES[key]
            if lo <= ac <= hi and lo <= dc <= hi:
                out[key] = (ac, dc)
            else:
                log.warning("processor setting %s has an out-of-range value (%s, %s); not shown", key, ac, dc)
        return out

    def _read_present(self, scheme: str | None = None) -> Values:
        """Raw (AC, DC) values of every setting Windows answers for. A setting answering with an
        unexpected error code is skipped (logged); only access denied fails the whole read."""
        ct = self._ct
        _name, scheme_g = self._scheme_guid(scheme)
        out: Values = {}
        for key, sg in self._guids.items():
            ac, dc = ct.c_ulong(0), ct.c_ulong(0)
            rc1 = self._pp.PowerReadACValueIndex(None, ct.byref(scheme_g), ct.byref(self._sub), ct.byref(sg),
                                                 ct.byref(ac))
            rc2 = self._pp.PowerReadDCValueIndex(None, ct.byref(scheme_g), ct.byref(self._sub), ct.byref(sg),
                                                 ct.byref(dc))
            if rc1 == ERROR_FILE_NOT_FOUND or rc2 == ERROR_FILE_NOT_FOUND:
                continue   # setting not present on this system
            if ERROR_ACCESS_DENIED in (rc1, rc2):
                raise CpuTuningError(_error_text(f"reading {key}", ERROR_ACCESS_DENIED))
            if rc1 != ERROR_SUCCESS or rc2 != ERROR_SUCCESS:
                log.warning("%s; setting skipped", _error_text(f"reading {key}", rc1 or rc2))
                continue
            out[key] = (int(ac.value), int(dc.value))
        return out

    def write(self, values: Mapping[str, int | tuple[int, int] | list[int]], scheme: str | None = None) -> None:
        ct = self._ct
        writes = _normalize_writes(values)
        name, scheme_g = self._scheme_guid(scheme)      # captured once: every write goes to this plan
        present = self._read_present(name)
        written = False
        error: CpuTuningError | None = None
        try:
            for key, (ac, dc) in writes.items():
                if key not in present:
                    log.info("processor setting %s not present; skipped", key)
                    continue
                sg = self._guids[key]
                rc = self._pp.PowerWriteACValueIndex(None, ct.byref(scheme_g), ct.byref(self._sub), ct.byref(sg),
                                                     ct.c_ulong(ac))
                if rc != ERROR_SUCCESS:
                    raise CpuTuningError(_error_text(f"writing {key} (charger)", rc))
                written = True
                rc = self._pp.PowerWriteDCValueIndex(None, ct.byref(scheme_g), ct.byref(self._sub), ct.byref(sg),
                                                     ct.c_ulong(dc))
                if rc != ERROR_SUCCESS:
                    raise CpuTuningError(_error_text(f"writing {key} (battery)", rc))
        except CpuTuningError as e:
            error = e
        finally:
            # Re-apply even after a partial failure, so the values already stored are the ones in effect.
            if written:
                try:
                    self._reapply(name, scheme_g)
                except CpuTuningError as e:
                    if error is None:
                        raise
                    log.warning("re-applying the power plan after a failed write also failed: %s", e)
        if error is not None:
            raise error
        log.info("processor power settings written to %s: %s", name, writes)

    def _reapply(self, name: str, scheme_g: Any) -> None:
        """PowerSetActiveScheme so the changes take effect, but only if `name` is still the active plan
        (otherwise the stored values take effect when that plan is next activated)."""
        if self.active_scheme() != name:
            log.info("power plan %s is no longer active; its processor settings apply when it is", name)
            return
        rc = self._pp.PowerSetActiveScheme(None, self._ct.byref(scheme_g))
        if rc != ERROR_SUCCESS:
            raise CpuTuningError(_error_text("PowerSetActiveScheme", rc))


def create_cpu_tuning(backend_name: str) -> ProcessorTuning | None:
    """Mirrors `powerplan.create_power_plans`: mock for "mock", Windows for the real backends, else None."""
    if backend_name == "mock":
        return MockProcessorTuning()
    if backend_name not in ("msi", "none") or sys.platform != "win32":
        return None
    try:
        return WindowsProcessorTuning()
    except Exception as e:  # noqa: BLE001 - DLL or export missing after a Windows update: hide the card
        log.warning("Windows processor power API unavailable: %s", e)
        return None


# ========================================================================================= presets
@dataclass(frozen=True, slots=True)
class Tuning:
    """User-level view of the settings. None = leave unchanged / unknown."""

    boost: int | None = None
    max_p: int | None = None          # P-core max processor state %
    max_e: int | None = None          # E-core max processor state % (hybrid CPUs)
    epp: int | None = None            # energy performance preference: 0 = performance, 100 = efficiency
    sched: int | None = None          # heterogeneous scheduling policy (both long and short threads)

    def to_values(self, hybrid: bool) -> dict[str, int]:
        v: dict[str, int] = {}
        if self.boost is not None:
            v["PERFBOOSTMODE"] = self.boost
        if hybrid:
            if self.max_p is not None:
                v["PROCTHROTTLEMAX1"] = self.max_p
            if self.max_e is not None:
                v["PROCTHROTTLEMAX"] = self.max_e
        elif self.max_p is not None:
            # Not (known to be) hybrid: one limit for every core, written to both class settings.
            v["PROCTHROTTLEMAX"] = v["PROCTHROTTLEMAX1"] = self.max_p
        if self.epp is not None:
            v["PERFEPP"] = v["PERFEPP1"] = self.epp
        if self.sched is not None and hybrid:
            v["SCHEDPOLICY"] = v["SHORTSCHEDPOLICY"] = self.sched
        return v

    @classmethod
    def from_values(cls, values: Mapping[str, tuple[int, int]], hybrid: bool, dc: bool = False) -> Tuning:
        i = 1 if dc else 0

        def get(key: str) -> int | None:
            v = values.get(key)
            return None if v is None else v[i]
        max_p = get("PROCTHROTTLEMAX1") if hybrid else get("PROCTHROTTLEMAX")
        return cls(boost=get("PERFBOOSTMODE"), max_p=max_p, max_e=get("PROCTHROTTLEMAX") if hybrid else None,
                   epp=get("PERFEPP1") if hybrid and "PERFEPP1" in values else get("PERFEPP"),
                   sched=get("SCHEDPOLICY") if hybrid else None)


@dataclass(frozen=True, slots=True)
class Preset:
    key: str
    title: str
    description: str
    tuning: Tuning


PRESETS: tuple[Preset, ...] = (
    Preset("coolest", "Coolest", "Turbo boost off, strong efficiency preference, light work kept on the "
           "E-cores. Much cooler and quieter; peak speed is clearly lower.",
           Tuning(BOOST_DISABLED, 100, 100, 80, SCHED_PREFER_EFFICIENT)),
    Preset("cooler", "Cooler", "Turbo only when it pays off, efficiency-leaning. Noticeably cooler with a "
           "small cost in peak speed.",
           Tuning(BOOST_EFFICIENT, 100, 100, 60, SCHED_AUTO)),
    Preset("full", "Full speed", "Aggressive turbo and a performance preference. Fastest, and hottest.",
           Tuning(BOOST_AGGRESSIVE, 100, 100, 25, SCHED_AUTO)),
)
PRESETS_BY_KEY = {p.key: p for p in PRESETS}


def matching_preset(values: Mapping[str, tuple[int, int]], hybrid: bool) -> str | None:
    """Key of the preset whose values are all set (on AC and DC), else None."""
    for p in PRESETS:
        wanted = {k: v for k, v in p.tuning.to_values(hybrid).items() if k in values}
        if wanted and all(values[k] == (v, v) for k, v in wanted.items()):
            return p.key
    return None


def e_core_cap(values: Mapping[str, tuple[int, int]], topology: CpuTopology | None) -> int | None:
    """Lowest E-core max state (%) when the E-cores are capped harder than the P-cores on a hybrid
    CPU, else None. That case pushes work onto the hotter P-cores; a lower P-core cap with a milder
    E-core cap (the Eco/Normal presets) is fine."""
    if topology is None or not topology.hybrid or "PROCTHROTTLEMAX" not in values:
        return None
    low = min(values["PROCTHROTTLEMAX"])
    p_low = min(values["PROCTHROTTLEMAX1"]) if "PROCTHROTTLEMAX1" in values else 100
    return low if low < 100 and low < p_low else None
