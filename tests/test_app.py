"""App integration: CLI, single instance, backend-open fallback, crash safety, persistence, UI hooks.

Every run uses MockBackend (or fakes) + offscreen Qt + fake telemetry; nothing touches hardware.
"""
import json
import logging
import threading
import time

import pytest
from PySide6.QtCore import QTimer

from msi_laptop_control_center import app as appmod
from msi_laptop_control_center import config
from msi_laptop_control_center.hw.base import BackendAccessDenied, BackendError, ShiftMode, is_access_denied
from msi_laptop_control_center.hw.mock import MockBackend
from msi_laptop_control_center.hw.null import NullBackend

from fakes import safe_collector


class CountingMock(MockBackend):
    instances: list["CountingMock"] = []

    def __init__(self, fail_open=False, denied=False):
        super().__init__(seed=2, auto_advance=False)
        self.fail_open = fail_open
        self.denied = denied
        self.closes = 0
        CountingMock.instances.append(self)

    def open(self):
        if self.denied:
            raise BackendAccessDenied("open: access denied by WMI (simulated)")
        if self.fail_open:
            raise BackendError("MSI_ACPI not found (simulated)")
        super().open()

    def close(self):
        self.closes += 1
        super().close()


@pytest.fixture(autouse=True)
def _reset():
    CountingMock.instances = []
    yield
    appmod.teardown_logging()


def factory(fail_names=(), denied_names=()):
    calls = []

    def make(name, allow, curves):
        calls.append((name, allow, curves))
        return CountingMock(fail_open=name in fail_names, denied=name in denied_names)
    make.calls = calls
    return make


def run(argv=(), **kw):
    kw.setdefault("backend_factory", factory())
    kw.setdefault("collector_factory", safe_collector)
    kw.setdefault("show_error", lambda *a: pytest.fail(f"unexpected error dialog {a}"))
    kw.setdefault("ask_fallback", lambda err, denied: pytest.fail(f"unexpected fallback dialog: {err}"))
    return appmod.main(["--exit-after-ms", "150", "--log-level", "DEBUG", *argv], **kw)


# --- CLI -------------------------------------------------------------------------------------------

def test_parse_args_defaults_and_flags():
    a = appmod.parse_args([])
    assert (a.mock, a.backend, a.minimized, a.log_level, a.admin, a.exit_after_ms) == (
        False, None, False, "INFO", False, None)
    a = appmod.parse_args(["--mock", "--backend", "msi", "--minimized", "--log-level", "debug"])
    assert a.mock and a.backend == "msi" and a.minimized and a.log_level == "DEBUG"
    with pytest.raises(SystemExit):
        appmod.parse_args(["--backend", "nope"])


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        appmod.parse_args(["--version"])
    assert e.value.code == 0
    from msi_laptop_control_center import __version__
    assert __version__ in capsys.readouterr().out


def test_backend_resolution_precedence():
    p = appmod.parse_args
    assert appmod.resolve_backend_name(p([]), {}) == "auto"
    assert appmod.resolve_backend_name(p([]), {"MSILCC_BACKEND": "MOCK"}) == "mock"
    assert appmod.resolve_backend_name(p([]), {"MSILCC_BACKEND": "junk"}) == "auto"
    assert appmod.resolve_backend_name(p(["--backend", "msi"]), {"MSILCC_BACKEND": "mock"}) == "msi"
    assert appmod.resolve_backend_name(p(["--mock", "--backend", "msi"]), {}) == "mock"


# --- close exactly once / crash handling -----------------------------------------------------------

