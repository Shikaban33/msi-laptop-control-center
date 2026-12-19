"""View-model between the pages and the hardware/telemetry layers.

Pages only talk to `Controller`. It owns the `Backend` (for writes and state reads) and the
`TelemetryPoller` (for snapshots), keeps the sparkline `History`, and runs every backend call on a
single background worker so the GUI thread never blocks on the EC/WMI. Results come back through
Qt signals (queued onto the GUI thread).

Settings are a plain dict (see `DEFAULT_SETTINGS`); every change is re-emitted through
`settings_changed(dict)` so the integration layer can persist it.
"""
from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QObject, QThreadPool, Signal, Slot

from ..cputune import CpuTopology, CpuTuningError, ProcessorTuning, sanitize_backup
from ..hw import ec_map, safety
from ..hw.base import Backend, BackendError, Capabilities, FanCurve, FanCurvePoint, FanMode, HwState, ShiftMode
from ..powerplan import PowerPlan, PowerPlanError, PowerPlans
from ..telemetry import Collector, GpuPolicy, History, Snapshot
from ..telemetry.poller import HIDDEN_INTERVAL_MS, TelemetryPoller

log = logging.getLogger(__name__)

HISTORY_SECONDS = 120
REFRESH_CHOICES_MS = (500, 1000, 2000, 5000)
#: Write labels (also shown in error toasts) the controller reacts to after a successful write.
SHIFT_WRITE_LABEL = "Performance mode"
FAN_WRITE_LABELS = frozenset({"Fan mode", "Fan curve", "Fan settings"})

DEFAULT_SETTINGS: dict[str, Any] = {
    "refresh_ms": 1000,              # telemetry interval while the window is visible
    "gpu_policy": GpuPolicy.WHEN_ACTIVE.value,   # "off" | "when_active" | "always"
    "start_minimized": False,
    "minimize_to_tray": True,
    "temp_unit": "C",                # "C" | "F"
    "hw_writes_enabled": True,       # on by default (user choice); writes also need Capabilities.can_write
    "experimental_curve_writes": False,  # passed to create_backend(...) by the app; needs a restart
    "tray_hint_shown": False,        # one-time "still running in the tray" balloon was shown
    # Last performance mode chosen in the app ("" = none yet); re-applied at startup when
    # `restore_shift_mode` is on, so the mode survives reboots without MSI Center.
    "last_shift_mode": "",
    "restore_shift_mode": True,
    # Last fan mode (+ curve when ADVANCED) chosen in the app ("" / {} = none yet). Re-applied at
    # startup and after a performance-mode change reset it (leaving Silent sets the fans to AUTO),
    # while `restore_fan_settings` is on. Closing the app still hands the fans back to the firmware.
    "last_fan_mode": "",
    "last_fan_curve": {},            # {"cpu": [[temp_c, pct], ...], "gpu": [...]}
    "restore_fan_settings": True,
    # User profiles (see msi_laptop_control_center.profiles): name -> profile dict. Auto-switch targets
    # are profile names ("" = off) applied on an AC/battery change, only while writes are enabled.
    "profiles": {},
    "auto_profile_ac": "",
    "auto_profile_battery": "",
    # Original processor power settings ({alias: [ac, dc]}) saved before the first change made by the
    # Processor tuning card; "Restore original" writes them back and clears this.
    "cpu_tuning_backup": {},
}

CollectorFactory = Callable[[Backend, GpuPolicy], Collector]


