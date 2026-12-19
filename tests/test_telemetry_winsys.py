"""winsys parsers fed with fake Windows APIs (no real ntdll/iphlpapi calls)."""
import ctypes
import struct

import pytest

from msi_laptop_control_center.telemetry.winsys import _MIB_IF_ROW2, IfCounters, ProcessCpuTop

from fakes import FakeClock

_ENTRY = 256


class FakeNt:
    """Builds SYSTEM_PROCESS_INFORMATION records in the caller's buffer."""

    def __init__(self) -> None:
        self.procs = [(0, 0, 0, "Idle"), (4, 0, 0, "System"), (100, 1, 0, "a.exe"), (200, 2, 0, "b.exe")]
        self.calls = 0

    def NtQuerySystemInformation(self, cls, buf, size, ret_ref):
        self.calls += 1
        need = _ENTRY * len(self.procs)
        ret_ref._obj.value = need
        if size < need:
            return 0xC0000004
        base = ctypes.addressof(buf)
        for i, (pid, create, cpu, name) in enumerate(self.procs):
            off = i * _ENTRY
            nxt = 0 if i == len(self.procs) - 1 else _ENTRY
            enc = name.encode("utf-16-le")
            rec = bytearray(_ENTRY)
            struct.pack_into("<I", rec, 0, nxt)
            struct.pack_into("<qqq", rec, 32, create, cpu, cpu // 2)  # create, user, kernel
            struct.pack_into("<HHI", rec, 56, len(enc), len(enc), 0)
            struct.pack_into("<Q", rec, 64, base + off + 200)
            struct.pack_into("<Q", rec, 80, pid)
            rec[200:200 + len(enc)] = enc
            ctypes.memmove(base + off, bytes(rec), _ENTRY)
        return 0


def _set_cpu(nt: FakeNt, pid: int, cpu: int) -> None:
    nt.procs = [(p, c, cpu if p == pid else t, n) for p, c, t, n in nt.procs]


def test_process_top_from_deltas_and_buffer_growth():
    nt, clock = FakeNt(), FakeClock()
    top = ProcessCpuTop(ncpu=4, clock=clock, bufsize=128, nt=nt)
    assert top() is None  # first call only primes
    nt.procs = [(0, 0, 10**9, "Idle"), (4, 0, 10**9, "System"), (100, 1, 4_000_000, "a.exe"),
                (200, 2, 1_000_000, "b.exe")]
    clock.advance(1.0)
    p = top()
    # a.exe: user 4e6 + kernel 2e6 = 6e6 * 100ns = 0.6 s CPU in 1 s on 4 CPUs -> 15 %
    assert p is not None and p.name == "a.exe" and p.pid == 100 and p.cpu_pct == pytest.approx(15.0)


def test_process_top_handles_pid_reuse():
    nt, clock = FakeNt(), FakeClock()
    top = ProcessCpuTop(ncpu=1, clock=clock, nt=nt)
    top()
    nt.procs = [(100, 99, 10**8, "new.exe")]  # same pid, new create time -> no delta
    clock.advance(1.0)
    assert top() is None


class FakeIp:
    def __init__(self) -> None:
        rows = [(1, 71, 1, 0x01), (2, 71, 1, 0x03), (3, 24, 1, 0x01), (4, 6, 2, 0x01), (5, 6, 1, 0x01)]
        self.table = ctypes.create_string_buffer(8 + 1352 * len(rows))
        ctypes.c_ulong.from_buffer(self.table).value = len(rows)
        for i, (idx, typ, oper, flags) in enumerate(rows):
            r = _MIB_IF_ROW2.from_buffer(self.table, 8 + i * 1352)
            r.InterfaceIndex, r.Type, r.OperStatus, r.Flags = idx, typ, oper, flags
        self.octets = {1: (100, 1000), 5: (10, 20)}
        self.entry_calls = 0

    def GetIfTable2(self, ref):
        ref._obj.value = ctypes.addressof(self.table)
        return 0

    def FreeMibTable(self, ptr):
        return None

    def GetIfEntry2(self, ref):
        self.entry_calls += 1
        row = ref._obj
        if row.InterfaceIndex not in self.octets:
            return 2
        row.OutOctets, row.InOctets = self.octets[row.InterfaceIndex]
        return 0


def test_if_counters_sum_physical_up_interfaces_only():
    ip = FakeIp()
    c = IfCounters(ip=ip, clock=FakeClock())
    assert c() == (110, 1020)  # rows 1 and 5; filter, loopback and down rows skipped
    assert ip.entry_calls == 2


def test_if_counters_new_interface_does_not_cause_a_burst():
    """Review fix: an interface that comes up later must not add its since-boot counters at once."""
    ip, clock = FakeIp(), FakeClock()
    ip.octets = {1: (100, 1000)}  # row 5 not readable yet
    c = IfCounters(ip=ip, clock=clock, rescan_s=30.0)
    assert c() == (100, 1000)
    ip.octets = {1: (150, 1100), 5: (10**9, 10**10)}  # Wi-Fi appears with huge lifetime counters
    clock.advance(1)
    assert c() == (150, 1100)  # baseline only for the new interface
    ip.octets = {1: (160, 1200), 5: (10**9 + 5, 10**10 + 7)}
    clock.advance(1)
    assert c() == (165, 1207)
    ip.octets = {1: (170, 1300)}  # interface 5 vanishes: total must not go backwards
    clock.advance(1)
    assert c() == (175, 1307)
    ip.octets = {1: (5, 5)}  # counter reset: re-baseline, no negative/huge delta
    clock.advance(1)
    assert c() == (175, 1307)
