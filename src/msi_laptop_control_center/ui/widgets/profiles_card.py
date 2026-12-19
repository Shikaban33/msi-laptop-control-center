"""Profiles card (Performance page): apply / save / delete named profiles + AC/battery auto-switch."""
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6.QtWidgets import QComboBox, QHBoxLayout, QInputDialog, QLabel, QPushButton, QWidget

from .common import Card, row

if TYPE_CHECKING:
    from ...profiles import ProfileManager
    from ..controller import Controller

NONE_LABEL = "(none)"


class ProfilesCard(Card):
    def __init__(self, controller: Controller, manager: ProfileManager, parent: QWidget | None = None) -> None:
        super().__init__("Profiles", parent)
        self.c = controller
        self.m = manager
        # Replaceable in tests: (title, label, default) -> name or None
        self.ask_name: Callable[[str, str, str], str | None] = self._ask_name_dialog

        hint = QLabel("A profile stores the performance mode, fan mode (and custom curve) and Cooler Boost.")
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)

        line = QHBoxLayout()
        line.setSpacing(10)
        self.combo = QComboBox()
        self.combo.setMinimumWidth(200)
        self.apply_btn = QPushButton("Apply")
        self.apply_btn.setObjectName("Primary")
        self.save_btn = QPushButton("Save current as…")
        self.delete_btn = QPushButton("Delete")
        self.summary = QLabel()
        self.summary.setObjectName("Muted")
        line.addWidget(self.combo)
        line.addWidget(self.apply_btn)
        line.addWidget(self.save_btn)
        line.addWidget(self.delete_btn)
        line.addWidget(self.summary, 1)
        self.body.addLayout(line)

        self.auto_ac = QComboBox()
        self.auto_bat = QComboBox()
        self.body.addWidget(row("When plugged in", self.auto_ac,
                                "Applied automatically when the charger is connected (only while writes are on)."))
        self.body.addWidget(row("On battery", self.auto_bat,
                                "Applied automatically when the charger is removed."))

        self.apply_btn.clicked.connect(self._apply)
        self.save_btn.clicked.connect(self._save)
        self.delete_btn.clicked.connect(self._delete)
        self.combo.currentIndexChanged.connect(lambda _i: self._update_summary())
        self.auto_ac.currentIndexChanged.connect(lambda _i: self._auto_changed())
        self.auto_bat.currentIndexChanged.connect(lambda _i: self._auto_changed())
        controller.settings_changed.connect(lambda _s: self.refresh())
        controller.writable_changed.connect(lambda _w: self._update_enabled())
        controller.state_changed.connect(lambda _s: self._update_enabled())
        self.refresh()

    # ------------------------------------------------------------------ view
    @staticmethod
    def _fill(combo: QComboBox, items: list[str], current: str, none: bool) -> None:
        combo.blockSignals(True)
        combo.clear()
        if none:
            combo.addItem(NONE_LABEL, "")
        for n in items:
            combo.addItem(n, n)
        i = combo.findData(current)
        combo.setCurrentIndex(i if i >= 0 else 0)
        combo.blockSignals(False)

    def refresh(self) -> None:
        names = self.m.names()
        s = self.c.settings
        self._fill(self.combo, names, self.combo.currentData() or "", none=False)
        self._fill(self.auto_ac, names, s["auto_profile_ac"], none=True)
        self._fill(self.auto_bat, names, s["auto_profile_battery"], none=True)
        self._update_summary()
        self._update_enabled()

    def _update_summary(self) -> None:
        name = self.combo.currentData()
        p = self.m.get(name) if name else None
        self.summary.setText(p.summary() if p else ("No profiles yet" if not name else ""))

    def _update_enabled(self) -> None:
        has = self.combo.count() > 0
        self.apply_btn.setEnabled(has and self.c.can_write)
        self.delete_btn.setEnabled(has)
        self.save_btn.setEnabled(self.c.state_loaded)

    # ------------------------------------------------------------------ actions
    def _ask_name_dialog(self, title: str, label: str, default: str) -> str | None:
        text, ok = QInputDialog.getText(self, title, label, text=default)
        return text if ok else None

    def _apply(self) -> None:
        name = self.combo.currentData()
        if name:
            self.m.apply(name)

    def _save(self) -> None:
        name = self.ask_name("Save profile", "Profile name:", self.combo.currentData() or "My profile")
        if not name:
            return
        try:
            p = self.m.save_current(name)
        except ValueError as e:
            self.c.error.emit(f"Save profile: {e}")
            return
        self.refresh()
        self.combo.setCurrentIndex(max(0, self.combo.findData(p.name)))

    def _delete(self) -> None:
        name = self.combo.currentData()
        if name:
            self.m.delete(name)

    def _auto_changed(self) -> None:
        self.m.set_auto(self.auto_ac.currentData() or "", self.auto_bat.currentData() or "")
