"""Security review hygiene: power plan name capping, LocalFree prototype, bounded process-name read."""
import ctypes
import struct
import sys

import pytest

from msi_laptop_control_center import powerplan
from msi_laptop_control_center.powerplan import MAX_PLAN_NAME, PowerPlan, elide_plan_name


def test_elide_plan_name():
    assert elide_plan_name("Balanced") == "Balanced"
    assert elide_plan_name("x" * MAX_PLAN_NAME) == "x" * MAX_PLAN_NAME
    long = "y" * 500
    short = elide_plan_name(long)
    assert len(short) == MAX_PLAN_NAME and short.endswith("…")


def test_windows_provider_caps_long_plan_names():
    from test_powerplan import BALANCED, FakeKernel32, FakePowrProf
    long = "A" * 300
    pp = powerplan.WindowsPowerPlans(powrprof=FakePowrProf({BALANCED: long}, BALANCED), kernel32=FakeKernel32())
    (plan,) = pp.list()
    assert len(plan.name) == MAX_PLAN_NAME and plan.full_name == long and plan.tooltip == long
    assert plan == PowerPlan(BALANCED, plan.name)          # full_name does not take part in equality


def test_short_plan_names_have_no_full_name():
    assert PowerPlan("g", "Balanced").tooltip == "Balanced"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows API")
def test_local_free_is_declared_pointer_sized():
    k32 = ctypes.WinDLL("kernel32.dll")       # loading kernel32 changes nothing on the system
    powerplan.declare_local_free(k32)
    assert k32.LocalFree.argtypes == [ctypes.c_void_p] and k32.LocalFree.restype is ctypes.c_void_p


def test_default_kernel32_gets_local_free_prototype():
    """Both providers declare LocalFree when they load kernel32 themselves (fakes are left alone)."""
    import inspect

    from msi_laptop_control_center import cputune
    for cls in (powerplan.WindowsPowerPlans, cputune.WindowsProcessorTuning):
        assert "declare_local_free(kernel32)" in inspect.getsource(cls.__init__)


# --- ProcessCpuTop: the name pointer must lie inside the returned data -----------------------------------
def _fake_nt(entries_builder):
    class FakeNt:
        def __init__(self):
            self.calls = 0

        def NtQuerySystemInformation(self, cls, buf, size, ret):  # noqa: N802
            data = entries_builder(ctypes.addressof(buf), self.calls)
            self.calls += 1
            ctypes.memmove(buf, data, len(data))
            ret._obj.value = len(data)
            return 0
    return FakeNt()


def _entry(pid, user, name_ptr, name_len):
    e = bytearray(256)
    struct.pack_into("<I", e, 0, 0)                 # NextEntryOffset: last entry
    struct.pack_into("<q", e, 32, 1)                # CreateTime
    struct.pack_into("<q", e, 40, user)             # UserTime
    struct.pack_into("<H", e, 56, name_len)
    struct.pack_into("<Q", e, 64, name_ptr)
    struct.pack_into("<Q", e, 80, pid)
    return e


@pytest.mark.skipif(ctypes.sizeof(ctypes.c_void_p) != 8, reason="64-bit only")
@pytest.mark.parametrize("inside", [True, False])
def test_process_name_read_is_bounded_by_returned_length(inside):
    from msi_laptop_control_center.telemetry.winsys import ProcessCpuTop

    from fakes import FakeClock
    name = "game.exe".encode("utf-16-le")

    def build(base, call):
        e = _entry(1234, 10_000_000 * (call + 1), 0, len(name))
        if inside:
            struct.pack_into("<Q", e, 64, base + 200)   # name stored at offset 200, inside the data
            e[200:200 + len(name)] = name
        else:
            struct.pack_into("<Q", e, 64, base + 250)   # starts inside, but runs past the 256 returned bytes
        return bytes(e)

    clock = FakeClock()
    top = ProcessCpuTop(ncpu=1, clock=clock, bufsize=4096, nt=_fake_nt(build))
    assert top() is None
    clock.advance(1)
    stats = top()
    assert stats is not None and stats.pid == 1234
    assert stats.name == ("game.exe" if inside else "?")
