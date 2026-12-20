"""Application entry: CLI, logging, settings, single instance, backend lifecycle, crash safety.

Exit-path invariant: the backend is closed exactly once (`BackendCloser`), whether the app quits
normally, an unhandled exception reaches `sys.excepthook` / `threading.excepthook`, or the
interpreter exits through atexit. Closing the real backend restores firmware AUTO fan control.

Heavy modules (Qt, the UI, psutil) are imported inside `main()` so `--version`/`--help` are instant.
"""
from __future__ import annotations

import argparse
import atexit
import logging
import os
import signal
import sys
import threading
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from types import TracebackType
from typing import TYPE_CHECKING, Any

from . import __version__

if TYPE_CHECKING:
    from .hw.base import Backend
    from .ui import UiHandles
    from .ui.controller import CollectorFactory

log = logging.getLogger("msi_laptop_control_center")

APP_NAME = "MSI Laptop Control Center"
BACKEND_CHOICES = ("auto", "msi", "mock")
LOG_FILE = "msilcc.log"
LOG_MAX_BYTES = 512 * 1024
LOG_BACKUPS = 3

#: (backend name, allow_writes, experimental_curve_writes) -> unopened Backend
BackendFactory = Callable[[str, bool, bool], "Backend"]
#: (error text, access_denied) -> "admin" | "readonly" | "mock" | "quit"
AskFallback = Callable[[str, bool], str]
#: (argv) -> True if an elevated copy was started
Relauncher = Callable[[list[str]], bool]
#: (title, text) -> None
ShowError = Callable[[str, str], None]


