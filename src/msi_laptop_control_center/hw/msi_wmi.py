"""`MsiWmiBackend`: real backend talking to the EC through MSI's WMI interface.

Transport (see ec_map.py for register sources):
- Namespace ``root\\WMI``, class ``MSI_ACPI`` (instance ``ACPI\\PNP0C14\\0_0``), methods take and
  return a ``Package_32`` (``Bytes``: uint8[32]) in the parameter named ``Data``.
- ``Get_Data``: in Bytes[0] = EC address; out Bytes[0] = status (0 = failure), Bytes[1] = value.
- ``Set_Data``: in Bytes[0] = EC address, Bytes[1] = value.
- ``Get_EC``: out Bytes[0] = status, Bytes[1] = flags, Bytes[2:] = EC firmware string
  (``1585EMS1.109`` + date + time).
  Sources: https://docs.kernel.org/wmi/devices/msi-wmi-platform.html (MOF, status byte,
  Get_EC layout), https://github.com/wygodad/ghostdeck (Core/Ec.cs, docs/TECHNICAL.md §5:
  Get_Data/Set_Data byte layout, parameter name "Data", Get_EC string at offset 2).
- The schema (class) exists only after MSI Center (NBFoundation service) was installed once.
- The ACPI method behind WMI is not thread-safe (kernel docs), and COM objects are
  apartment-bound, so every WMI call runs on ONE dedicated worker thread owned by the backend.

Safety: read-only unless constructed with ``allow_writes=True`` AND the EC firmware matches a
known `EcMap`. Every setter is validated by `hw.safety.guarded_write` and verified by reading the
register back. Independently of the setters, the transport is wrapped in `_WriteGuard`: a
``Set_Data`` can only ever be issued for an address the matched map names, and only while writes
are enabled. Fan-curve writes are additionally off unless ``experimental_curve_writes=True``
while the map lists the curve registers as unverified; a curve is written as a transaction
(snapshot, write, roll back on any failure). `close()` (also registered with atexit) restores
AUTO fan mode, turns Cooler Boost off and puts back the original curve registers if this session
changed them.
"""
from __future__ import annotations

import atexit
import logging
import queue
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import wait as _wait_futures
from dataclasses import replace
from typing import Any, Protocol, TypeVar

from . import safety
from .base import (
    Backend,
    BackendAccessDenied,
    BackendError,
    Capabilities,
    FanCurve,
    FanCurvePoint,
    FanMode,
    HwReadings,
    HwState,
    ShiftMode,
    is_access_denied,
)
from .ec_map import (
    FW_VERSION_ADDRESS,
    FW_VERSION_LENGTH,
    GENERIC_READ_ONLY,
    RPM_DIVISOR,
    BitReg,
    CurveRegs,
    EcMap,
    capabilities_from_map,
    find_map,
)

log = logging.getLogger(__name__)

T = TypeVar("T")

WMI_NAMESPACE = "root\\WMI"
WMI_CLASS = "MSI_ACPI"
PACKAGE_CLASS = "Package_32"
PACKAGE_LEN = 32


class EcTransport(Protocol):
    """Byte-level EC access. Implementations are only ever used from the worker thread."""

    def firmware(self) -> str: ...
    def read_byte(self, addr: int) -> int: ...
    def write_byte(self, addr: int, value: int) -> None: ...


def _prop(obj: Any, name: str) -> Any:
    return obj.Properties_.Item(name)


