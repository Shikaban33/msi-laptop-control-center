"""MsiWmiBackend against an in-memory fake of the SWbem COM object model. Never real WMI."""
import threading

import pytest

from msi_laptop_control_center.hw.base import BackendError, FanCurve, FanCurvePoint, FanMode, ShiftMode
from msi_laptop_control_center.hw.ec_map import KATANA_15_B13V
from msi_laptop_control_center.hw.msi_wmi import ComEcTransport, MsiWmiBackend
from msi_laptop_control_center.hw.safety import SafetyError


# ---------------------------------------------------------------- fake SWbem object model
class _Prop:
    def __init__(self, value=None):
        self.Value = value


class _Props:
    def __init__(self, names):
        self._p = {n: _Prop() for n in names}

    def Item(self, name):
        return self._p[name]


class _Obj:
    def __init__(self, *names):
        self.Properties_ = _Props(names)
        self._names = names

    def SpawnInstance_(self):
        return _Obj(*self._names)


class _Method:
    def __init__(self):
        self.InParameters = _Obj("Data")


class _Methods:
    def __init__(self, names):
        self._m = {n: _Method() for n in names}

    def Item(self, name):
        return self._m[name]


class FakeEc:
    """256-byte EC with Get_EC/Get_Data/Set_Data semantics of MSI_ACPI."""

    def __init__(self, fw="1585EMS1.109"):
        self.mem = bytearray(256)
        self.fw = fw
        self.calls = []
        self.writes = []
        self.readonly = set()   # addresses that ignore writes (to test verify)
        self.fail = False
        m = KATANA_15_B13V
        for a, v in {0x68: 52, 0x80: 47, 0x71: 43, 0x89: 0, 0xD2: 0xC1, 0xD4: 0x0D, 0xEB: 0x00,
                     0x98: 0x02, 0xD7: 0x80 | 100, 0x2E: 0x02, 0xE8: 0x10,
                     0xC8: 0x00, 0xC9: 0xA0, 0xCA: 0x00, 0xCB: 0x00}.items():
            self.mem[a] = v
        for regs, pts in ((m.cpu.curve, m.factory_curve.cpu), (m.gpu.curve, m.factory_curve.gpu)):
            for a, p in zip(regs.speed_addrs, pts):
                self.mem[a] = p.speed_pct
            for a, p in zip(regs.temp_addrs, pts[1:]):
                self.mem[a] = p.temp_c
        fwb = fw.encode()
        self.mem[0xA0:0xA0 + len(fwb)] = fwb

    def exec(self, method, in_params):
        self.calls.append(method)
        if self.fail:
            raise OSError("(-2147217407, 'Generic failure')")
        out = _Obj("Data")
        pkg = _Obj("Bytes")
        res = [0] * 32
        if method == "Get_EC":
            res[0], res[1] = 1, 0x81
            s = (self.fw + "07052023" + "10:31:00").encode()
            res[2:2 + len(s)] = list(s)
        else:
            data = in_params.Properties_.Item("Data").Value.Properties_.Item("Bytes").Value
            assert len(data) == 32
            addr, val = data[0], data[1]
            if method == "Get_Data":
                res[0], res[1] = 1, self.mem[addr]
            elif method == "Set_Data":
                self.writes.append((addr, val))
                if addr not in self.readonly:
                    self.mem[addr] = val
                res[0] = 1
            else:
                raise AssertionError(method)
        pkg.Properties_.Item("Bytes").Value = tuple(res)
        out.Properties_.Item("Data").Value = pkg
        return out


class FakeInstance:
    def __init__(self, ec):
        self._ec = ec
        self.Methods_ = _Methods(["Get_Data", "Set_Data", "Get_EC"])

    def ExecMethod_(self, method, in_params=None):
        return self._ec.exec(method, in_params)


