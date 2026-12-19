"""Fan mode + CPU/GPU fan-curve editors. Everything on this page is staged until Apply."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QWidget

from ...hw.base import FanCurve, FanMode, HwState
from ...telemetry import Snapshot
from .. import theme
from ..controller import Controller
from ..widgets.common import Card, Segmented
from ..widgets.fan_curve import PRESET_NAMES, FanCurveEditor, make_preset
from .base import Page

FAN_MODE_LABELS = {
    FanMode.AUTO: "Auto",
    FanMode.SILENT: "Silent",
    FanMode.BASIC: "Basic",
    FanMode.ADVANCED: "Advanced (custom curve)",
}


class FansPage(Page):
    writes_page = True

    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(controller, "Fans",
                         "Pick a fan mode and edit the custom curves. Nothing is written until you press Apply.",
                         parent)
        caps = controller.capabilities
        self.curves_supported = caps.curve_points > 0
        self._staged_mode: FanMode | None = None
        self._loaded = False

        # --- fan mode -------------------------------------------------------------------------
        mode_card = Card("Fan mode")
        self.mode_seg = Segmented([(m, FAN_MODE_LABELS[m]) for m in caps.fan_modes])
        self.mode_seg.selected.connect(self._mode_picked)
        mode_card.body.addWidget(self.mode_seg)
        if not caps.fan_modes:
            lbl = QLabel("This device does not expose fan modes.")
            lbl.setObjectName("Muted")
            mode_card.body.addWidget(lbl)
        self.mode_hint = QLabel("The custom curves below are only used in Advanced mode.")
        self.mode_hint.setObjectName("Muted")
        mode_card.body.addWidget(self.mode_hint)
        self.layout_.addWidget(mode_card)

        # --- curves ---------------------------------------------------------------------------
        curve_card = Card("Fan curves")
        self.cpu_editor = FanCurveEditor("CPU fan", theme.CPU, caps.max_fan_pct)
        self.gpu_editor = FanCurveEditor("GPU fan", theme.GPU, caps.max_fan_pct)
        self.unavailable = QLabel(
            "Custom fan curves are not available for this device/backend. The curve register layout "
            "has not been verified for this firmware, so curve writes are disabled. (Experimental curve "
            "writes can be enabled in Settings; they take effect after a restart.)")
        self.unavailable.setWordWrap(True)
        self.unavailable.setObjectName("Muted")
        if self.curves_supported:
            presets = QHBoxLayout()
            presets.setSpacing(8)
            lbl = QLabel("Presets")
            lbl.setObjectName("Muted")
            presets.addWidget(lbl)
            self.preset_buttons: dict[str, QPushButton] = {}
            for name in (*PRESET_NAMES, "factory"):
                b = QPushButton(name.capitalize())
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.clicked.connect(lambda _=False, n=name: self.apply_preset(n))
                presets.addWidget(b)
                self.preset_buttons[name] = b
            presets.addStretch(1)
            curve_card.header.addLayout(presets)
            editors = QHBoxLayout()
            editors.setSpacing(16)
            editors.addWidget(self.cpu_editor, 1)
            editors.addWidget(self.gpu_editor, 1)
            curve_card.body.addLayout(editors)
            hint = QLabel("Drag points to edit (snaps to whole degrees/percent; arrow keys work too). "
                          "The shaded area is ≥ 85 °C where the fan must run at least 70 %. "
                          "The EC applies the curve in steps, as drawn.")
            hint.setObjectName("Muted")
            hint.setWordWrap(True)
            curve_card.body.addWidget(hint)
            self.cpu_editor.changed.connect(self._edited)
            self.gpu_editor.changed.connect(self._edited)
        else:
            self.preset_buttons = {}
            self.cpu_editor.hide()
            self.gpu_editor.hide()
            curve_card.body.addWidget(self.unavailable)
        self.layout_.addWidget(curve_card)

        # --- apply bar ------------------------------------------------------------------------
        bar = QHBoxLayout()
        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setObjectName("Error")
        self.error_label.setWordWrap(True)
        bar.addWidget(self.error_label, 1)
        self.revert_btn = QPushButton("Revert")
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setObjectName("Primary")
        self.revert_btn.clicked.connect(self.revert)
        self.apply_btn.clicked.connect(self.apply)
        bar.addWidget(self.revert_btn)
        bar.addWidget(self.apply_btn)
        self.layout_.addLayout(bar)
        self.layout_.addStretch(1)

        controller.state_changed.connect(self._on_state)
        controller.write_finished.connect(self._write_finished)
        controller.busy_changed.connect(lambda _b: self._refresh_controls())
        controller.settings_changed.connect(self._units_changed)
        self._units_changed(controller.settings)
        self._on_state(controller.state)
        self.update_write_access()

    # ------------------------------------------------------------------ staging
    def staged_curve(self) -> FanCurve:
        return FanCurve(cpu=self.cpu_editor.points(), gpu=self.gpu_editor.points())

    def staged_mode(self) -> FanMode | None:
        return self._staged_mode

    def is_dirty(self) -> bool:
        st = self.c.state
        if self._staged_mode is not None and self._staged_mode is not st.fan_mode:
            return True
        return self.curves_supported and st.fan_curve is not None and self.staged_curve() != st.fan_curve

    def _mode_picked(self, mode: object) -> None:
        self._staged_mode = mode  # type: ignore[assignment]
        self._refresh_controls()

    def _edited(self) -> None:
        self._refresh_controls()

    def apply_preset(self, name: str) -> None:
        caps = self.c.capabilities
        if name == "factory":
            fc = self.c.factory_curve()
            if fc is None:
                self.error_label.setText("Factory curve is unknown for this device.")
                return
            cpu, gpu = fc.cpu, fc.gpu
        else:
            cpu = gpu = make_preset(name, caps.curve_points, caps.max_fan_pct)
        self.cpu_editor.set_points(cpu)
        self.gpu_editor.set_points(gpu)
        self._refresh_controls()

    def validation_error(self) -> str | None:
        if not self.curves_supported:
            return None
        return self.c.validate_curve(self.staged_curve())

    def _refresh_controls(self) -> None:
        err = self.validation_error()
        self.error_label.setText(err or "")
        dirty = self.is_dirty()
        writable = self.c.can_write
        self.apply_btn.setEnabled(writable and dirty and err is None and not self.c.busy)
        self.revert_btn.setEnabled(dirty)
        if self._staged_mode is not None:
            self.mode_seg.set_value(self._staged_mode)
        adv = self._staged_mode is FanMode.ADVANCED
        self.mode_hint.setVisible(self.curves_supported and not adv)

    # ------------------------------------------------------------------ apply / revert
    def apply(self) -> None:
        err = self.validation_error()
        if err is not None:
            self.error_label.setText(err)
            return
        st = self.c.state
        curve = self.staged_curve() if self.curves_supported and self.staged_curve() != st.fan_curve else None
        mode = self._staged_mode if self._staged_mode is not st.fan_mode else None
        if curve is None and mode is None:
            return
        self.apply_btn.setEnabled(False)
        self.c.apply_fan_settings(mode, curve)

    def revert(self) -> None:
        self._load_from_state(self.c.state)

    def _write_finished(self, label: str, ok: bool) -> None:
        if label == "Fan settings" and ok:
            self._load_from_state(self.c.state)
        else:
            self._refresh_controls()

    def _load_from_state(self, st: HwState) -> None:
        self._staged_mode = st.fan_mode
        self.mode_seg.set_value(st.fan_mode)
        if self.curves_supported and st.fan_curve is not None:
            self.cpu_editor.set_points(st.fan_curve.cpu)
            self.gpu_editor.set_points(st.fan_curve.gpu)
        self._refresh_controls()

    def _on_state(self, st: HwState) -> None:
        # Keep the user's unsaved edits; otherwise follow the hardware.
        if not self._loaded or not self.is_dirty():
            if st.fan_mode is not None or st.fan_curve is not None:
                self._loaded = True
            self._load_from_state(st)
        else:
            self._refresh_controls()

    def _units_changed(self, settings: dict) -> None:
        unit = settings.get("temp_unit", "C")
        self.cpu_editor.set_temp_unit(unit)
        self.gpu_editor.set_temp_unit(unit)

    def set_controls_enabled(self, enabled: bool) -> None:
        self.mode_seg.setEnabled(enabled)
        self.cpu_editor.set_editable(enabled)
        self.gpu_editor.set_editable(enabled)
        for b in self.preset_buttons.values():
            b.setEnabled(enabled)
        self._refresh_controls()

    # ------------------------------------------------------------------ live marker
    def on_snapshot(self, s: Snapshot) -> None:
        if self.curves_supported:
            self.cpu_editor.set_live(s.cpu.temp_c, s.fans.cpu_pct)
            self.gpu_editor.set_live(s.gpu.temp_c, s.fans.gpu_pct)