class ComEcTransport:
    """EC access over an ``SWbemServices``-like object (real: win32com; tests: a fake).

    All COM objects (instance, Package_32 buffer, in-parameter objects) are created once and
    reused, so a byte read is a single ``ExecMethod_`` round trip.
    """

    def __init__(self, services: Any) -> None:
        instances = list(services.InstancesOf(WMI_CLASS))
        if not instances:
            raise BackendError(f"no {WMI_CLASS} instance in {WMI_NAMESPACE} (MSI firmware interface missing)")
        self._inst = instances[0]
        self._pkg = services.Get(PACKAGE_CLASS).SpawnInstance_()
        methods = self._inst.Methods_
        self._get_in = methods.Item("Get_Data").InParameters.SpawnInstance_()
        self._set_in = methods.Item("Set_Data").InParameters.SpawnInstance_()

    def _exec(self, method: str, in_params: Any, addr: int, value: int = 0) -> list[int]:
        buf = [0] * PACKAGE_LEN
        buf[0] = addr
        buf[1] = value
        _prop(self._pkg, "Bytes").Value = buf
        _prop(in_params, "Data").Value = self._pkg
        out = self._inst.ExecMethod_(method, in_params)
        return self._bytes_of(out)

    @staticmethod
    def _bytes_of(out: Any) -> list[int]:
        data = _prop(out, "Data").Value
        raw = _prop(data, "Bytes").Value
        if raw is None:
            raise BackendError("WMI returned an empty package")
        return [int(b) & 0xFF for b in raw]

    def read_byte(self, addr: int) -> int:
        out = self._exec("Get_Data", self._get_in, addr)
        if len(out) < 2 or out[0] == 0:
            raise BackendError(f"Get_Data(0x{addr:02X}) reported failure")
        return out[1]

    def write_byte(self, addr: int, value: int) -> None:
        self._exec("Set_Data", self._set_in, addr, value)

    def firmware(self) -> str:
        """EC firmware string via Get_EC; falls back to reading EC 0xA0..0xAB with Get_Data."""
        try:
            out = self._bytes_of(self._inst.ExecMethod_("Get_EC"))
            if out and out[0] != 0:
                fw = _ascii(out[2:])[:FW_VERSION_LENGTH]
                if fw:
                    return fw
        except Exception as e:  # noqa: BLE001 - fall back below
            log.debug("Get_EC failed (%s), falling back to EC 0xA0", e)
        raw = [self.read_byte(FW_VERSION_ADDRESS + i) for i in range(FW_VERSION_LENGTH)]
        return _ascii(raw)


def _ascii(raw: list[int]) -> str:
    chars = []
    for b in raw:
        if b == 0:
            break
        if 32 <= b < 127:
            chars.append(chr(b))
    return "".join(chars).strip()


def default_transport_factory() -> ComEcTransport:
    """Connect to the real WMI service. Runs on the backend worker thread (COM initialised there)."""
    try:
        import win32com.client  # type: ignore[import-not-found]
    except ImportError as e:
        raise BackendError("pywin32 is not installed (Windows only)") from e
    locator = win32com.client.Dispatch("WbemScripting.SWbemLocator")
    services = locator.ConnectServer(".", WMI_NAMESPACE)
    return ComEcTransport(services)


class _WriteGuard:
    """Last line of defence in front of ``Set_Data``, below the setters and their validators.

    `allowed()` returns the addresses that may be written right now (empty while read-only).
    """

    def __init__(self, inner: EcTransport, allowed: Callable[[], frozenset[int]]) -> None:
        self._inner = inner
        self._allowed = allowed

    def firmware(self) -> str:
        return self._inner.firmware()

    def read_byte(self, addr: int) -> int:
        return self._inner.read_byte(addr)

    def write_byte(self, addr: int, value: int) -> None:
        if isinstance(addr, bool) or isinstance(value, bool) or not isinstance(addr, int) \
                or not isinstance(value, int) or not 0 <= addr <= 0xFF or not 0 <= value <= 0xFF:
            raise safety.SafetyError(f"EC write refused: malformed address/value {addr!r}={value!r}")
        if addr not in self._allowed():
            raise safety.SafetyError(f"EC write refused: 0x{addr:02X} is not writable in this session")
        self._inner.write_byte(addr, value)


def _map_write_addrs(m: EcMap, *, curves: bool) -> frozenset[int]:
    """Every EC address the backend may write for map `m`."""
    addrs: set[int] = set()
    for a in (m.shift_mode_addr, m.fan_mode_addr, m.charge_control_addr,
              m.super_battery_addr if m.super_battery_mask else None):
        if a is not None:
            addrs.add(a)
    for reg in (m.cooler_boost, m.webcam, m.fn_win_swap):
        if reg is not None:
            addrs.add(reg.address)
    if curves:
        addrs.update(_curve_addrs(m))
    return frozenset(addrs)


def _curve_addrs(m: EcMap) -> tuple[int, ...]:
    out: list[int] = []
    for fan in (m.cpu, m.gpu):
        c = fan.curve
        if c is not None:
            out += [*c.speed_addrs, *c.temp_addrs, *(c.down_temp_addrs or ())]
    return tuple(out)


