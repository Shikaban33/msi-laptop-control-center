"""CPU topology, processor power tuning provider, backup/restore and the related UI.

Fakes only: the real powrprof write functions are never called and no system setting is changed."""
import ctypes
import os
import struct
import uuid

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import QPoint  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from msi_laptop_control_center import config, ui  # noqa: E402
from msi_laptop_control_center.cputune import (  # noqa: E402
    BOOST_AGGRESSIVE,
    BOOST_DISABLED,
    BOOST_EFFICIENT,
    PRESETS_BY_KEY,
    SCHED_AUTO,
    SCHED_PREFER_EFFICIENT,
    SETTINGS,
    CpuTopology,
    CpuTuningError,
    MockProcessorTuning,
    Tuning,
    WindowsProcessorTuning,
    create_cpu_topology,
    create_cpu_tuning,
    e_core_cap,
    fallback_topology,
    matching_preset,
    mock_topology,
    parse_core_buffer,
    read_topology,
    sanitize_backup,
)
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.telemetry import CpuStats, Snapshot  # noqa: E402
from msi_laptop_control_center.ui.controller import DEFAULT_SETTINGS, _sanitize  # noqa: E402
from msi_laptop_control_center.ui.widgets.core_load import CoreLoadView, load_color  # noqa: E402

from fakes import safe_collector  # noqa: E402

ORIGINAL = {
    "PERFBOOSTMODE": (2, 2),
    "PROCTHROTTLEMAX": (30, 30),
    "PROCTHROTTLEMAX1": (100, 100),
    "PERFEPP": (45, 60),
    "PERFEPP1": (45, 60),
    "SCHEDPOLICY": (5, 5),
    "SHORTSCHEDPOLICY": (5, 5),
}


# ------------------------------------------------------------------ topology
def _core_entry(eff: int, mask: int, smt: bool, group: int = 0, rel: int = 0) -> bytes:
    size = 32 + 16
    head = struct.pack("<IIBB20sH", rel, size, 1 if smt else 0, eff, b"", 1)
    return head + struct.pack("<QH6x", mask, group)


def _hybrid_buffer() -> bytes:
    buf = b""
    for i in range(6):                                  # P-cores: 2 threads each
        buf += _core_entry(1, 0b11 << (2 * i), True)
    for i in range(4):                                  # E-cores: 1 thread each
        buf += _core_entry(0, 1 << (12 + i), False)
    return buf


def test_parse_hybrid_buffer():
    # an unrelated relationship entry (cache) in the middle is skipped
    other = struct.pack("<II", 2, 24) + bytes(16)
    t = parse_core_buffer(_hybrid_buffer()[:48 * 3] + other + _hybrid_buffer()[48 * 3:], pointer_size=8)
    assert t.logical_count == 16
    assert t.hybrid
    assert [c.logical for c in t.p_cores()] == [(0, 1), (2, 3), (4, 5), (6, 7), (8, 9), (10, 11)]
    assert [c.logical for c in t.e_cores()] == [(12,), (13,), (14,), (15,)]
    assert {c.efficiency_class for c in t.e_cores()} == {0}
    assert t.describe() == "6P + 4E cores · 16 threads"
    assert t == CpuTopology(mock_topology().cores)


def test_parse_32bit_layout_and_truncated_buffer():
    entry = struct.pack("<IIBB20sH", 0, 32 + 12, 0, 0, b"", 1) + struct.pack("<IH6x", 0b1010, 0)
    t = parse_core_buffer(entry + b"\x00\x00\x00", pointer_size=4)   # trailing garbage ignored
    assert [c.logical for c in t.cores] == [(1, 3)]
    assert not t.hybrid
    assert parse_core_buffer(b"").cores == ()


class FakeTopoKernel32:
    def __init__(self, data: bytes, fail: bool = False) -> None:
        self.data, self.fail = data, fail

    def GetLogicalProcessorInformationEx(self, rel, buf, length):  # noqa: N802
        assert rel == 0
        if buf is None:
            length._obj.value = len(self.data)
            return 0
        if self.fail:
            return 0
        ctypes.memmove(buf, self.data, len(self.data))
        length._obj.value = len(self.data)
        return 1


def test_read_topology_with_fake_kernel32():
    t = read_topology(FakeTopoKernel32(_hybrid_buffer()))
    assert t is not None and t.hybrid and t.logical_count == 16
    assert read_topology(FakeTopoKernel32(_hybrid_buffer(), fail=True)) is None
    assert read_topology(FakeTopoKernel32(b"")) is None