class FakeServices:
    def __init__(self, ec, has_class=True):
        self._ec = ec
        self._has = has_class
        self.queries = 0

    def InstancesOf(self, cls):
        assert cls == "MSI_ACPI"
        self.queries += 1
        return [FakeInstance(self._ec)] if self._has else []

    def Get(self, cls):
        assert cls == "Package_32"
        return _Obj("Bytes")


# ---------------------------------------------------------------- helpers
def make(ec=None, allow_writes=True, has_class=True, curves=True, **kw):
    ec = ec or FakeEc()
    svc = FakeServices(ec, has_class)
    b = MsiWmiBackend(allow_writes=allow_writes, transport_factory=lambda: ComEcTransport(svc),
                      register_atexit=False, experimental_curve_writes=curves, **kw)
    return b, ec, svc


@pytest.fixture
def backend():
    b, ec, svc = make()
    b.open()
    yield b, ec, svc
    b.close()


# ---------------------------------------------------------------- tests
def test_open_detects_model(backend):
    b, ec, _ = backend
    assert b.firmware == "1585EMS1.109"
    assert b.model_known
    caps = b.capabilities()
    assert caps.can_write and "1585EMS1.109" in caps.model
    assert caps.curve_points == 7  # fixture enables experimental curve writes


def test_read_values_and_session_cached(backend):
    b, ec, svc = backend
    r = b.read()
    assert r.cpu_temp_c == 52.0 and r.gpu_temp_c == 47.0
    assert r.cpu_fan_pct == 43 and r.gpu_fan_pct == 0
    assert r.cpu_fan_rpm == 480000 // 0xA0 and r.gpu_fan_rpm == 0
    for _ in range(20):
        b.read()
    assert svc.queries == 1  # class queried once, COM objects reused
    assert all(c in ("Get_Data", "Get_EC") for c in ec.calls)


def test_read_plausibility(backend):
    b, ec, _ = backend
    ec.mem[0x68] = 0
    ec.mem[0x80] = 200
    ec.mem[0xC8], ec.mem[0xC9] = 0, 10  # 48000 rpm: torn/garbage
    r = b.read()
    assert r.cpu_temp_c is None and r.gpu_temp_c is None and r.cpu_fan_rpm is None


def test_get_state(backend):
    b, ec, _ = backend
    s = b.get_state()
    assert s.shift_mode is ShiftMode.BALANCED
    assert s.fan_mode is FanMode.AUTO
    assert s.cooler_boost is False
    assert s.battery_threshold_pct == 100
    assert s.webcam_enabled is True
    assert s.fn_win_swapped is False      # bit 4 set + invert => not swapped
    assert s.fan_curve == KATANA_15_B13V.factory_curve
    assert s.extra["model_known"] is True


def test_shift_mode_recipes(backend):
    b, ec, _ = backend
    b.set_shift_mode(ShiftMode.SILENT)
    assert (ec.mem[0xD2], ec.mem[0xD4]) == (0xC1, 0x1D)
    assert b.get_state().shift_mode is ShiftMode.SILENT
    b.set_shift_mode(ShiftMode.ECO)
    assert (ec.mem[0xD2], ec.mem[0xD4], ec.mem[0xEB] & 0x0F) == (0xC2, 0x0D, 0x0F)
    b.set_shift_mode(ShiftMode.PERFORMANCE)
    assert (ec.mem[0xD2], ec.mem[0xEB] & 0x0F) == (0xC4, 0)
    assert b.get_state().shift_mode is ShiftMode.PERFORMANCE