class _Worker:
    """Single daemon thread that owns the COM apartment and serialises all WMI calls.

    A daemon thread (not ThreadPoolExecutor) so that it is still alive while atexit handlers run.
    """

    def __init__(self, com_init: bool) -> None:
        self._q: queue.SimpleQueue[tuple[Callable[[], Any], Future[Any]] | None] = queue.SimpleQueue()
        self._com_init = com_init
        self._thread = threading.Thread(target=self._loop, name="msi-wmi", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        pythoncom = None
        if self._com_init:
            try:
                import pythoncom as _pc  # type: ignore[import-not-found]
                _pc.CoInitialize()
                pythoncom = _pc
            except ImportError:
                pass
        try:
            while (item := self._q.get()) is not None:
                fn, fut = item
                if fut.set_running_or_notify_cancel():
                    try:
                        fut.set_result(fn())
                    except BaseException as e:  # noqa: BLE001 - delivered to caller
                        fut.set_exception(e)
        finally:
            if pythoncom is not None:
                pythoncom.CoUninitialize()

    @property
    def alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, fn: Callable[[], T]) -> Future[T]:
        fut: Future[T] = Future()
        if threading.current_thread() is self._thread:  # re-entrant use from inside a job
            try:
                fut.set_result(fn())
            except BaseException as e:  # noqa: BLE001 - delivered to caller
                fut.set_exception(e)
        else:
            self._q.put((fn, fut))
        return fut

    def call(self, fn: Callable[[], T], timeout: float) -> T:
        return self.submit(fn).result(timeout)

    def stop(self, timeout: float = 2.0) -> None:
        self._q.put(None)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)


_TEMP_RANGE = (1, 119)        # plausible EC temperature readings
_MAX_PLAUSIBLE_RPM = 9000
_SLOW_READ_S = 0.040          # if read() gets slower than this, refresh RPM less often
_RPM_DECIMATE = 3
_RPM_EVERY = 2                # RPM = 2 EC reads per fan; fans change slowly, so refresh every 2nd read


