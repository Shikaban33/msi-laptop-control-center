"""Cheap Windows replacements for two psutil calls that are slow on Windows (read-only APIs).

* `IfCounters`: psutil.net_io_counters() calls GetIfTable2, which walks *every* interface
  (WFP filters, Hyper-V, tunnels...) and measured ~7 ms per call on the target machine. We call
  GetIfTable2 only on a slow tier to pick the up, physical, non-filter interfaces, then per tick use
  GetIfEntry2 on just those rows. Counting physical NICs only also avoids double counting VPN or
  virtual-switch traffic.
* `ProcessCpuTop`: psutil.process_iter()+cpu_percent() opens every process and falls back to slow
  paths for protected ones (~650 ms for ~340 processes measured). One
  NtQuerySystemInformation(SystemProcessInformation) call returns CPU times for all processes.

Both raise OSError if the API is unavailable; callers wrap them in ErrorGate / fall back to psutil.
"""
from __future__ import annotations

import ctypes
import struct
import time
from collections.abc import Callable
from ctypes import wintypes
from typing import Any

from ..winpaths import load_system_dll
from .snapshot import ProcStats

# --- network ------------------------------------------------------------------------------------

class _MIB_IF_ROW2(ctypes.Structure):
    _fields_ = [
        ("InterfaceLuid", ctypes.c_uint64), ("InterfaceIndex", wintypes.ULONG), ("InterfaceGuid", ctypes.c_ubyte * 16),
        ("Alias", ctypes.c_wchar * 257), ("Description", ctypes.c_wchar * 257),
        ("PhysicalAddressLength", wintypes.ULONG), ("PhysicalAddress", ctypes.c_ubyte * 32),
        ("PermanentPhysicalAddress", ctypes.c_ubyte * 32), ("Mtu", wintypes.ULONG), ("Type", wintypes.ULONG),
        ("TunnelType", ctypes.c_int), ("MediaType", ctypes.c_int), ("PhysicalMediumType", ctypes.c_int),
        ("AccessType", ctypes.c_int), ("DirectionType", ctypes.c_int), ("Flags", ctypes.c_ubyte),
        ("OperStatus", ctypes.c_int), ("AdminStatus", ctypes.c_int), ("MediaConnectState", ctypes.c_int),
        ("NetworkGuid", ctypes.c_ubyte * 16), ("ConnectionType", ctypes.c_int),
        ("TransmitLinkSpeed", ctypes.c_uint64), ("ReceiveLinkSpeed", ctypes.c_uint64),
        ("InOctets", ctypes.c_uint64), ("InUcastPkts", ctypes.c_uint64), ("InNUcastPkts", ctypes.c_uint64),
        ("InDiscards", ctypes.c_uint64), ("InErrors", ctypes.c_uint64), ("InUnknownProtos", ctypes.c_uint64),
        ("InUcastOctets", ctypes.c_uint64), ("InMulticastOctets", ctypes.c_uint64),
        ("InBroadcastOctets", ctypes.c_uint64), ("OutOctets", ctypes.c_uint64), ("OutUcastPkts", ctypes.c_uint64),
        ("OutNUcastPkts", ctypes.c_uint64), ("OutDiscards", ctypes.c_uint64), ("OutErrors", ctypes.c_uint64),
        ("OutUcastOctets", ctypes.c_uint64), ("OutMulticastOctets", ctypes.c_uint64),
        ("OutBroadcastOctets", ctypes.c_uint64), ("OutQLen", ctypes.c_uint64),
    ]


_IF_TYPE_SOFTWARE_LOOPBACK = 24
_IF_OPER_STATUS_UP = 1
_FLAG_HARDWARE = 0x01
_FLAG_FILTER = 0x02


class IfCounters:
    """Callable -> monotonic (bytes_sent, bytes_recv) accumulated over up physical interfaces.

    The totals are sums of per-interface *deltas*, not of the raw counters: when an interface
    appears later (Wi-Fi connects, dock plugged in) its since-boot counters must not show up as
    one huge burst, and one that disappears must not make the total go backwards.
    """

    def __init__(self, rescan_s: float = 30.0, clock: Callable[[], float] = time.monotonic,
                 ip: Any | None = None) -> None:
        if ctypes.sizeof(_MIB_IF_ROW2) != 1352:
            raise OSError("unexpected MIB_IF_ROW2 layout")
        self._ip = ip if ip is not None else self._load()
        self._clock = clock
        self.rescan_s = rescan_s
        self._rows: list[_MIB_IF_ROW2] = []
        self._scanned_at: float | None = None
        self._last: dict[tuple[int, int], tuple[int, int]] = {}  # (LUID, index) -> last raw (out, in)
        self._first = True
        self._sent = self._recv = 0

    @staticmethod
    def _load() -> Any:
        ip = load_system_dll("iphlpapi.dll")
        ip.GetIfTable2.argtypes = [ctypes.POINTER(ctypes.c_void_p)]
        ip.GetIfEntry2.argtypes = [ctypes.POINTER(_MIB_IF_ROW2)]
        ip.FreeMibTable.argtypes = [ctypes.c_void_p]
        return ip

    def _scan(self) -> None:
        ptr = ctypes.c_void_p()
        if self._ip.GetIfTable2(ctypes.byref(ptr)) != 0:
            raise OSError("GetIfTable2 failed")
        try:
            n = ctypes.c_ulong.from_address(ptr.value).value
            base = ptr.value + 8  # MIB_IF_TABLE2.Table is 8-byte aligned after NumEntries
            rows = []
            for i in range(n):
                r = _MIB_IF_ROW2.from_address(base + i * 1352)
                if (r.Type != _IF_TYPE_SOFTWARE_LOOPBACK and r.OperStatus == _IF_OPER_STATUS_UP
                        and r.Flags & _FLAG_HARDWARE and not r.Flags & _FLAG_FILTER):
                    row = _MIB_IF_ROW2()
                    row.InterfaceLuid = r.InterfaceLuid
                    row.InterfaceIndex = r.InterfaceIndex
                    rows.append(row)
        finally:
            self._ip.FreeMibTable(ptr)
        self._rows = rows
        keep = {(row.InterfaceLuid, row.InterfaceIndex) for row in rows}
        for luid in [k for k in self._last if k not in keep]:
            del self._last[luid]  # went down: re-baseline if it comes back

    def __call__(self) -> tuple[int, int]:
        now = self._clock()
        if self._scanned_at is None or now - self._scanned_at >= self.rescan_s:
            self._scanned_at = now
            self._scan()
        last, first = self._last, self._first
        for row in self._rows:
            luid = (row.InterfaceLuid, row.InterfaceIndex)
            if self._ip.GetIfEntry2(ctypes.byref(row)) != 0:
                self._scanned_at = None  # interface vanished: rescan next tick
                last.pop(luid, None)
                continue
            out, inn = row.OutOctets, row.InOctets
            prev = last.get(luid)
            last[luid] = (out, inn)
            if prev is None:
                if first:  # very first reading: start from the raw counters
                    self._sent += out
                    self._recv += inn
                continue  # interface seen for the first time later on: baseline only
            if out >= prev[0] and inn >= prev[1]:  # else: counters were reset, re-baseline
                self._sent += out - prev[0]
                self._recv += inn - prev[1]
        self._first = False
        return self._sent, self._recv


