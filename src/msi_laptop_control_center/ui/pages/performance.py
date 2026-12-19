"""Performance modes (MSI 'User Scenario'), Cooler Boost and the Windows power plan."""
from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ...hw.base import HwState, ShiftMode
from ...powerplan import OVERLAY_BALANCED, OVERLAY_BEST_EFFICIENCY, OVERLAY_BEST_PERFORMANCE, OVERLAY_NAMES, PowerPlan
from ...telemetry import Snapshot
from .. import fmt, icons, theme
from ..controller import Controller
from ..widgets.common import Card, StatTile, ToggleSwitch
from .base import Page

MODE_INFO: dict[ShiftMode, tuple[str, str, str]] = {
    ShiftMode.ECO: ("Eco", "eco", "Super Battery. Lowest power limits for the longest battery life."),
    ShiftMode.SILENT: ("Silent", "silent", "Quiet fans and reduced power limits for light work."),
    ShiftMode.BALANCED: ("Balanced", "balanced", "Firmware-managed balance of performance and noise."),
    ShiftMode.PERFORMANCE: ("Performance", "turbo", "Extreme Performance. Highest power limits; fans ramp up."),
}
MODE_ORDER = (ShiftMode.ECO, ShiftMode.SILENT, ShiftMode.BALANCED, ShiftMode.PERFORMANCE)

POWER_PLAN_HINT = ("Windows power plan (Control Panel > Power Options): sleep, display and processor settings. "
                   "Independent of the MSI performance mode above; changing it does not need hardware writes.")