class MsiWmiBackend(Backend):
    name = "msi"

    def __init__(
        self,
        allow_writes: bool = False,
        *,
        transport_factory: Callable[[], EcTransport] | None = None,
        call_timeout_s: float = 5.0,
        register_atexit: bool = True,
        experimental_curve_writes: bool = False,
        stuck_wait_s: float = 10.0,
    ) -> None:
        """
        allow_writes: enable setters (only effective if the EC firmware matches a known map).
        experimental_curve_writes: also allow `set_fan_curve` when the map marks the curve
            registers as unverified for this firmware. Off by default: a wrong layout would write
            fan speeds/thresholds to unknown EC registers.
        transport_factory: builds the EC transport on the worker thread; defaults to real WMI.
            Tests inject a fake here. COM is initialised on the worker only for the default.
        stuck_wait_s: how long the firmware-control restore (close / writes switched off) waits for
            an earlier timed-out WMI call to finish before giving up.
        """
        self._allow_writes = allow_writes
        self._experimental_curves = experimental_curve_writes
        self._curve_writes = False                      # decided in open()
        self._write_addrs: frozenset[int] = frozenset()
        self._curve_backup: dict[int, int] | None = None  # curve registers before our first write
        self._stuck: Future[Any] | None = None          # a call that timed out and may still run
        self._stuck_wait = stuck_wait_s
        self._fw_mismatch = False                       # sticky: EC firmware changed on a reconnect
        self._shift_fan_raw: int | None = None          # fan-mode value last set by a shift-mode recipe
        self._factory = transport_factory or default_transport_factory
        self._com_init = transport_factory is None
        self._timeout = call_timeout_s
        self._register_atexit = register_atexit
        self._lock = threading.RLock()
        self._worker: _Worker | None = None
        self._transport: EcTransport | None = None
        self._map: EcMap = GENERIC_READ_ONLY
        self._known = False
        self._fw = ""
        self._caps = capabilities_from_map(GENERIC_READ_ONLY, can_write=False)
        self._fan_touched = False
        self._boost_touched = False
        self._read_count = 0
        self._slow = False
        self._last_rpm: tuple[int | None, int | None] = (None, None)
        self._atexit_registered = False

    # ------------------------------------------------------------------ properties
    @property
    def firmware(self) -> str:
        return self._fw

    @property
    def model_known(self) -> bool:
        return self._known

    @property
    def ec_map(self) -> EcMap:
        return self._map

    # ------------------------------------------------------------------ worker plumbing
    def _ensure_transport(self) -> EcTransport:
        """Worker thread only. (Re)connects lazily, e.g. after the WMI provider host recycled."""
        if self._transport is None:
            t = self._factory()
            if self._fw:
                fw = t.firmware()
                if fw != self._fw:
                    log.error("EC firmware changed from %s to %s: writes disabled", self._fw, fw)
                    self._fw_mismatch = True   # sticky: _apply_write_policy must not re-enable writes
                    self._write_addrs = frozenset()
                    self._caps = _replace_can_write(self._caps, False)
            self._transport = _WriteGuard(t, self._writable_addrs)
        return self._transport

    def _writable_addrs(self) -> frozenset[int]:
        return self._write_addrs if self._caps.can_write else frozenset()

    def _run(self, what: str, job: Callable[[EcTransport], T], *, retry: bool = False,
             timeout: float | None = None) -> T:
        """Run `job(transport)` on the worker. Errors -> BackendError; reads may retry once.

        A timed-out job is NOT cancelled (it keeps running on the worker, so a multi-register
        write is never abandoned half way by the timeout itself). While it is still running every
        further call fails immediately instead of blocking each caller for a full timeout.
        """
        timeout = self._timeout if timeout is None else timeout
        with self._lock:
            worker = self._worker
            if worker is None or not worker.alive:
                raise BackendError(f"{what}: MSI backend is not open")
            if self._stuck is not None:
                if not self._stuck.done():
                    raise BackendError(f"{what}: a previous WMI call is still running (timed out earlier)")
                self._stuck = None

            def call() -> T:
                try:
                    return job(self._ensure_transport())
                except Exception:
                    self._transport = None  # drop a possibly stale COM session, on its own thread
                    raise

            attempts = 2 if retry else 1
            for attempt in range(attempts):
                fut = worker.submit(call)
                try:
                    return fut.result(timeout)
                except TimeoutError as e:
                    self._stuck = fut
                    raise BackendError(f"{what}: WMI call timed out after {timeout:.1f} s") from e
                except Exception as e:  # noqa: BLE001
                    if attempt + 1 < attempts:
                        log.debug("%s failed (%s), retrying on a fresh session", what, e)
                        continue
                    if isinstance(e, BackendError):
                        raise
                    if is_access_denied(e):
                        raise BackendAccessDenied(
                            f"{what}: access denied by WMI (administrator rights are required to read "
                            f"the MSI firmware): {e}") from e
                    raise BackendError(f"{what}: {e}") from e
            raise AssertionError("unreachable")

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        with self._lock:
            if self._worker is not None:
                return
            self._worker = _Worker(com_init=self._com_init)
            try:
                fw = self._run("open", lambda t: t.firmware())
            except BackendError:
                self._worker.stop()
                self._worker = None
                raise
            self._fw = fw
            self._fw_mismatch = False   # a fresh open re-detects the map from the current firmware
            m = find_map(fw)
            self._known = m is not None
            self._map = m or GENERIC_READ_ONLY
            self._apply_write_policy()
            if not self._known:
                log.warning("Unknown MSI EC firmware %r: read-only mode", fw)
            if self._register_atexit and not self._atexit_registered:
                atexit.register(self.close)
                self._atexit_registered = True

    def _apply_write_policy(self) -> None:
        """(Re)compute capabilities and the writable address set from allow_writes + the EC map."""
        fw = self._fw
        can_write = self._allow_writes and self._known and not self._fw_mismatch
        label = f"{self._map.name} [{fw or 'unknown EC'}]"
        curve_unverified = any(u in ("all", "cpu.curve", "gpu.curve") for u in self._map.unverified)
        # Whether curves are offered does not depend on allow_writes (so the editor does not appear
        # and disappear with the write switch); actually writing one still needs can_write.
        self._curve_writes = (self._known and self._map.curve_points > 0
                              and (self._experimental_curves or not curve_unverified))
        self._write_addrs = (_map_write_addrs(self._map, curves=self._curve_writes)
                             if can_write else frozenset())
        self._caps = capabilities_from_map(self._map, can_write=can_write, model=label,
                                           curve_writes=self._curve_writes)
        if self._known and not self._curve_writes and self._map.curve_points > 0:
            log.info("Fan curve writes disabled: register layout unverified for %s "
                     "(enable with experimental_curve_writes=True)", fw)
        if self._known:
            log.info("MSI EC %s: writes %s", fw, "ENABLED" if can_write else "disabled (read-only)")

    @property
    def writes_possible(self) -> bool:
        """True when the EC firmware is known, i.e. writes work once `set_allow_writes(True)`."""
        return self._known

    def set_allow_writes(self, allow: bool) -> None:
        """Switch writes on/off at runtime (the user's "Enable hardware writes" setting).

        Still only effective for a known EC firmware. Switching OFF first hands fan control back to
        the firmware (AUTO fan mode, Cooler Boost off, original curve) exactly like `close()` does,
        because afterwards the write guard would refuse that restore.
        """
        allow = bool(allow)
        with self._lock:
            if allow == self._allow_writes:
                return
            if not allow and self._worker is not None:
                self._restore_firmware_control()
            self._allow_writes = allow
            if self._worker is not None:
                self._apply_write_policy()

    def close(self) -> None:
        with self._lock:
            if self._worker is None:
                return
            try:
                self._restore_firmware_control()
            finally:
                worker, self._worker = self._worker, None
                self._transport_drop(worker)
                if self._atexit_registered:
                    atexit.unregister(self.close)
                    self._atexit_registered = False

    def _transport_drop(self, worker: _Worker) -> None:
        def drop() -> None:
            self._transport = None  # release COM objects on their own thread
        try:
            worker.call(drop, 1.0)
        except Exception:  # noqa: BLE001
            pass
        worker.stop()

    def _restore_firmware_control(self) -> None:
        """Give fan control back to the firmware if this session took it. Never raises."""
        m = self._map
        if not (self._fan_touched or self._boost_touched or self._curve_backup):
            return
        stuck = self._stuck
        if stuck is not None and not stuck.done():
            # An earlier call timed out but may still finish: give it a moment rather than skipping
            # the restore (which would leave e.g. ADVANCED fans / Cooler Boost on after exit).
            log.warning("restore: waiting up to %.1f s for a timed-out WMI call to finish", self._stuck_wait)
            _wait_futures([stuck], timeout=self._stuck_wait)
            if not stuck.done():
                log.error("Could not restore firmware fan control: a previous WMI call is still running "
                          "after %.1f s", self._stuck_wait)
                return
        shift_fan = self._shift_fan_raw

        def restore(t: EcTransport) -> None:
            # Each step is independent: a failure in one must not skip the others.
            errors: list[str] = []
            if self._fan_touched and m.fan_mode_addr is not None and FanMode.AUTO in m.fan_mode_values:
                auto = m.fan_mode_values[FanMode.AUTO]
                try:
                    cur = t.read_byte(m.fan_mode_addr)
                    # Leave a fan mode that the user's last performance-mode recipe set (e.g. Silent
                    # = 0xC1 + silent fans): it is firmware-managed, and reverting it would silently
                    # turn Silent into Balanced. Anything else (ADVANCED, ...) goes back to AUTO.
                    if cur != auto and cur != shift_fan:
                        _write_verified(t, m.fan_mode_addr, auto)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"fan mode: {e}")
            if self._boost_touched and m.cooler_boost is not None:
                try:
                    _set_bit(t, m.cooler_boost, False)
                except Exception as e:  # noqa: BLE001
                    errors.append(f"cooler boost: {e}")
            if self._curve_backup:
                errors += _restore_bytes(t, self._curve_backup)
            if errors:
                raise BackendError("; ".join(errors))

        try:
            self._run("restore on close", restore, timeout=max(self._timeout, 10.0))
            self._fan_touched = self._boost_touched = False
            self._curve_backup = None
            self._shift_fan_raw = None
            log.info("Restored firmware AUTO fan control")
        except BackendError as e:
            log.error("Could not restore firmware fan control: %s", e)

    # ------------------------------------------------------------------ reads
    def capabilities(self) -> Capabilities:
        return self._caps

    def read(self) -> HwReadings:
        m = self._map
        self._read_count += 1
        # First read always fetches RPM; then every _RPM_EVERY-th read (every _RPM_DECIMATE-th while slow).
        # Cuts WMI calls per tick from 8 to 6 on average (tools/profile_tick.py).
        every = _RPM_DECIMATE if self._slow else _RPM_EVERY
        want_rpm = (self._read_count - 1) % every == 0

        def job(t: EcTransport) -> HwReadings:
            cpu_t = _temp(t.read_byte(m.cpu.temp_addr))
            gpu_t = _temp(t.read_byte(m.gpu.temp_addr))
            cpu_d = _pct(t.read_byte(m.cpu.duty_addr))
            gpu_d = _pct(t.read_byte(m.gpu.duty_addr))
            if want_rpm:
                self._last_rpm = (_rpm(t, m.cpu.rpm_addr), _rpm(t, m.gpu.rpm_addr))
            return HwReadings(cpu_temp_c=cpu_t, gpu_temp_c=gpu_t,
                              cpu_fan_rpm=self._last_rpm[0], gpu_fan_rpm=self._last_rpm[1],
                              cpu_fan_pct=cpu_d, gpu_fan_pct=gpu_d)

        t0 = time.perf_counter()
        result = self._run("read", job, retry=True)
        self._slow = (time.perf_counter() - t0) > _SLOW_READ_S
        return result

    def get_state(self) -> HwState:
        m = self._map
        known = self._known

        def job(t: EcTransport) -> HwState:
            extra: dict[str, object] = {"backend": "msi", "firmware": self._fw, "model_known": known,
                                        "ec_map": m.name, "unverified": m.unverified}
            if not known:
                return HwState(extra=extra)
            fan_raw = t.read_byte(m.fan_mode_addr) if m.fan_mode_addr is not None else None
            shift = None
            if m.shift_mode_addr is not None:
                shift = m.shift_mode_from_raw(t.read_byte(m.shift_mode_addr), fan_raw)
            if m.super_battery_addr is not None:
                extra["super_battery"] = bool(t.read_byte(m.super_battery_addr) & m.super_battery_mask)
            return HwState(
                shift_mode=shift,
                fan_mode=m.fan_mode_from_raw(fan_raw) if fan_raw is not None else None,
                cooler_boost=_get_bit(t, m.cooler_boost),
                battery_threshold_pct=_read_charge(t, m.charge_control_addr),
                webcam_enabled=_get_bit(t, m.webcam),
                fn_win_swapped=_get_bit(t, m.fn_win_swap),
                fan_curve=_read_curve(t, m),
                extra=extra,
            )

        return self._run("get_state", job, retry=True)

    # ------------------------------------------------------------------ writes
    @safety.guarded_write(safety.validate_shift_mode)
    def set_shift_mode(self, mode: ShiftMode) -> None:
        m = self._map
        recipe = m.shift_recipes[mode]
        assert m.shift_mode_addr is not None

        sb_addr = m.super_battery_addr if m.super_battery_mask else None
        sb_mask = m.super_battery_mask

        def job(t: EcTransport) -> None:
            # Transaction like set_fan_curve: snapshot what we may touch, roll back on any failure,
            # so e.g. Super Battery (GPU fan off while the dGPU idles) never stays on outside Eco.
            before = {a: t.read_byte(a) for a in (sb_addr, m.shift_mode_addr, m.fan_mode_addr) if a is not None}
            shift_fan: int | None = None
            try:
                if sb_addr is not None:
                    raw = before[sb_addr]
                    new = raw | sb_mask if recipe.super_battery else raw & ~sb_mask
                    if new != raw:
                        _write_verified(t, sb_addr, new)
                _write_verified(t, m.shift_mode_addr, recipe.shift_value)
                if m.fan_mode_addr is not None:
                    silent = m.fan_mode_values.get(FanMode.SILENT)
                    if recipe.fan_mode is not None:
                        shift_fan = m.fan_mode_values[recipe.fan_mode]
                        _write_verified(t, m.fan_mode_addr, shift_fan)
                    elif silent is not None and t.read_byte(m.fan_mode_addr) == silent:
                        _write_verified(t, m.fan_mode_addr, m.fan_mode_values[FanMode.AUTO])
            except Exception as e:
                failed = _rollback_shift(t, before, sb_addr, sb_mask)
                if failed:
                    log.error("set_shift_mode: rollback incomplete: %s", "; ".join(failed))
                    raise BackendError(f"set_shift_mode failed ({e}) and rollback was incomplete: "
                                       f"{'; '.join(failed)}") from e
                raise
            advanced = m.fan_mode_values.get(FanMode.ADVANCED)
            self._shift_fan_raw = shift_fan if shift_fan != advanced else None

        if m.fan_mode_addr is not None:
            self._fan_touched = True   # this writes the fan-mode register: close() must check it
        self._run(f"set_shift_mode({mode.value})", job)

    @safety.guarded_write(safety.validate_fan_mode)
    def set_fan_mode(self, mode: FanMode) -> None:
        m = self._map
        assert m.fan_mode_addr is not None
        value = m.fan_mode_values[mode]
        check_curve = mode is FanMode.ADVANCED and m.cpu.curve is not None and m.gpu.curve is not None
        caps = replace(self._caps, curve_points=m.curve_points, max_fan_pct=m.max_fan_pct)

        def job(t: EcTransport) -> str | None:
            # ADVANCED makes the EC follow whatever curve is in its registers right now (written by
            # us, by MSI Center or left by an earlier session), so check that curve first. Read and
            # write run in one worker job: nothing can change the curve in between.
            if check_curve:
                err = _check_ec_curve(caps, _read_curve(t, m))
                if err is not None:
                    return err
            _write_verified(t, m.fan_mode_addr, value)
            self._shift_fan_raw = None   # an explicit fan mode overrides the shift-mode recipe's
            return None

        self._fan_touched = True
        err = self._run(f"set_fan_mode({mode.value})", job)
        if err is not None:
            raise safety.SafetyError(f"set_fan_mode(advanced) refused: the fan curve currently in the EC "
                                     f"is unsafe ({err}); write a valid curve first")

    @safety.guarded_write(safety.validate_curve)
    def set_fan_curve(self, curve: FanCurve) -> None:
        m = self._map
        if not self._curve_writes or m.cpu.curve is None or m.gpu.curve is None:
            # Defence in depth: capabilities().curve_points is 0 in this case, so validate_curve
            # has normally refused already.
            raise safety.SafetyError("set_fan_curve: fan curve writes are disabled (register layout "
                                     "unverified for this firmware; needs experimental_curve_writes)")

        def job(t: EcTransport) -> None:
            # Transaction: snapshot every curve register, write, and on ANY failure put the
            # snapshot back so the EC is never left with a half-written (possibly non-monotonic)
            # curve. The snapshot of the first write is kept to restore the original on close().
            before = {a: t.read_byte(a) for a in _curve_addrs(m)}
            try:
                _write_curve(t, m.cpu.curve, curve.cpu)  # type: ignore[arg-type]
                _write_curve(t, m.gpu.curve, curve.gpu)  # type: ignore[arg-type]
            except Exception as e:
                failed = _restore_bytes(t, before)
                if failed:
                    log.error("set_fan_curve: rollback incomplete: %s", "; ".join(failed))
                    raise BackendError(f"set_fan_curve failed ({e}) and rollback was incomplete: "
                                       f"{'; '.join(failed)}") from e
                raise
            if self._curve_backup is None:
                self._curve_backup = before

        self._run("set_fan_curve", job, timeout=max(self._timeout, 15.0))

    @safety.guarded_write(safety.validate_cooler_boost)
    def set_cooler_boost(self, on: bool) -> None:
        reg = self._map.cooler_boost
        assert reg is not None
        if on:
            self._boost_touched = True
        self._run(f"set_cooler_boost({on})", lambda t: _set_bit(t, reg, on))

    @safety.guarded_write(safety.validate_battery_threshold)
    def set_battery_threshold(self, pct: int) -> None:
        addr = self._map.charge_control_addr
        assert addr is not None
        self._run(f"set_battery_threshold({pct})", lambda t: _write_verified(t, addr, 0x80 | pct, mask=0x7F))

    @safety.guarded_write(safety.validate_webcam)
    def set_webcam(self, on: bool) -> None:
        reg = self._map.webcam
        assert reg is not None
        self._run(f"set_webcam({on})", lambda t: _set_bit(t, reg, on))

    @safety.guarded_write(safety.validate_fn_win_swap)
    def set_fn_win_swap(self, on: bool) -> None:
        reg = self._map.fn_win_swap
        assert reg is not None
        self._run(f"set_fn_win_swap({on})", lambda t: _set_bit(t, reg, on))


