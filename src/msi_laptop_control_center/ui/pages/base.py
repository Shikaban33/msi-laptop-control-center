"""Common page scaffolding: scrollable content, header, optional read-only banner."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QScrollArea, QVBoxLayout, QWidget

from ...telemetry import Snapshot
from ..controller import Controller
from ..widgets.common import Banner


class Page(QScrollArea):
    """Pages receive snapshots from MainWindow only while they are the visible page."""

    navigate = Signal(str)        # ask MainWindow to switch page (e.g. banner -> "settings")
    writes_page = False           # show the read-only banner and disable write controls

    def __init__(self, controller: Controller, title: str, subtitle: str = "",
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.c = controller
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        inner = QWidget()
        inner.setObjectName("PageInner")
        self.layout_ = QVBoxLayout(inner)
        self.layout_.setContentsMargins(28, 24, 28, 28)
        self.layout_.setSpacing(16)
        self.setWidget(inner)
        head = QVBoxLayout()
        head.setSpacing(2)
        t = QLabel(title)
        t.setObjectName("PageTitle")
        head.addWidget(t)
        if subtitle:
            s = QLabel(subtitle)
            s.setObjectName("PageSubtitle")
            s.setWordWrap(True)
            head.addWidget(s)
        top = QHBoxLayout()
        top.setSpacing(8)
        top.addLayout(head, 1)
        #: Small page-level actions, top-right of the header (e.g. the dashboard's overlay button).
        self.header_actions = QHBoxLayout()
        self.header_actions.setSpacing(8)
        top.addLayout(self.header_actions, 0)
        top.setAlignment(self.header_actions, Qt.AlignmentFlag.AlignTop)
        self.layout_.addLayout(top)
        self.banner: Banner | None = None
        if self.writes_page:
            self.banner = Banner("", action="Open Settings")
            self.banner.action_clicked.connect(lambda: self.navigate.emit("settings"))
            self.layout_.addWidget(self.banner)
            controller.writable_changed.connect(self._writable_changed)

    def _writable_changed(self, _writable: bool) -> None:
        self.update_write_access()

    def update_write_access(self) -> None:
        reason = self.c.read_only_reason()
        if self.banner is not None:
            self.banner.set_text(reason or "")
            self.banner.setVisible(reason is not None)
            if self.banner.button is not None:
                # Opening Settings only helps when the user switch is the blocker.
                self.banner.button.setVisible(self.c.backend_can_write)
        self.set_controls_enabled(reason is None)

    def set_controls_enabled(self, enabled: bool) -> None:
        """Override: enable/disable write controls."""

    def on_snapshot(self, snap: Snapshot) -> None:
        """Override: cheap, GUI-thread update from a new telemetry snapshot."""

    def on_shown(self) -> None:
        """Called by MainWindow when the page becomes current (refresh from cached data)."""
        if self.c.latest is not None:
            self.on_snapshot(self.c.latest)