# --- CLI -------------------------------------------------------------------------------------------

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="msi-laptop-control-center",
                                description="Control center for MSI laptops (performance modes, fans, battery).")
    p.add_argument("--mock", action="store_true", help="use the simulated backend (never touches hardware)")
    p.add_argument("--backend", choices=BACKEND_CHOICES, default=None,
                   help="hardware backend (default: $MSILCC_BACKEND, else auto)")
    p.add_argument("--minimized", action="store_true", help="start hidden in the tray (this run only)")
    p.add_argument("--log-level", default="INFO", type=str.upper,
                   choices=("DEBUG", "INFO", "WARNING", "ERROR"), help="log verbosity (default INFO)")
    p.add_argument("--admin", action="store_true",
                   help="relaunch elevated (UAC prompt); this is the default for the real backend")
    p.add_argument("--no-admin", action="store_true",
                   help="do not relaunch elevated automatically (limited telemetry, no controls)")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    # Development/profiling: quit automatically N ms after startup (make profile-startup, tests).
    p.add_argument("--exit-after-ms", type=int, default=None, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def resolve_backend_name(args: argparse.Namespace, env: dict[str, str] | os._Environ[str] | None = None) -> str:
    """--mock > --backend > $MSILCC_BACKEND > auto."""
    env = os.environ if env is None else env
    if args.mock:
        return "mock"
    if args.backend:
        return args.backend
    value = (env.get("MSILCC_BACKEND") or "").strip().lower()
    if value in BACKEND_CHOICES:
        return value
    if value:
        log.warning("ignoring invalid MSILCC_BACKEND=%r", value)
    return "auto"


# --- logging ---------------------------------------------------------------------------------------

_handlers: list[logging.Handler] = []


class SizeRotatingFileHandler(logging.FileHandler):
    """Minimal size-based rotation (``msilcc.log`` -> ``.1`` .. ``.N``).

    Same behaviour as `logging.handlers.RotatingFileHandler` for our needs, without importing
    logging.handlers (socket, pickle, queue...) on the startup path.

    The (elevated) app never opens or renames a log file when `root` (default: the log folder) or
    anything below it is a junction/symbolic link (`config.no_reparse_points`): such records are dropped.
    """

    def __init__(self, path: Path, max_bytes: int, backups: int, root: Path | None = None) -> None:
        super().__init__(path, encoding="utf-8", delay=True)
        self.max_bytes, self.backups = max_bytes, backups
        self._root = Path(root) if root is not None else Path(path).parent
        try:
            if path.stat().st_size >= max_bytes:
                self._rotate()
        except OSError:
            pass

    def _safe(self, *paths: str) -> bool:
        from .config import no_reparse_points
        return all(no_reparse_points(Path(p), self._root) for p in paths)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.stream is not None and self.stream.tell() >= self.max_bytes:
                self._rotate()
        except (OSError, ValueError):
            pass
        if self.stream is None and not self._safe(self.baseFilename):
            return    # never (re)open a log file behind a junction/symlink
        super().emit(record)

    def _rotate(self) -> None:
        if self.stream is not None:
            self.stream.close()
            self.stream = None  # type: ignore[assignment]  # reopened lazily (delay=True)
        base = self.baseFilename
        if not self._safe(base, *(f"{base}.{i}" for i in range(1, self.backups + 1))):
            return
        for i in range(self.backups - 1, 0, -1):
            if os.path.exists(f"{base}.{i}"):
                os.replace(f"{base}.{i}", f"{base}.{i + 1}")
        if os.path.exists(base):
            os.replace(base, f"{base}.1")


def setup_logging(level: str, directory: Path | None) -> Path | None:
    """Rotating file log (512 KB x 3) + stderr when there is a console. Returns the log path.

    `directory` None (the config folder could not be determined): stderr only."""
    teardown_logging()
    root = logging.getLogger()
    root.setLevel(getattr(logging, level, logging.INFO))
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s [%(threadName)s] %(name)s: %(message)s")
    path: Path | None = directory / LOG_FILE if directory is not None else None
    from .config import no_reparse_points
    try:
        if directory is None or path is None:
            raise OSError("the settings folder could not be determined")
        # The config folder (parent of the log folder) is user-writable: refuse junctions/symlinks there.
        if not no_reparse_points(directory / LOG_FILE, directory.parent):
            raise OSError("the log folder is a junction/symbolic link")
        directory.mkdir(parents=True, exist_ok=True)
        fh: logging.Handler = SizeRotatingFileHandler(path, LOG_MAX_BYTES, LOG_BACKUPS, root=directory.parent)
        fh.setFormatter(fmt)
        _handlers.append(fh)
    except OSError as e:
        path = None
        print(f"msi-laptop-control-center: cannot open log directory {directory}: {e}", file=sys.stderr)
    if sys.stderr is not None:            # windowed (PyInstaller) builds have no console
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        _handlers.append(sh)
    for h in _handlers:
        root.addHandler(h)
    return path


def teardown_logging() -> None:
    root = logging.getLogger()
    while _handlers:
        h = _handlers.pop()
        root.removeHandler(h)
        h.close()


# --- backend lifecycle -----------------------------------------------------------------------------

class BackendCloser:
    """Calls `backend.close()` at most once, from whichever exit path gets there first. Thread-safe."""

    def __init__(self, backend: Backend | None = None) -> None:
        self._lock = threading.Lock()
        self._backend = backend
        self._closed = False
        self.calls = 0

    def set(self, backend: Backend | None) -> None:
        with self._lock:
            self._backend = backend
            self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def __call__(self) -> None:
        with self._lock:
            if self._closed or self._backend is None:
                return
            self._closed = True
            backend = self._backend
            self.calls += 1
        try:
            log.info("closing backend %r", backend.name)
            backend.close()
        except Exception:  # noqa: BLE001 - close must never raise into an exit path
            log.exception("backend close failed")


def default_backend_factory(name: str, allow_writes: bool, experimental_curve_writes: bool) -> Backend:
    from .hw import BackendError, create_backend, msi_wmi_schema_present

    if name == "auto":
        if not msi_wmi_schema_present():
            raise BackendError("The MSI WMI interface (class MSI_ACPI in root\\WMI) is not installed. "
                               "Install MSI Center once so its NBFoundation service registers it.")
        name = "msi"
    return create_backend(name, allow_writes=allow_writes, experimental_curve_writes=experimental_curve_writes)


#: At logon (``--minimized``) Windows' WMI service may not be ready yet: keep retrying this long.
LOGON_RETRY_S = 90.0
LOGON_RETRY_PAUSE_S = 3.0


def open_backend(name: str, settings: dict[str, Any], factory: BackendFactory,
                 ask_fallback: AskFallback, *, retry_for_s: float = 0.0,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep) -> tuple[Backend | None, str]:
    """Create and open the backend. On failure ask the user what to do.

    ``retry_for_s`` > 0 (used at logon) retries a failed open until that many seconds have passed,
    pausing between attempts, before asking: right after sign-in the WMI service often answers late.
    Access denied is never retried (waiting cannot fix it).

    Returns ``(backend, choice)``: choice is "ok" when the requested backend opened, otherwise the
    user's answer: "readonly" (NullBackend, telemetry only), "mock" (demo), "admin" (caller relaunches
    elevated; backend is None) or "quit" (backend is None).
    """
    from .hw.base import is_access_denied

    allow, curves = bool(settings["hw_writes_enabled"]), bool(settings["experimental_curve_writes"])
    deadline = clock() + max(0.0, retry_for_s)
    attempt = 0
    while True:
        attempt += 1
        backend: Backend | None = None
        try:
            backend = factory(name, allow, curves)
            backend.open()
            if attempt > 1:
                log.info("the %r backend opened on attempt %d", name, attempt)
            return backend, "ok"
        except Exception as e:  # noqa: BLE001 - BackendError, COM/access errors, missing pywin32...
            denied = is_access_denied(e)
            if backend is not None:
                try:
                    backend.close()
                except Exception:  # noqa: BLE001
                    log.exception("close after failed open")
            error = str(e) or type(e).__name__
            if not denied and clock() + LOGON_RETRY_PAUSE_S < deadline:
                log.warning("could not open the %r backend yet (attempt %d): %s; retrying for up to %.0f s",
                            name, attempt, error, deadline - clock())
                sleep(LOGON_RETRY_PAUSE_S)
                continue
            log.error("could not open the %r backend%s: %s", name, " (access denied: needs administrator)"
                      if denied else "", e, exc_info=not (_is_backend_error(e) or denied))
            break
    choice = ask_fallback(error, denied)
    log.info("backend fallback chosen: %s", choice)
    if choice == "admin" and not denied:
        choice = "readonly"   # only offered for access-denied; treat anything else as read-only
    if choice == "readonly":
        return open_readonly(error), choice
    if choice == "mock" and name != "mock":
        mock = factory("mock", False, False)
        mock.open()
        return mock, choice
    if choice == "admin":
        return None, choice
    return None, "quit"


def open_readonly(reason: str) -> Backend:
    from .hw.null import NullBackend
    nb = NullBackend(reason)
    nb.open()
    return nb


def _is_backend_error(e: BaseException) -> bool:
    from .hw.base import BackendError
    return isinstance(e, BackendError)


def _ask_fallback_dialog(error: str, access_denied: bool) -> str:
    from PySide6.QtWidgets import QMessageBox

    role = QMessageBox.ButtonRole
    if access_denied:
        box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME,
                          "Administrator rights are required to read the MSI firmware "
                          "(CPU temperature, fans, performance modes).")
        box.setInformativeText(
            "Windows denied access to MSI's WMI interface for this (non-elevated) process.\n\n"
            "Restart as administrator to use all features (one UAC prompt), or continue with limited "
            "telemetry (CPU load, GPU, battery; no fan speeds, EC temperatures or controls).")
        admin = box.addButton("Restart as administrator", role.AcceptRole)
        ro = box.addButton("Continue with limited telemetry", role.ActionRole)
        box.addButton("Quit", role.RejectRole)
        box.setDefaultButton(admin)
        demo = None
    else:
        box = QMessageBox(QMessageBox.Icon.Warning, APP_NAME, "The MSI hardware interface could not be opened.")
        box.setInformativeText(
            "You can continue with limited telemetry: CPU load, GPU and battery still work, but fan speeds, "
            "EC temperatures and all controls are unavailable.\n\n"
            "Most likely cause: MSI Center was never installed (it registers the MSI_ACPI WMI class).")
        admin = None
        ro = box.addButton("Continue with limited telemetry", role.AcceptRole)
        demo = box.addButton("Demo (simulated)", role.ActionRole)
        box.addButton("Quit", role.RejectRole)
        box.setDefaultButton(ro)
    box.setDetailedText(error)
    box.exec()
    clicked = box.clickedButton()
    if admin is not None and clicked is admin:
        return "admin"
    if clicked is ro:
        return "readonly"
    if demo is not None and clicked is demo:
        return "mock"
    return "quit"