# ---------------------------------------------------------------------- register helpers
def _replace_can_write(caps: Capabilities, can_write: bool) -> Capabilities:
    return replace(caps, can_write=can_write)


def _rollback_shift(t: EcTransport, before: dict[int, int], sb_addr: int | None, sb_mask: int) -> list[str]:
    """Put back the registers set_shift_mode touched; only the mask bits of the super-battery register."""
    errors: list[str] = []
    if sb_addr is not None:
        try:
            raw = t.read_byte(sb_addr)
            want = (raw & ~sb_mask & 0xFF) | (before[sb_addr] & sb_mask)
            if want != raw:
                _write_verified(t, sb_addr, want, mask=sb_mask)
        except Exception as e:  # noqa: BLE001 - keep going, restore as much as possible
            errors.append(f"0x{sb_addr:02X}: {e}")
    errors += _restore_bytes(t, {a: v for a, v in before.items() if a != sb_addr})
    return errors


def _normalise_ec_points(points: tuple[FanCurvePoint, ...], max_pct: int) -> tuple[FanCurvePoint, ...]:
    """Interpret raw EC curve speeds like ec_map does for the factory table.

    Speeds above 100 mean "full speed" (the factory table stores 113 / 150); they are capped at
    `max_pct`. A point right after such a full-speed point that reads lower (factory: 85 % at the last
    point) is treated as that full speed too -- but only if it is itself at least the high-temperature
    floor, so a genuinely low speed at a high temperature is still refused by the validator.
    """
    floor = min(safety.HIGH_TEMP_MIN_PCT, max_pct)
    out: list[FanCurvePoint] = []
    full: int | None = None
    for p in points:
        s = p.speed_pct
        if s > 100:
            s = full = min(s, max_pct)
        elif full is not None and floor <= s < full:
            s = full
        else:
            full = None
        out.append(FanCurvePoint(p.temp_c, s))
    return tuple(out)


