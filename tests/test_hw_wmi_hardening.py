"""MsiWmiBackend hardening (security review #15/#16/#17/#19). Fake SWbem objects only, never real WMI."""
import logging
import threading
import time

import pytest

from msi_laptop_control_center.hw.base import BackendError, FanCurvePoint, FanMode, ShiftMode
from msi_laptop_control_center.hw.ec_map import KATANA_15_B13V, capabilities_from_map
from msi_laptop_control_center.hw.msi_wmi import _check_ec_curve
from msi_laptop_control_center.hw.safety import SafetyError
from msi_laptop_control_center.presets import BUILTIN_PRESETS
from test_hw_wmi_fake import FakeEc, make

M = KATANA_15_B13V
CPU_SPEEDS = M.cpu.curve.speed_addrs
GPU_SPEEDS = M.gpu.curve.speed_addrs


# ---------------------------------------------------------------- #15 restore waits for a stuck call
def test_close_waits_for_stuck_call_then_restores():
    release = threading.Event()
    b, ec, _ = make(call_timeout_s=0.1, stuck_wait_s=5.0)
    b.open()
    try:
        b.set_fan_mode(FanMode.ADVANCED)
        b.set_cooler_boost(True)
        with pytest.raises(BackendError, match="timed out"):
            b._run("hang", lambda t: release.wait(5))
        threading.Timer(0.3, release.set).start()
        t0 = time.monotonic()
        b.close()
        assert 0.2 < time.monotonic() - t0 < 4.0
        assert ec.mem[0xD4] == 0x0D and ec.mem[0x98] & 0x80 == 0
    finally:
        release.set()
        b.close()


def test_close_gives_up_after_stuck_wait_and_logs(caplog):
    release = threading.Event()
    b, ec, _ = make(call_timeout_s=0.1, stuck_wait_s=0.2)
    b.open()
    try:
        b.set_fan_mode(FanMode.ADVANCED)
        with pytest.raises(BackendError, match="timed out"):
            b._run("hang", lambda t: release.wait(5))
        with caplog.at_level(logging.ERROR):
            t0 = time.monotonic()
            b.close()
            assert time.monotonic() - t0 < 5.0  # 0.2 s wait + existing 1 s drop + 2 s join
        assert "still running" in caplog.text
        assert ec.mem[0xD4] == 0x8D  # could not restore (logged), but close() did not hang
    finally:
        release.set()
        b.close()


# ---------------------------------------------------------------- #16 shift-mode transaction
def test_shift_mode_rolls_back_super_battery_when_d2_write_fails():
    b, ec, _ = make()
    b.open()
    try:
        ec.mem[0xEB] = 0xA0          # unrelated high bits must survive
        before = {a: ec.mem[a] for a in (0xEB, 0xD2, 0xD4)}
        ec.readonly.add(0xD2)
        with pytest.raises(BackendError, match="verify failed"):
            b.set_shift_mode(ShiftMode.ECO)
        assert (0xEB, 0xAF) in ec.writes            # Super Battery had been switched on ...
        assert {a: ec.mem[a] for a in (0xEB, 0xD2, 0xD4)} == before  # ... and was rolled back
    finally:
        b.close()


def test_shift_mode_rolls_back_d2_and_eb_when_fan_mode_write_fails():
    b, ec, _ = make()
    b.open()
    try:
        b.set_shift_mode(ShiftMode.ECO)
        before = {a: ec.mem[a] for a in (0xEB, 0xD2, 0xD4)}
        ec.readonly.add(0xD4)
        with pytest.raises(BackendError, match="verify failed"):
            b.set_shift_mode(ShiftMode.SILENT)
        assert {a: ec.mem[a] for a in (0xEB, 0xD2, 0xD4)} == before
        assert before[0xD2] == 0xC2 and before[0xEB] & 0x0F == 0x0F
    finally:
        b.close()


def test_shift_mode_marks_fan_touched_but_keeps_silent_on_close():
    b, ec, _ = make()
    b.open()
    b.set_shift_mode(ShiftMode.SILENT)
    assert b._fan_touched
    b.close()
    assert (ec.mem[0xD2], ec.mem[0xD4]) == (0xC1, 0x1D)   # Silent mode is not turned into Balanced


def test_fan_mode_after_shift_mode_is_restored_on_close():
    b, ec, _ = make()
    b.open()
    b.set_shift_mode(ShiftMode.SILENT)
    b.set_fan_mode(FanMode.ADVANCED)
    b.close()
    assert ec.mem[0xD4] == 0x0D