def _sanitize(settings: dict[str, Any]) -> dict[str, Any]:
    s = dict(DEFAULT_SETTINGS)
    s.update({k: v for k, v in settings.items()})
    try:
        s["refresh_ms"] = max(250, min(10_000, int(s["refresh_ms"])))
    except (TypeError, ValueError):
        s["refresh_ms"] = DEFAULT_SETTINGS["refresh_ms"]
    if s["gpu_policy"] not in {p.value for p in GpuPolicy}:
        s["gpu_policy"] = DEFAULT_SETTINGS["gpu_policy"]
    if s["temp_unit"] not in ("C", "F"):
        s["temp_unit"] = "C"
    if s["last_shift_mode"] not in {"", *(m.value for m in ShiftMode)}:
        s["last_shift_mode"] = ""
    if s["last_fan_mode"] not in {"", *(m.value for m in FanMode)}:
        s["last_fan_mode"] = ""
    if s["last_fan_curve"] and curve_from_json(s["last_fan_curve"]) is None:
        s["last_fan_curve"] = {}
    for key in ("start_minimized", "minimize_to_tray", "hw_writes_enabled", "experimental_curve_writes",
                "tray_hint_shown", "restore_shift_mode", "restore_fan_settings"):
        s[key] = bool(s[key])
    if not isinstance(s["profiles"], dict):
        s["profiles"] = {}
    for key in ("auto_profile_ac", "auto_profile_battery"):
        if not isinstance(s[key], str) or s[key] not in s["profiles"]:
            s[key] = ""
    s["cpu_tuning_backup"] = sanitize_backup(s["cpu_tuning_backup"])
    return s