def test_fan_mode_curve_boost_battery(backend):
    b, ec, _ = backend
    pts = tuple(FanCurvePoint(t, s) for t, s in
                ((0, 30), (50, 40), (60, 50), (70, 60), (80, 70), (85, 80), (90, 100)))
    b.set_fan_curve(FanCurve(cpu=pts, gpu=pts))
    b.set_fan_mode(FanMode.ADVANCED)
    assert ec.mem[0xD4] == 0x8D
    assert list(ec.mem[0x72:0x79]) == [30, 40, 50, 60, 70, 80, 100]
    assert list(ec.mem[0x6A:0x70]) == [50, 60, 70, 80, 85, 90]
    assert list(ec.mem[0x7A:0x80]) == [0, 0, 0, 0, 0, 0]   # hysteresis step registers are never written
    assert list(ec.mem[0x8A:0x91]) == [30, 40, 50, 60, 70, 80, 100]
    assert b.get_state().fan_curve.cpu == pts
    b.set_cooler_boost(True)
    assert ec.mem[0x98] == 0x82
    b.set_battery_threshold(80)
    assert ec.mem[0xD7] == 0x80 | 80
    b.set_webcam(False)
    assert ec.mem[0x2E] & 0x02 == 0
    b.set_fn_win_swap(True)
    assert ec.mem[0xE8] & 0x10 == 0


def test_close_restores_auto_and_boost():
    b, ec, _ = make()
    b.open()
    b.set_fan_mode(FanMode.ADVANCED)
    b.set_cooler_boost(True)
    b.close()
    assert ec.mem[0xD4] == 0x0D and ec.mem[0x98] & 0x80 == 0
    b.close()  # idempotent


def test_close_without_changes_writes_nothing():
    b, ec, _ = make()
    b.open()
    b.read()
    b.get_state()
    b.close()
    assert ec.writes == []


def test_writes_disabled_by_default():
    b, ec, _ = make(allow_writes=False)
    b.open()
    assert not b.capabilities().can_write
    with pytest.raises(SafetyError, match="read-only"):
        b.set_cooler_boost(True)
    b.close()
    assert ec.writes == []


def test_unknown_model_is_read_only():
    ec = FakeEc(fw="9999XMS1.100")
    b, ec, _ = make(ec=ec)
    b.open()
    assert not b.model_known and not b.capabilities().can_write
    r = b.read()
    assert r.cpu_temp_c == 52.0 and r.cpu_fan_rpm is None
    assert b.get_state().shift_mode is None
    with pytest.raises(BackendError):
        b.set_battery_threshold(80)
    b.close()
    assert ec.writes == []


def test_validation_blocks_bad_values(backend):
    b, ec, _ = backend
    with pytest.raises(SafetyError):
        b.set_battery_threshold(20)
    bad = tuple(FanCurvePoint(t, 10) for t in (0, 50, 60, 70, 80, 85, 90))
    with pytest.raises(SafetyError):
        b.set_fan_curve(FanCurve(cpu=bad, gpu=bad))
    assert ec.writes == []


def test_verify_failure_raises(backend):
    b, ec, _ = backend
    ec.readonly.add(0x98)
    with pytest.raises(BackendError, match="verify failed"):
        b.set_cooler_boost(True)


def test_com_errors_become_backend_error(backend):
    b, ec, _ = backend
    ec.fail = True
    with pytest.raises(BackendError):
        b.read()
    with pytest.raises(BackendError):
        b.get_state()
    ec.fail = False
    assert b.read().cpu_temp_c == 52.0  # session rebuilt


def test_missing_class_open_fails():
    b, _, _ = make(has_class=False)
    with pytest.raises(BackendError, match="MSI_ACPI"):
        b.open()
    with pytest.raises(BackendError):
        b.read()


def test_not_open():
    b, _, _ = make()
    with pytest.raises(BackendError):
        b.read()


def test_firmware_fallback_to_ec_bytes():
    ec = FakeEc()
    orig = ec.exec

    def no_get_ec(method, in_params):
        if method == "Get_EC":
            raise OSError("not supported")
        return orig(method, in_params)

    ec.exec = no_get_ec
    b, _, _ = make(ec=ec)
    b.open()
    assert b.firmware == "1585EMS1.109" and b.model_known
    b.close()


