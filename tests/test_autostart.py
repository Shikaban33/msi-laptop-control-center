"""Start-with-Windows task: a fake schtasks runner and a fake COM registrar, the real Task Scheduler
is never called."""
import os
import xml.etree.ElementTree as ET

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from msi_laptop_control_center import autostart  # noqa: E402
from msi_laptop_control_center.autostart import TASK_NAME, Autostart, task_xml  # noqa: E402

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class FakeSchtasks:
    """schtasks.exe for /Query and /Delete, plus the COM registrar (`register`) for creation."""

    def __init__(self, exists=False, fail=False):
        self.exists, self.fail = exists, fail
        self.calls = []
        self.xml = None
        self.registered = []

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb = argv[1]
        assert verb in ("/Query", "/Delete")      # creation never goes through schtasks / a file
        if self.fail and verb != "/Query":
            return 1, "ERROR: Access is denied."
        if verb == "/Query":
            return (0 if self.exists else 1), ""
        if verb == "/Delete":
            self.exists = False
        return 0, "SUCCESS"

    def register(self, name, xml):
        if self.fail:
            raise PermissionError("Access is denied.")
        self.registered.append(name)
        self.xml = xml
        self.exists = True


def allow_any_location(program):
    return None


def make(fake, check=allow_any_location):
    return Autostart(runner=fake, registrar=fake.register, location_check=check)


def test_task_xml_is_elevated_and_battery_safe():
    root = ET.fromstring(task_xml(r"C:\a b\app.exe", ["--minimized", "x & y"], r"C:\a b", "PC\\me").encode("utf-16"))
    assert root.find(".//t:RunLevel", NS).text == "HighestAvailable"
    assert root.find(".//t:DisallowStartIfOnBatteries", NS).text == "false"
    assert root.find(".//t:StopIfGoingOnBatteries", NS).text == "false"
    assert root.find(".//t:ExecutionTimeLimit", NS).text == "PT0S"
    assert root.find(".//t:Command", NS).text == r"C:\a b\app.exe"
    assert root.find(".//t:Arguments", NS).text == '--minimized "x & y"'
    assert root.find(".//t:LogonTrigger/t:UserId", NS).text == "PC\\me"


def test_enable_disable_roundtrip(config_dir):
    fake = FakeSchtasks()
    a = make(fake)
    assert not a.is_enabled()
    a.enable()
    assert a.is_enabled() and "--minimized" in fake.xml
    assert fake.registered == [TASK_NAME]
    program, args, workdir = autostart.launch_command()
    assert fake.xml == task_xml(program, args, workdir, autostart._current_user())   # XML unchanged
    assert not config_dir.exists() or not list(config_dir.iterdir())   # no XML file written anywhere
    a.disable()
    assert not a.is_enabled()


def test_enable_failure_raises():
    a = make(FakeSchtasks(fail=True))
    with pytest.raises(autostart.AutostartError, match="Access is denied"):
        a.enable()


def test_schtasks_path_ignores_environment(monkeypatch):
    monkeypatch.setenv("SystemRoot", r"C:\Evil")
    path = autostart._schtasks()
    assert path.lower().endswith(r"\system32\schtasks.exe") and "evil" not in path.lower()


def test_enable_refuses_unsafe_location_before_registering():
    fake = FakeSchtasks()
    a = Autostart(runner=fake, registrar=fake.register)       # default check: a source checkout is refused
    with pytest.raises(autostart.UnsafeLocationError, match=r"Program Files"):
        a.enable()
    assert fake.registered == [] and not fake.exists


def test_location_check_rules():
    pf = [r"C:\Program Files", r"C:\Program Files (x86)"]
    check = autostart.check_program_location
    check(r"C:\Program Files\MSILaptopControlCenter\MSILaptopControlCenter.exe", frozen=True, program_files=pf)
    check(r"c:\program files (x86)\MSILCC\app.exe", frozen=True, program_files=pf)
    for bad in (r"C:\USER\Projects\msi\dist\MSILaptopControlCenter\MSILaptopControlCenter.exe",
                r"C:\Program Files Evil\app.exe", r"D:\Program Files\app.exe", r"C:\Users\me\app.exe"):
        with pytest.raises(autostart.UnsafeLocationError, match=r"C:\\Program Files\\MSILaptopControlCenter"):
            check(bad, frozen=True, program_files=pf)
    with pytest.raises(autostart.UnsafeLocationError, match="running from source"):
        check(r"C:\Program Files\MSILaptopControlCenter\python.exe", frozen=False, program_files=pf)
    with pytest.raises(autostart.UnsafeLocationError):
        check(r"C:\Program Files\x\app.exe", frozen=True, program_files=[])   # known folder lookup failed


def test_com_error_text_uses_description():
    class FakeComError(Exception):
        excepinfo = (0, "Schedule.Service", "Access is denied.", None, 0, -2147024891)
    assert autostart._com_error_text(FakeComError(-2147352567, "Exception occurred.")) == "Access is denied."
    assert autostart._com_error_text(ValueError("plain")) == "plain"


def _wait(page, timeout=3.0):
    """Scheduler calls run off the GUI thread: wait until the page has the answer."""
    import time

    from PySide6.QtWidgets import QApplication
    deadline = time.monotonic() + timeout
    while page.autostart_busy and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    QApplication.processEvents()
    assert not page.autostart_busy


def test_settings_toggle(make_settings_page=None):
    from PySide6.QtWidgets import QApplication

    from msi_laptop_control_center import ui
    from msi_laptop_control_center.hw.mock import MockBackend

    from fakes import safe_collector
    QApplication.instance() or QApplication([])
    b = MockBackend(seed=1, auto_advance=False)
    b.open()
    h = ui.build(b, {}, collector_factory=safe_collector, poll=False)
    fake = FakeSchtasks()
    h.controller.autostart = make(fake)
    try:
        page = h.window.page("settings")
        _wait(page)
        assert page.autostart is not None and not page.autostart.isChecked()
        page.autostart.click()
        _wait(page)
        assert fake.exists and page.autostart.isChecked()
        page.autostart.click()
        _wait(page)
        assert not fake.exists and not page.autostart.isChecked()
    finally:
        h.controller.shutdown()
        h.window.deleteLater()


def test_settings_toggle_shows_unsafe_location_message():
    from PySide6.QtWidgets import QApplication

    from msi_laptop_control_center import ui
    from msi_laptop_control_center.hw.mock import MockBackend

    from fakes import safe_collector
    QApplication.instance() or QApplication([])
    b = MockBackend(seed=1, auto_advance=False)
    b.open()
    h = ui.build(b, {}, collector_factory=safe_collector, poll=False)
    fake = FakeSchtasks()

    def refuse(program):
        raise autostart.UnsafeLocationError("not under Program Files; install to C:\\Program Files\\X")

    h.controller.autostart = make(fake, refuse)
    errors = []
    h.controller.error.connect(errors.append)
    try:
        page = h.window.page("settings")
        _wait(page)
        page.autostart.click()
        _wait(page)
        assert not fake.exists and not page.autostart.isChecked()
        assert errors and errors[0].startswith("Start with Windows: ") and "Program Files" in errors[0]
        assert "<" not in errors[0]                     # shown as plain text by the toast
    finally:
        h.controller.shutdown()
        h.window.deleteLater()