def _check_ec_curve(caps: Capabilities, curve: FanCurve | None) -> str | None:
    """Validate the curve read from the EC before ADVANCED is enabled. Returns an error or None."""
    if curve is None:
        return "no fan curve registers"
    norm = FanCurve(cpu=_normalise_ec_points(curve.cpu, caps.max_fan_pct),
                    gpu=_normalise_ec_points(curve.gpu, caps.max_fan_pct))
    try:
        safety.validate_curve(caps, norm)
    except BackendError as e:
        return str(e)
    return None


def _write_verified(t: EcTransport, addr: int, value: int, mask: int = 0xFF) -> None:
    if not (0 <= addr <= 0xFF and 0 <= value <= 0xFF):
        raise BackendError(f"EC write out of range: 0x{addr:X}=0x{value:X}")
    t.write_byte(addr, value)
    back = t.read_byte(addr)
    if (back & mask) != (value & mask):
        raise BackendError(f"EC verify failed at 0x{addr:02X}: wrote 0x{value:02X}, read 0x{back:02X}")


def _restore_bytes(t: EcTransport, saved: dict[int, int]) -> list[str]:
    """Best-effort: write back every register that differs from `saved`. Returns error strings."""
    errors: list[str] = []
    for addr, value in saved.items():
        try:
            if t.read_byte(addr) != value:
                _write_verified(t, addr, value)
        except Exception as e:  # noqa: BLE001 - keep going, restore as much as possible
            errors.append(f"0x{addr:02X}: {e}")
    return errors