def test_topology_factories():
    assert create_cpu_topology("mock") == mock_topology()
    assert create_cpu_topology("fake") is None
    fb = fallback_topology(4)
    assert fb.logical_count == 4 and not fb.hybrid and fb.source == "fallback"


# ------------------------------------------------------------------ providers
class FakePowrProf:
    """powrprof.dll stand-in working on the ctypes byref() objects it receives. Never touches Windows."""

    SCHEME = "381b4222-f694-41f0-9685-ff5bb260df2e"

    def __init__(self, values: dict[str, tuple[int, int]]) -> None:
        self.values = {SETTINGS[k]: list(v) for k, v in values.items()}
        self.writes: list[tuple[str, str, int]] = []
        self.applied = 0
        self.write_rc = 0
        self._keep: list[object] = []

    @staticmethod
    def _guid(ref) -> str:
        return str(uuid.UUID(bytes_le=ctypes.string_at(ref, 16)))

    def PowerGetActiveScheme(self, root, out):  # noqa: N802
        ptr = out._obj
        g = ptr._type_()
        ctypes.memmove(ctypes.byref(g), uuid.UUID(self.SCHEME).bytes_le, 16)
        self._keep.append(g)
        ptr.contents = g
        return 0

    def _read(self, i, scheme, sub, setting, out):
        assert self._guid(scheme) == self.SCHEME
        assert self._guid(sub) == "54533251-82be-4824-96c1-47b60b740d00"
        v = self.values.get(self._guid(setting))
        if v is None:
            return 2
        out._obj.value = v[i]
        return 0

    def PowerReadACValueIndex(self, root, scheme, sub, setting, out):  # noqa: N802
        return self._read(0, scheme, sub, setting, out)

    def PowerReadDCValueIndex(self, root, scheme, sub, setting, out):  # noqa: N802
        return self._read(1, scheme, sub, setting, out)

    def _write(self, i, setting, value):
        if self.write_rc:
            return self.write_rc
        g = self._guid(setting)
        self.writes.append(("AC" if i == 0 else "DC", g, value.value))
        self.values[g][i] = value.value
        return 0

    def PowerWriteACValueIndex(self, root, scheme, sub, setting, value):  # noqa: N802
        return self._write(0, setting, value)

    def PowerWriteDCValueIndex(self, root, scheme, sub, setting, value):  # noqa: N802
        return self._write(1, setting, value)

    def PowerSetActiveScheme(self, root, scheme):  # noqa: N802
        assert self._guid(scheme) == self.SCHEME
        self.applied += 1
        return 0


class FakeKernel32:
    def __init__(self) -> None:
        self.freed = 0

    def LocalFree(self, ptr):  # noqa: N802
        self.freed += 1


def test_windows_provider_reads_and_writes_both_power_sources():
    vals = dict(ORIGINAL)
    del vals["SHORTSCHEDPOLICY"]                      # not present on this "system"
    dll, k32 = FakePowrProf(vals), FakeKernel32()
    p = WindowsProcessorTuning(powrprof=dll, kernel32=k32)
    assert p.read() == vals
    assert k32.freed == 1
    p.write({"PROCTHROTTLEMAX": 100, "PERFEPP": (50, 70), "SHORTSCHEDPOLICY": 4})
    assert dll.applied == 1
    assert ("AC", SETTINGS["PROCTHROTTLEMAX"], 100) in dll.writes
    assert ("DC", SETTINGS["PROCTHROTTLEMAX"], 100) in dll.writes
    assert not any(g == SETTINGS["SHORTSCHEDPOLICY"] for _, g, _ in dll.writes)   # skipped
    after = p.read()
    assert after["PROCTHROTTLEMAX"] == (100, 100) and after["PERFEPP"] == (50, 70)


def test_windows_provider_errors():
    dll = FakePowrProf(ORIGINAL)
    p = WindowsProcessorTuning(powrprof=dll, kernel32=FakeKernel32())
    dll.write_rc = 5
    with pytest.raises(CpuTuningError, match="Administrator rights"):
        p.write({"PERFEPP": 60})
    dll.write_rc = 87
    with pytest.raises(CpuTuningError, match="error 87"):
        p.write({"PERFEPP": 60})
    with pytest.raises(CpuTuningError):
        p.write({"PROCTHROTTLEMAX": 101})
    with pytest.raises(CpuTuningError):
        p.write({"NOPE": 1})
    assert dll.applied == 0