def _show_error_dialog(title: str, text: str) -> None:
    try:
        from PySide6.QtWidgets import QApplication, QMessageBox
        if QApplication.instance() is not None:
            QMessageBox.critical(None, title, text)
            return
    except Exception:  # noqa: BLE001
        pass
    if sys.stderr is not None:
        print(f"{title}: {text}", file=sys.stderr)


def mock_collector_factory(backend: Backend, _policy: Any) -> Any:
    """Collector for the demo backend: GPU polling OFF (no NVML), no battery IOCTL. On Windows the
    cheap NtQuerySystemInformation top-process source is used (psutil's fallback opens every process,
    ~650 ms per refresh)."""
    from .telemetry import Collector, GpuMonitor, GpuPolicy
    kw: dict[str, Any] = {}
    if sys.platform == "win32":
        try:
            import psutil

            from .telemetry.winsys import IfCounters, ProcessCpuTop
            kw = {"top_source": ProcessCpuTop(psutil.cpu_count() or 1), "net_counters": IfCounters()}
        except OSError as e:
            log.info("demo telemetry: Windows sources unavailable (%s), using psutil", e)
    return Collector(backend, gpu=GpuMonitor(policy=GpuPolicy.OFF), **kw)


class _MemorySettingsStore:
    """Stand-in for `config.SettingsStore` when the settings folder cannot be used: defaults, no file."""

    path = "(not saved)"
    curve_writes_reset = False
    dropped_legacy: list[str] = []

    def __init__(self) -> None:
        self.settings: dict[str, Any] = {}

    def load(self) -> dict[str, Any]:
        from .config import default_settings
        self.settings = default_settings()
        return dict(self.settings)

    def schedule(self, settings: dict[str, Any]) -> None:
        self.settings = dict(settings)

    def flush(self) -> bool:
        return False