# --- processes ----------------------------------------------------------------------------------

_SystemProcessInformation = 5
_STATUS_INFO_LENGTH_MISMATCH = 0xC0000004
# SYSTEM_PROCESS_INFORMATION (x64) offsets
_OFF_CREATE, _OFF_USER, _OFF_KERNEL = 32, 40, 48
_OFF_NAME_LEN, _OFF_NAME_BUF, _OFF_PID = 56, 64, 80
# NextEntryOffset, CreateTime, UserTime, KernelTime, UniqueProcessId in one unpack per entry
_ENTRY = struct.Struct(f"<I{_OFF_CREATE - 4}xqqq{_OFF_PID - _OFF_KERNEL - 8}xQ")


class ProcessCpuTop:
    """Callable -> ProcStats of the process with the most CPU since the previous call (or None)."""

    def __init__(self, ncpu: int, clock: Callable[[], float] = time.monotonic, bufsize: int = 1 << 20,
                 nt: Any | None = None) -> None:
        if ctypes.sizeof(ctypes.c_void_p) != 8:
            raise OSError("64-bit only")
        if nt is None:
            nt = ctypes.WinDLL("ntdll")
            nt.NtQuerySystemInformation.restype = ctypes.c_ulong
            nt.NtQuerySystemInformation.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
                                                    ctypes.POINTER(ctypes.c_ulong)]
        self._nt = nt
        self._ncpu = max(1, ncpu)
        self._clock = clock
        self._buf = ctypes.create_string_buffer(bufsize)
        self._ret = ctypes.c_ulong(0)
        self._prev: dict[tuple[int, int], int] = {}
        self._prev_t: float | None = None

    def _query(self) -> memoryview:
        while True:
            rc = self._nt.NtQuerySystemInformation(_SystemProcessInformation, self._buf, len(self._buf),
                                                   ctypes.byref(self._ret))
            if rc == 0:
                return memoryview(self._buf)[: self._ret.value]
            if rc != _STATUS_INFO_LENGTH_MISMATCH or len(self._buf) >= 1 << 26:
                raise OSError(f"NtQuerySystemInformation failed: 0x{rc:08x}")
            self._buf = ctypes.create_string_buffer(max(len(self._buf) * 2, self._ret.value + 65536))

    def __call__(self) -> ProcStats | None:
        mv = self._query()
        now = self._clock()
        base = ctypes.addressof(self._buf)
        unpack = struct.unpack_from
        entry = _ENTRY.unpack_from
        cur: dict[tuple[int, int], int] = {}
        prev, dt = self._prev, (None if self._prev_t is None else now - self._prev_t)
        prev_get = prev.get
        best_delta, best_off, best_pid = 0, -1, 0
        off = 0
        while True:
            nxt, create, user, kernel, pid = entry(mv, off)
            if pid > 4:  # skip Idle (0) and System (4)
                key = (pid, create)
                total = user + kernel
                cur[key] = total
                old = prev_get(key)
                if old is not None and total - old > best_delta:
                    best_delta, best_off, best_pid = total - old, off, pid
            if nxt == 0:
                break
            off += nxt
        self._prev, self._prev_t = cur, now
        if best_off < 0 or not dt or dt <= 0:
            return None
        name_len, = unpack("<H", mv, best_off + _OFF_NAME_LEN)
        name_ptr, = unpack("<Q", mv, best_off + _OFF_NAME_BUF)
        name = "?"
        # the name must lie entirely inside the data the call returned (never read past it)
        if name_ptr and base <= name_ptr and name_ptr + name_len <= base + len(mv):
            name = ctypes.wstring_at(name_ptr, name_len // 2)
        pct = best_delta / (dt * 1e7 * self._ncpu) * 100.0  # times are in 100 ns units
        return ProcStats(name=name, pid=best_pid, cpu_pct=min(pct, 100.0))