def test_mock_provider_and_factory():
    m = MockProcessorTuning()
    assert m.read() == ORIGINAL
    m.write({"PERFBOOSTMODE": 0, "PERFEPP": (1, 2)})
    assert m.read()["PERFBOOSTMODE"] == (0, 0) and m.read()["PERFEPP"] == (1, 2)
    assert isinstance(create_cpu_tuning("mock"), MockProcessorTuning)
    assert create_cpu_tuning("fake") is None


# ------------------------------------------------------------------ presets / helpers
def test_presets_fix_the_e_core_cap():
    for key in ("coolest", "cooler", "full"):
        v = PRESETS_BY_KEY[key].tuning.to_values(hybrid=True)
        assert v["PROCTHROTTLEMAX"] == 100 and v["PROCTHROTTLEMAX1"] == 100
    coolest = PRESETS_BY_KEY["coolest"].tuning.to_values(True)
    assert coolest["PERFBOOSTMODE"] == BOOST_DISABLED and coolest["PERFEPP"] == coolest["PERFEPP1"] == 80
    assert coolest["SCHEDPOLICY"] == coolest["SHORTSCHEDPOLICY"] == SCHED_PREFER_EFFICIENT
    assert PRESETS_BY_KEY["cooler"].tuning.boost == BOOST_EFFICIENT
    full = PRESETS_BY_KEY["full"].tuning
    assert (full.boost, full.epp, full.sched) == (BOOST_AGGRESSIVE, 25, SCHED_AUTO)
    # non-hybrid: one limit written to both class settings, no scheduling policy
    flat = Tuning(max_p=80, sched=4).to_values(hybrid=False)
    assert flat == {"PROCTHROTTLEMAX": 80, "PROCTHROTTLEMAX1": 80}


def test_from_values_matching_and_cap():
    t = Tuning.from_values(ORIGINAL, hybrid=True)
    assert t == Tuning(boost=2, max_p=100, max_e=30, epp=45, sched=5)
    assert Tuning.from_values(ORIGINAL, hybrid=True, dc=True).epp == 60
    assert matching_preset(ORIGINAL, True) is None
    full = {k: (v, v) for k, v in PRESETS_BY_KEY["full"].tuning.to_values(True).items()}
    assert matching_preset(full, True) == "full"
    assert e_core_cap(ORIGINAL, mock_topology()) == 30
    assert e_core_cap(ORIGINAL, fallback_topology(4)) is None
    assert e_core_cap(full, mock_topology()) is None


def test_backup_validation():
    raw = {"PERFEPP": [45, 60], "PERFBOOSTMODE": [2, 9], "NOPE": [1, 1], "PROCTHROTTLEMAX": "x",
           "SCHEDPOLICY": [True, 5], "PROCTHROTTLEMAX1": [100, 100, 1]}
    assert sanitize_backup(raw) == {"PERFEPP": [45, 60]}
    assert sanitize_backup([1, 2]) == {}
    assert DEFAULT_SETTINGS["cpu_tuning_backup"] == {}
    assert list(DEFAULT_SETTINGS).index("cpu_tuning_backup") == list(DEFAULT_SETTINGS).index(
        "auto_profile_battery") + 1
    assert config.validate({"cpu_tuning_backup": raw})["cpu_tuning_backup"] == {"PERFEPP": [45, 60]}
    assert config.validate({"cpu_tuning_backup": [1]})["cpu_tuning_backup"] == {}
    assert _sanitize({"cpu_tuning_backup": raw})["cpu_tuning_backup"] == {"PERFEPP": [45, 60]}
    assert _sanitize({"cpu_tuning_backup": None})["cpu_tuning_backup"] == {}


# ------------------------------------------------------------------ controller + UI
@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def _build(app, tuning, topology="auto", settings=None):
    backend = MockBackend(seed=3, auto_advance=False)
    backend.open()
    h = ui.build(backend, settings, collector_factory=safe_collector, power_plans=None, cpu_tuning=tuning,
                 cpu_topology=topology, poll=False)
    app.processEvents()
    return h


def _close(h):
    h.controller.shutdown()
    h.window.deleteLater()
    h.tray.hide()