# --- crash safety ----------------------------------------------------------------------------------

class CrashHandler:
    """sys/threading excepthooks: log, restore firmware fan control (close the backend), then notify.

    `notify(text)` is called once, for the first crash; the app connects it to a GUI-thread dialog
    followed by a non-zero exit.
    """

    def __init__(self, closer: Callable[[], None], notify: Callable[[str], None] | None = None) -> None:
        self.closer = closer
        self.notify = notify
        self.crashes = 0
        self._lock = threading.Lock()
        self._prev_sys: Any = None
        self._prev_thread: Any = None

    def install(self) -> None:
        self._prev_sys, sys.excepthook = sys.excepthook, self._sys_hook
        self._prev_thread, threading.excepthook = threading.excepthook, self._thread_hook

    def uninstall(self) -> None:
        if self._prev_sys is not None and sys.excepthook == self._sys_hook:
            sys.excepthook = self._prev_sys
        if self._prev_thread is not None and threading.excepthook == self._thread_hook:
            threading.excepthook = self._prev_thread
        self._prev_sys = self._prev_thread = None

    def _sys_hook(self, et: type[BaseException], ev: BaseException, tb: TracebackType | None) -> None:
        self.handle(et, ev, tb, None)

    def _thread_hook(self, args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        self.handle(args.exc_type, args.exc_value, args.exc_traceback, args.thread)

    def handle(self, et: type[BaseException], ev: BaseException | None, tb: TracebackType | None,
               thread: threading.Thread | None) -> None:
        if issubclass(et, KeyboardInterrupt):
            log.info("interrupted")
            self.closer()
            if self.notify is not None:
                self.notify("")
            return
        where = f" in thread {thread.name}" if thread is not None else ""
        log.critical("unhandled exception%s", where, exc_info=(et, ev, tb) if ev is not None else None)
        with self._lock:
            self.crashes += 1
            first = self.crashes == 1
        self.closer()     # restores firmware AUTO fan control before anything else can go wrong
        if first and self.notify is not None:
            try:
                self.notify(f"{et.__name__}: {ev}")
            except Exception:  # noqa: BLE001
                log.exception("crash notification failed")


# --- single instance -------------------------------------------------------------------------------

def instance_name(cfg_dir: Path) -> str:
    """Per user / per config dir, so tests with a temporary config dir never meet the real app."""
    digest = zlib.crc32(str(cfg_dir.resolve()).lower().encode())
    return f"msilcc-{digest:08x}"


class _NamedMutexLock:
    """Windows: a named kernel mutex in the session namespace decides who is first. No file is involved
    (a lock file in the user-writable config folder could be redirected by a junction), and the OS
    frees the mutex when the owning process dies, so there are no stale locks."""

    def __init__(self, name: str) -> None:
        self._name = "Local\\" + name
        self._handle: Any = None

    def try_lock(self) -> bool:
        if self._handle is not None:
            return True
        import win32api  # type: ignore[import-not-found]
        import win32event  # type: ignore[import-not-found]
        import winerror  # type: ignore[import-not-found]
        handle = win32event.CreateMutex(None, False, self._name)
        if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
            handle.Close()
            return False
        self._handle = handle
        return True

    def is_locked(self) -> bool:
        return self._handle is not None

    def unlock(self) -> None:
        if self._handle is not None:
            handle, self._handle = self._handle, None
            handle.Close()


class _QtFileLock:
    """Other platforms (development only): QLockFile in `lock_dir`."""

    def __init__(self, name: str, lock_dir: Path) -> None:
        from PySide6.QtCore import QLockFile
        self._dir = lock_dir
        self._lock = QLockFile(str(lock_dir / f"{name}.lock"))
        self._lock.setStaleLockTime(0)   # stale only when the owning process is gone

    def try_lock(self) -> bool:
        self._dir.mkdir(parents=True, exist_ok=True)
        return bool(self._lock.tryLock(0))

    def is_locked(self) -> bool:
        return bool(self._lock.isLocked())

    def unlock(self) -> None:
        if self._lock.isLocked():
            self._lock.unlock()


def _pipe_server_pid(native_handle: int) -> int | None:
    if sys.platform != "win32":
        return None
    import ctypes
    from ctypes import wintypes
    pid = wintypes.ULONG()
    ok = ctypes.windll.kernel32.GetNamedPipeServerProcessId(wintypes.HANDLE(native_handle), ctypes.byref(pid))
    return int(pid.value) if ok else None


def _process_image(pid: int) -> str | None:
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = wintypes.HANDLE
    h = k32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return None
    try:
        buf = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buf))
        if not k32.QueryFullProcessImageNameW(wintypes.HANDLE(h), 0, buf, ctypes.byref(size)):
            return None
        return buf.value
    finally:
        k32.CloseHandle(wintypes.HANDLE(h))


