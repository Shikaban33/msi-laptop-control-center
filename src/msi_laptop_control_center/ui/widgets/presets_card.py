"""Presets card (top of the Performance page).

Built-in presets first (Eco / Normal / High / Extreme), then "My presets": the user's custom presets,
saved from the current settings ("Save current as preset…"). One click sets the power plan, power mode,
processor settings, MSI performance mode, fan curves and Cooler Boost (see
`msi_laptop_control_center.presets`). Each custom preset has a menu (⋯ button or right-click) with
Update from current / Rename… / Delete. Two combo boxes choose the presets applied automatically when
the charger is plugged in or removed.
"""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import QPoint, QRectF, QSize, Qt
from PySide6.QtGui import QAction, QBrush, QColor, QFont, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QComboBox,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from ...presets import (
    BUILTIN_PRESETS,
    MAX_CUSTOM_PRESETS,
    SystemPreset,
    apply_preset,
    custom_presets,
    delete_preset,
    find_preset,
    rename_preset,
    save_current_preset,
    update_preset_from_current,
)
from .. import fmt, icons, theme
from ..controller import Controller
from .common import Card, message_box, plain_label, set_text

PRESET_ICONS = {"eco": "eco", "normal": "balanced", "high": "turbo", "extreme": "boost"}
PRESETS_HINT = ("Sets the Windows power plan and power mode, the processor settings, the MSI performance mode, "
                "the fan curves and Cooler Boost in one click. You can still fine-tune anything below.")
WRITES_OFF_NOTE = "Hardware writes are off: a preset changes only the Windows settings (plan, power mode, processor)."
NO_CUSTOM_TEXT = ("No presets of your own yet. Set the performance mode, P-/E-cores, fans and so on the way you "
                  "like them, then click \"Save current as preset…\".")
CUSTOM_COLUMNS = 4
OFF_LABEL = "Off"


class PresetButton(QAbstractButton):
    """Selectable preset tile, painted directly like the performance mode cards. Custom presets get a
    smaller tile with a one-line summary and a ⋯ menu button."""

    def __init__(self, preset: SystemPreset, parent: QWidget | None = None, *, compact: bool = False) -> None:
        super().__init__(parent)
        self.preset = preset
        self.compact = compact
        self.setText(preset.name)
        self.setToolTip(fmt.plain_tooltip(preset.details()))
        self.setAccessibleName(f"{preset.name} preset")
        self.setAccessibleDescription(self._desc_text())
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._height = 76 if compact else 118
        self.setMinimumHeight(self._height)
        icon = PRESET_ICONS.get(preset.key, "performance")
        size = 18 if compact else 24
        self._icon_on = icons.pixmap(icon, theme.ACCENT, size)
        self._icon_off = icons.pixmap(icon, theme.MUTED, size)
        self._title_font = QFont(theme.FONT_FAMILY)
        self._title_font.setPixelSize(14 if compact else 16)
        self._title_font.setBold(True)
        self._desc_font = QFont(theme.FONT_FAMILY)
        self._desc_font.setPixelSize(11 if compact else 12)
        self._tag_font = QFont(theme.FONT_FAMILY)
        self._tag_font.setPixelSize(11)
        self._bg = QBrush(QColor(theme.CARD))
        self._bg_hover = QBrush(QColor(theme.CARD_HOVER))
        self._bg_on = QBrush(QColor(theme.ACCENT_SOFT))
        self._border = QPen(QColor(theme.BORDER), 1.0)
        self._border_on = QPen(QColor(theme.ACCENT), 2.0)
        self._text = QColor(theme.TEXT)
        self._muted = QColor(theme.MUTED)
        self._accent = QColor(theme.ACCENT)
        self._hover = False
        self.menu_button: QToolButton | None = None
        if compact:
            self.menu_button = QToolButton(self)
            self.menu_button.setText("⋯")
            self.menu_button.setToolTip(fmt.plain_tooltip(f"Options for {preset.name}"))
            self.menu_button.setAccessibleName(f"{preset.name} options")
            self.menu_button.setAutoRaise(True)
            self.menu_button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.menu_button.setFixedSize(26, 22)
            self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def _desc_text(self) -> str:
        return self.preset.summary() if self.compact else self.preset.description

    def sizeHint(self) -> QSize:
        return QSize(160 if self.compact else 180, self._height)

    def resizeEvent(self, e: object) -> None:
        if self.menu_button is not None:
            self.menu_button.move(self.width() - self.menu_button.width() - 8, 8)

    def enterEvent(self, e: object) -> None:
        self._hover = True
        self.update()

    def leaveEvent(self, e: object) -> None:
        self._hover = False
        self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        on = self.isChecked()
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.setPen(self._border_on if on else self._border)
        p.setBrush(self._bg_on if on else (self._bg_hover if self._hover else self._bg))
        p.drawRoundedRect(r, 12, 12)
        right = 40 if self.compact else 14      # room for the ⋯ button
        if self.compact:
            p.drawPixmap(14, 13, self._icon_on if on else self._icon_off)
            title = QRectF(40, 8, r.width() - 40 - right, 26)
            desc = QRectF(14, 38, r.width() - 26, r.height() - 42)
        else:
            p.drawPixmap(16, 16, self._icon_on if on else self._icon_off)
            title = QRectF(48, 14, r.width() - 60, 28)
            desc = QRectF(16, 50, r.width() - 30, r.height() - 56)
        p.setFont(self._title_font)
        p.setPen(self._text)
        p.drawText(title, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   p.fontMetrics().elidedText(self.text(), Qt.TextElideMode.ElideRight, int(title.width())))
        if on and not self.compact:
            p.setFont(self._tag_font)
            p.setPen(self._accent)
            p.drawText(QRectF(16, 14, r.width() - 30, 28),
                       Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, "Last applied")
        p.setFont(self._desc_font)
        p.setPen(self._muted)
        p.drawText(desc, Qt.TextFlag.TextWordWrap, self._desc_text())


