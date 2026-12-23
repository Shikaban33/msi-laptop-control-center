"""`MockBackend`: a thread-safe thermal/fan simulator of a Katana 15 B13VGK.

Physics (deliberately simple, but it reacts the way the real machine does):
- CPU/GPU load follows a seeded random walk with occasional bursts (or is pinned via `set_load`).
- Package power = idle + load * (cap - idle); the cap depends on the shift mode.
- Equilibrium temperature = ambient + power * R(fan duty); R falls as the fan speeds up.
  Temperatures approach equilibrium with first-order lag (CPU fast, GPU slower).
- Fan target duty comes from the active curve (factory curve in AUTO, a quieter one in SILENT,
  the user curve in ADVANCED), stepping like the EC does (speed of the highest threshold
  reached, no interpolation). Cooler Boost forces max duty. Duty ramps at a limited rate and
  RPM follows duty.

Time: by default `read()` advances the simulation by the wall-clock time since the last call.
Tests should pass `auto_advance=False` and drive time with `advance(seconds)`; with a `seed`
the whole run is deterministic.
"""
from __future__ import annotations

import math
import random
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace

from . import safety
from .base import (
    Backend,
    BackendError,
    Capabilities,
    FanCurve,
    FanCurvePoint,
    FanMode,
    HwReadings,
    HwState,
    ShiftMode,
)
from .ec_map import KATANA_15_B13V, capabilities_from_map

AMBIENT_C = 25.0
_STEP_S = 0.25              # integration sub-step
_MAX_ADVANCE_S = 30.0       # cap for one advance (e.g. after the laptop slept)
_DUTY_RAMP_PCT_S = 20.0     # how fast the fan duty can change


@dataclass(frozen=True, slots=True)
class _Thermal:
    idle_w: float
    r_min: float            # C/W at 100% duty
    r_max: float            # C/W at 0% duty
    tau_s: float            # thermal time constant
    max_rpm: int


_CPU = _Thermal(idle_w=6.0, r_min=0.95, r_max=1.8, tau_s=4.0, max_rpm=5600)
_GPU = _Thermal(idle_w=4.0, r_min=0.45, r_max=0.95, tau_s=10.0, max_rpm=5800)

# (CPU W, GPU W) power caps per scenario; B13VGK: i7-13620H, RTX 4070 Laptop up to ~105 W.
_POWER_CAPS: dict[ShiftMode, tuple[float, float]] = {
    ShiftMode.ECO: (15.0, 30.0),
    ShiftMode.SILENT: (25.0, 45.0),
    ShiftMode.BALANCED: (45.0, 80.0),
    ShiftMode.PERFORMANCE: (65.0, 105.0),
}

_SILENT_SCALE = 0.75        # SILENT fan mode: factory curve scaled down ...
_SILENT_CAP_PCT = 60        # ... and capped


def _step_speed(points: tuple[FanCurvePoint, ...], temp_c: float) -> int:
    """EC semantics: use the speed of the highest point whose threshold has been reached."""
    speed = points[0].speed_pct if points else 0
    for p in points:
        if temp_c >= p.temp_c:
            speed = p.speed_pct
        else:
            break
    return speed


def _silent_curve(curve: FanCurve, max_pct: int) -> FanCurve:
    def scale(pts: tuple[FanCurvePoint, ...]) -> tuple[FanCurvePoint, ...]:
        return tuple(FanCurvePoint(p.temp_c, min(_SILENT_CAP_PCT, max_pct, int(p.speed_pct * _SILENT_SCALE)))
                     for p in pts)
    return FanCurve(cpu=scale(curve.cpu), gpu=scale(curve.gpu))