def test_controller_backup_and_restore(app):
    tuning = MockProcessorTuning()
    h = _build(app, tuning)
    saved: list[dict] = []
    h.controller.settings_changed.connect(saved.append)
    try:
        c = h.controller
        assert c.cpu_tuning_values == ORIGINAL
        assert c.apply_cpu_tuning(PRESETS_BY_KEY["coolest"].tuning.to_values(True))
        backup = {k: list(v) for k, v in ORIGINAL.items()}
        assert c.cpu_tuning_backup == backup
        assert saved[-1]["cpu_tuning_backup"] == backup                  # persisted
        assert c.cpu_tuning_values["PROCTHROTTLEMAX"] == (100, 100)
        # a second change keeps the first backup
        assert c.apply_cpu_tuning({"PERFEPP": 70})
        assert c.cpu_tuning_backup == backup
        assert c.restore_cpu_tuning()
        assert tuning.read() == ORIGINAL
        assert c.cpu_tuning_backup == {}
        assert not c.restore_cpu_tuning()                                 # nothing left to restore
    finally:
        _close(h)


def test_controller_failed_write_reports_error_and_drops_backup(app):
    tuning = MockProcessorTuning()

    def deny(_values):
        raise CpuTuningError("access denied. Administrator rights are needed")
    tuning.write = deny
    h = _build(app, tuning)
    errors: list[str] = []
    h.controller.error.connect(errors.append)
    try:
        assert not h.controller.apply_cpu_tuning({"PERFEPP": 70})
        assert errors == ["Processor tuning: access denied. Administrator rights are needed"]
        assert h.controller.cpu_tuning_backup == {}
    finally:
        _close(h)


def test_tuning_card_presets_manual_and_restore(app):
    tuning = MockProcessorTuning()
    h = _build(app, tuning, settings={"hw_writes_enabled": False})   # not gated by hardware writes
    try:
        card = h.window.page("performance").cpu_tuning_card
        assert card is not None and card.hybrid
        assert not card.warning.isHidden() and "30 %" in card.warning.text()
        assert not card.restore_button.isEnabled()
        # charger/battery EPP differ (45/60): Apply would align both to what is shown
        assert card.apply_button.isEnabled() and "Battery values differ" in card.status.text()
        assert card.boost.value() == BOOST_AGGRESSIVE and card.max_e.value() == 30

        card.presets.buttons["coolest"].click()
        assert tuning.read()["PERFBOOSTMODE"] == (BOOST_DISABLED, BOOST_DISABLED)
        assert tuning.read()["PROCTHROTTLEMAX"] == (100, 100)
        assert card.warning.isHidden()
        assert card.presets.value() == "coolest"
        assert card.restore_button.isEnabled()
        assert not card.apply_button.isEnabled() and card.status.text() == ""

        card.epp.slider.setValue(30)
        assert card.apply_button.isEnabled()
        card.apply_button.click()
        assert tuning.read()["PERFEPP"] == (30, 30) and tuning.read()["PERFEPP1"] == (30, 30)
        assert card.presets.value() is None
        assert not card.apply_button.isEnabled()

        card.restore_button.click()
        assert tuning.read() == ORIGINAL
        assert not card.restore_button.isEnabled()
        assert not card.warning.isHidden()
    finally:
        _close(h)


def test_no_tuning_card_without_provider(app):
    h = _build(app, None)
    try:
        assert h.window.page("performance").cpu_tuning_card is None
    finally:
        _close(h)


def test_core_load_view_groups_and_repaints_only_on_change(app):
    v = CoreLoadView(mock_topology())
    v.resize(320, 130)
    assert v.groups == [("P-cores", list(range(12))), ("E-cores", [12, 13, 14, 15])]
    loads = [float(i * 6) for i in range(16)]
    assert v.set_loads(loads)
    assert not v.set_loads(loads)                      # unchanged -> no update()
    assert v.loads[15] == 90
    assert not v.grab().isNull()
    tip = v.tooltip_text(13)
    assert "CPU 13 · E-core 2: 78%" in tip and "P-cores" in tip and "CPU 1 · P-core 1, thread 2" in tip
    assert v.bar_at(QPoint(1, 5)) == 0
    # a snapshot with another CPU count falls back to a flat layout
    v.set_loads([10.0, 20.0])
    assert v.groups == [("Cores", [0, 1])]
    assert load_color(10) != load_color(60) != load_color(95)


def test_dashboard_cores_card(app):
    h = _build(app, None)
    try:
        page = h.window.page("dashboard")
        assert page.cores_info.text() == "6P + 4E cores · 16 threads"
        snap = Snapshot(timestamp=1.0, cpu=CpuStats(usage_pct=20.0, per_core_pct=tuple(float(i) for i in range(16))))
        h.controller.inject_snapshot(snap)
        page.on_snapshot(snap)
        assert page.cores_view.loads == tuple(range(16))
        assert page.cores_view.groups[0][0] == "P-cores"
    finally:
        _close(h)