class Controller(QObject):
    snapshot = Signal(object)            # telemetry.Snapshot (GUI thread)
    state_changed = Signal(object)       # hw.base.HwState
    error = Signal(str)                  # human readable, shown as a toast
    write_finished = Signal(str, bool)   # (operation, ok)
    busy_changed = Signal(bool)
    writable_changed = Signal(bool)
    settings_changed = Signal(dict)
    history_reset = Signal()
    #: (plans: tuple[PowerPlan, ...], active guid | None) after a refresh or a switch
    power_plans_changed = Signal(object, object)
    #: processor tuning values ({alias: (ac, dc)}) after a refresh, apply or restore
    cpu_tuning_changed = Signal(object)

    _job_done = Signal(str, object, object, bool)   # worker -> GUI: (op, error|None, HwState|None, is_write)

    def __init__(
        self,
        backend: Backend,
        settings: dict[str, Any] | None = None,
        *,
        collector_factory: CollectorFactory | None = None,
        power_plans: PowerPlans | None = None,
        cpu_tuning: ProcessorTuning | None = None,
        cpu_topology: CpuTopology | None = None,
        parent: QObject | None = None,
    ) -> None:
        """
        backend: an *opened* backend (`ui.run` opens/closes it).
        collector_factory: `(backend, gpu_policy) -> Collector`; defaults to `Collector.create_default`.
            Tests inject a collector built on fake psutil so nothing real is touched.
        power_plans: Windows power plan provider (None hides the power plan controls).
        cpu_tuning: processor power settings provider (None hides the Processor tuning card).
        cpu_topology: P-core/E-core layout for the dashboard Cores view (None = flat layout).
        """
        super().__init__(parent)
        self._backend = backend
        self._caps: Capabilities = backend.capabilities()
        self._settings = _sanitize(settings or {})
        self._collector_factory = collector_factory
        self._history = History(self._history_capacity())
        self._latest: Snapshot | None = None
        self._state = HwState()
        self._state_loaded = False
        self._restore_checked = False
        self._initial_curve: FanCurve | None = None
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)          # serialises all backend calls from the UI
        self._pending = 0
        self._poller: Any = None
        self._visible = True
        self._shut_down = False
        #: Optional `profiles.ProfileManager`, attached by the app layer (pages show a card if set).
        self.profiles: Any = None
        #: Optional `autostart.Autostart`, attached by the app layer for the real backend only.
        self.autostart: Any = None
        self._power_plans = power_plans
        self._plans: tuple[PowerPlan, ...] = ()
        self._active_plan: str | None = None
        self._cpu_tuning = cpu_tuning
        self._cpu_topology = cpu_topology
        self._cpu_values: dict[str, tuple[int, int]] | None = None
        self._job_done.connect(self._on_job_done)

    # ------------------------------------------------------------------ read-only properties
    @property
    def backend_name(self) -> str:
        return self._backend.name

    @property
    def capabilities(self) -> Capabilities:
        return self._caps

    @property
    def state(self) -> HwState:
        return self._state

    @property
    def state_loaded(self) -> bool:
        return self._state_loaded

    @property
    def latest(self) -> Snapshot | None:
        return self._latest

    @property
    def history(self) -> History:
        return self._history

    @property
    def settings(self) -> dict[str, Any]:
        return dict(self._settings)

    @property
    def temp_unit(self) -> str:
        return self._settings["temp_unit"]

    @property
    def writes_enabled(self) -> bool:
        return self._settings["hw_writes_enabled"]

    @property
    def backend_can_write(self) -> bool:
        """The backend can write on this machine, possibly only after the user enables writes
        (the real backend reports can_write=False until `set_allow_writes(True)`)."""
        return self._caps.can_write or bool(getattr(self._backend, "writes_possible", False))

    @property
    def can_write(self) -> bool:
        return self._caps.can_write and self._settings["hw_writes_enabled"]

    def read_only_reason(self) -> str | None:
        """None when writes are possible, else a sentence for the banner."""
        if not self.backend_can_write:
            return (f"The '{self._backend.name}' backend is read-only on this machine "
                    f"({self._caps.model}). Controls are shown for reference only.")
        if not self._settings["hw_writes_enabled"]:
            return "Hardware writes are disabled. Enable them in Settings to change modes, fans and battery."
        return None

    @property
    def busy(self) -> bool:
        return self._pending > 0

    @property
    def poller(self) -> Any:
        return self._poller

    # ------------------------------------------------------------------ lifecycle
    def start(self, *, poll: bool = True) -> None:
        """Start telemetry (unless `poll` is False) and load the hardware state in the background."""
        if poll and self._poller is None:
            self._poller = self._make_poller()
            self._poller.start()
        self.refresh_state()
        self.refresh_power_plans()
        self.refresh_cpu_tuning()

    def shutdown(self) -> None:
        """Stop telemetry and wait for pending writes. Idempotent. Does not close the backend."""
        if self._shut_down:
            return
        self._shut_down = True
        if self._poller is not None:
            self._poller.stop()
            self._poller = None
        self._pool.waitForDone(5000)

    def _make_poller(self) -> Any:
        policy = GpuPolicy(self._settings["gpu_policy"])
        factory = self._collector_factory
        backend = self._backend
        if factory is None:
            make = lambda: Collector.create_default(backend, gpu_policy=policy)  # noqa: E731
        else:
            make = lambda: factory(backend, policy)  # noqa: E731
        poller = TelemetryPoller(backend, interval_ms=self._current_interval(), collector_factory=make,
                                 gpu_policy=policy, parent=self)
        poller.snapshot_ready.connect(self.inject_snapshot)
        # Bound QObject slot, not a lambda: `error` is emitted from the poller's worker thread and a
        # receiver object is what guarantees a queued delivery on the GUI thread.
        poller.error.connect(self._on_poller_error)
        return poller

    @Slot(str)
    def _on_poller_error(self, msg: str) -> None:
        self.error.emit(f"Telemetry stopped: {msg}")

    def _restart_poller(self) -> None:
        if self._poller is None or self._shut_down:
            return
        self._poller.stop()
        self._poller.deleteLater()
        self._poller = self._make_poller()
        self._poller.start()

    def _current_interval(self) -> int:
        ms = self._settings["refresh_ms"]
        return ms if self._visible else max(ms, HIDDEN_INTERVAL_MS)

    def _history_capacity(self) -> int:
        return max(30, min(1200, math.ceil(HISTORY_SECONDS * 1000 / self._settings["refresh_ms"])))

    @Slot(bool)
    def set_ui_visible(self, visible: bool) -> None:
        """Window shown/hidden/minimised: slow the poller down while nobody is looking."""
        if visible == self._visible:
            return
        self._visible = visible
        if self._poller is not None:
            self._poller.set_interval(self._current_interval())
            if visible:
                self._poller.poll_now()
        if visible:
            self.refresh_state()
            self.refresh_power_plans()

    @property
    def ui_visible(self) -> bool:
        return self._visible

    # ------------------------------------------------------------------ telemetry
    @Slot(object)
    def inject_snapshot(self, snap: Snapshot) -> None:
        """Poller slot (GUI thread). Also used by tests to feed snapshots directly."""
        self._latest = snap
        self._history.push(snap)
        self.snapshot.emit(snap)

    # ------------------------------------------------------------------ settings
    def set_setting(self, key: str, value: Any) -> None:
        self.update_settings({key: value})

    def update_settings(self, changes: dict[str, Any]) -> None:
        unknown = set(changes) - set(DEFAULT_SETTINGS)
        if unknown:
            log.warning("ignoring unknown settings: %s", sorted(unknown))
        new = _sanitize({**self._settings, **{k: v for k, v in changes.items() if k in DEFAULT_SETTINGS}})
        old = self._settings
        if new == old:
            return
        self._settings = new
        if new["refresh_ms"] != old["refresh_ms"]:
            self._history = History(self._history_capacity())
            if self._latest is not None:
                self._history.push(self._latest)
            self.history_reset.emit()
            if self._poller is not None:
                self._poller.set_interval(self._current_interval())
        if new["gpu_policy"] != old["gpu_policy"]:
            # GpuMonitor.set_policy is poller-thread only, so we rebuild the poller instead.
            self._restart_poller()
        if new["hw_writes_enabled"] != old["hw_writes_enabled"]:
            # The real backend has its own write switch (defence in depth below this UI gate); keep
            # it in step so enabling writes in Settings works without a restart. It may do EC I/O
            # (switching off restores firmware fan control), so it runs on the worker; the new
            # capabilities are picked up in _on_job_done.
            setter = getattr(self._backend, "set_allow_writes", None)
            if callable(setter):
                allow = bool(new["hw_writes_enabled"])
                self._submit("Hardware writes", lambda _b: setter(allow), is_write=False)
            self.writable_changed.emit(self.can_write)
        self.settings_changed.emit(dict(new))

    # ------------------------------------------------------------------ fan curve helpers (pure)
    def validate_curve(self, curve: FanCurve) -> str | None:
        """Run hw.safety on the GUI thread (pure, microseconds). Returns an error message or None."""
        try:
            safety.validate_curve(self._caps, curve)
        except BackendError as e:
            return str(e)
        return None

    def factory_curve(self) -> FanCurve | None:
        """Firmware default curve. The Backend API has no getter, so look it up from the EC map
        (by firmware string, then by model) and fall back to the curve read at startup."""
        get = getattr(self._backend, "factory_curve", None)
        try:
            fc = get() if callable(get) else get
        except Exception:  # noqa: BLE001
            fc = None
        n = self._caps.curve_points
        if isinstance(fc, FanCurve) and len(fc.cpu) == n:
            return fc
        fw = self._state.extra.get("firmware")
        m = ec_map.find_map(str(fw)) if fw else None
        if m is None:
            m = next((mm for mm in ec_map.EC_MAPS if any(name in self._caps.model for name in mm.models)), None)
        if m is not None and m.factory_curve is not None and len(m.factory_curve.cpu) == n:
            return m.factory_curve
        return self._initial_curve

    # ------------------------------------------------------------------ actions (all async)
    @Slot()
    def refresh_state(self) -> None:
        self._submit("Read state", None, is_write=False)

    @Slot(object)
    def set_shift_mode(self, mode: ShiftMode) -> None:
        self._write(SHIFT_WRITE_LABEL, lambda b: b.set_shift_mode(mode))

    @Slot(bool)
    def set_cooler_boost(self, on: bool) -> None:
        self._write("Cooler Boost", lambda b: b.set_cooler_boost(bool(on)))

    @Slot(object)
    def set_fan_mode(self, mode: FanMode) -> None:
        self._write("Fan mode", lambda b: b.set_fan_mode(mode))

    @Slot(object)
    def set_fan_curve(self, curve: FanCurve) -> None:
        self._write("Fan curve", lambda b: b.set_fan_curve(curve))

    def apply_fan_settings(self, mode: FanMode | None, curve: FanCurve | None) -> None:
        """Curve first, then mode, so switching to ADVANCED immediately uses the new curve."""
        def job(b: Backend) -> None:
            if curve is not None:
                b.set_fan_curve(curve)
            if mode is not None:
                b.set_fan_mode(mode)
        self._write("Fan settings", job)

    @Slot(int)
    def set_battery_threshold(self, pct: int) -> None:
        self._write("Battery charge limit", lambda b: b.set_battery_threshold(int(pct)))

    @Slot(bool)
    def set_webcam(self, on: bool) -> None:
        self._write("Webcam", lambda b: b.set_webcam(bool(on)))

    @Slot(bool)
    def set_fn_win_swap(self, on: bool) -> None:
        self._write("Fn/Win swap", lambda b: b.set_fn_win_swap(bool(on)))

    def _restore_shift_mode(self, state: HwState) -> bool:
        """Startup: put the remembered performance mode back if the firmware came up in another one.

        Returns True when a write was queued."""
        saved = self._settings["last_shift_mode"]
        if not saved or not self._settings["restore_shift_mode"] or not self.can_write:
            return False
        mode = ShiftMode(saved)
        if mode is state.shift_mode or mode not in self._caps.shift_modes:
            return False
        log.info("restoring remembered performance mode %s (firmware reports %s)", mode.value,
                 state.shift_mode.value if state.shift_mode else "unknown")
        self.set_shift_mode(mode)
        return True

    def _remember_fan_settings(self, state: HwState) -> None:
        """After a successful fan write: store the fan mode (+ curve when ADVANCED) for later restores."""
        if state.fan_mode is None:
            return
        changes: dict[str, Any] = {"last_fan_mode": state.fan_mode.value}
        if state.fan_mode is FanMode.ADVANCED and state.fan_curve is not None:
            changes["last_fan_curve"] = curve_to_json(state.fan_curve)
        self.update_settings(changes)

    def _restore_fan_settings(self, state: HwState) -> bool:
        """Re-apply the remembered fan mode/curve if the hardware differs. Returns True when queued.

        Skipped in the Silent performance mode: the firmware couples it to the silent fan mode."""
        saved = self._settings["last_fan_mode"]
        if not saved or not self._settings["restore_fan_settings"] or not self.can_write:
            return False
        if state.shift_mode is ShiftMode.SILENT:
            return False
        mode = FanMode(saved)
        if mode not in self._caps.fan_modes:
            return False
        curve = None
        if mode is FanMode.ADVANCED:
            curve = curve_from_json(self._settings["last_fan_curve"])
            if curve is not None and self.validate_curve(curve) is not None:
                log.warning("remembered fan curve rejected by the safety checks; not restored")
                return False
            if curve is None and state.fan_curve is None:
                return False   # no curve to run ADVANCED with
        same_curve = curve is None or curve == state.fan_curve
        if mode is state.fan_mode and same_curve:
            return False
        log.info("restoring remembered fan mode %s (hardware reports %s)", mode.value,
                 state.fan_mode.value if state.fan_mode else "unknown")
        self.apply_fan_settings(mode, None if same_curve else curve)
        return True

    # ------------------------------------------------------------------ Windows power plans
    # Not a firmware write: switching the plan is an ordinary Windows user setting, so it is not gated
    # by `hw_writes_enabled`. The powrprof calls are fast local calls and run on the GUI thread.
    @property
    def has_power_plans(self) -> bool:
        return self._power_plans is not None

    @property
    def power_plans(self) -> tuple[PowerPlan, ...]:
        return self._plans

    @property
    def active_power_plan(self) -> str | None:
        return self._active_plan

    @property
    def can_open_power_options(self) -> bool:
        return self._power_plans is not None and self._power_plans.can_open_settings

    @Slot()
    def refresh_power_plans(self) -> None:
        if self._power_plans is None or self._shut_down:
            return
        try:
            plans, active = self._power_plans.list(), self._power_plans.active()
        except (PowerPlanError, OSError) as e:
            log.warning("reading power plans failed: %s", e)
            return
        if (plans, active) != (self._plans, self._active_plan):
            self._plans, self._active_plan = plans, active
            self.power_plans_changed.emit(plans, active)

    @Slot(str)
    def set_power_plan(self, guid: str) -> None:
        if self._power_plans is None:
            return
        try:
            self._power_plans.set_active(guid)
        except (PowerPlanError, OSError) as e:
            self.error.emit(f"Power plan: {e}")
        self._plans = ()   # force a re-emit so the selection snaps to the real state
        self.refresh_power_plans()

    @Slot()
    def open_power_options(self) -> None:
        if self._power_plans is None:
            return
        try:
            self._power_plans.open_settings()
        except (PowerPlanError, OSError) as e:
            self.error.emit(str(e))

    # ------------------------------------------------------------------ processor tuning (cputune)
    # Windows power plan settings like the plan switch above: not gated by `hw_writes_enabled`, fast local
    # calls on the GUI thread. The original values are saved in settings before the first change.
    @property
    def has_cpu_tuning(self) -> bool:
        return self._cpu_tuning is not None

    @property
    def cpu_topology(self) -> CpuTopology | None:
        return self._cpu_topology

    @property
    def cpu_tuning_values(self) -> dict[str, tuple[int, int]]:
        """Last read {alias: (charger, battery)} values ({} before the first read or on failure)."""
        return dict(self._cpu_values or {})

    @property
    def cpu_tuning_backup(self) -> dict[str, list[int]]:
        return dict(self._settings["cpu_tuning_backup"])

    @Slot()
    def refresh_cpu_tuning(self) -> None:
        if self._cpu_tuning is None or self._shut_down:
            return
        try:
            values = self._cpu_tuning.read()
        except (CpuTuningError, OSError) as e:
            log.warning("reading processor settings failed: %s", e)
            return
        if values != self._cpu_values:
            self._cpu_values = values
            self.cpu_tuning_changed.emit(dict(values))

    def apply_cpu_tuning(self, changes: dict[str, int]) -> bool:
        """Write `changes` ({alias: value}, same value on charger and battery). Returns True on success."""
        if self._cpu_tuning is None or not changes:
            return False
        ok = True
        saved_backup = False
        try:
            current = self._cpu_tuning.read()
            if not self._settings["cpu_tuning_backup"]:
                self.set_setting("cpu_tuning_backup", {k: [ac, dc] for k, (ac, dc) in current.items()})
                saved_backup = True
            self._cpu_tuning.write(changes)
        except (CpuTuningError, OSError) as e:
            ok = False
            self.error.emit(f"Processor tuning: {e}")
        self._cpu_values = None   # force a re-emit so the card snaps to the real state
        self.refresh_cpu_tuning()
        if not ok and saved_backup and self._cpu_values is not None:
            # Nothing was changed: drop the backup again so "Restore original" stays meaningful.
            backup = {k: tuple(v) for k, v in self._settings["cpu_tuning_backup"].items()}
            if all(self._cpu_values.get(k) == v for k, v in backup.items()):
                self.set_setting("cpu_tuning_backup", {})
        return ok

    def restore_cpu_tuning(self) -> bool:
        """Write the saved original values back and clear the backup. Returns True on success."""
        backup = self._settings["cpu_tuning_backup"]
        if self._cpu_tuning is None or not backup:
            return False
        try:
            self._cpu_tuning.write({k: (v[0], v[1]) for k, v in backup.items()})
        except (CpuTuningError, OSError) as e:
            self.error.emit(f"Processor tuning: {e}")
            ok = False
        else:
            self.set_setting("cpu_tuning_backup", {})
            ok = True
        self._cpu_values = None
        self.refresh_cpu_tuning()
        return ok

    # ------------------------------------------------------------------ worker plumbing
    def _write(self, label: str, fn: Callable[[Backend], None]) -> None:
        reason = self.read_only_reason()
        if reason is not None:
            self.error.emit(f"{label}: {reason}")
            self.write_finished.emit(label, False)
            # Re-emit the real state so optimistic widgets snap back.
            self.state_changed.emit(self._state)
            return
        self._submit(label, fn, is_write=True)

    def _submit(self, label: str, fn: Callable[[Backend], None] | None, *, is_write: bool) -> None:
        if self._shut_down:
            return
        self._pending += 1
        if self._pending == 1:
            self.busy_changed.emit(True)
        backend, done = self._backend, self._job_done

        def run() -> None:  # worker thread
            err: str | None = None
            if fn is not None:
                try:
                    fn(backend)
                except BackendError as e:
                    err = str(e)
                except Exception as e:  # noqa: BLE001 - never kill the worker
                    log.exception("%s failed", label)
                    err = f"unexpected error: {e!r}"
            try:
                state = backend.get_state()
            except Exception as e:  # noqa: BLE001
                state = None
                if err is None and not is_write:
                    err = str(e)
            try:
                done.emit(label, err, state, is_write)
            except RuntimeError:  # controller already destroyed (job outlived shutdown's wait)
                pass

        self._pool.start(run)

    @Slot(str, object, object, bool)
    def _on_job_done(self, label: str, err: str | None, state: HwState | None, is_write: bool) -> None:
        self._pending = max(0, self._pending - 1)
        if self._pending == 0:
            self.busy_changed.emit(False)
        try:
            caps = self._backend.capabilities()   # cheap; changes when the backend's write switch does
        except Exception:  # noqa: BLE001
            caps = self._caps
        if caps != self._caps:
            self._caps = caps
            self.writable_changed.emit(self.can_write)
        if state is not None:
            if self._initial_curve is None and state.fan_curve is not None:
                self._initial_curve = state.fan_curve
            self._state = state
            self._state_loaded = True
            self.state_changed.emit(state)
            if is_write and err is None and state.shift_mode is not None:
                self.set_setting("last_shift_mode", state.shift_mode.value)
            if is_write and err is None and label in FAN_WRITE_LABELS:
                self._remember_fan_settings(state)
            if not self._restore_checked:
                self._restore_checked = True
                # A restored performance mode re-applies the fans after it lands (branch below).
                if not self._restore_shift_mode(state):
                    self._restore_fan_settings(state)
            elif is_write and err is None and label == SHIFT_WRITE_LABEL and self._pending == 0:
                # Only when nothing else is queued: a profile queues its own fan settings after the mode.
                self._restore_fan_settings(state)
        if err is not None:
            self.error.emit(f"{label}: {err}")
        if is_write:
            self.write_finished.emit(label, err is None)

    def wait_idle(self, timeout_ms: int = 5000) -> bool:
        """Block until queued backend jobs finished (tests / shutdown). Results still need the event loop."""
        return self._pool.waitForDone(timeout_ms)