def test_backend_closer_runs_once():
    b = CountingMock()
    b.open()
    closer = appmod.BackendCloser(b)
    threads = [threading.Thread(target=closer) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    closer()
    assert b.closes == 1 and closer.calls == 1


def test_crash_handler_closes_once_and_notifies_once(caplog):
    b = CountingMock()
    b.open()
    closer = appmod.BackendCloser(b)
    notes = []
    crash = appmod.CrashHandler(closer, notes.append)
    crash.install()
    try:
        for _ in range(2):
            try:
                raise ValueError("boom")
            except ValueError as e:
                import sys
                sys.excepthook(type(e), e, e.__traceback__)
        t = threading.Thread(target=lambda: 1 / 0, name="worker")
        t.start()
        t.join()
    finally:
        crash.uninstall()
    closer()                                   # the normal exit path afterwards
    assert b.closes == 1
    assert crash.crashes == 3
    assert notes == ["ValueError: boom"]
    assert "unhandled exception in thread worker" in caplog.text


def test_main_crash_in_slot_restores_and_exits(config_dir):
    errors = []

    def on_ready(h):
        def boom():
            raise RuntimeError("slot exploded")
        QTimer.singleShot(20, boom)

    f = factory()
    code = appmod.main(["--mock", "--exit-after-ms", "3000"], backend_factory=f, collector_factory=safe_collector,
                       show_error=lambda title, text: errors.append((title, text)), on_ready=on_ready)
    assert code == 1
    assert len(errors) == 1 and "slot exploded" in errors[0][1]
    assert [b.closes for b in CountingMock.instances] == [1]
    log_text = (config_dir / "logs" / "msilcc.log").read_text(encoding="utf-8")
    assert "unhandled exception" in log_text and "slot exploded" in log_text


# --- normal runs -----------------------------------------------------------------------------------

def test_main_mock_run_closes_once_and_persists(config_dir):
    seen = {}

    def on_ready(h):
        seen["backend"] = h.controller.backend_name
        h.controller.set_setting("temp_unit", "F")
        h.controller.set_setting("refresh_ms", 2000)

    f = factory()
    assert run(["--mock"], backend_factory=f, on_ready=on_ready) == 0
    assert f.calls == [("mock", True, False)]   # writes are on by default
    assert seen["backend"] == "mock"
    assert [b.closes for b in CountingMock.instances] == [1]
    saved = json.loads((config_dir / "settings.json").read_text())
    assert saved["temp_unit"] == "F" and saved["refresh_ms"] == 2000
    assert not list(config_dir.glob("*.lock"))           # instance lock released


def test_persisted_writes_honoured_with_indicator(config_dir, caplog):
    s = config.default_settings()
    s.update(hw_writes_enabled=True, experimental_curve_writes=True)
    config.save(s)
    seen = {}

    def on_ready(h):
        w = h.window
        seen["badge"] = w.writes_badge.isVisibleTo(w)
        seen["can_write"] = h.controller.can_write

    f = factory()
    with caplog.at_level(logging.WARNING):
        assert run(["--backend", "msi"], backend_factory=f, on_ready=on_ready) == 0
    assert f.calls == [("msi", True, True)]               # settings passed to create_backend
    assert seen == {"badge": True, "can_write": True}
    assert "Hardware writes are ENABLED from saved settings" in caplog.text


def test_writes_badge_shown_by_default():
    seen = {}
    run(["--mock"], on_ready=lambda h: seen.setdefault("badge", h.window.writes_badge.isVisibleTo(h.window)))
    assert seen["badge"] is True


def test_writes_badge_hidden_when_writes_turned_off(config_dir):
    s = config.default_settings()
    s["hw_writes_enabled"] = False
    config.save(s)
    seen = {}
    run(["--mock"], on_ready=lambda h: seen.setdefault("badge", h.window.writes_badge.isVisibleTo(h.window)))
    assert seen["badge"] is False


def test_env_backend_honoured(monkeypatch):
    monkeypatch.setenv("MSILCC_BACKEND", "mock")
    f = factory()
    assert run([], backend_factory=f) == 0
    assert f.calls[0][0] == "mock"


def test_preset_manager_attached(config_dir):
    from msi_laptop_control_center.presets import PresetManager
    seen = {}

    def on_ready(h):
        seen["manager"] = h.controller.presets
        page = h.window.page("performance")
        seen["card"] = page.presets_card
        seen["no_profiles"] = not hasattr(page, "profiles_card")

    run(["--mock"], on_ready=on_ready)
    assert isinstance(seen["manager"], PresetManager) and seen["card"] is not None and seen["no_profiles"]


# --- backend open failure --------------------------------------------------------------------------

def test_open_failure_continue_read_only():
    asked, seen = [], {}
    f = factory(fail_names=("msi",))

    def on_ready(h):
        seen["name"] = h.controller.backend_name
        seen["can_write"] = h.controller.can_write
        h.window.goto("performance")
        h.window.goto("fans")
        h.window.goto("battery")

    code = run(["--backend", "msi"], backend_factory=f, ask_fallback=lambda e, d: asked.append((e, d)) or "readonly",
               on_ready=on_ready)
    assert code == 0
    assert asked and "MSI_ACPI" in asked[0][0] and asked[0][1] is False
    assert seen == {"name": NullBackend.name, "can_write": False}
    assert [b.closes for b in CountingMock.instances] == [1]   # failed backend released once


def test_open_failure_demo_and_quit():
    f = factory(fail_names=("msi",))
    seen = {}
    assert run(["--backend", "msi"], backend_factory=f, ask_fallback=lambda e, d: "mock",
               on_ready=lambda h: seen.setdefault("name", h.controller.backend_name)) == 0
    assert [c[0] for c in f.calls] == ["msi", "mock"] and seen["name"] == "mock"
    assert [b.closes for b in CountingMock.instances] == [1, 1]

    CountingMock.instances = []
    assert run(["--backend", "msi"], backend_factory=factory(fail_names=("msi",)),
               ask_fallback=lambda e, d: "quit") == 2
    assert [b.closes for b in CountingMock.instances] == [1]


def test_default_factory_auto_without_schema(monkeypatch):
    import msi_laptop_control_center.hw as hw
    monkeypatch.setattr(hw, "msi_wmi_schema_present", lambda: False)
    with pytest.raises(BackendError, match="MSI Center"):
        appmod.default_backend_factory("auto", False, False)
    assert isinstance(appmod.default_backend_factory("mock", True, True), MockBackend)


# --- single instance -------------------------------------------------------------------------------

def _pump(app, cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return False


def test_single_instance_signals_first(tmp_path, _qt_application):
    name = f"msilcc-test-{time.monotonic_ns()}"
    first = appmod._make_single_instance(name, tmp_path)
    second = appmod._make_single_instance(name, tmp_path)
    hits = []
    first.activated.connect(lambda: hits.append(1))
    assert first.acquire() is True
    assert second.acquire() is False
    assert _pump(_qt_application, lambda: hits)
    first.release()
    third = appmod._make_single_instance(name, tmp_path)
    assert third.acquire() is True                         # lock released => next launch is primary
    third.release()


def test_second_launch_exits_and_shows_first(config_dir, _qt_application):
    holder = appmod._make_single_instance(appmod.instance_name(config.config_dir()), config.config_dir())
    hits = []
    holder.activated.connect(lambda: hits.append(1))
    assert holder.acquire()
    try:
        f = factory()
        assert run(["--mock"], backend_factory=f) == 0
        assert f.calls == []                                # never created a backend
        assert _pump(_qt_application, lambda: hits)
    finally:
        holder.release()


# --- tray hint -------------------------------------------------------------------------------------

def test_tray_hint_shown_once():
    seen = {}

    def on_ready(h):
        msgs = []
        h.tray.available = True
        h.tray.icon.showMessage = lambda *a: msgs.append(a)
        h.window.close()                  # minimize_to_tray (default) => hides + hint
        h.window.show()
        h.window.close()                  # second time: no balloon
        seen["msgs"] = len(msgs)
        seen["flag"] = h.controller.settings["tray_hint_shown"]
        h.window.quit()

    assert run(["--mock"], on_ready=on_ready) == 0
    assert seen == {"msgs": 1, "flag": True}
    assert config.load()["tray_hint_shown"] is True        # persisted (flushed on exit)


def test_minimized_flag_keeps_window_hidden_without_persisting():
    seen = {}

    def on_ready(h):
        seen["shown_normal"] = h.window.isVisible() and not h.window.isMinimized()
        seen["setting"] = h.controller.settings["start_minimized"]

    run(["--mock", "--minimized"], on_ready=on_ready)
    # Hidden in the tray, or minimized when there is no tray (offscreen); the setting is untouched.
    assert seen == {"shown_normal": False, "setting": False}


def test_startup_mode_switch_through_app(config_dir, _qt_application):
    """End to end: enable writes in settings, change the mode via the controller, it reaches the backend."""
    s = config.default_settings()
    s["hw_writes_enabled"] = True
    config.save(s)
    seen = {}

    def on_ready(h):
        def go():
            h.controller.set_shift_mode(ShiftMode.ECO)
            h.controller.wait_idle()
            _qt_application.processEvents()
            seen["mode"] = CountingMock.instances[0].get_state().shift_mode
        QTimer.singleShot(10, go)

    assert run(["--mock"], on_ready=on_ready) == 0
    assert seen["mode"] is ShiftMode.ECO


def test_log_rotation(tmp_path):
    h = appmod.SizeRotatingFileHandler(tmp_path / "x.log", max_bytes=200, backups=2)
    h.setFormatter(logging.Formatter("%(message)s"))
    for i in range(40):
        h.emit(logging.LogRecord("t", logging.INFO, __file__, 1, f"line {i:03d} " + "x" * 20, None, None))
    h.close()
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["x.log", "x.log.1", "x.log.2"]
    assert all(p.stat().st_size <= 260 for p in tmp_path.iterdir())
    assert "line 039" in (tmp_path / "x.log").read_text()


# --- access denied / restart as administrator ------------------------------------------------------

# Exactly what pywin32 raised on the user's machine (com_error args), wrapped like MsiWmiBackend does.
_USER_COM_ARGS = (-2147352567, "Exception occurred.",
                  (0, "SWbemObjectSet", "Access denied ", None, 0, -2147217405), None)


def test_is_access_denied_detection():
    assert is_access_denied(Exception(*_USER_COM_ARGS))
    try:
        try:
            raise Exception(*_USER_COM_ARGS)
        except Exception as inner:
            raise BackendError("open: wrapped") from inner
    except BackendError as outer:
        assert is_access_denied(outer)
    assert is_access_denied(BackendAccessDenied("x"))
    assert not is_access_denied(BackendError("MSI_ACPI not found"))
    assert not is_access_denied(Exception(-2147352567, "Exception occurred.", (0, "x", "y", None, 0, -1), None))
    assert not is_access_denied(Exception(True))


def test_wmi_backend_raises_access_denied():
    from msi_laptop_control_center.hw.msi_wmi import MsiWmiBackend

    def denied_factory():
        raise Exception(*_USER_COM_ARGS)

    b = MsiWmiBackend(transport_factory=denied_factory, register_atexit=False, call_timeout_s=2.0)
    with pytest.raises(BackendAccessDenied, match="administrator"):
        b.open()
    b.close()


def test_relaunch_args():
    assert appmod.relaunch_args(["--admin", "--log-level", "DEBUG"], "msi") == [
        "--log-level", "DEBUG", "--backend", "msi"]
    assert appmod.relaunch_args(["--mock"], "mock") == ["--mock"]
    assert appmod.relaunch_args(["--backend", "auto", "--minimized"], "auto") == ["--backend", "auto", "--minimized"]


def test_relaunch_as_admin_uses_runas_with_mocked_shell_execute():
    calls = []

    def fake_shell_execute(hwnd, verb, exe, params, cwd, show):
        calls.append((verb, exe, params, cwd, show))
        return 42                               # > 32 = started

    assert appmod.relaunch_as_admin(["--backend", "msi", "--admin"], shell_execute=fake_shell_execute)
    verb, exe, params, cwd, show = calls[0]
    assert verb == "runas" and show == 1
    assert params == "-m msi_laptop_control_center --backend msi"
    assert exe.lower().endswith("pythonw.exe")
    assert appmod.relaunch_as_admin(["--mock"], console=True, shell_execute=fake_shell_execute)
    assert calls[1][1].lower().endswith("python.exe") and not calls[1][1].lower().endswith("pythonw.exe")
    assert appmod.relaunch_as_admin([], shell_execute=lambda *a: 5) is False          # UAC cancelled
    assert appmod.relaunch_as_admin([], shell_execute=lambda *a: 1 / 0) is False      # never raises


def test_access_denied_restart_as_admin_releases_lock_first(config_dir):
    asked, relaunched = [], []

    def relauncher(argv):
        # The non-elevated copy must have released the single-instance lock already.
        probe = appmod._make_single_instance(appmod.instance_name(config.config_dir()), config.config_dir())
        relaunched.append((argv, probe.acquire()))
        probe.release()
        return True

    f = factory(denied_names=("msi",))
    code = run(["--backend", "msi", "--log-level", "INFO"], backend_factory=f, relauncher=relauncher,
               ask_fallback=lambda e, d: asked.append(d) or "admin")
    assert code == 0
    assert asked == [True]
    assert relaunched == [(["--exit-after-ms", "150", "--log-level", "DEBUG", "--backend", "msi", "--log-level",
                            "INFO"], True)]
    assert [b.closes for b in CountingMock.instances] == [1]


def test_access_denied_elevation_cancelled_continues_limited(monkeypatch):
    monkeypatch.setenv("MSILCC_BACKEND", "msi")
    seen, relaunched = {}, []
    f = factory(denied_names=("msi",))
    code = run([], backend_factory=f, relauncher=lambda argv: relaunched.append(argv) or False,
               ask_fallback=lambda e, d: "admin",
               on_ready=lambda h: seen.setdefault("name", h.controller.backend_name))
    assert code == 0
    assert seen["name"] == NullBackend.name
    assert relaunched[0][-2:] == ["--backend", "msi"]          # env backend made explicit for the copy


# --- reviewer additions -------------------------------------------------------------------------------
def test_review_unreachable_primary_is_reported(tmp_path, _qt_application):
    """Lock held by a live owner that does not answer (hung, or its pipe is not reachable):
    acquire() must say so instead of pretending the window was shown, and must not steal the lock."""
    name = f"msilcc-test-{time.monotonic_ns()}"
    held = appmod._NamedMutexLock(name)          # a live owner without an activation server
    assert held.try_lock()
    try:
        second = appmod._make_single_instance(name, tmp_path)
        assert second.acquire() is False and second.reached is False
        assert held.is_locked()
        second.release()                         # releasing a non-owner never frees the owner's lock
        assert appmod._make_single_instance(name, tmp_path).acquire() is False
    finally:
        held.unlock()


def test_review_leftover_lock_file_does_not_block_start(tmp_path, _qt_application):
    name = f"msilcc-test-{time.monotonic_ns()}"
    (tmp_path / f"{name}.lock").write_text("999999\nnot-running\nold-host\n", encoding="utf-8")
    inst = appmod._make_single_instance(name, tmp_path)
    try:
        assert inst.acquire() is True
    finally:
        inst.release()


def test_single_instance_uses_no_files(tmp_path, _qt_application):
    """The lock is a named kernel mutex: nothing is created, and an old lock file is left untouched."""
    name = f"msilcc-test-{time.monotonic_ns()}"
    old = tmp_path / f"{name}.lock"
    old.write_text("123\n", encoding="utf-8")
    lock_dir = tmp_path / "missing"                       # not even created
    inst = appmod._make_single_instance(name, lock_dir)
    try:
        assert inst.acquire() is True
        assert not lock_dir.exists()
    finally:
        inst.release()
    assert old.read_text(encoding="utf-8") == "123\n"     # not deleted, not rewritten
    again = appmod._make_single_instance(name, lock_dir)
    assert again.acquire() is True                        # released => free again
    again.release()


class FakeLock:
    held: set = set()

    def __init__(self, name, _dir):
        self.name, self.mine = name, False

    def try_lock(self):
        if self.name in FakeLock.held:
            return False
        FakeLock.held.add(self.name)
        self.mine = True
        return True

    def is_locked(self):
        return self.mine

    def unlock(self):
        if self.mine:
            FakeLock.held.discard(self.name)
            self.mine = False


def test_single_instance_injectable_lock_and_squatter_check(tmp_path, _qt_application):
    name = f"msilcc-test-{time.monotonic_ns()}"
    first = appmod._make_single_instance(name, tmp_path, lock_factory=FakeLock)
    hits, checked = [], []
    first.activated.connect(lambda: hits.append(1))
    assert first.acquire() is True
    try:
        # A pipe server that is not a genuine instance (squatter): treated as "not reached".
        squat = appmod._make_single_instance(name, tmp_path, lock_factory=FakeLock,
                                             server_check=lambda h: checked.append(h) or False)
        assert squat.acquire() is False and squat.reached is False and checked
        ok = appmod._make_single_instance(name, tmp_path, lock_factory=FakeLock, server_check=lambda h: True)
        assert ok.acquire() is False and ok.reached is True
        assert _pump(_qt_application, lambda: hits)
    finally:
        first.release()
    assert not FakeLock.held


def test_same_program_server_own_process_and_garbage():
    import sys
    if sys.platform != "win32":
        assert appmod.same_program_server(0) is True
        return
    assert appmod.same_program_server(0) is False          # not a pipe handle: not verified


# --- session end (logoff / shutdown) ---------------------------------------------------------------

def test_end_session_saves_and_restores_once():
    order = []

    class Ctl:
        def shutdown(self):
            order.append("shutdown")

    class Handles:
        controller = Ctl()

    class Store:
        def flush(self):
            order.append("flush")

    b = CountingMock()
    b.open()
    closer = appmod.BackendCloser(b)
    appmod.end_session(Handles(), Store(), closer, lambda: order.append("quit"))
    assert order == ["shutdown", "flush", "quit"] and b.closes == 1
    closer()                                                # normal exit path afterwards: no second close
    assert b.closes == 1


def test_session_end_signal_wired_in_main(monkeypatch):
    slots, seen = [], {}
    real = appmod._connect_session_end
    monkeypatch.setattr(appmod, "_connect_session_end", lambda app, slot: slots.append(slot) or real(app, slot))

    def on_ready(h):
        slots[0](None)               # what the commitDataRequest(QSessionManager) connection calls
        seen["closes"] = [b.closes for b in CountingMock.instances]

    assert run(["--mock"], on_ready=on_ready) == 0
    assert len(slots) == 1
    assert seen["closes"] == [1]                              # backend closed at session end
    assert [b.closes for b in CountingMock.instances] == [1]  # and not again on exit


# --- settings never block startup --------------------------------------------------------------------

@pytest.mark.parametrize("content", [
    b"[" * 200_000 + b"]" * 200_000,                       # RecursionError in json
    b'{"temp_unit": "' + b"x" * (config.MAX_SETTINGS_BYTES + 10) + b'"}',   # > 1 MB
    b"\xff\xfe garbage",
])
def test_app_starts_with_hostile_settings_file(config_dir, content):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_bytes(content)
    seen = {}
    assert run(["--mock"], on_ready=lambda h: seen.setdefault("unit", h.controller.settings["temp_unit"])) == 0
    assert seen["unit"] == "C"
    assert (config_dir / "settings.json.bak").read_bytes() == content


def test_app_starts_when_validation_raises(config_dir, monkeypatch):
    config.save({"temp_unit": "F"})

    def boom(*a, **k):
        raise TypeError("unexpected validator failure")
    monkeypatch.setattr(config, "validate", boom)
    seen = {}
    assert run(["--mock"], on_ready=lambda h: seen.setdefault("unit", h.controller.settings["temp_unit"])) == 0
    assert seen["unit"] == "C"


def test_curve_writes_reset_notice_shown(config_dir, monkeypatch):
    s = config.default_settings()
    s["experimental_curve_writes"] = True
    config.save(s)

    class NoRecord:
        def get(self):
            return None

        def set(self, d):
            raise AssertionError("not elevated: must not write the record")

    monkeypatch.setattr(config, "default_hash_store", lambda: NoRecord())
    errors, f = [], factory()

    def on_ready(h):
        h.controller.error.connect(errors.append)
    assert run(["--mock"], backend_factory=f, on_ready=on_ready) == 0
    assert f.calls == [("mock", True, False)]               # the backend never got curve writes
    assert errors == [config.CURVE_WRITES_RESET_NOTICE]
    assert config.load()["experimental_curve_writes"] is False


def test_review_relaunch_quotes_arguments_safely():
    """Arguments with spaces/quotes/metacharacters reach the elevated copy as single argv items."""
    import ctypes
    import sys
    seen = {}

    def fake_shell_execute(hwnd, verb, exe, params, cwd, show):
        seen.update(verb=verb, exe=exe, params=params)
        return 42

    nasty = ["--log-level", "DEBUG", "a b", 'say "hi"', "x & calc.exe", "trailing\\", "%PATH%", "--admin"]
    assert appmod.relaunch_as_admin(nasty, shell_execute=fake_shell_execute)
    assert seen["verb"] == "runas" and "--admin" not in seen["params"].split()
    if sys.platform == "win32":      # parse it back exactly as the new process will
        argc = ctypes.c_int()
        ctypes.windll.shell32.CommandLineToArgvW.restype = ctypes.POINTER(ctypes.c_wchar_p)
        argv = ctypes.windll.shell32.CommandLineToArgvW("exe " + seen["params"], ctypes.byref(argc))
        got = [argv[i] for i in range(argc.value)][1:]
        assert got[-len(nasty) + 1:] == nasty[:-1]


def test_review_ec_dump_is_structurally_read_only():
    import importlib.util
    from pathlib import Path
    path = Path(__file__).resolve().parent.parent / "tools" / "ec_dump.py"
    src = path.read_text(encoding="utf-8")
    spec = importlib.util.spec_from_file_location("ec_dump_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)          # import only: main() is never called (it would use real WMI)

    class Inner:
        writes = []

        def firmware(self):
            return "1585EMS1.109"

        def read_byte(self, addr):
            return addr

        def write_byte(self, addr, value):
            self.writes.append((addr, value))

    ro = mod.ReadOnly(Inner())
    assert ro.read_byte(0x68) == 0x68 and ro.firmware() == "1585EMS1.109"
    with pytest.raises(RuntimeError, match="read-only"):
        ro.write_byte(0xD4, 0x0D)
    assert Inner.writes == [] and not hasattr(ro, "_exec")
    body = src.split("def main")[1]
    assert "write_byte" not in body and "Set_Data" not in body and "ExecMethod" not in body


# --- automatic elevation ---------------------------------------------------------------------------

@pytest.mark.parametrize("argv, expect_relaunch", [
    (["--backend", "msi"], True),
    (["--mock"], False),                       # demo never elevates
    (["--backend", "msi", "--no-admin"], False),
])
def test_auto_elevate_relaunches_real_backend(monkeypatch, argv, expect_relaunch):
    monkeypatch.setattr(appmod, "is_admin", lambda: False)
    monkeypatch.setattr(appmod.sys, "platform", "win32")
    relaunched = []
    code = run(argv, auto_elevate=True, relauncher=lambda a: relaunched.append(a) or True)
    assert bool(relaunched) is expect_relaunch
    if expect_relaunch:
        assert code == 0 and "--no-admin" not in relaunched[0]


def test_no_auto_elevation_by_default(monkeypatch):
    monkeypatch.setattr(appmod, "is_admin", lambda: False)
    relaunched = []
    assert run(["--mock"], relauncher=lambda a: relaunched.append(a) or True) == 0
    assert relaunched == []


def test_remembered_shift_mode_restored_at_startup(config_dir):
    s = config.default_settings()
    s["last_shift_mode"] = "performance"
    config.save(s)
    seen = {}

    def ready(h):
        QTimer.singleShot(100, lambda: seen.setdefault("mode", h.controller.state.shift_mode))
    assert run(["--mock"], on_ready=ready) == 0
    assert seen["mode"] is ShiftMode.PERFORMANCE


# --- logon retry: WMI often answers late right after sign-in -----------------------------------

class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def _flaky_factory(fail_times: int, exc: Exception, clock: _Clock):
    calls = []

    def factory(name, allow, curves):
        calls.append(name)
        if len(calls) <= fail_times:
            clock.t += 5.0          # a WMI open that times out costs ~5 s
            raise exc
        return MockBackend()
    return factory, calls


_SETTINGS = {"hw_writes_enabled": False, "experimental_curve_writes": False}


def test_logon_retry_opens_once_wmi_is_ready():
    clock = _Clock()
    factory, calls = _flaky_factory(3, BackendError("open: WMI call timed out after 5.0 s"), clock)
    asked = []
    backend, choice = appmod.open_backend("auto", _SETTINGS, factory, lambda e, d: asked.append(e) or "quit",
                                          retry_for_s=90, clock=clock, sleep=clock.sleep)
    assert choice == "ok" and isinstance(backend, MockBackend) and len(calls) == 4 and not asked
    backend.close()


def test_logon_retry_gives_up_after_the_limit():
    clock = _Clock()
    factory, calls = _flaky_factory(10_000, BackendError("open: WMI call timed out after 5.0 s"), clock)
    backend, choice = appmod.open_backend("auto", _SETTINGS, factory, lambda e, d: "readonly",
                                          retry_for_s=90, clock=clock, sleep=clock.sleep)
    assert choice == "readonly" and isinstance(backend, NullBackend)
    assert clock.t <= 90 + 5 and 8 <= len(calls) <= 12   # ~8 s per attempt
    backend.close()


def test_access_denied_is_never_retried():
    clock = _Clock()
    factory, calls = _flaky_factory(10_000, BackendAccessDenied("access denied"), clock)
    appmod.open_backend("auto", _SETTINGS, factory, lambda e, d: "quit",
                        retry_for_s=90, clock=clock, sleep=clock.sleep)
    assert len(calls) == 1


def test_no_retry_by_default():
    clock = _Clock()
    factory, calls = _flaky_factory(10_000, BackendError("boom"), clock)
    appmod.open_backend("auto", _SETTINGS, factory, lambda e, d: "quit", clock=clock, sleep=clock.sleep)
    assert len(calls) == 1
