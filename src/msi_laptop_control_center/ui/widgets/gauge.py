"""Circular 270-degree gauge.

The static layer (track arc, tick marks, title) is rendered once into a pixmap per size; each
paint only draws the value arc and two strings. `set_value` is a no-op (no update()) when the
displayed text and the arc position (quantised to 0.5 degree) are unchanged.
"""
from __future__ import annotations

import math
from collections.abc import Callable

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPaintEvent, QPen, QPixmap, QResizeEvent
from PySide6.QtWidgets import QSizePolicy, QWidget

from .. import theme

_START_DEG = 225.0
_SPAN_DEG = 270.0


#: Largest dial diameter in px (height cap; the width keeps stretching).
MAX_SIDE_PX = 250

class CircularGauge(QWidget):
    def __init__(
        self,
        title: str,
        minimum: float,
        maximum: float,
        color: str | Callable[[float | None], str] = theme.ACCENT,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(150, 150)
        # Cap the height: on a maximised/full-screen window the gauges would otherwise grow to
        # ~380 px and push the graphs and stats down. The width still stretches (dial stays centred).
        self.setMaximumHeight(MAX_SIDE_PX)
        self._title = title
        self._min, self._max = float(minimum), float(maximum)
        self._color = color
        self._value: float | None = None
        self._text = "–"
        self._sub = ""
        self._q = -1                     # quantised arc span (half-degrees) last painted
        self._static: QPixmap | None = None
        self._pens: dict[str, QPen] = {}
        self._value_font = QFont(theme.FONT_FAMILY)
        self._value_font.setBold(True)
        self._sub_font = QFont(theme.FONT_FAMILY)
        self._title_font = QFont(theme.FONT_FAMILY)
        self._title_font.setWeight(QFont.Weight.DemiBold)
        self._text_color = QColor(theme.TEXT)
        self._muted = QColor(theme.MUTED)
        self._arc_rect = QRectF()
        self._thickness = 10.0

    def sizeHint(self) -> QSize:
        return QSize(190, 190)

    def hasHeightForWidth(self) -> bool:  # noqa: N802
        return True

    def heightForWidth(self, w: int) -> int:  # noqa: N802
        return w

    # ------------------------------------------------------------------ data
    def set_range(self, minimum: float, maximum: float) -> None:
        if (minimum, maximum) != (self._min, self._max):
            self._min, self._max = float(minimum), float(maximum)
            self._q = -1
            self.update()

    def set_value(self, value: float | None, text: str, sub: str = "") -> bool:
        """Returns True when a repaint was scheduled."""
        q = self._quantise(value)
        if q == self._q and text == self._text and sub == self._sub:
            return False
        self._value, self._text, self._sub, self._q = value, text, sub, q
        self.update()
        return True

    def value(self) -> float | None:
        return self._value

    def text(self) -> str:
        return self._text

    def _quantise(self, value: float | None) -> int:
        if value is None or math.isnan(value):
            return -2
        frac = (value - self._min) / (self._max - self._min) if self._max > self._min else 0.0
        frac = min(1.0, max(0.0, frac))
        return int(round(frac * _SPAN_DEG * 2))

    def _color_for(self, value: float | None) -> str:
        return self._color(value) if callable(self._color) else self._color

    def _pen(self, color: str) -> QPen:
        p = self._pens.get(color)
        if p is None:
            p = QPen(QColor(color), self._thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            self._pens[color] = p
        return p

    # ------------------------------------------------------------------ painting
    def resizeEvent(self, event: QResizeEvent) -> None:
        self._static = None
        self._pens.clear()
        super().resizeEvent(event)

    def _layout(self) -> None:
        side = min(self.width(), self.height())
        self._thickness = max(6.0, side * 0.065)
        pad = self._thickness / 2 + 4
        x = (self.width() - side) / 2
        y = (self.height() - side) / 2
        self._arc_rect = QRectF(x + pad, y + pad, side - 2 * pad, side - 2 * pad)
        self._value_font.setPixelSize(max(12, int(side * 0.17)))
        self._sub_font.setPixelSize(max(9, int(side * 0.07)))
        self._title_font.setPixelSize(max(10, int(side * 0.075)))

    def _build_static(self) -> QPixmap:
        self._layout()
        dpr = self.devicePixelRatioF()
        px = QPixmap(int(self.width() * dpr), int(self.height() * dpr))
        px.setDevicePixelRatio(dpr)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = QPen(QColor(theme.GRID), self._thickness, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(track)
        p.drawArc(self._arc_rect, int(_START_DEG * 16), int(-_SPAN_DEG * 16))
        # ticks every 10 % of the range, inside the track
        r_out = self._arc_rect.width() / 2 - self._thickness * 0.9
        r_in = r_out - max(3.0, self._thickness * 0.45)
        c = self._arc_rect.center()
        tick = QPen(QColor(theme.FAINT), 1.2)
        p.setPen(tick)
        for i in range(11):
            a = math.radians(_START_DEG - _SPAN_DEG * i / 10)
            ca, sa = math.cos(a), -math.sin(a)
            p.drawLine(c.x() + ca * r_in, c.y() + sa * r_in, c.x() + ca * r_out, c.y() + sa * r_out)
        # title in the open bottom of the ring
        p.setFont(self._title_font)
        p.setPen(self._muted)
        tr = QRectF(self._arc_rect.left(), self._arc_rect.bottom() - self._arc_rect.height() * 0.2,
                    self._arc_rect.width(), self._arc_rect.height() * 0.2)
        p.drawText(tr, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter, self._title)
        p.end()
        return px

    def paintEvent(self, event: QPaintEvent) -> None:
        if self._static is None or self._static.devicePixelRatio() != self.devicePixelRatioF():
            self._static = self._build_static()  # also after moving to a screen with another scale
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.drawPixmap(0, 0, self._static)
        if self._q > 0:
            p.setPen(self._pen(self._color_for(self._value)))
            p.drawArc(self._arc_rect, int(_START_DEG * 16), int(-self._q / 2 * 16))
        r = self._arc_rect
        p.setFont(self._value_font)
        p.setPen(self._text_color)
        vr = QRectF(r.left(), r.top() + r.height() * 0.30, r.width(), r.height() * 0.30)
        p.drawText(vr, Qt.AlignmentFlag.AlignCenter, self._text)
        if self._sub:
            p.setFont(self._sub_font)
            p.setPen(self._muted)
            sr = QRectF(r.left(), r.top() + r.height() * 0.58, r.width(), r.height() * 0.12)
            p.drawText(sr, Qt.AlignmentFlag.AlignCenter, self._sub)
