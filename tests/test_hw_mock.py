import threading

import pytest

from msi_laptop_control_center.hw import create_backend
from msi_laptop_control_center.hw.base import BackendError, FanCurve, FanCurvePoint, FanMode, ShiftMode
from msi_laptop_control_center.hw.mock import MockBackend
from msi_laptop_control_center.hw.safety import SafetyError


@pytest.fixture
def mock():
    b = MockBackend(seed=42, auto_advance=False)
    b.open()
    yield b
    b.close()


def flat_curve(speed):
    pts = tuple(FanCurvePoint(t, max(speed, 70) if t >= 85 else speed)
                for t in (0, 50, 60, 70, 80, 85, 95))
    return FanCurve(cpu=pts, gpu=pts)


def test_requires_open():
    b = MockBackend(seed=1)
    with pytest.raises(BackendError):
        b.read()
    b.open()
    b.read()
    b.close()
    with pytest.raises(BackendError):
        b.get_state()


def test_capabilities(mock):
    caps = mock.capabilities()
    assert caps.can_write
    assert caps.curve_points == 7
    assert ShiftMode.PERFORMANCE in caps.shift_modes


def test_readings_plausible(mock):
    r = mock.advance(5)
    assert 20 < r.cpu_temp_c < 100 and 20 < r.gpu_temp_c < 100
    assert 0 <= r.cpu_fan_pct <= 100 and r.cpu_fan_rpm >= 0


def test_deterministic_with_seed():
    def run():
        b = MockBackend(seed=7, auto_advance=False)
        b.open()
        return [b.advance(1.0) for _ in range(30)]
    assert run() == run()


def test_performance_runs_hotter_than_eco():
    def settle(mode):
        b = MockBackend(seed=3, auto_advance=False)
        b.open()
        b.set_load(1.0)
        b.set_shift_mode(mode)
        for _ in range(12):
            r = b.advance(10)
        return r
    eco, perf = settle(ShiftMode.ECO), settle(ShiftMode.PERFORMANCE)
    assert perf.cpu_temp_c > eco.cpu_temp_c + 10
    assert perf.gpu_temp_c > eco.gpu_temp_c + 10
    assert perf.cpu_fan_pct > eco.cpu_fan_pct


def test_cooler_boost_maxes_fans_and_cools(mock):
    # Moderate load: at full load the real factory curve already runs the fans at 100 %.
    mock.set_load(0.5)
    mock.set_shift_mode(ShiftMode.PERFORMANCE)
    for _ in range(12):
        hot = mock.advance(10)
    mock.set_cooler_boost(True)
    for _ in range(12):
        boosted = mock.advance(10)
    assert boosted.cpu_fan_pct == 100 and boosted.gpu_fan_pct == 100
    assert boosted.cpu_temp_c < hot.cpu_temp_c
    assert boosted.cpu_fan_rpm > hot.cpu_fan_rpm


def test_advanced_curve_followed(mock):
    mock.set_load(0.0)
    mock.set_fan_curve(flat_curve(30))
    mock.set_fan_mode(FanMode.ADVANCED)
    for _ in range(10):
        r = mock.advance(5)
    assert r.cpu_fan_pct == 30 and r.gpu_fan_pct == 30
    mock.set_fan_curve(flat_curve(60))
    for _ in range(5):
        r = mock.advance(5)
    assert r.cpu_fan_pct == 60


def test_silent_fan_mode_is_quieter():
    def settle(mode):
        b = MockBackend(seed=3, auto_advance=False)
        b.open()
        b.set_load(0.6)
        b.set_fan_mode(mode)
        for _ in range(12):
            r = b.advance(10)
        return r
    assert settle(FanMode.SILENT).cpu_fan_pct < settle(FanMode.AUTO).cpu_fan_pct


def test_silent_shift_couples_fan_mode(mock):
    mock.set_shift_mode(ShiftMode.SILENT)
    assert mock.get_state().fan_mode is FanMode.SILENT
    mock.set_shift_mode(ShiftMode.BALANCED)
    assert mock.get_state().fan_mode is FanMode.AUTO


def test_all_setters_and_state(mock):
    mock.set_battery_threshold(60)
    mock.set_webcam(False)
    mock.set_fn_win_swap(True)
    mock.set_shift_mode(ShiftMode.ECO)
    s = mock.get_state()
    assert s.battery_threshold_pct == 60
    assert s.webcam_enabled is False
    assert s.fn_win_swapped is True
    assert s.shift_mode is ShiftMode.ECO
    assert "cpu_power_w" in s.extra
    s.extra["x"] = 1  # returned state is a copy
    assert "x" not in mock.get_state().extra
    assert [w for w, _ in mock.write_log] == ["battery_threshold", "webcam", "fn_win_swap", "shift_mode"]


def test_setters_validate(mock):
    with pytest.raises(SafetyError):
        mock.set_battery_threshold(30)
    with pytest.raises(SafetyError):
        mock.set_fan_mode(FanMode.BASIC)
    with pytest.raises(SafetyError):
        mock.set_fan_curve(FanCurve(cpu=(), gpu=()))
    assert mock.write_log == []


def test_close_restores_auto(mock):
    mock.set_fan_mode(FanMode.ADVANCED)
    mock.set_cooler_boost(True)
    mock.close()
    mock.open()
    s = mock.get_state()
    assert s.fan_mode is FanMode.AUTO and s.cooler_boost is False


def test_failure_injection():
    b = MockBackend(seed=1, auto_advance=False, read_fail_rate=1.0)
    b.open()
    with pytest.raises(BackendError):
        b.read()


def test_auto_advance_uses_clock():
    now = [100.0]
    b = MockBackend(seed=1, clock=lambda: now[0])
    b.open()
    b.set_load(1.0)
    b.set_shift_mode(ShiftMode.PERFORMANCE)
    first = b.read()
    now[0] += 60
    later = b.read()
    assert later.cpu_temp_c > first.cpu_temp_c


def test_thread_safety():
    b = MockBackend(seed=5)
    b.open()
    errors = []

    def reader():
        try:
            for _ in range(300):
                b.read()
                b.get_state()
        except Exception as e:  # pragma: no cover
            errors.append(e)

    def writer():
        try:
            for i in range(150):
                b.set_cooler_boost(i % 2 == 0)
                b.set_shift_mode(list(ShiftMode)[i % 4])
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors


def test_create_backend_mock(monkeypatch):
    assert isinstance(create_backend("mock"), MockBackend)
    monkeypatch.setenv("MSILCC_BACKEND", "mock")
    assert isinstance(create_backend(), MockBackend)
    with pytest.raises(BackendError):
        create_backend("nope")


def test_create_backend_falls_back_to_mock(monkeypatch, caplog):
    import msi_laptop_control_center.hw as hw
    monkeypatch.delenv("MSILCC_BACKEND", raising=False)
    monkeypatch.setattr(hw, "msi_wmi_schema_present", lambda: False)
    assert isinstance(create_backend(), MockBackend)
    assert "falling back" in caplog.text


def test_create_backend_msi_is_lazy(monkeypatch):
    import msi_laptop_control_center.hw as hw
    from msi_laptop_control_center.hw.msi_wmi import MsiWmiBackend
    monkeypatch.delenv("MSILCC_BACKEND", raising=False)
    monkeypatch.setattr(hw, "msi_wmi_schema_present", lambda: True)
    b = create_backend(allow_writes=True)
    assert isinstance(b, MsiWmiBackend)  # constructed only: never opened, no WMI touched
    assert not b.capabilities().can_write