def same_program_server(native_handle: int) -> bool:
    """True if the process serving the activation pipe runs a program from the same folder as we do
    (same folder rather than same file: in development pythonw.exe and python.exe both qualify).

    Anyone in the session can create a pipe with our name first; a launch must not treat such a
    squatter as the running instance. Off Windows: always True."""
    if sys.platform != "win32":
        return True
    try:
        pid = _pipe_server_pid(native_handle)
        if pid is None:
            return False
        if pid == os.getpid():
            return True
        theirs, ours = _process_image(pid), _process_image(os.getpid()) or sys.executable
        if not theirs:
            return False
        folder = lambda p: os.path.normcase(os.path.dirname(os.path.realpath(p)))  # noqa: E731
        return folder(theirs) == folder(ours)
    except Exception:  # noqa: BLE001
        log.exception("could not verify the single-instance server")
        return False


def _make_single_instance(name: str, lock_dir: Path, *, defer_listen: bool = False,
                          lock_factory: Callable[[str, Path], Any] | None = None,
                          server_check: Callable[[int], bool] | None = None) -> Any:
    """`defer_listen`: start the activation server from the event loop (keeps QtNetwork off the
    startup path). Later launches retry for 2 s, so the short window without a server is harmless.

    lock_factory: (name, lock_dir) -> lock with try_lock() / is_locked() / unlock(); default: a named
    mutex on Windows (`lock_dir` unused), QLockFile elsewhere. server_check: (native pipe handle) ->
    whether the pipe server is a genuine instance (default `same_program_server`). Test hooks."""
    from PySide6.QtCore import QObject, QTimer, Signal

    if lock_factory is None:
        lock_factory = (lambda n, _d: _NamedMutexLock(n)) if sys.platform == "win32" else _QtFileLock
    check = server_check or same_program_server

    class SingleInstance(QObject):
        """The lock decides who is first (Windows lets several QLocalServers share a pipe name);
        the QLocalServer lets later launches ask the first one to show its window."""

        activated = Signal()

        def __init__(self) -> None:
            super().__init__()
            self.name = name
            self._lock = lock_factory(name, lock_dir)
            self._server: Any = None
            #: After acquire() returned False: whether the running instance answered.
            self.reached = False

        def acquire(self) -> bool:
            """True: we are the primary instance. False: another one runs and was asked to show."""
            if self._lock.try_lock():
                if defer_listen:
                    QTimer.singleShot(0, self._listen)
                else:
                    self._listen()
                return True
            self.reached = self.signal_primary()
            return False

        def _listen(self) -> None:
            from PySide6.QtNetwork import QLocalServer
            if not self._lock.is_locked():
                return    # released before the deferred start ran
            QLocalServer.removeServer(self.name)
            srv = QLocalServer(self)
            srv.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
            if not srv.listen(self.name):
                log.warning("single-instance server failed: %s", srv.errorString())
                return
            srv.newConnection.connect(self._on_connection)
            self._server = srv

        def _on_connection(self) -> None:
            # Any connection is a "show yourself" request: no payload to lose if the client is gone
            # before we read (it disconnects immediately).
            assert self._server is not None
            while (sock := self._server.nextPendingConnection()) is not None:
                sock.disconnected.connect(sock.deleteLater)
                sock.disconnectFromServer()
            log.info("another launch asked us to show the window")
            self.activated.emit()

        def signal_primary(self, timeout_s: float = 2.0) -> bool:
            from PySide6.QtNetwork import QLocalSocket
            end = time.monotonic() + timeout_s
            while True:   # the primary may still be starting up and not listening yet
                sock = QLocalSocket()
                sock.connectToServer(self.name)
                if sock.waitForConnected(200):
                    genuine = check(int(sock.socketDescriptor()))
                    sock.disconnectFromServer()     # never send anything over the pipe
                    if not genuine:
                        log.warning("the single-instance pipe is served by another program; ignoring it")
                        return False
                    return True
                if time.monotonic() >= end:
                    log.warning("could not reach the running instance: %s", sock.errorString())
                    return False
                time.sleep(0.1)

        def release(self) -> None:
            if self._server is not None:
                self._server.close()
                self._server = None
            self._lock.unlock()

    return SingleInstance()