class PresetsCard(Card):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__("Presets", parent)
        self.c = controller
        # Replaceable in tests: (title, label, default) -> text or None; (title, text) -> bool
        self.ask_name: Callable[[str, str, str], str | None] = self._ask_name_dialog
        self.confirm: Callable[[str, str], bool] = self._confirm_dialog

        hint = QLabel(PRESETS_HINT)
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)

        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[str, PresetButton] = {}       # built-in + custom, by preset key
        line = QHBoxLayout()
        line.setSpacing(12)
        for preset in BUILTIN_PRESETS:
            b = PresetButton(preset)
            b.clicked.connect(lambda _=False, k=preset.key: self.apply(k))
            self.group.addButton(b)
            self.buttons[preset.key] = b
            line.addWidget(b, 1)
        self.body.addLayout(line)

        # My presets
        head = QHBoxLayout()
        head.setContentsMargins(0, 6, 0, 0)
        mine = QLabel("My presets")
        mine.setObjectName("CardTitle")
        head.addWidget(mine)
        head.addStretch(1)
        self.save_btn = QPushButton("Save current as preset…")
        self.save_btn.setToolTip("Saves the current MSI mode, fans (with the curve), Cooler Boost, processor "
                                 "settings, power plan and power mode as a preset of your own.")
        self.save_btn.clicked.connect(self.save_current)
        head.addWidget(self.save_btn)
        self.body.addLayout(head)
        self.empty_label = QLabel(NO_CUSTOM_TEXT)
        self.empty_label.setObjectName("Muted")
        self.empty_label.setWordWrap(True)
        self.body.addWidget(self.empty_label)
        self.custom_grid = QGridLayout()
        self.custom_grid.setHorizontalSpacing(12)
        self.custom_grid.setVerticalSpacing(12)
        for col in range(CUSTOM_COLUMNS):
            self.custom_grid.setColumnStretch(col, 1)
        self.body.addLayout(self.custom_grid)
        self.custom_buttons: dict[str, PresetButton] = {}
        self._custom_data: dict | None = None
        self._auto_data: tuple[str, str] | None = None

        # Auto-switch on charger plug/unplug
        auto = QHBoxLayout()
        auto.setContentsMargins(0, 4, 0, 0)
        auto.setSpacing(8)
        self.auto_ac = QComboBox()
        self.auto_bat = QComboBox()
        tip = "Applied automatically when the charger is {} (only while hardware writes are on)."
        self.auto_ac.setToolTip(tip.format("plugged in"))
        self.auto_bat.setToolTip(tip.format("removed"))
        for label, combo in (("On charger", self.auto_ac), ("On battery", self.auto_bat)):
            text = QLabel(label)
            text.setObjectName("Muted")
            auto.addWidget(text)
            combo.setMinimumWidth(150)
            auto.addWidget(combo)
            auto.addSpacing(12)
        auto.addStretch(1)
        self.body.addLayout(auto)
        self.auto_ac.currentIndexChanged.connect(lambda _i: self._auto_changed())
        self.auto_bat.currentIndexChanged.connect(lambda _i: self._auto_changed())

        self.status = plain_label()   # shows the (user-chosen) preset name
        self.status.setObjectName("Muted")
        self.status.setWordWrap(True)
        self.body.addWidget(self.status)
        controller.settings_changed.connect(lambda _s: self.refresh())
        controller.writable_changed.connect(lambda _w: self.refresh())
        self.refresh()

    # ------------------------------------------------------------------ view
    def _rebuild_custom(self) -> None:
        for key, b in self.custom_buttons.items():
            self.group.removeButton(b)
            self.custom_grid.removeWidget(b)
            b.hide()
            b.deleteLater()
            self.buttons.pop(key, None)
        self.custom_buttons = {}
        for i, preset in enumerate(custom_presets(self.c)):
            b = PresetButton(preset, compact=True)
            k = preset.key
            b.clicked.connect(lambda _=False, k=k: self.apply(k))
            b.customContextMenuRequested.connect(lambda pos, k=k, b=b: self._show_menu(k, b.mapToGlobal(pos)))
            assert b.menu_button is not None
            mb = b.menu_button
            mb.clicked.connect(lambda _=False, k=k, mb=mb: self._show_menu(k, mb.mapToGlobal(QPoint(0, mb.height()))))
            self.group.addButton(b)
            self.custom_grid.addWidget(b, i // CUSTOM_COLUMNS, i % CUSTOM_COLUMNS)
            self.custom_buttons[k] = b
            self.buttons[k] = b
        self.empty_label.setVisible(not self.custom_buttons)

    def _fill_auto(self, combo: QComboBox, current: str) -> None:
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(OFF_LABEL, "")
        for p in BUILTIN_PRESETS:
            combo.addItem(p.name, p.key)
        for p in custom_presets(self.c):
            combo.addItem(p.name, p.key)
        i = combo.findData(current)
        combo.setCurrentIndex(i if i >= 0 else 0)
        combo.blockSignals(False)

    def refresh(self) -> None:
        s = self.c.settings
        customs_changed = s["custom_presets"] != self._custom_data
        if customs_changed:
            self._custom_data = s["custom_presets"]
            self._rebuild_custom()
        auto = (s["auto_preset_ac"], s["auto_preset_battery"])
        if customs_changed or auto != self._auto_data:
            self._auto_data = auto
            self._fill_auto(self.auto_ac, auto[0])
            self._fill_auto(self.auto_bat, auto[1])
        self.save_btn.setEnabled(len(s["custom_presets"]) < MAX_CUSTOM_PRESETS)
        key = s["active_preset"]
        b = self.buttons.get(key)
        if b is not None:
            if not b.isChecked():
                b.setChecked(True)
        elif (checked := self.group.checkedButton()) is not None:
            self.group.setExclusive(False)
            checked.setChecked(False)
            self.group.setExclusive(True)
        preset = find_preset(self.c, key) if key else None
        text = (f"Last applied: {preset.name}. Settings changed by hand since then are kept until you apply a "
                "preset again." if preset else "No preset applied yet.")
        if self.c.read_only_reason() is not None:
            text += " " + WRITES_OFF_NOTE
        set_text(self.status, text)

    # ------------------------------------------------------------------ actions
    def apply(self, key: str) -> None:
        try:
            apply_preset(self.c, key)
        except KeyError:
            self.c.error.emit("That preset no longer exists.")
        self.refresh()   # also when the key did not change (Qt toggled the clicked button)

    def _ask_name_dialog(self, title: str, label: str, default: str) -> str | None:
        text, ok = QInputDialog.getText(self, title, label, text=default)
        return text if ok else None

    def _confirm_dialog(self, title: str, text: str) -> bool:
        # same buttons as QMessageBox.question, but the text (holds a preset name) is never HTML
        box = message_box(QMessageBox.Icon.Question, title, text,
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, self)
        return box.exec() == QMessageBox.StandardButton.Yes

    def _default_name(self) -> str:
        taken = {n.casefold() for n in self.c.settings["custom_presets"]}
        n = 1
        while f"my preset {n}" in taken:
            n += 1
        return f"My preset {n}"

    def save_current(self) -> None:
        name = self.ask_name("Save current as preset", "Preset name:", self._default_name())
        if name is None:
            return
        try:
            p = save_current_preset(self.c, name)
        except ValueError as e:
            self.c.error.emit(f"Save preset: {e}")
            return
        self.c.info.emit(f"Saved \"{p.name}\" under My presets.")
        self.refresh()

    def preset_menu(self, key: str, parent: QWidget | None = None) -> QMenu:
        """Menu for custom preset `key`: Apply / Update from current / Rename… / Delete."""
        menu = QMenu(parent or self)
        actions: list[tuple[str, Callable[[], None]]] = [
            ("Apply", lambda: self.apply(key)),
            ("Update from current", lambda: self.update_from_current(key)),
            ("Rename…", lambda: self.rename(key)),
            ("Delete", lambda: self.delete(key)),
        ]
        for text, fn in actions:
            a = QAction(text, menu)
            a.triggered.connect(lambda _=False, fn=fn: fn())
            menu.addAction(a)
            if text == "Apply":
                menu.addSeparator()
        return menu

    def _show_menu(self, key: str, pos: QPoint) -> None:
        menu = self.preset_menu(key)
        menu.exec(pos)
        menu.deleteLater()

    def update_from_current(self, key: str) -> None:
        p = find_preset(self.c, key)
        if p is None:
            return
        if not self.confirm("Update preset", f"Replace \"{p.name}\" with the current settings?"):
            return
        try:
            update_preset_from_current(self.c, key)
        except (KeyError, ValueError) as e:
            self.c.error.emit(f"Update preset: {e}")
            return
        self.c.info.emit(f"\"{p.name}\" now holds the current settings.")

    def rename(self, key: str) -> None:
        p = find_preset(self.c, key)
        if p is None:
            return
        name = self.ask_name("Rename preset", "New name:", p.name)
        if name is None:
            return
        try:
            rename_preset(self.c, key, name)
        except (KeyError, ValueError) as e:
            self.c.error.emit(f"Rename preset: {e}")

    def delete(self, key: str) -> None:
        p = find_preset(self.c, key)
        if p is None:
            return
        if self.confirm("Delete preset", f"Delete the preset \"{p.name}\"? This cannot be undone."):
            delete_preset(self.c, key)

    def _auto_changed(self) -> None:
        changes = {"auto_preset_ac": self.auto_ac.currentData() or "",
                   "auto_preset_battery": self.auto_bat.currentData() or ""}
        manager = self.c.presets
        if manager is not None:
            manager.set_auto(changes["auto_preset_ac"], changes["auto_preset_battery"])
        else:
            self.c.update_settings(changes)