def _get_bit(t: EcTransport, reg: BitReg | None) -> bool | None:
    if reg is None:
        return None
    return bool(t.read_byte(reg.address) & reg.mask) ^ reg.invert


def _set_bit(t: EcTransport, reg: BitReg, on: bool) -> None:
    raw = t.read_byte(reg.address)
    bit_set = on ^ reg.invert
    new = raw | reg.mask if bit_set else raw & ~reg.mask & 0xFF
    if new != raw:
        _write_verified(t, reg.address, new, mask=reg.mask)


def _read_charge(t: EcTransport, addr: int | None) -> int | None:
    if addr is None:
        return None
    raw = t.read_byte(addr)
    pct = raw & 0x7F
    if not raw & 0x80 or not 10 <= pct <= 100:  # msi-ec: 0 = unknown, valid 10..100
        return None
    return pct


def _read_curve(t: EcTransport, m: EcMap) -> FanCurve | None:
    if m.cpu.curve is None or m.gpu.curve is None:
        return None

    def one(regs: CurveRegs) -> tuple[FanCurvePoint, ...]:
        speeds = [t.read_byte(a) for a in regs.speed_addrs]
        temps = [0] + [t.read_byte(a) for a in regs.temp_addrs]
        return tuple(FanCurvePoint(tc, sp) for tc, sp in zip(temps, speeds))

    return FanCurve(cpu=one(m.cpu.curve), gpu=one(m.gpu.curve))