def _connect_session_end(app: Any, slot: Callable[..., None]) -> None:
    """Qt emits commitDataRequest for WM_QUERYENDSESSION (logoff / shutdown / restart)."""
    app.commitDataRequest.connect(slot)


def end_session(handles: Any, store: Any, closer: Callable[[], None], quit_app: Callable[[], None]) -> None:
    """Windows is ending the session (logoff / shutdown / restart): stop telemetry, save settings and
    restore firmware fan control now, then quit. Every step is idempotent with the normal exit path."""
    log.info("session is ending: saving settings and restoring firmware fan control")
    try:
        if handles is not None:
            handles.controller.shutdown()
    except Exception:  # noqa: BLE001
        log.exception("controller shutdown at session end failed")
    try:
        store.flush()
    except Exception:  # noqa: BLE001
        log.exception("settings flush at session end failed")
    closer()
    quit_app()


# --- admin relaunch (automatic for the real backend) ------------------------------------------------------

def is_admin() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def relaunch_args(argv: list[str], backend_name: str) -> list[str]:
    """Arguments for the elevated copy: same command line minus --admin, with the backend made
    explicit (an elevated process started by ShellExecute does not inherit our environment, so
    $MSILCC_BACKEND would be lost)."""
    args = [a for a in argv if a not in ("--admin", "--no-admin")]
    if "--mock" not in args and not any(a == "--backend" or a.startswith("--backend=") for a in args):
        args += ["--backend", backend_name]
    return args


def relaunch_as_admin(argv: list[str], *, console: bool = False,
                      shell_execute: Callable[..., int] | None = None) -> bool:
    """Start an elevated copy (UAC prompt) with `argv` (see `relaunch_args`). Used automatically at
    startup for the real backend (see `main(auto_elevate=...)`), by --admin, by the "Restart as
    administrator" button and by make run-admin. Returns True if the copy was started (False:
    cancelled or failed).

    console: use python.exe (a console window shows the log) instead of pythonw.exe; ignored when
    frozen. shell_execute: injectable ``ShellExecuteW`` for tests.
    """
    if shell_execute is None:
        if sys.platform != "win32":
            return False
        import ctypes
        shell_execute = ctypes.windll.shell32.ShellExecuteW
    import subprocess

    args = [a for a in argv if a != "--admin"]
    if getattr(sys, "frozen", False):
        exe, params = sys.executable, args
    else:
        exe = sys.executable
        low = exe.lower()
        if not console and low.endswith("python.exe"):
            exe = exe[: -len("python.exe")] + "pythonw.exe"
        elif console and low.endswith("pythonw.exe"):
            exe = exe[: -len("pythonw.exe")] + "python.exe"
        params = ["-m", "msi_laptop_control_center", *args]
    log.info("requesting elevation: %s %s", exe, subprocess.list2cmdline(params))
    try:
        rc = shell_execute(None, "runas", exe, subprocess.list2cmdline(params), os.getcwd(), 1)
    except Exception:  # noqa: BLE001
        log.exception("ShellExecuteW failed")
        return False
    ok = int(rc) > 32      # <= 32 is an error code (e.g. cancelled UAC prompt)
    if not ok:
        log.warning("elevation not started (ShellExecuteW returned %s)", rc)
    return ok