class PowerPlanCard(Card):
    """One button per Windows power plan + a shortcut to Power Options. Rebuilt when the plan list changes."""

    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__("Windows power plan", parent)
        self.c = controller
        self.setToolTip(POWER_PLAN_HINT)
        hint = QLabel("Choose the Windows power plan. This is separate from the MSI mode and is always available.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)
        row = QHBoxLayout()
        row.setSpacing(6)
        self._buttons_row = QHBoxLayout()
        self._buttons_row.setSpacing(6)
        row.addLayout(self._buttons_row)
        row.addStretch(1)
        self.open_button = QPushButton("Power Options…")
        self.open_button.setToolTip("Open Control Panel > Power Options to create or edit plans")
        self.open_button.setVisible(controller.can_open_power_options)
        self.open_button.clicked.connect(controller.open_power_options)
        row.addWidget(self.open_button)
        self.body.addLayout(row)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[str, QPushButton] = {}
        self._plans: tuple[PowerPlan, ...] = ()
        self.empty = QLabel("No power plans found.")
        self.empty.setObjectName("Muted")
        self._buttons_row.addWidget(self.empty)
        controller.power_plans_changed.connect(self.set_plans)
        self.set_plans(controller.power_plans, controller.active_power_plan)
        self.overlay_buttons: dict[str, QPushButton] = {}
        if controller.has_power_overlay:
            self._build_overlay_row()

    def _build_overlay_row(self) -> None:
        """Windows 11 Settings > Power mode (overlay on the Balanced plan; current power source only)."""
        row = QHBoxLayout()
        row.setSpacing(6)
        label = QLabel("Power mode")
        label.setObjectName("Muted")
        label.setToolTip("Windows 11 power mode (Settings > System > Power) for the current power source "
                         "(charger or battery). Applies on top of the Balanced plan.")
        row.addWidget(label)
        self.overlay_group = QButtonGroup(self)
        self.overlay_group.setExclusive(True)
        for guid in (OVERLAY_BEST_EFFICIENCY, OVERLAY_BALANCED, OVERLAY_BEST_PERFORMANCE):
            b = QPushButton(OVERLAY_NAMES[guid])
            b.setObjectName("Segment")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setAccessibleName(f"{OVERLAY_NAMES[guid]} power mode")
            b.clicked.connect(lambda _=False, g=guid: self._choose_overlay(g))
            self.overlay_group.addButton(b)
            self.overlay_buttons[guid] = b
            row.addWidget(b)
        row.addStretch(1)
        self.body.addLayout(row)
        self.c.power_overlay_changed.connect(self.set_overlay)
        self.set_overlay(self.c.power_overlay)

    def set_overlay(self, guid: str | None) -> None:
        b = self.overlay_buttons.get(guid) if guid else None
        if b is not None:
            b.setChecked(True)
        elif (checked := self.overlay_group.checkedButton()) is not None:
            self.overlay_group.setExclusive(False)
            checked.setChecked(False)
            self.overlay_group.setExclusive(True)

    def _choose_overlay(self, guid: str) -> None:
        if guid != self.c.power_overlay:
            self.c.set_power_overlay(guid)

    def set_plans(self, plans: tuple[PowerPlan, ...], active: str | None) -> None:
        if plans != self._plans:
            for b in self.buttons.values():
                self.group.removeButton(b)
                b.deleteLater()
            self.buttons.clear()
            for plan in plans:
                b = QPushButton(fmt.menu_text(plan.name))   # '&' is not a mnemonic here
                if plan.full_name:   # elided long name: full one in the tooltip
                    b.setToolTip(fmt.plain_tooltip(plan.full_name))
                b.setObjectName("Segment")
                b.setCheckable(True)
                b.setCursor(Qt.CursorShape.PointingHandCursor)
                b.setAccessibleName(f"{plan.name} power plan")
                b.clicked.connect(lambda _=False, g=plan.guid: self._choose(g))
                self.group.addButton(b)
                self.buttons[plan.guid] = b
                self._buttons_row.addWidget(b)
            self._plans = plans
            self.empty.setVisible(not plans)
        b = self.buttons.get(active) if active else None
        if b is not None:
            b.setChecked(True)
        elif (checked := self.group.checkedButton()) is not None:
            self.group.setExclusive(False)
            checked.setChecked(False)
            self.group.setExclusive(True)

    def _choose(self, guid: str) -> None:
        if guid != self.c.active_power_plan:
            self.c.set_power_plan(guid)


COOLER_BOOST_WARNING = ("Cooler Boost runs both fans at full speed. It is loud and increases wear; use it for "
                        "short heavy loads. It stays on until you turn it off.")


class ModeCard(QAbstractButton):
    """Large selectable card, painted directly (fonts/pens cached)."""

    def __init__(self, mode: ShiftMode, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.mode = mode
        title, icon_name, desc = MODE_INFO[mode]
        self.setText(title)
        self.setToolTip(desc)
        self.setAccessibleName(f"{title} mode")
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(150)
        self._desc = desc
        self._icon_on = icons.pixmap(icon_name, theme.ACCENT, 30)
        self._icon_off = icons.pixmap(icon_name, theme.MUTED, 30)
        self._icon_dis = icons.pixmap(icon_name, theme.FAINT, 30)
        self._title_font = QFont(theme.FONT_FAMILY)
        self._title_font.setPixelSize(17)
        self._title_font.setBold(True)
        self._desc_font = QFont(theme.FONT_FAMILY)
        self._desc_font.setPixelSize(12)
        self._bg = QBrush(QColor(theme.CARD))
        self._bg_hover = QBrush(QColor(theme.CARD_HOVER))
        self._bg_on = QBrush(QColor(theme.ACCENT_SOFT))
        self._border = QPen(QColor(theme.BORDER), 1.0)
        self._border_on = QPen(QColor(theme.ACCENT), 2.0)
        self._text = QColor(theme.TEXT)
        self._muted = QColor(theme.MUTED)
        self._faint = QColor(theme.FAINT)
        self._dot = QBrush(QColor(theme.ACCENT))
        self._hover = False

    def sizeHint(self) -> QSize:
        return QSize(200, 150)

    def enterEvent(self, e: object) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, e: object) -> None:
        self._hover = False
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on, en = self.isChecked(), self.isEnabled()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(self._border_on if on else self._border)
        p.setBrush(self._bg_on if on else (self._bg_hover if self._hover and en else self._bg))
        p.drawRoundedRect(r, 14, 14)
        p.drawPixmap(18, 18, self._icon_on if on and en else (self._icon_off if en else self._icon_dis))
        p.setFont(self._title_font)
        p.setPen(self._text if en else self._faint)
        p.drawText(QRectF(18, 58, r.width() - 30, 24), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self.text())
        p.setFont(self._desc_font)
        p.setPen(self._muted if en else self._faint)
        p.drawText(QRectF(18, 86, r.width() - 30, r.height() - 92), Qt.TextFlag.TextWordWrap, self._desc)
        if on:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._dot)
            p.drawEllipse(QRectF(r.right() - 24, 18, 10, 10))