def curve_from_points(cpu: list[tuple[int, int]] | tuple[FanCurvePoint, ...],
                      gpu: list[tuple[int, int]] | tuple[FanCurvePoint, ...]) -> FanCurve:
    def conv(pts: Any) -> tuple[FanCurvePoint, ...]:
        return tuple(p if isinstance(p, FanCurvePoint) else FanCurvePoint(int(p[0]), int(p[1])) for p in pts)
    return FanCurve(cpu=conv(cpu), gpu=conv(gpu))


def curve_to_json(curve: FanCurve) -> dict[str, list[list[int]]]:
    return {"cpu": [[p.temp_c, p.speed_pct] for p in curve.cpu],
            "gpu": [[p.temp_c, p.speed_pct] for p in curve.gpu]}


def curve_from_json(raw: Any) -> FanCurve | None:
    """Parse a stored curve ({"cpu": [[t, pct], ...], "gpu": [...]}); None if missing or malformed."""
    if not isinstance(raw, dict):
        return None

    def pts(key: str) -> tuple[FanCurvePoint, ...] | None:
        v = raw.get(key)
        if not isinstance(v, list) or not 1 <= len(v) <= 16:
            return None
        out = []
        for p in v:
            if (not isinstance(p, list) or len(p) != 2
                    or not all(isinstance(x, int) and not isinstance(x, bool) for x in p)
                    or not (0 <= p[0] <= 110 and 0 <= p[1] <= 150)):
                return None
            out.append(FanCurvePoint(p[0], p[1]))
        return tuple(out)

    cpu, gpu = pts("cpu"), pts("gpu")
    return None if cpu is None or gpu is None else FanCurve(cpu=cpu, gpu=gpu)
