"""Main window: sidebar navigation + lazily built pages in a QStackedWidget."""
from __future__ import annotations

from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QCloseEvent, QHideEvent, QResizeEvent, QShowEvent
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..telemetry import Snapshot
from . import icons
from .controller import Controller
from .pages import PAGES, Page
from .widgets.common import Toast

if TYPE_CHECKING:
    from .tray import Tray


#: Usable text width in the sidebar: 224 px - 2 x 14 px layout margins - 2 x 6 px label padding (+ slack).
SIDEBAR_TEXT_WIDTH = 180


def _split_model(model: str) -> list[str]:
    """'Katana 15 B13VGK [1585EMS1.109]' -> two lines at the first ' [' or ' ('."""
    for sep in (" [", " ("):
        i = model.find(sep)
        if i > 0:
            return [model[:i], model[i + 1:]]
    return [model]


def set_footer_text(label: QLabel, lines: list[str], width: int = SIDEBAR_TEXT_WIDTH) -> None:
    """Small sidebar text: explicit lines, each elided to the sidebar width (no reliance on word wrap,
    whose height-for-width is unreliable in the fixed-width sidebar). Full text in the tooltip."""
    label.setWordWrap(False)
    label.ensurePolished()
    fm = label.fontMetrics()
    shown = [fm.elidedText(t, Qt.TextElideMode.ElideRight, width) for t in lines]
    text = "\n".join(shown)
    if label.text() != text:
        label.setText(text)
    full = "\n".join(lines)
    label.setToolTip(full if shown != lines else "")


class MainWindow(QMainWindow):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.c = controller
        self.tray: Tray | None = None
        self.setWindowTitle("MSI Laptop Control Center")
        self.setWindowIcon(icons.app_icon())
        self.resize(1240, 800)
        self.setMinimumSize(980, 640)

        root = QWidget()
        root.setObjectName("Root")
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        # --- sidebar --------------------------------------------------------------------------
        side = QFrame()
        side.setObjectName("Sidebar")
        side.setFixedWidth(224)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(14, 18, 14, 14)
        sl.setSpacing(4)
        brand_row = QHBoxLayout()
        logo = QLabel()
        px = icons.app_pixmap(56)
        px.setDevicePixelRatio(2.0)
        logo.setPixmap(px)
        brand_row.addWidget(logo)
        brand = QLabel("Laptop Control Center")
        brand.setObjectName("Brand")
        brand.setWordWrap(True)
        brand_row.addWidget(brand, 1)
        sl.addLayout(brand_row)
        model = QLabel()
        model.setTextFormat(Qt.TextFormat.PlainText)
        model.setObjectName("BrandSub")
        set_footer_text(model, _split_model(controller.capabilities.model))
        sl.addWidget(model)
        self.model_label = model
        sl.addSpacing(14)

        self.nav = QButtonGroup(self)
        self.nav.setExclusive(True)
        self.nav_buttons: dict[str, QPushButton] = {}
        for key, title, icon_name, _factory in PAGES:
            b = QPushButton(title.replace("&", "&&"))
            b.setObjectName("NavButton")
            b.setCheckable(True)
            b.setIcon(icons.icon(icon_name))
            b.setIconSize(QSize(20, 20))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, k=key: self.goto(k))
            self.nav.addButton(b)
            self.nav_buttons[key] = b
            sl.addWidget(b)
        sl.addStretch(1)
        # Subtle but always visible reminder that EC/firmware writes are live (may come from a
        # persisted setting, which is honoured at startup without re-confirmation).
        self.writes_badge = QLabel("● Hardware writes ON")
        self.writes_badge.setObjectName("WritesBadge")
        self.writes_badge.setToolTip("This app may change performance mode, fans and battery settings. "
                                     "Turn it off in Settings.")
        sl.addWidget(self.writes_badge)
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setObjectName("BrandSub")
        sl.addWidget(self.status)
        lay.addWidget(side)

        # --- pages ----------------------------------------------------------------------------
        self.stack = QStackedWidget()
        lay.addWidget(self.stack, 1)
        self.setCentralWidget(root)
        self.pages: dict[str, Page] = {}
        self._factories = {key: factory for key, _t, _i, factory in PAGES}
        self._current: str | None = None
        self._active = False          # window visible and not minimised
        controller.set_ui_visible(False)  # until the window is actually shown

        self.toast = Toast(root)
        controller.error.connect(lambda msg: self.toast.show_message(msg, "error"))
        controller.info.connect(lambda msg: self.toast.show_message(msg, "info"))
        controller.snapshot.connect(self._on_snapshot)
        controller.writable_changed.connect(lambda _w: self._update_status())
        controller.busy_changed.connect(lambda _b: self._update_status())
        self._update_status()
        self.goto("dashboard")

    # ------------------------------------------------------------------ navigation
    def page(self, key: str) -> Page:
        """Return the page, building it on first use."""
        p = self.pages.get(key)
        if p is None:
            p = self._factories[key](self.c)
            p.navigate.connect(self.goto)
            self.pages[key] = p
            self.stack.addWidget(p)
        return p

    def goto(self, key: str) -> None:
        p = self.page(key)
        self._current = key
        self.stack.setCurrentWidget(p)
        btn = self.nav_buttons[key]
        if not btn.isChecked():
            btn.setChecked(True)
        if self._active:
            p.on_shown()

    @property
    def current_key(self) -> str | None:
        return self._current

    def current_page(self) -> Page | None:
        return self.pages.get(self._current) if self._current else None

    # ------------------------------------------------------------------ snapshots
    def _on_snapshot(self, snap: Snapshot) -> None:
        # Only the visible page is updated, and nothing at all while hidden/minimised.
        if not self._active:
            return
        p = self.current_page()
        if p is not None:
            p.on_snapshot(snap)

    def _update_status(self) -> None:
        c = self.c
        if not c.backend_can_write:
            w = "read-only"
        elif c.can_write:
            w = "writes enabled"
        else:
            w = "writes disabled"
        busy = " · applying…" if c.busy else ""
        set_footer_text(self.status, [f"Backend: {c.backend_name}", f"{w}{busy}"])
        self.writes_badge.setVisible(c.can_write)

    # ------------------------------------------------------------------ visibility
    def is_active(self) -> bool:
        return self._active

    def _update_active(self) -> None:
        active = self.isVisible() and not self.isMinimized()
        if active == self._active:
            return
        self._active = active
        self.c.set_ui_visible(active)
        if active:
            p = self.current_page()
            if p is not None:
                p.on_shown()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._update_active()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._update_active()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._update_active()
            if self.isMinimized() and self._to_tray():
                QTimer.singleShot(0, self.hide)
                self._tray_hint()

    def _to_tray(self) -> bool:
        return bool(self.c.settings["minimize_to_tray"] and self.tray is not None and self.tray.available)

    def _tray_hint(self) -> None:
        if self.tray is not None:
            self.tray.show_hint_once()

    def show_normal(self) -> None:
        """Restore from tray/minimised."""
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._to_tray() and not getattr(self, "_quitting", False):
            event.ignore()
            self.hide()
            self._tray_hint()
            return
        event.accept()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def quit(self) -> None:
        """Really quit (tray menu). Must also work while the window is hidden in the tray, where
        close() does not reliably deliver a closeEvent, so the application is asked to quit directly."""
        self._quitting = True
        self.close()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        if self.toast.isVisible():
            self.toast.reposition()