class PerformancePage(Page):
    writes_page = True

    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(controller, "Performance", "Choose how much power the CPU and GPU may draw", parent)
        caps = controller.capabilities
        # One-click presets, built-in and custom (power plan + power mode + processor + MSI mode + fans +
        # Cooler Boost), always the first card
        from ..widgets.presets_card import PresetsCard
        self.presets_card = PresetsCard(controller)
        self.layout_.addWidget(self.presets_card)

        modes_card = Card("Performance mode")
        row = QHBoxLayout()
        row.setSpacing(14)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.mode_cards: dict[ShiftMode, ModeCard] = {}
        for m in MODE_ORDER:
            if m not in caps.shift_modes:
                continue
            card = ModeCard(m)
            card.clicked.connect(lambda _=False, mode=m: self._choose(mode))
            self.group.addButton(card)
            self.mode_cards[m] = card
            row.addWidget(card, 1)
        if not self.mode_cards:
            lbl = QLabel("This device does not expose performance modes.")
            lbl.setObjectName("Muted")
            row.addWidget(lbl)
        modes_card.body.addLayout(row)
        self.layout_.addWidget(modes_card)

        # Cooler boost
        self.boost = ToggleSwitch()
        self.boost.setAccessibleName("Cooler Boost")
        self.boost.setToolTip(COOLER_BOOST_WARNING)
        self.boost.clicked.connect(self._boost_clicked)
        boost_card = Card()
        brow = QHBoxLayout()
        brow.setSpacing(14)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("boost", theme.ACCENT, 28))
        brow.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        text = QWidget()
        tl = QHBoxLayout(text)
        tl.setContentsMargins(0, 0, 0, 0)
        title = QLabel("Cooler Boost")
        title.setObjectName("CardTitle")
        warn = QLabel()
        warn.setPixmap(icons.pixmap("warning", theme.WARNING, 16))
        warn.setToolTip(COOLER_BOOST_WARNING)
        tl.addWidget(title)
        tl.addWidget(warn)
        tl.addStretch(1)
        col = QWidget()
        cl = QVBoxLayout(col)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(4)
        cl.addWidget(text)
        hint = QLabel("Maximum fan speed for both fans. Loud: intended for short, heavy loads.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        cl.addWidget(hint)
        brow.addWidget(col, 1)
        brow.addWidget(self.boost, 0, Qt.AlignmentFlag.AlignVCenter)
        boost_card.body.addLayout(brow)
        boost_card.setVisible(caps.has_cooler_boost)
        self.layout_.addWidget(boost_card)

        # Windows power plan (not a firmware write: stays enabled when hardware writes are off)
        self.power_plan_card: PowerPlanCard | None = None
        if controller.has_power_plans:
            self.power_plan_card = PowerPlanCard(controller)
            self.layout_.addWidget(self.power_plan_card)

        # Processor tuning (Windows power plan settings: also not gated by hardware writes)
        self.cpu_tuning_card = None
        if controller.has_cpu_tuning:
            from ..widgets.cpu_tuning_card import ProcessorTuningCard
            self.cpu_tuning_card = ProcessorTuningCard(controller)
            self.layout_.addWidget(self.cpu_tuning_card)

        # Live readout
        live = Card("Right now")
        lrow = QHBoxLayout()
        self.t_cpu = StatTile("CPU temperature")
        self.t_gpu = StatTile("GPU temperature")
        self.t_cpu_fan = StatTile("CPU fan")
        self.t_gpu_fan = StatTile("GPU fan")
        self.t_fan_mode = StatTile("Fan mode")
        for t in (self.t_cpu, self.t_gpu, self.t_cpu_fan, self.t_gpu_fan, self.t_fan_mode):
            lrow.addWidget(t, 1)
        live.body.addLayout(lrow)
        self.layout_.addWidget(live)
        self.layout_.addStretch(1)

        controller.state_changed.connect(self._on_state)
        self._on_state(controller.state)
        self.update_write_access()

    def set_controls_enabled(self, enabled: bool) -> None:
        for card in self.mode_cards.values():
            card.setEnabled(enabled)
        self.boost.setEnabled(enabled)

    def _choose(self, mode: ShiftMode) -> None:
        if mode is not self.c.state.shift_mode:
            self.c.set_shift_mode(mode)

    def _boost_clicked(self, checked: bool) -> None:
        self.c.set_cooler_boost(checked)

    def _on_state(self, state: HwState) -> None:
        card = self.mode_cards.get(state.shift_mode) if state.shift_mode is not None else None
        if card is not None:
            if not card.isChecked():
                card.setChecked(True)
        else:
            checked = self.group.checkedButton()
            if checked is not None:
                self.group.setExclusive(False)
                checked.setChecked(False)
                self.group.setExclusive(True)
        if state.cooler_boost is not None and self.boost.isChecked() != state.cooler_boost:
            self.boost.setChecked(state.cooler_boost)
        self.t_fan_mode.set_value(state.fan_mode.value.capitalize() if state.fan_mode else fmt.NA)

    def on_shown(self) -> None:
        super().on_shown()
        self.c.refresh_power_plans()   # the plan may have been changed outside the app
        self.c.refresh_cpu_tuning()

    def on_snapshot(self, s: Snapshot) -> None:
        u = self.c.temp_unit
        self.t_cpu.set_value(fmt.temp(s.cpu.temp_c, u))
        self.t_gpu.set_value(fmt.temp(s.gpu.temp_c, u))
        self.t_cpu_fan.set_value(fmt.rpm(s.fans.cpu_rpm))
        self.t_gpu_fan.set_value(fmt.rpm(s.fans.gpu_rpm))