class MockBackend(Backend):
    """Simulated MSI laptop. All setters work and go through `hw.safety`. can_write=True."""

    name = "mock"

    def __init__(
        self,
        seed: int | None = None,
        *,
        auto_advance: bool = True,
        require_open: bool = True,
        read_fail_rate: float = 0.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        seed: makes the load random walk (and injected failures) deterministic.
        auto_advance: read() advances the simulation by wall-clock time since the last read.
        require_open: raise BackendError when used before open() / after close(), like the
            real backend. Set False for quick scripts.
        read_fail_rate: probability (0..1) that read() raises BackendError, to test UI error paths.
        clock: monotonic time source (defaults to time.monotonic).
        """
        m = KATANA_15_B13V
        assert m.factory_curve is not None
        self._caps = capabilities_from_map(m, can_write=True, model="Katana 15 B13VGK (mock)")
        self._factory = m.factory_curve
        # Both inputs are fixed for the backend's lifetime, so build the SILENT curve once
        # instead of on every 0.25 s simulation step.
        self._silent = _silent_curve(self._factory, self._caps.max_fan_pct)
        self._lock = threading.RLock()
        self._rng = random.Random(seed)
        self._auto = auto_advance
        self._require_open = require_open
        self._fail_rate = read_fail_rate
        self._clock = clock or time.monotonic
        self._opened = False
        self._last_t: float | None = None
        self.write_log: list[tuple[str, object]] = []  # (setter, value), for tests/debugging

        self._state = HwState(
            shift_mode=ShiftMode.BALANCED,
            fan_mode=FanMode.AUTO,
            cooler_boost=False,
            battery_threshold_pct=100,
            webcam_enabled=True,
            fn_win_swapped=False,
            fan_curve=self._factory,
            extra={"backend": "mock", "firmware": "1585EMS1.109 (simulated)"},
        )
        self._pinned_load: tuple[float, float] | None = None
        self._load = [0.15, 0.10]
        self._burst_left = 0.0
        self._temp = [45.0, 40.0]
        self._duty = [float(self._factory.cpu[0].speed_pct), float(self._factory.gpu[0].speed_pct)]
        self._power = [0.0, 0.0]

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        with self._lock:
            self._opened = True
            self._last_t = self._clock()

    def close(self) -> None:
        with self._lock:
            # Mirror the real backend: leave the "firmware" in AUTO with boost off.
            self._state.fan_mode = FanMode.AUTO
            self._state.cooler_boost = False
            self._opened = False

    def _check_open(self) -> None:
        if self._require_open and not self._opened:
            raise BackendError("mock backend is not open")

    # ------------------------------------------------------------------ reads
    def capabilities(self) -> Capabilities:
        return self._caps

    def read(self) -> HwReadings:
        with self._lock:
            self._check_open()
            if self._auto:
                now = self._clock()
                if self._last_t is not None:
                    self._advance_locked(now - self._last_t)
                self._last_t = now
            if self._fail_rate and self._rng.random() < self._fail_rate:
                raise BackendError("mock: simulated read failure")
            return self._readings_locked()

    def get_state(self) -> HwState:
        with self._lock:
            self._check_open()
            s = self._state
            extra = dict(s.extra)
            extra.update(cpu_power_w=round(self._power[0], 1), gpu_power_w=round(self._power[1], 1),
                         cpu_load=round(self._load[0], 3), gpu_load=round(self._load[1], 3))
            return replace(s, extra=extra)  # copy: callers cannot mutate our state

    # ------------------------------------------------------------------ simulation controls
    def advance(self, seconds: float) -> HwReadings:
        """Advance the simulation by `seconds` and return the new readings (tests, demos)."""
        with self._lock:
            self._advance_locked(seconds)
            if self._last_t is not None:
                self._last_t = self._clock()
            return self._readings_locked()

    def set_load(self, cpu: float | None, gpu: float | None = None) -> None:
        """Pin the load (0..1) of CPU and GPU; `set_load(None)` resumes the random walk."""
        with self._lock:
            if cpu is None:
                self._pinned_load = None
            else:
                c = min(1.0, max(0.0, cpu))
                g = min(1.0, max(0.0, gpu if gpu is not None else cpu))
                self._pinned_load = (c, g)
                self._load = [c, g]

    def _readings_locked(self) -> HwReadings:
        rpm = []
        for i, th in enumerate((_CPU, _GPU)):
            d = self._duty[i]
            if d < 1.0:
                rpm.append(0)
            else:
                jitter = 1.0 + self._rng.uniform(-0.01, 0.01)
                rpm.append(int(round(th.max_rpm * d / 100.0 * jitter / 10.0)) * 10)
        return HwReadings(
            cpu_temp_c=float(round(self._temp[0])),
            gpu_temp_c=float(round(self._temp[1])),
            cpu_fan_rpm=rpm[0],
            gpu_fan_rpm=rpm[1],
            cpu_fan_pct=int(round(self._duty[0])),
            gpu_fan_pct=int(round(self._duty[1])),
        )

    def _active_curve_locked(self) -> FanCurve:
        s = self._state
        if s.fan_mode is FanMode.ADVANCED and s.fan_curve is not None:
            return s.fan_curve
        if s.fan_mode is FanMode.SILENT:
            return self._silent
        return self._factory

    def _advance_locked(self, seconds: float) -> None:
        remaining = min(max(0.0, seconds), _MAX_ADVANCE_S)
        while remaining > 1e-9:
            dt = min(_STEP_S, remaining)
            self._step_locked(dt)
            remaining -= dt

    def _step_locked(self, dt: float) -> None:
        s = self._state
        self._update_load(dt)
        caps = _POWER_CAPS[s.shift_mode or ShiftMode.BALANCED]
        curve = self._active_curve_locked()
        max_pct = float(self._caps.max_fan_pct)
        for i, (th, pts) in enumerate(((_CPU, curve.cpu), (_GPU, curve.gpu))):
            power = th.idle_w + self._load[i] * max(0.0, caps[i] - th.idle_w)
            self._power[i] = power
            # Cooler Boost = full speed (100 % duty); curve points may go higher (up to max_pct).
            target = min(100.0, max_pct) if s.cooler_boost else min(max_pct, float(_step_speed(pts, self._temp[i])))
            step = _DUTY_RAMP_PCT_S * dt
            self._duty[i] += max(-step, min(step, target - self._duty[i]))
            frac = min(1.0, self._duty[i] / 100.0)
            r = th.r_max - (th.r_max - th.r_min) * frac
            t_eq = AMBIENT_C + power * r
            self._temp[i] += (t_eq - self._temp[i]) * (1.0 - math.exp(-dt / th.tau_s))

    def _update_load(self, dt: float) -> None:
        if self._pinned_load is not None:
            self._load = list(self._pinned_load)
            return
        rng = self._rng
        if self._burst_left > 0:
            self._burst_left -= dt
        elif rng.random() < 0.02 * dt:  # ~ one burst per 50 s
            self._burst_left = rng.uniform(5.0, 30.0)
        sigma = 0.08 * math.sqrt(dt)
        for i in range(2):
            target = 0.9 if self._burst_left > 0 else 0.15
            drift = (target - self._load[i]) * 0.3 * dt
            self._load[i] = min(1.0, max(0.0, self._load[i] + drift + rng.gauss(0.0, sigma)))

    # ------------------------------------------------------------------ writes
    def _record(self, what: str, value: object) -> None:
        self._check_open()
        self.write_log.append((what, value))

    @safety.guarded_write(safety.validate_shift_mode)
    def set_shift_mode(self, mode: ShiftMode) -> None:
        with self._lock:
            self._record("shift_mode", mode)
            # Same coupling as the real firmware recipes: Silent scenario => silent fan mode.
            if mode is ShiftMode.SILENT:
                self._state.fan_mode = FanMode.SILENT
            elif self._state.fan_mode is FanMode.SILENT:
                self._state.fan_mode = FanMode.AUTO
            self._state.shift_mode = mode

    @safety.guarded_write(safety.validate_fan_mode)
    def set_fan_mode(self, mode: FanMode) -> None:
        with self._lock:
            self._record("fan_mode", mode)
            self._state.fan_mode = mode

    @safety.guarded_write(safety.validate_curve)
    def set_fan_curve(self, curve: FanCurve) -> None:
        with self._lock:
            self._record("fan_curve", curve)
            self._state.fan_curve = curve

    @safety.guarded_write(safety.validate_cooler_boost)
    def set_cooler_boost(self, on: bool) -> None:
        with self._lock:
            self._record("cooler_boost", on)
            self._state.cooler_boost = on

    @safety.guarded_write(safety.validate_battery_threshold)
    def set_battery_threshold(self, pct: int) -> None:
        with self._lock:
            self._record("battery_threshold", pct)
            self._state.battery_threshold_pct = pct

    @safety.guarded_write(safety.validate_webcam)
    def set_webcam(self, on: bool) -> None:
        with self._lock:
            self._record("webcam", on)
            self._state.webcam_enabled = on

    @safety.guarded_write(safety.validate_fn_win_swap)
    def set_fn_win_swap(self, on: bool) -> None:
        with self._lock:
            self._record("fn_win_swap", on)
            self._state.fn_win_swapped = on
