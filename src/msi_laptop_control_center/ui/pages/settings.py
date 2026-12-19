"""App settings + About. Changes go to `Controller.update_settings` (re-emitted as settings_changed)."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import QComboBox, QFormLayout, QHBoxLayout, QLabel, QMessageBox, QPushButton, QWidget

from ...hw.base import HwState
from ...telemetry import GpuPolicy
from ..controller import REFRESH_CHOICES_MS, Controller
from ..overlay import OverlaySettingsDialog, set_overlay_enabled
from ..widgets.common import Card, ToggleSwitch, row
from .base import Page

WRITES_WARNING = (
    "Hardware writes let this app change EC/firmware settings: performance mode, fan mode and curves, "
    "Cooler Boost, battery charge limit, webcam and Fn/Win swap.\n\n"
    "Wrong values can make the laptop run hot or loud, or behave unexpectedly until the settings are "
    "reset. Every value is checked against safety limits before it is written, and automatic fan "
    "control is restored when the app closes, but you use this at your own risk.\n\n"
    "Enable hardware writes?"
)
CURVE_WARNING = (
    "Fan curve registers for this firmware have not been verified on real hardware. Writing a curve "
    "to the wrong registers could leave the fans in an unexpected state until reboot.\n\n"
    "This option takes effect after restarting the app. Enable experimental fan curve writes?"
)

GPU_POLICY_LABELS = {
    GpuPolicy.OFF: "Off (never query the GPU)",
    GpuPolicy.WHEN_ACTIVE: "When active (recommended)",
    GpuPolicy.ALWAYS: "Always (may keep the dGPU awake)",
}


def _app_version() -> str:
    # Package constant: also correct in a frozen (PyInstaller) build, which has no dist metadata.
    from ... import __version__
    return __version__


class SettingsPage(Page):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(controller, "Settings", "Application behaviour and safety", parent)
        # Replaceable in tests: (title, text) -> bool
        self.confirm: Callable[[str, str], bool] = self._confirm_dialog
        s = controller.settings

        # --- monitoring -------------------------------------------------------------------------
        mon = Card("Monitoring")
        self.refresh = QComboBox()
        for ms in REFRESH_CHOICES_MS:
            self.refresh.addItem(f"{ms / 1000:g} s", ms)
        self._select(self.refresh, s["refresh_ms"])
        self.refresh.currentIndexChanged.connect(
            lambda _i: controller.set_setting("refresh_ms", self.refresh.currentData()))
        mon.body.addWidget(row("Refresh interval", self.refresh,
                               "How often sensors are read while the window is visible (5 s when hidden)."))
        self.gpu_policy = QComboBox()
        for p, label in GPU_POLICY_LABELS.items():
            self.gpu_policy.addItem(label, p.value)
        self._select(self.gpu_policy, s["gpu_policy"])
        self.gpu_policy.currentIndexChanged.connect(
            lambda _i: controller.set_setting("gpu_policy", self.gpu_policy.currentData()))
        mon.body.addWidget(row("GPU polling", self.gpu_policy,
                               "Reading NVIDIA sensors can wake the discrete GPU and cost battery."))
        self.units = QComboBox()
        self.units.addItem("Celsius (°C)", "C")
        self.units.addItem("Fahrenheit (°F)", "F")
        self._select(self.units, s["temp_unit"])
        self.units.currentIndexChanged.connect(lambda _i: controller.set_setting("temp_unit", self.units.currentData()))
        mon.body.addWidget(row("Temperature units", self.units))
        self.layout_.addWidget(mon)

        # --- window ---------------------------------------------------------------------------
        win = Card("Window")
        self.start_min = ToggleSwitch()
        self.start_min.setChecked(s["start_minimized"])
        self.start_min.toggled.connect(lambda on: controller.set_setting("start_minimized", on))
        win.body.addWidget(row("Start minimized", self.start_min))
        self.to_tray = ToggleSwitch()
        self.to_tray.setChecked(s["minimize_to_tray"])
        self.to_tray.toggled.connect(lambda on: controller.set_setting("minimize_to_tray", on))
        win.body.addWidget(row("Minimize to tray", self.to_tray,
                               "Closing or minimizing the window keeps the app running in the system tray."))
        self.autostart: ToggleSwitch | None = None
        if controller.autostart is not None:
            self.autostart = ToggleSwitch()
            try:
                self.autostart.setChecked(controller.autostart.is_enabled())
            except Exception:  # noqa: BLE001 - never break the page over a scheduler query
                pass
            self.autostart.clicked.connect(self._autostart_clicked)
            win.body.addWidget(row("Start with Windows", self.autostart,
                                   "Starts minimized in the tray at logon, as administrator, without a UAC "
                                   "prompt (Task Scheduler). Restores your performance mode."))
        # Stats overlay: on/off + customise (also the way out of click-through mode)
        ov = QWidget()
        ov_lay = QHBoxLayout(ov)
        ov_lay.setContentsMargins(0, 0, 0, 0)
        ov_lay.setSpacing(12)
        self.overlay_customize = QPushButton("Customize…")
        self.overlay_customize.clicked.connect(self.open_overlay_settings)
        ov_lay.addWidget(self.overlay_customize)
        self.overlay_toggle = ToggleSwitch()
        self.overlay_toggle.setChecked(s["overlay"]["enabled"])
        self.overlay_toggle.toggled.connect(lambda on: set_overlay_enabled(controller, on))
        ov_lay.addWidget(self.overlay_toggle)
        win.body.addWidget(row("Stats overlay", ov,
                               "Small always-on-top window with live stats for borderless/windowed games (no FPS). "
                               "Drag to move, right-click for options. If click-through is on, change it here or "
                               "from the tray menu."))
        self._overlay_dialog: OverlaySettingsDialog | None = None
        self.layout_.addWidget(win)

        # --- safety ---------------------------------------------------------------------------
        safe = Card("Hardware control")
        self.writes = ToggleSwitch()
        self.writes.setChecked(s["hw_writes_enabled"])
        self.writes.clicked.connect(self._writes_clicked)
        hint = "On by default. Required to change modes, fans, battery and device settings."
        if not controller.backend_can_write:
            hint = "This backend is read-only on this machine, so this switch has no effect."
        safe.body.addWidget(row("Enable hardware writes", self.writes, hint))
        self.curve_writes = ToggleSwitch()
        self.curve_writes.setChecked(s["experimental_curve_writes"])
        self.curve_writes.clicked.connect(self._curve_clicked)
        safe.body.addWidget(row("Experimental: fan curve writes", self.curve_writes,
                                "Advanced. Allows writing custom fan curves on firmware whose curve registers are "
                                "unverified. Takes effect after a restart."))
        self.layout_.addWidget(safe)

        # --- about ----------------------------------------------------------------------------
        about = Card("About")
        form = QFormLayout()
        form.setHorizontalSpacing(24)
        form.setVerticalSpacing(8)
        caps = controller.capabilities
        self.about_backend = QLabel(controller.backend_name)
        self.about_model = QLabel(caps.model)
        self.about_fw = QLabel("–")
        self.about_write = QLabel()
        self.about_version = QLabel(_app_version())
        for k, v in (("Backend", self.about_backend), ("Model", self.about_model), ("EC firmware", self.about_fw),
                     ("Can write", self.about_write), ("Version", self.about_version)):
            lab = QLabel(k)
            lab.setObjectName("Muted")
            form.addRow(lab, v)
        about.body.addLayout(form)
        self.layout_.addWidget(about)
        self.layout_.addStretch(1)

        controller.state_changed.connect(self._on_state)
        controller.settings_changed.connect(self._on_settings)
        self._on_state(controller.state)
        self._update_write_label()

    @staticmethod
    def _select(combo: QComboBox, data: object) -> None:
        i = combo.findData(data)
        if i >= 0 and i != combo.currentIndex():
            combo.blockSignals(True)
            combo.setCurrentIndex(i)
            combo.blockSignals(False)

    def _confirm_dialog(self, title: str, text: str) -> bool:
        box = QMessageBox(QMessageBox.Icon.Warning, title, text,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, self)
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _writes_clicked(self, on: bool) -> None:
        if on and not self.confirm("Enable hardware writes", WRITES_WARNING):
            self.writes.setChecked(False)
            return
        self.c.set_setting("hw_writes_enabled", on)

    def _autostart_clicked(self, on: bool) -> None:
        a = self.c.autostart
        try:
            a.enable() if on else a.disable()
        except Exception as e:  # noqa: BLE001
            self.c.error.emit(f"Start with Windows: {e}")
        if self.autostart is not None:
            try:
                actual = a.is_enabled()
            except Exception:  # noqa: BLE001
                actual = not on
            self.autostart.setChecked(actual)

    def _curve_clicked(self, on: bool) -> None:
        if on and not self.confirm("Experimental fan curve writes", CURVE_WARNING):
            self.curve_writes.setChecked(False)
            return
        self.c.set_setting("experimental_curve_writes", on)

    def _on_settings(self, s: dict) -> None:
        self._select(self.refresh, s["refresh_ms"])
        self._select(self.gpu_policy, s["gpu_policy"])
        self._select(self.units, s["temp_unit"])
        for sw, key in ((self.start_min, "start_minimized"), (self.to_tray, "minimize_to_tray"),
                        (self.writes, "hw_writes_enabled"), (self.curve_writes, "experimental_curve_writes")):
            if sw.isChecked() != s[key]:
                sw.blockSignals(True)
                sw.setChecked(s[key])
                sw.blockSignals(False)
        if self.overlay_toggle.isChecked() != s["overlay"]["enabled"]:
            self.overlay_toggle.blockSignals(True)
            self.overlay_toggle.setChecked(s["overlay"]["enabled"])
            self.overlay_toggle.blockSignals(False)
        self._update_write_label()

    def open_overlay_settings(self) -> OverlaySettingsDialog:
        if self.c.overlay is not None:
            return self.c.overlay.open_settings()
        if self._overlay_dialog is None:   # no manager (bare controller in tests): standalone dialog
            self._overlay_dialog = OverlaySettingsDialog(self.c, self)
        self._overlay_dialog.show()
        return self._overlay_dialog

    def _update_write_label(self) -> None:
        c = self.c
        if not c.backend_can_write:
            text = "No (read-only backend)"
        elif c.can_write:
            text = "Yes"
        else:
            text = "Supported, disabled in settings"
        self.about_write.setText(text)

    def _on_state(self, st: HwState) -> None:
        fw = st.extra.get("firmware")
        if fw:
            self.about_fw.setText(str(fw))
