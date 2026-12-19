"""System tray icon: temperatures in the tooltip, quick menu for presets, modes, power plan, Cooler Boost, show
and quit."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject
from PySide6.QtGui import QAction, QActionGroup
from PySide6.QtWidgets import QMenu, QSystemTrayIcon

from ..hw.base import HwState, ShiftMode
from ..powerplan import PowerPlan
from ..presets import BUILTIN_PRESETS, CUSTOM_PREFIX, apply_preset, custom_presets
from ..telemetry import Snapshot
from . import fmt, icons
from .controller import Controller
from .overlay import fill_layouts_menu, layouts_menu_key, set_overlay_enabled
from .pages.performance import MODE_INFO, MODE_ORDER

if TYPE_CHECKING:
    from .main_window import MainWindow


class Tray(QObject):
    def __init__(self, controller: Controller, window: MainWindow, parent: QObject | None = None) -> None:
        super().__init__(parent or window)
        self.c = controller
        self.window = window
        self.available = QSystemTrayIcon.isSystemTrayAvailable()
        self.icon = QSystemTrayIcon(icons.app_icon(), self)
        self._tip = ""
        self._tip_key: tuple | None = None
        self.menu = QMenu()
        self.show_action = QAction("Show Laptop Control Center", self.menu)
        self.show_action.triggered.connect(window.show_normal)
        self.menu.addAction(self.show_action)
        self.menu.addSeparator()
        # Presets: built-ins, a separator, then the custom presets (the Windows parts apply even while
        # hardware writes are off). The custom part is rebuilt when the stored presets change.
        self.preset_menu = QMenu("Presets", self.menu)
        self.preset_group = QActionGroup(self.preset_menu)
        self.preset_group.setExclusive(True)
        self.preset_actions: dict[str, QAction] = {}
        for preset in BUILTIN_PRESETS:
            self._add_preset_action(preset)
        self._custom_sep = self.preset_menu.addSeparator()
        self._custom_data: dict | None = None
        self._sync_custom_presets()
        self.preset_menu.setToolTipsVisible(True)
        self.menu.addMenu(self.preset_menu)
        self.menu.addSeparator()
        caps = controller.capabilities
        self.mode_group = QActionGroup(self.menu)
        self.mode_group.setExclusive(True)
        self.mode_actions: dict[ShiftMode, QAction] = {}
        for m in MODE_ORDER:
            if m not in caps.shift_modes:
                continue
            a = QAction(MODE_INFO[m][0], self.menu)
            a.setCheckable(True)
            a.triggered.connect(lambda _=False, mode=m: controller.set_shift_mode(mode))
            self.mode_group.addAction(a)
            self.menu.addAction(a)
            self.mode_actions[m] = a
        # Windows power plan submenu (rebuilt when the plan list changes; not gated by hardware writes)
        self.plan_menu: QMenu | None = None
        self.plan_actions: dict[str, QAction] = {}
        self._plans: tuple[PowerPlan, ...] = ()
        if controller.has_power_plans:
            self.plan_menu = QMenu("Power plan", self.menu)
            self.plan_group = QActionGroup(self.plan_menu)
            self.plan_group.setExclusive(True)
            self.menu.addMenu(self.plan_menu)
            self.menu.aboutToShow.connect(controller.refresh_power_plans)   # may have changed while hidden
            controller.power_plans_changed.connect(self._on_power_plans)
            self._on_power_plans(controller.power_plans, controller.active_power_plan)
        self.boost_action = QAction("Cooler Boost", self.menu)
        self.boost_action.setCheckable(True)
        self.boost_action.triggered.connect(controller.set_cooler_boost)
        if caps.has_cooler_boost:
            self.menu.addSeparator()
            self.menu.addAction(self.boost_action)
        self.menu.addSeparator()
        # Stats overlay on/off (also the way back when the overlay is click-through)
        self.overlay_action = QAction("Stats overlay", self.menu)
        self.overlay_action.setCheckable(True)
        self.overlay_action.triggered.connect(lambda on: set_overlay_enabled(controller, on))
        self.menu.addAction(self.overlay_action)
        # Overlay layouts: one-click switching (also turns the overlay on)
        self.overlay_layouts_menu = QMenu("Overlay layouts", self.menu)
        self.overlay_layout_actions: dict[str, QAction] = {}
        self._overlay_layouts_key: tuple | None = None
        self.menu.addMenu(self.overlay_layouts_menu)
        self.overlay_settings_action = QAction("Overlay settings…", self.menu)
        self.overlay_settings_action.triggered.connect(self._overlay_settings)
        self.menu.addAction(self.overlay_settings_action)
        self.menu.addSeparator()
        self.quit_action = QAction("Quit", self.menu)
        self.quit_action.triggered.connect(window.quit)
        self.menu.addAction(self.quit_action)
        self.icon.setContextMenu(self.menu)
        self.icon.activated.connect(self._activated)

        controller.state_changed.connect(self._on_state)
        controller.snapshot.connect(self._on_snapshot)
        controller.writable_changed.connect(lambda _w: self._update_enabled())
        controller.settings_changed.connect(lambda _s: self._refresh_tip())
        controller.settings_changed.connect(lambda _s: self._sync_custom_presets())
        controller.settings_changed.connect(lambda _s: self._sync_preset())
        controller.settings_changed.connect(self._sync_overlay)
        self._sync_overlay(controller.settings)
        self._sync_preset()
        self._on_state(controller.state)
        self._update_enabled()
        self.set_tooltip("MSI Laptop Control Center")

    def show(self) -> None:
        if self.available:
            self.icon.show()

    def hide(self) -> None:
        self.icon.hide()

    def show_hint_once(self) -> bool:
        """First time the window goes to the tray: explain that the app is still running."""
        if self.c.settings["tray_hint_shown"] or not self.available:
            return False
        self.icon.showMessage("MSI Laptop Control Center",
                              "Still running in the tray. Right-click the icon to quit.",
                              QSystemTrayIcon.MessageIcon.Information, 5000)
        self.c.set_setting("tray_hint_shown", True)
        return True

    def _activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if self.window.isVisible() and not self.window.isMinimized():
                self.window.hide()
            else:
                self.window.show_normal()

    def _on_power_plans(self, plans: tuple[PowerPlan, ...], active: str | None) -> None:
        if self.plan_menu is None:
            return
        if plans != self._plans:
            for a in self.plan_actions.values():
                self.plan_group.removeAction(a)
                a.deleteLater()
            self.plan_menu.clear()
            self.plan_actions = {}
            for plan in plans:
                a = QAction(fmt.menu_text(plan.name), self.plan_menu)   # '&' is not a mnemonic here
                if plan.full_name:   # elided long name: full one in the tooltip
                    a.setToolTip(fmt.plain_tooltip(plan.full_name))
                a.setCheckable(True)
                a.triggered.connect(lambda _=False, g=plan.guid: self._choose_plan(g))
                self.plan_group.addAction(a)
                self.plan_menu.addAction(a)
                self.plan_actions[plan.guid] = a
            if self.c.can_open_power_options:
                self.plan_menu.addSeparator()
                self.plan_menu.addAction("Power Options…", self.c.open_power_options)
            self._plans = plans
        a = self.plan_actions.get(active) if active else None
        if a is not None:
            a.setChecked(True)

    def _add_preset_action(self, preset: Any) -> QAction:
        a = QAction(fmt.menu_text(preset.name), self.preset_menu)
        a.setCheckable(True)
        a.setToolTip(fmt.plain_tooltip(preset.details()))
        a.triggered.connect(lambda _=False, k=preset.key: self._apply_preset(k))
        self.preset_group.addAction(a)
        self.preset_menu.addAction(a)
        self.preset_actions[preset.key] = a
        return a

    def _sync_custom_presets(self) -> None:
        """Rebuild the custom part of the Presets submenu when the stored custom presets changed."""
        data = self.c.settings["custom_presets"]
        if data == self._custom_data:
            return
        self._custom_data = data
        for key in [k for k in self.preset_actions if k.startswith(CUSTOM_PREFIX)]:
            a = self.preset_actions.pop(key)
            self.preset_group.removeAction(a)
            self.preset_menu.removeAction(a)
            a.deleteLater()
        customs = custom_presets(self.c)
        for preset in customs:
            self._add_preset_action(preset)
        self._custom_sep.setVisible(bool(customs))

    def _apply_preset(self, key: str) -> None:
        try:
            result = apply_preset(self.c, key)
        except KeyError:
            self.c.error.emit("That preset no longer exists.")
            return
        self._sync_preset()
        if self.available and not self.window.isVisible():
            self.icon.showMessage("MSI Laptop Control Center", result.summary,
                                  QSystemTrayIcon.MessageIcon.Information, 4000)

    def _sync_overlay(self, s: dict) -> None:
        on = bool(s["overlay"]["enabled"])
        if self.overlay_action.isChecked() != on:
            self.overlay_action.setChecked(on)
        key = layouts_menu_key(s["overlay"])
        if key != self._overlay_layouts_key:
            self._overlay_layouts_key = key
            self.overlay_layout_actions = fill_layouts_menu(self.overlay_layouts_menu, self.c, enable=True)

    def _overlay_settings(self) -> None:
        if self.c.overlay is not None:
            self.c.overlay.open_settings()

    def _sync_preset(self) -> None:
        """Check the last applied preset (none checked when there is none)."""
        a = self.preset_actions.get(self.c.settings["active_preset"])
        if a is not None:
            a.setChecked(True)
        elif (checked := self.preset_group.checkedAction()) is not None:
            self.preset_group.setExclusive(False)
            checked.setChecked(False)
            self.preset_group.setExclusive(True)

    def _choose_plan(self, guid: str) -> None:
        if guid != self.c.active_power_plan:
            self.c.set_power_plan(guid)

    def _update_enabled(self) -> None:
        w = self.c.can_write
        for a in self.mode_actions.values():
            a.setEnabled(w)
        self.boost_action.setEnabled(w)

    def _on_state(self, st: HwState) -> None:
        a = self.mode_actions.get(st.shift_mode) if st.shift_mode is not None else None
        if a is not None and not a.isChecked():
            a.setChecked(True)
        if st.cooler_boost is not None and self.boost_action.isChecked() != st.cooler_boost:
            self.boost_action.setChecked(st.cooler_boost)

    def set_tooltip(self, text: str) -> None:
        self._tip_key = None       # any direct text change: the next snapshot formats again
        if text != self._tip:      # setToolTip only on change (temps are integers)
            self._tip = text
            self.icon.setToolTip(text)

    def tooltip(self) -> str:
        return self._tip

    def _on_snapshot(self, s: Snapshot) -> None:
        u = self.c.temp_unit
        key = (s.cpu.temp_c, s.gpu.temp_c, u)
        if key == self._tip_key:   # same inputs as last time: skip formatting (runs every poll, also in the tray)
            return
        temps = f"CPU {fmt.temp(s.cpu.temp_c, u)} · GPU {fmt.temp(s.gpu.temp_c, u)}"
        self.set_tooltip(f"MSI Laptop Control Center\n{temps}")
        self._tip_key = key

    def _refresh_tip(self) -> None:
        if self.c.latest is not None:
            self._on_snapshot(self.c.latest)
