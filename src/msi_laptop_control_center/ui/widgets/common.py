"""Small reusable widgets: cards, stat tiles, banner, toast, toggle switch, segmented control."""
from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from PySide6.QtCore import Property, QEasingCurve, QPoint, QPropertyAnimation, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .. import icons, theme


def plain_label(text: str = "", parent: QWidget | None = None) -> QLabel:
    """QLabel that never interprets its text as HTML (for anything holding user-controlled strings:
    preset / layout / power plan / process names, error messages)."""
    label = QLabel(parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    return label


def message_box(icon: QMessageBox.Icon, title: str, text: str, buttons: QMessageBox.StandardButton,
                parent: QWidget | None = None,
                default: QMessageBox.StandardButton = QMessageBox.StandardButton.NoButton) -> QMessageBox:
    """QMessageBox showing `text` literally (the static helpers auto-detect rich text)."""
    box = QMessageBox(icon, title, text, buttons, parent)
    box.setTextFormat(Qt.TextFormat.PlainText)
    if default != QMessageBox.StandardButton.NoButton:
        box.setDefaultButton(default)
    return box


def set_text(label: QLabel, text: str) -> None:
    """setText only when the text really changed (avoids relayout + repaint every tick)."""
    if label.text() != text:
        label.setText(text)


class Card(QFrame):
    """Rounded surface with an optional title row."""

    def __init__(self, title: str | None = None, parent: QWidget | None = None, *, margins: int = 16,
                 spacing: int = 10) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(margins, margins - 2, margins, margins)
        self.body.setSpacing(spacing)
        self.title_label: QLabel | None = None
        if title:
            self.header = QHBoxLayout()
            self.header.setSpacing(8)
            self.title_label = plain_label(title)   # may be replaced by the GPU name
            self.title_label.setObjectName("CardTitle")
            self.header.addWidget(self.title_label)
            self.header.addStretch(1)
            self.body.addLayout(self.header)


class StatTile(QWidget):
    """Label over a value; value updates are no-ops when the text is unchanged."""

    def __init__(self, label: str, value: str = "–", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(2)
        self.label = QLabel(label)
        self.label.setObjectName("StatLabel")
        self.value = plain_label(value)   # may show a process name
        self.value.setObjectName("StatValue")
        self.value.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
        lay.addWidget(self.label)
        lay.addWidget(self.value)

    def set_value(self, text: str) -> None:
        set_text(self.value, text)


class Banner(QFrame):
    """Inline explanation strip (e.g. read-only backend). Optional action button."""

    action_clicked = Signal()

    def __init__(self, text: str = "", action: str | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Banner")
        lay = QHBoxLayout(self)
        lay.setContentsMargins(12, 9, 12, 9)
        lay.setSpacing(10)
        ic = QLabel()
        ic.setPixmap(icons.pixmap("lock", "#f8d58e", 18))
        lay.addWidget(ic, 0, Qt.AlignmentFlag.AlignTop)
        self.text = plain_label(text)   # may include error text
        self.text.setWordWrap(True)
        lay.addWidget(self.text, 1)
        self.button: QPushButton | None = None
        if action:
            self.button = QPushButton(action)
            self.button.clicked.connect(self.action_clicked)
            lay.addWidget(self.button, 0)

    def set_text(self, text: str) -> None:
        set_text(self.text, text)


class Toast(QFrame):
    """Non-blocking notification anchored to the bottom-right of its parent. One instance is reused."""

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self.setObjectName("Toast")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 10, 14, 10)
        lay.setSpacing(10)
        self._icon = QLabel()
        lay.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignTop)
        self.label = plain_label()   # messages include preset / layout / plan names and error text
        self.label.setWordWrap(True)
        self.label.setMaximumWidth(380)
        lay.addWidget(self.label, 1)
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(24)
        shadow.setOffset(0, 4)
        shadow.setColor(QColor(0, 0, 0, 160))
        self.setGraphicsEffect(shadow)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def show_message(self, text: str, kind: str = "error", ms: int = 5000) -> None:
        if self.property("kind") != kind:
            self.setProperty("kind", kind)
            self.style().unpolish(self)
            self.style().polish(self)
        self._icon.setPixmap(icons.pixmap("warning" if kind == "error" else "plug",
                                          theme.CRITICAL if kind == "error" else theme.GOOD, 18))
        self.label.setText(text)
        self.adjustSize()
        self.reposition()
        self.show()
        self.raise_()
        self._timer.start(ms)

    def reposition(self) -> None:
        p = self.parentWidget()
        if p is None:
            return
        self.move(QPoint(max(8, p.width() - self.width() - 20), max(8, p.height() - self.height() - 20)))

    def mousePressEvent(self, event: Any) -> None:  # click to dismiss
        self.hide()


class ToggleSwitch(QAbstractButton):
    """iOS-style switch. Checkable QAbstractButton, so `toggled`/`setChecked` work as usual."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self._pos = 0.0
        self._anim = QPropertyAnimation(self, b"knob", self)
        self._anim.setDuration(140)
        self._anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.toggled.connect(self._animate)
        self._on = QBrush(QColor(theme.ACCENT))
        self._off = QBrush(QColor(theme.BORDER))
        self._disabled = QBrush(QColor(theme.CARD_HOVER))
        self._knob = QBrush(QColor("#ffffff"))
        self._knob_off = QBrush(QColor(theme.MUTED))

    def sizeHint(self) -> QSize:
        return QSize(44, 24)

    def _get_knob(self) -> float:
        return self._pos

    def _set_knob(self, v: float) -> None:
        self._pos = v
        self.update()

    knob = Property(float, _get_knob, _set_knob)

    def _animate(self, checked: bool) -> None:
        self._anim.stop()
        if not self.isVisible():
            self._pos = 1.0 if checked else 0.0
            self.update()
            return
        self._anim.setStartValue(self._pos)
        self._anim.setEndValue(1.0 if checked else 0.0)
        self._anim.start()

    def setChecked(self, checked: bool) -> None:  # noqa: N802 - Qt API
        super().setChecked(checked)
        if not self._anim.state() == QPropertyAnimation.State.Running:
            self._pos = 1.0 if self.isChecked() else 0.0
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        r = QRectF(0, 0, 44, 24)
        if not self.isEnabled():
            p.setBrush(self._disabled)
        else:
            p.setBrush(self._on if self.isChecked() else self._off)
        p.drawRoundedRect(r, 12, 12)
        x = 3 + self._pos * 20
        p.setBrush(self._knob if self.isEnabled() else self._knob_off)
        p.drawEllipse(QRectF(x, 3, 18, 18))

    def hitButton(self, pos: QPoint) -> bool:  # noqa: N802
        return self.rect().contains(pos)


class Segmented(QWidget):
    """Row of exclusive checkable buttons. Emits `selected(value)` on user clicks only."""

    selected = Signal(object)

    def __init__(self, options: Sequence[tuple[object, str]], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[object, QPushButton] = {}
        for value, text in options:
            b = QPushButton(text)
            b.setObjectName("Segment")
            b.setCheckable(True)
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, v=value: self.selected.emit(v))
            self.group.addButton(b)
            self.buttons[value] = b
            lay.addWidget(b)
        lay.addStretch(1)

    def set_value(self, value: object) -> None:
        b = self.buttons.get(value)
        if b is not None and not b.isChecked():
            b.setChecked(True)
        elif b is None:
            checked = self.group.checkedButton()
            if checked is not None:
                self.group.setExclusive(False)
                checked.setChecked(False)
                self.group.setExclusive(True)

    def value(self) -> object | None:
        for v, b in self.buttons.items():
            if b.isChecked():
                return v
        return None


def row(label: str, widget: QWidget, hint: str | None = None) -> QWidget:
    """A settings-style row: title (+ muted hint) on the left, control on the right."""
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 4, 0, 4)
    lay.setSpacing(12)
    text = QVBoxLayout()
    text.setSpacing(1)
    t = QLabel(label)
    text.addWidget(t)
    if hint:
        h = QLabel(hint)
        h.setObjectName("Muted")
        h.setWordWrap(True)
        text.addWidget(h)
    lay.addLayout(text, 1)
    lay.addWidget(widget, 0, Qt.AlignmentFlag.AlignVCenter)
    return w


def pen(color: str | QColor, width: float = 1.0, style: Qt.PenStyle = Qt.PenStyle.SolidLine,
        cap: Qt.PenCapStyle = Qt.PenCapStyle.RoundCap) -> QPen:
    p = QPen(QColor(color) if isinstance(color, str) else color, width, style, cap, Qt.PenJoinStyle.RoundJoin)
    p.setCosmetic(False)
    return p