def test_calls_run_on_one_thread(backend):
    b, ec, _ = backend
    seen = set()
    orig = ec.exec

    def spy(method, in_params):
        seen.add(threading.get_ident())
        return orig(method, in_params)

    ec.exec = spy
    threads = [threading.Thread(target=lambda: [b.read() for _ in range(20)]) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(seen) == 1 and threading.get_ident() not in seen


# ---------------------------------------------------------------- reviewer additions
_PTS = tuple(FanCurvePoint(t, s) for t, s in
             ((0, 30), (50, 40), (60, 50), (70, 60), (80, 70), (85, 80), (90, 100)))
_CURVE_ADDRS = (list(range(0x72, 0x79)) + list(range(0x6A, 0x70)) + list(range(0x7A, 0x80))
                + list(range(0x8A, 0x91)) + list(range(0x82, 0x88)) + list(range(0x92, 0x98)))


def test_curve_writes_are_off_by_default_even_with_allow_writes():
    b, ec, _ = make(curves=False)
    b.open()
    try:
        caps = b.capabilities()
        assert caps.can_write and caps.curve_points == 0
        with pytest.raises(SafetyError):
            b.set_fan_curve(FanCurve(cpu=_PTS, gpu=_PTS))
        # the inner check holds too, even if a caller bypasses the validator
        with pytest.raises(SafetyError, match="disabled"):
            MsiWmiBackend.set_fan_curve.__wrapped__(b, FanCurve(cpu=_PTS, gpu=_PTS))
        assert ec.writes == []
        assert b.get_state().fan_curve is not None  # reading the curve is still fine
        b.set_cooler_boost(True)                    # other writes still work
        assert ec.mem[0x98] & 0x80
    finally:
        b.close()


def test_write_guard_blocks_unlisted_addresses_and_read_only_sessions():
    b, ec, _ = make(curves=False)
    b.open()
    try:
        for addr in (0x00, 0x72, 0x6A, 0xA0, 0xD3, 0x2F):  # incl. curve registers (not enabled)
            with pytest.raises(BackendError, match="not writable"):
                b._run("raw", lambda t, a=addr: t.write_byte(a, 1))
        with pytest.raises(BackendError, match="malformed"):
            b._run("raw", lambda t: t.write_byte(0xD4, 0x1FF))
        assert ec.writes == []
    finally:
        b.close()
    for kw in ({"allow_writes": False}, {"ec": FakeEc(fw="9999XMS1.100")}, {"ec": FakeEc(fw="1585EMS1.209")}):
        b, ec, _ = make(**kw)
        b.open()
        try:
            assert not b.capabilities().can_write
            with pytest.raises(BackendError, match="not writable"):
                b._run("raw", lambda t: t.write_byte(0xD4, 0x0D))  # even a "valid" register
            assert ec.writes == []
        finally:
            b.close()


def test_curve_write_is_rolled_back_on_failure(backend):
    b, ec, _ = backend
    before = bytes(ec.mem)
    ec.readonly.add(0x8C)  # a GPU speed register refuses the write -> verify fails mid-transaction
    with pytest.raises(BackendError, match="verify failed"):
        b.set_fan_curve(FanCurve(cpu=_PTS, gpu=_PTS))
    assert bytes(ec.mem) == before          # CPU part and first GPU points were put back
    assert any(a == 0x72 for a, _ in ec.writes)  # ... although they had been written
    assert b.read().cpu_temp_c == 52.0      # backend still usable


def test_close_restores_original_curve_registers():
    b, ec, _ = make()
    b.open()
    before = bytes(ec.mem)
    b.set_fan_curve(FanCurve(cpu=_PTS, gpu=_PTS))
    b.set_fan_mode(FanMode.ADVANCED)
    assert bytes(ec.mem) != before
    b.close()
    assert all(ec.mem[a] == before[a] for a in _CURVE_ADDRS) and ec.mem[0xD4] == 0x0D
    n = len(ec.writes)
    b.close()
    assert len(ec.writes) == n  # idempotent


def test_restore_steps_are_independent():
    b, ec, _ = make()
    b.open()
    b.set_fan_mode(FanMode.ADVANCED)
    b.set_cooler_boost(True)
    ec.readonly.add(0xD4)  # fan-mode restore fails ...
    b.close()
    assert ec.mem[0x98] & 0x80 == 0  # ... cooler boost is still switched off


def test_bit_writes_preserve_other_bits(backend):
    b, ec, _ = backend
    ec.mem[0x98], ec.mem[0x2E], ec.mem[0xE8] = 0x5A, 0xFF, 0xEF
    b.set_cooler_boost(True)
    assert ec.mem[0x98] == 0xDA
    b.set_cooler_boost(False)
    assert ec.mem[0x98] == 0x5A
    b.set_webcam(False)
    assert ec.mem[0x2E] == 0xFD
    b.set_fn_win_swap(False)        # inverted: logical off == bit set
    assert ec.mem[0xE8] == 0xFF
    ec.mem[0xEB] = 0xA0
    b.set_shift_mode(ShiftMode.ECO)
    assert ec.mem[0xEB] == 0xAF and ec.mem[0xD2] == 0xC2
    b.set_shift_mode(ShiftMode.PERFORMANCE)
    assert ec.mem[0xEB] == 0xA0 and ec.mem[0xD2] == 0xC4


def test_hung_call_fails_fast_instead_of_blocking_every_caller():
    import time

    release = threading.Event()
    b, ec, _ = make(call_timeout_s=0.1)
    b.open()
    try:
        with pytest.raises(BackendError, match="timed out"):
            b._run("hang", lambda t: release.wait(5))
        t0 = time.monotonic()
        with pytest.raises(BackendError, match="still running"):
            b.read()
        assert time.monotonic() - t0 < 0.05
        release.set()
        time.sleep(0.05)
        assert b.read().cpu_temp_c == 52.0  # recovered
    finally:
        release.set()
        b.close()


def test_rpm_read_every_second_tick(backend):
    """Idle-CPU follow-up: RPM (2 EC reads per fan) refreshes every 2nd read, the value is cached."""
    b, ec, _ = backend
    ec.calls.clear()
    r1 = b.read()
    n1 = len(ec.calls)
    r2 = b.read()
    n2 = len(ec.calls) - n1
    assert r1.cpu_fan_rpm == r2.cpu_fan_rpm == 480000 // 0xA0     # cached value on the light read
    assert n1 == 8 and n2 == 4
    b.read()
    assert len(ec.calls) - n1 - n2 == 8


def test_review_runtime_write_switch():
    """Settings -> "Enable hardware writes" must work without restarting the app."""
    b, ec, _ = make(allow_writes=False, curves=False)
    b.open()
    try:
        assert b.writes_possible and not b.capabilities().can_write
        with pytest.raises(SafetyError, match="read-only"):
            b.set_cooler_boost(True)
        b.set_allow_writes(True)
        assert b.capabilities().can_write and b.capabilities().curve_points == 0
        b.set_fan_mode(FanMode.ADVANCED)
        b.set_cooler_boost(True)
        assert ec.mem[0xD4] == 0x8D and ec.mem[0x98] & 0x80
        b.set_allow_writes(False)           # hands control back to the firmware first
        assert ec.mem[0xD4] == 0x0D and ec.mem[0x98] & 0x80 == 0
        assert not b.capabilities().can_write
        n = len(ec.writes)
        with pytest.raises(SafetyError):
            b.set_shift_mode(ShiftMode.PERFORMANCE)
        with pytest.raises(BackendError, match="not writable"):
            b._run("raw", lambda t: t.write_byte(0xD4, 0x0D))
        assert len(ec.writes) == n
    finally:
        b.close()


def test_review_unknown_firmware_cannot_be_write_enabled():
    b, ec, _ = make(ec=FakeEc(fw="9999XMS1.100"), allow_writes=False)
    b.open()
    try:
        b.set_allow_writes(True)
        assert not b.writes_possible and not b.capabilities().can_write
        with pytest.raises(BackendError):
            b.set_cooler_boost(True)
        assert ec.writes == []
    finally:
        b.close()
