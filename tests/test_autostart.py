"""Start-with-Windows task: a fake schtasks runner, the real Task Scheduler is never called."""
import os
import xml.etree.ElementTree as ET

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from msi_laptop_control_center import autostart  # noqa: E402
from msi_laptop_control_center.autostart import TASK_NAME, Autostart, task_xml  # noqa: E402

NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}


class FakeSchtasks:
    def __init__(self, exists=False, fail=False):
        self.exists, self.fail = exists, fail
        self.calls = []
        self.xml = None

    def __call__(self, argv):
        self.calls.append(list(argv))
        verb = argv[1]
        if self.fail and verb != "/Query":
            return 1, "ERROR: Access is denied."
        if verb == "/Query":
            return (0 if self.exists else 1), ""
        if verb == "/Create":
            with open(argv[argv.index("/XML") + 1], encoding="utf-16") as f:
                self.xml = f.read()
            self.exists = True
        if verb == "/Delete":
            self.exists = False
        return 0, "SUCCESS"


def test_task_xml_is_elevated_and_battery_safe():
    root = ET.fromstring(task_xml(r"C:\a b\app.exe", ["--minimized", "x & y"], r"C:\a b", "PC\\me").encode("utf-16"))
    assert root.find(".//t:RunLevel", NS).text == "HighestAvailable"
    assert root.find(".//t:DisallowStartIfOnBatteries", NS).text == "false"
    assert root.find(".//t:StopIfGoingOnBatteries", NS).text == "false"
    assert root.find(".//t:ExecutionTimeLimit", NS).text == "PT0S"
    assert root.find(".//t:Command", NS).text == r"C:\a b\app.exe"
    assert root.find(".//t:Arguments", NS).text == '--minimized "x & y"'
    assert root.find(".//t:LogonTrigger/t:UserId", NS).text == "PC\\me"


def test_enable_disable_roundtrip(tmp_path):
    fake = FakeSchtasks()
    a = Autostart(runner=fake, temp_dir=tmp_path)
    assert not a.is_enabled()
    a.enable()
    assert a.is_enabled() and "--minimized" in fake.xml
    assert fake.calls[-2][1:4] == ["/Create", "/TN", TASK_NAME]
    assert not list(tmp_path.iterdir())          # temporary XML removed
    a.disable()
    assert not a.is_enabled()


def test_enable_failure_raises(tmp_path):
    a = Autostart(runner=FakeSchtasks(fail=True), temp_dir=tmp_path)
    try:
        a.enable()
    except autostart.AutostartError as e:
        assert "Access is denied" in str(e)
    else:
        raise AssertionError("expected AutostartError")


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
    import tempfile
    h.controller.autostart = Autostart(runner=fake, temp_dir=__import__("pathlib").Path(tempfile.mkdtemp()))
    try:
        page = h.window.page("settings")
        assert page.autostart is not None and not page.autostart.isChecked()
        page.autostart.click()
        assert fake.exists and page.autostart.isChecked()
        page.autostart.click()
        assert not fake.exists and not page.autostart.isChecked()
    finally:
        h.controller.shutdown()
        h.window.deleteLater()