# ---------------------------------------------------------------- #17 sticky firmware mismatch
def test_firmware_change_lockout_survives_write_toggle():
    b, ec, _ = make()
    b.open()
    try:
        assert b.capabilities().can_write
        ec.fail = True
        with pytest.raises(BackendError):
            b.read()                 # drops the COM session
        ec.fail = False
        ec.fw = "1585EMS1.999"       # firmware changed behind our back
        b.read()                     # reconnect detects it
        assert not b.capabilities().can_write
        b.set_allow_writes(False)
        b.set_allow_writes(True)
        assert not b.capabilities().can_write
        n = len(ec.writes)
        with pytest.raises(SafetyError):
            b.set_cooler_boost(True)
        with pytest.raises(BackendError, match="not writable"):
            b._run("raw", lambda t: t.write_byte(0x98, 0x82))
        assert len(ec.writes) == n
    finally:
        b.close()


# ---------------------------------------------------------------- #19 ADVANCED checks the EC curve
def _set_raw_factory(ec):
    """The real 1585EMS1.111 factory table, including the >100 and trailing 85 % values."""
    for addrs, speeds in ((CPU_SPEEDS, (20, 56, 73, 86, 92, 113, 85)), (GPU_SPEEDS, (20, 56, 71, 81, 88, 150, 85))):
        for a, s in zip(addrs, speeds):
            ec.mem[a] = s


@pytest.mark.parametrize("curves", [True, False])
def test_advanced_refused_on_unsafe_ec_curve(curves):
    b, ec, _ = make(curves=curves)
    b.open()
    try:
        for a in CPU_SPEEDS:
            ec.mem[a] = 20           # 20 % even above 85 C
        with pytest.raises(SafetyError, match="curve currently in the EC"):
            b.set_fan_mode(FanMode.ADVANCED)
        assert not any(a == 0xD4 for a, _ in ec.writes)
        assert ec.mem[0xD4] == 0x0D
        b.set_fan_mode(FanMode.AUTO)   # other modes are not affected
    finally:
        b.close()


def test_advanced_refused_on_low_point_after_full_speed():
    b, ec, _ = make()
    b.open()
    try:
        _set_raw_factory(ec)
        ec.mem[GPU_SPEEDS[-1]] = 10    # "full speed" then 10 % at 83 C: still refused
        with pytest.raises(SafetyError):
            b.set_fan_mode(FanMode.ADVANCED)
        assert not any(a == 0xD4 for a, _ in ec.writes)
    finally:
        b.close()


@pytest.mark.parametrize("curves", [True, False])
def test_advanced_accepted_on_factory_curve(curves):
    b, ec, _ = make(curves=curves)
    b.open()
    try:
        b.set_fan_mode(FanMode.ADVANCED)          # fake's factory table (as in ec_map)
        assert ec.mem[0xD4] == 0x8D
        b.set_fan_mode(FanMode.AUTO)
        _set_raw_factory(ec)                      # raw firmware values 113/150 + trailing 85
        b.set_fan_mode(FanMode.ADVANCED)
        assert ec.mem[0xD4] == 0x8D
    finally:
        b.close()


def test_builtin_preset_curves_pass_the_ec_check():
    caps = capabilities_from_map(M, can_write=True)
    curves = [p.curve for p in BUILTIN_PRESETS if p.curve is not None]
    assert curves
    for c in curves:
        assert _check_ec_curve(caps, c) is None


def test_preset_order_curve_then_advanced():
    """The controller writes the curve first, then ADVANCED: the check sees the new curve."""
    b, ec, _ = make(ec=FakeEc())
    b.open()
    try:
        for a in CPU_SPEEDS:
            ec.mem[a] = 20
        for p in BUILTIN_PRESETS:
            if p.curve is None:
                continue
            b.set_fan_curve(p.curve)
            b.set_fan_mode(FanMode.ADVANCED)
            assert ec.mem[0xD4] == 0x8D
            assert list(ec.mem[CPU_SPEEDS[0]:CPU_SPEEDS[-1] + 1]) == [s.speed_pct for s in p.curve.cpu]
    finally:
        b.close()


def test_normalisation_matches_ec_map_factory_curve():
    from msi_laptop_control_center.hw.msi_wmi import _normalise_ec_points
    raw = tuple(FanCurvePoint(p.temp_c, s) for p, s in zip(M.factory_curve.cpu, (20, 56, 73, 86, 92, 113, 85)))
    assert _normalise_ec_points(raw, 100) == M.factory_curve.cpu
    raw = tuple(FanCurvePoint(p.temp_c, s) for p, s in zip(M.factory_curve.gpu, (20, 56, 71, 81, 88, 150, 85)))
    assert _normalise_ec_points(raw, 100) == M.factory_curve.gpu
