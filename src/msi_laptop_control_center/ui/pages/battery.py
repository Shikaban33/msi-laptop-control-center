"""Battery charge limit and device toggles (webcam, Fn/Win swap)."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSlider, QWidget

from ...hw import safety
from ...hw.base import HwState
from ...telemetry import Snapshot
from .. import fmt
from ..controller import Controller
from ..widgets.common import Card, StatTile, ToggleSwitch, row
from .base import Page

CHARGE_PRESETS = (60, 80, 100)


class BatteryPage(Page):
    writes_page = True

    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(controller, "Battery & device", "Protect battery health and toggle device features", parent)
        caps = controller.capabilities

        # --- status ---------------------------------------------------------------------------
        status = Card("Battery status")
        srow = QHBoxLayout()
        self.t_pct = StatTile("Charge")
        self.t_rate = StatTile("Rate")
        self.t_time = StatTile("Time left")
        self.t_src = StatTile("Power source")
        for t in (self.t_pct, self.t_rate, self.t_time, self.t_src):
            srow.addWidget(t, 1)
        status.body.addLayout(srow)
        self.layout_.addWidget(status)

        # --- charge limit -----------------------------------------------------------------------
        limit = Card("Charge limit")
        hint = QLabel("Stop charging at a lower level to extend battery lifespan when the laptop is mostly "
                      "plugged in. 100% disables the limit.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        limit.body.addWidget(hint)
        prow = QHBoxLayout()
        prow.setSpacing(8)
        self.preset_buttons: dict[int, QPushButton] = {}
        for pct in CHARGE_PRESETS:
            label = {60: "60%  Best for battery", 80: "80%  Balanced", 100: "100%  Full capacity"}[pct]
            b = QPushButton(label)
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, p=pct: self.choose_limit(p))
            self.preset_buttons[pct] = b
            prow.addWidget(b)
        prow.addStretch(1)
        limit.body.addLayout(prow)
        crow = QHBoxLayout()
        crow.setSpacing(12)
        cl = QLabel("Custom")
        cl.setObjectName("Muted")
        crow.addWidget(cl)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(safety.BATTERY_MIN_PCT, safety.BATTERY_MAX_PCT)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setAccessibleName("Custom charge limit")
        crow.addWidget(self.slider, 1)
        self.slider_value = QLabel("–")
        self.slider_value.setMinimumWidth(44)
        crow.addWidget(self.slider_value)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setObjectName("Primary")
        self.apply_btn.clicked.connect(lambda: self.choose_limit(self.slider.value()))
        crow.addWidget(self.apply_btn)
        limit.body.addLayout(crow)
        self.limit_status = QLabel("")
        self.limit_status.setTextFormat(Qt.TextFormat.PlainText)
        self.limit_status.setObjectName("Muted")
        limit.body.addWidget(self.limit_status)
        self.slider.valueChanged.connect(self._slider_moved)
        limit.setVisible(caps.has_battery_threshold)
        self.layout_.addWidget(limit)

        # --- device ---------------------------------------------------------------------------
        dev = Card("Device")
        self.webcam = ToggleSwitch()
        self.webcam.setAccessibleName("Webcam")
        self.webcam.clicked.connect(lambda on: self.c.set_webcam(on))
        self.fnwin = ToggleSwitch()
        self.fnwin.setAccessibleName("Swap Fn and Win keys")
        self.fnwin.clicked.connect(lambda on: self.c.set_fn_win_swap(on))
        self.webcam_row = row("Webcam", self.webcam, "Turn the built-in camera on or off at the hardware level.")
        self.fnwin_row = row("Swap Fn and Win keys", self.fnwin,
                             "Exchange the positions of the Fn and Windows keys.")
        self.webcam_row.setVisible(caps.has_webcam_toggle)
        self.fnwin_row.setVisible(caps.has_fn_win_swap)
        dev.body.addWidget(self.webcam_row)
        dev.body.addWidget(self.fnwin_row)
        if not (caps.has_webcam_toggle or caps.has_fn_win_swap):
            none = QLabel("No device toggles are supported on this model.")
            none.setObjectName("Muted")
            dev.body.addWidget(none)
        self.layout_.addWidget(dev)
        self.layout_.addStretch(1)

        controller.state_changed.connect(self._on_state)
        self._on_state(controller.state)
        self.update_write_access()

    def choose_limit(self, pct: int) -> None:
        pct = max(safety.BATTERY_MIN_PCT, min(safety.BATTERY_MAX_PCT, int(pct)))
        self.slider.blockSignals(True)
        self.slider.setValue(pct)
        self.slider.blockSignals(False)
        self._sync_limit_widgets(pct)
        if pct != self.c.state.battery_threshold_pct:
            self.c.set_battery_threshold(pct)

    def _slider_moved(self, v: int) -> None:
        self.slider_value.setText(f"{v}%")
        self.apply_btn.setEnabled(self.c.can_write and v != self.c.state.battery_threshold_pct)

    def _sync_limit_widgets(self, pct: int | None) -> None:
        for p, b in self.preset_buttons.items():
            b.setChecked(p == pct)
        self.slider_value.setText(fmt.NA if pct is None else f"{pct}%")
        self.apply_btn.setEnabled(self.c.can_write and pct != self.c.state.battery_threshold_pct)

    def _on_state(self, st: HwState) -> None:
        pct = st.battery_threshold_pct
        if pct is not None:
            self.slider.blockSignals(True)
            self.slider.setValue(pct)
            self.slider.blockSignals(False)
            self.limit_status.setText("No limit: charges to 100%." if pct >= 100 else
                                      f"Charging stops at {pct}%.")
        self._sync_limit_widgets(pct)
        if st.webcam_enabled is not None and self.webcam.isChecked() != st.webcam_enabled:
            self.webcam.setChecked(st.webcam_enabled)
        if st.fn_win_swapped is not None and self.fnwin.isChecked() != st.fn_win_swapped:
            self.fnwin.setChecked(st.fn_win_swapped)

    def set_controls_enabled(self, enabled: bool) -> None:
        for b in self.preset_buttons.values():
            b.setEnabled(enabled)
        self.slider.setEnabled(enabled)
        self.webcam.setEnabled(enabled)
        self.fnwin.setEnabled(enabled)
        self._sync_limit_widgets(self.c.state.battery_threshold_pct)

    def on_snapshot(self, s: Snapshot) -> None:
        b = s.battery
        self.t_pct.set_value(fmt.pct(b.percent))
        self.t_rate.set_value(fmt.watts(b.rate_w, signed=True))
        self.t_time.set_value("on AC" if b.plugged and b.time_left_s is None else fmt.duration(b.time_left_s))
        self.t_src.set_value(fmt.NA if b.plugged is None else ("AC adapter" if b.plugged else "Battery"))