def _write_curve(t: EcTransport, regs: CurveRegs, points: tuple[FanCurvePoint, ...]) -> None:
    """Point 0 has no temperature register (it is the speed below the first threshold)."""
    for addr, p in zip(regs.speed_addrs, points):
        _write_verified(t, addr, p.speed_pct)
    for addr, p in zip(regs.temp_addrs, points[1:]):
        _write_verified(t, addr, p.temp_c)
    # `down_temp_addrs` are deliberately NOT written: on EC 1585EMS1 they hold the firmware's
    # hysteresis *step sizes* (factory 8/3/3/3/3/3 C), not absolute temperatures. Writing
    # "up - 3" there (as this code used to) gave e.g. a 47 C hysteresis, so the fans never slowed
    # down. Leaving them alone keeps the firmware's own hysteresis for any curve we write.


def _temp(raw: int) -> float | None:
    return float(raw) if _TEMP_RANGE[0] <= raw <= _TEMP_RANGE[1] else None


def _pct(raw: int) -> int | None:
    return raw if 0 <= raw <= 150 else None


def _rpm(t: EcTransport, hi_addr: int | None) -> int | None:
    """Big-endian 16-bit tach pair at hi_addr/hi_addr+1; RPM = 480000 / raw, 0 => stopped."""
    if hi_addr is None:
        return None
    raw = (t.read_byte(hi_addr) << 8) | t.read_byte(hi_addr + 1)
    if raw == 0:
        return 0
    rpm = RPM_DIVISOR // raw
    return rpm if rpm <= _MAX_PLAUSIBLE_RPM else None