# --- main ------------------------------------------------------------------------------------------

def main(
    argv: list[str] | None = None,
    *,
    start_time: float | None = None,
    backend_factory: BackendFactory | None = None,
    collector_factory: CollectorFactory | None = None,
    ask_fallback: AskFallback | None = None,
    show_error: ShowError | None = None,
    on_ready: Callable[[UiHandles], None] | None = None,
    relauncher: Relauncher | None = None,
    auto_elevate: bool = False,
) -> int:
    """Run the app; returns the process exit code. Keyword arguments are test/embedding hooks.

    auto_elevate: relaunch elevated (one UAC prompt) when not already administrator and the backend
    is not the mock. The real entry points pass True; tests keep the default False.
    """
    t0 = start_time if start_time is not None else time.perf_counter()
    argv = sys.argv[1:] if argv is None else list(argv)
    args = parse_args(argv)

    from . import config

    try:
        log_folder: Path | None = config.log_dir()
    except Exception as e:  # noqa: BLE001 - e.g. no profile folder at an early logon: log to stderr only
        log_folder = None
        if sys.stderr is not None:
            print(f"msi-laptop-control-center: cannot determine the settings folder: {e}", file=sys.stderr)
    log_path = setup_logging(args.log_level, log_folder)
    log.info("%s %s starting (pid %d, python %s)", APP_NAME, __version__, os.getpid(), sys.version.split()[0])
    if log_path is not None:
        log.debug("log file: %s", log_path)

    relauncher = relauncher or relaunch_as_admin
    wants_admin = args.admin or (auto_elevate and not args.no_admin and resolve_backend_name(args) != "mock")
    if wants_admin and sys.platform == "win32" and not is_admin():
        if relauncher(relaunch_args(argv, resolve_backend_name(args))):
            log.info("relaunched elevated; exiting this copy")
            return 0
        log.warning("elevation was cancelled or failed; continuing without administrator rights")

    show_error = show_error or _show_error_dialog
    closer = BackendCloser()
    crash = CrashHandler(closer)
    crash.install()
    atexit.register(closer)
    instance: Any = None
    try:
        config.migrate_old_config()
    except Exception:  # noqa: BLE001 - never stop the app over the one-time copy
        log.exception("could not migrate the old settings folder")
    store: Any
    try:
        store = config.SettingsStore()
    except Exception:  # noqa: BLE001 - settings folder unusable: run with defaults, nothing is saved
        log.exception("settings store unavailable; using defaults (changes will not be saved)")
        store = _MemorySettingsStore()
    handles: UiHandles | None = None
    prev_sigint: Any = None
    try:
        from PySide6.QtCore import QObject, QTimer, Signal
        from PySide6.QtWidgets import QApplication

        app = QApplication.instance() or QApplication(sys.argv[:1])
        assert isinstance(app, QApplication)

        class _FatalBridge(QObject):
            fatal = Signal(str)   # emitted from any thread, handled on the GUI thread

        bridge = _FatalBridge()

        def on_fatal(text: str) -> None:
            if text:
                show_error(f"{APP_NAME} crashed",
                           f"An unexpected error occurred and the app will close.\n\n{text}\n\n"
                           f"Firmware fan control was restored. Details are in the log:\n{log_path or '(no log)'}")
            app.exit(1 if text else 130)

        bridge.fatal.connect(on_fatal)
        crash.notify = bridge.fatal.emit

        instance = _make_single_instance(instance_name(config.config_dir()), config.config_dir(), defer_listen=True)
        if not instance.acquire():
            if instance.reached:
                log.info("already running: asked the existing instance to show its window")
            else:
                log.warning("already running, but the existing instance did not answer")
                show_error(APP_NAME, "MSI Laptop Control Center is already running but did not respond.\n\n"
                                     "Look for its icon in the system tray. If it is stuck, end "
                                     "MSILaptopControlCenter / python in Task Manager and start it again.")
            return 0

        # Only the primary instance reads (and may rewrite) the settings file; a second launch exits
        # above without importing the UI modules that settings defaults pull in.
        settings = store.load()
        name = resolve_backend_name(args)
        fallback_notes: list[str] = []
        ask = ask_fallback or _ask_fallback_dialog
        if args.minimized and ask_fallback is None:
            # Started at logon (autostart): never block the session with a modal question. Continue
            # with limited telemetry and say so in a toast once the window exists.
            def ask(error: str, access_denied: bool) -> str:
                fallback_notes.append("The MSI hardware interface could not be opened, so the app runs with "
                                      "limited telemetry (no fan speeds, EC temperatures or controls). "
                                      f"Details: {error}")
                return "readonly"
        # At logon the WMI service can answer late: keep trying for up to 90 s before falling back.
        retry_s = LOGON_RETRY_S if args.minimized and backend_factory is None else 0.0
        backend, choice = open_backend(name, settings, backend_factory or default_backend_factory, ask,
                                       retry_for_s=retry_s)
        if choice == "admin":
            # Release the single-instance lock first so the elevated copy becomes the primary.
            instance.release()
            if relauncher(relaunch_args(argv, name)):
                log.info("relaunched elevated; exiting this copy")
                return 0
            log.warning("elevation cancelled or failed; continuing with limited telemetry")
            instance.acquire()
            backend = open_readonly("administrator rights are required to read the MSI firmware")
        if backend is None:
            log.info("no backend chosen; quitting")
            return 2
        closer.set(backend)
        if collector_factory is None and backend.name == "mock":
            collector_factory = mock_collector_factory

        caps = backend.capabilities()
        log.info("backend %r opened: model=%s can_write=%s", backend.name, caps.model, caps.can_write)
        if settings["hw_writes_enabled"]:
            log.warning("Hardware writes are ENABLED from saved settings (%s); honoured without re-confirmation%s",
                        store.path, "" if caps.can_write else ", but this backend is read-only")
        if settings["experimental_curve_writes"]:
            log.warning("Experimental fan curve writes are enabled in settings")

        from . import ui
        from .presets import PresetManager

        handles = ui.build(backend, settings, collector_factory=collector_factory,
                           on_settings_changed=store.schedule, start=False)
        handles.controller.presets = PresetManager(handles.controller)
        if backend.name != "mock" and sys.platform == "win32":
            from .autostart import Autostart
            handles.controller.autostart = Autostart()
        handles.controller.start()
        instance.activated.connect(handles.window.show_normal)
        _connect_session_end(app, lambda _sm=None: end_session(handles, store, closer, app.quit))
        for note in fallback_notes:
            ctl0 = handles.controller
            QTimer.singleShot(0, lambda n=note, c=ctl0: c.error.emit(n))
        if store.curve_writes_reset:
            from .config import CURVE_WRITES_RESET_NOTICE
            ctl = handles.controller
            QTimer.singleShot(0, lambda: ctl.error.emit(CURVE_WRITES_RESET_NOTICE))

        prev_sigint = signal.signal(signal.SIGINT, lambda *_: handles.window.quit() if handles else app.quit())

        handles.tray.show()
        if args.minimized or settings["start_minimized"]:
            if not handles.tray.available:
                handles.window.showMinimized()
        else:
            handles.window.show()
        if args.exit_after_ms is not None:
            QTimer.singleShot(max(0, args.exit_after_ms), handles.window.quit)
        QTimer.singleShot(0, lambda: log.info("startup completed in %.0f ms",
                                              (time.perf_counter() - t0) * 1000))
        if on_ready is not None:
            on_ready(handles)
        code = app.exec()
        log.info("event loop finished (code %d)", code)
        return code
    except Exception as e:  # noqa: BLE001 - startup failure: log, restore, tell the user
        log.critical("fatal error during startup", exc_info=True)
        closer()
        show_error(f"{APP_NAME} could not start", f"{type(e).__name__}: {e}")
        return 1
    finally:
        if prev_sigint is not None:
            signal.signal(signal.SIGINT, prev_sigint)
        if handles is not None:
            if handles.overlay is not None:
                handles.overlay.shutdown()
            handles.controller.shutdown()   # stop telemetry and wait for writes before closing
            handles.tray.hide()
            handles.window.deleteLater()
        store.flush()
        closer()
        atexit.unregister(closer)
        if instance is not None:
            instance.release()
        crash.uninstall()
        log.info("exit")
        teardown_logging()
