"""Security review: user-controlled names (custom presets, power plans, layouts, processes) are never
rendered as HTML by the elevated app, and '&' in menu texts is not eaten as a mnemonic.

Mock stack only (MockBackend, MockPowerPlans, MockProcessorTuning); Qt runs offscreen."""
import os
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest  # noqa: E402
from PySide6.QtCore import Qt  # noqa: E402
from PySide6.QtGui import Qt as QtGuiNs  # noqa: E402
from PySide6.QtGui import QTextDocument  # noqa: E402
from PySide6.QtWidgets import QMessageBox  # noqa: E402

from msi_laptop_control_center import ui  # noqa: E402
from msi_laptop_control_center.cputune import MockProcessorTuning, mock_topology  # noqa: E402
from msi_laptop_control_center.hw.mock import MockBackend  # noqa: E402
from msi_laptop_control_center.powerplan import BALANCED, POWER_SAVER, MockPowerPlans, PowerPlan  # noqa: E402
from msi_laptop_control_center.presets import save_current_preset  # noqa: E402
from msi_laptop_control_center.ui import fmt  # noqa: E402
from msi_laptop_control_center.ui.widgets import common  # noqa: E402

from fakes import safe_collector  # noqa: E402

EVIL = '<b>x</b> <img src="\\\\host\\share\\a.png"> & co'


def wait(app, cond, timeout=3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.002)
    return False


def rendered(tooltip: str) -> str:
    """What Qt shows for a tooltip string (rich text is rendered, plain text shown as is)."""
    if not QtGuiNs.mightBeRichText(tooltip):
        return tooltip
    d = QTextDocument()
    d.setHtml(tooltip)
    return d.toPlainText()


@pytest.fixture
def app(_qt_application):
    return _qt_application


@pytest.fixture
def h(app):
    backend = MockBackend(seed=3, auto_advance=False)
    backend.open()
    plans = MockPowerPlans(plans=(PowerPlan(BALANCED, "Balanced"), PowerPlan(POWER_SAVER, "Fast & <i>cool</i>")),
                           active=POWER_SAVER)
    hh = ui.build(backend, {"hw_writes_enabled": True}, collector_factory=safe_collector, power_plans=plans,
                  cpu_tuning=MockProcessorTuning(), cpu_topology=mock_topology(), poll=False)
    hh.backend = backend
    assert wait(app, lambda: hh.controller.state_loaded)
    yield hh
    hh.controller.shutdown()
    hh.window._quitting = True  # noqa: SLF001
    hh.window.deleteLater()
    hh.tray.hide()
    backend.close()
    app.processEvents()


def test_plain_tooltip_escapes_and_keeps_layout():
    text = "Eco  preset — 45°C · fans\nMSI mode: Silent"
    tip = fmt.plain_tooltip(text)
    assert QtGuiNs.mightBeRichText(tip) and rendered(tip) == text
    assert rendered(fmt.plain_tooltip(EVIL)) == EVIL and "<img" not in fmt.plain_tooltip(EVIL)
    assert fmt.plain_tooltip("") == ""


def test_menu_text_escapes_mnemonics():
    assert fmt.menu_text("Fast & cool") == "Fast && cool" and fmt.menu_text("Balanced") == "Balanced"


def test_toast_and_message_box_are_plain_text(app):
    from PySide6.QtWidgets import QWidget
    parent = QWidget()
    t = common.Toast(parent)
    t.show_message(f'Applied "{EVIL}".', "info")
    assert t.label.textFormat() == Qt.TextFormat.PlainText and t.label.text() == f'Applied "{EVIL}".'
    box = common.message_box(QMessageBox.Icon.Question, "t", EVIL,
                             QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, parent)
    assert box.textFormat() == Qt.TextFormat.PlainText and box.text() == EVIL
    box.deleteLater()
    parent.deleteLater()


def test_custom_preset_named_with_html_is_shown_literally(app, h):
    c = h.controller
    card = h.window.page("performance").presets_card
    name = "<b>x</b> & co"
    try:
        p = save_current_preset(c, name)
    except ValueError:
        pytest.skip("preset names with markup are refused outright (also safe)")
    card.refresh()
    app.processEvents()
    b = card.custom_buttons[p.key]
    assert "<b>" not in b.toolTip().replace("&lt;b&gt;", "") and rendered(b.toolTip()).startswith(p.name)
    assert rendered(b.menu_button.toolTip()) == f"Options for {p.name}"
    # status label after applying
    card.apply(p.key)
    app.processEvents()
    assert card.status.textFormat() == Qt.TextFormat.PlainText and f"Last applied: {p.name}." in card.status.text()
    # toast from the controller (info/error messages quote the name)
    c.info.emit(f'Saved "{p.name}" under My presets.')
    toast = h.window.toast
    assert toast.label.textFormat() == Qt.TextFormat.PlainText and p.name in toast.label.text()
    # tray: '&' preserved (escaped as '&&' for the mnemonic parser), tooltip escaped
    h.tray._sync_custom_presets()  # noqa: SLF001
    a = h.tray.preset_actions[p.key]
    assert a.text() == p.name.replace("&", "&&") and rendered(a.toolTip()).startswith(p.name)


def test_confirm_dialog_is_plain_text(app, h, monkeypatch):
    card = h.window.page("performance").presets_card
    seen = []

    def fake_exec(box):
        seen.append((box.textFormat(), box.text(), box.standardButtons()))
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert card._confirm_dialog("Delete preset", f'Delete the preset "{EVIL}"?') is True  # noqa: SLF001
    assert seen == [(Qt.TextFormat.PlainText, f'Delete the preset "{EVIL}"?',
                     QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)]


def test_power_plan_names_keep_ampersand(app, h):
    h.controller.refresh_power_plans()
    assert wait(app, lambda: h.tray.plan_actions)
    texts = [a.text() for a in h.tray.plan_actions.values()]
    assert "Fast && <i>cool</i>" in texts
    perf = h.window.page("performance")
    if perf.power_plan_card is not None:
        assert wait(app, lambda: perf.power_plan_card.buttons)
        assert perf.power_plan_card.buttons[POWER_SAVER].text() == "Fast && <i>cool</i>"


def test_long_power_plan_name_full_text_in_tooltip(app, h):
    full = "P" * 200
    plan = PowerPlan(BALANCED, "P" * 63 + "…", full)
    h.tray._on_power_plans((plan,), BALANCED)  # noqa: SLF001
    a = h.tray.plan_actions[BALANCED]
    assert a.text() == plan.name and rendered(a.toolTip()) == full


def test_top_process_and_overlay_labels_are_plain_text(app, h):
    dash = h.window.page("dashboard")
    assert dash.s_cpu_top.value.textFormat() == Qt.TextFormat.PlainText
    assert h.overlay.widget is None or all(
        v.textFormat() == Qt.TextFormat.PlainText for v, _u in h.overlay.widget._rows.values())  # noqa: SLF001
