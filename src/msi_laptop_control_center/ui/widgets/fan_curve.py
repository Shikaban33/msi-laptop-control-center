"""Interactive fan-curve editor.

Points are integer (temp C, duty %) pairs. Dragging snaps to integers and keeps the curve valid
in shape: temperatures stay strictly increasing (a point cannot pass its neighbours) and speeds
never decrease (raising a point lifts later points, lowering it lowers earlier ones). The first
point's temperature is fixed (the EC applies it "below the first threshold"). Range/safety rules
(e.g. >= 70 % at >= 85 C) are *not* forced while dragging; the page validates with hw.safety and
shows errors inline.

The curve is drawn as steps, which is how the EC applies it (speed of the highest threshold
reached, no interpolation). A live marker shows the current temperature and fan duty.

Also usable from the keyboard: Tab focuses, Left/Right select a point, Up/Down/Shift+Left/Right
move it.
"""
from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from ...hw import safety
from ...hw.base import FanCurvePoint
from .. import fmt, theme

_HIT_PX = 14.0


class FanCurveEditor(QWidget):
    changed = Signal()            # user edit (drag, key, move_point); not emitted by set_points

    def __init__(self, title: str, color: str = theme.CPU, max_pct: int = 100,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumSize(320, 240)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(f"{title} fan curve")
        self._title = title
        self._color = QColor(color)
        self._max_pct = max_pct
        self._t_min, self._t_max = safety.TEMP_MIN_C, safety.TEMP_MAX_C
        self._pts: list[list[int]] = []
        self._lock_first_temp = True
        self._editable = True
        self._drag: int | None = None
        self._hover: int | None = None
        self._selected: int | None = None
        self._live_t: int | None = None
        self._live_s: int | None = None
        self._unit = "C"
        self._static: QPixmap | None = None
        self._plot = QRectF()
        # cached curve geometry (step line, fill, point positions), keyed by points + plot geometry
        self._geom_key: tuple | None = None
        self._geom: tuple[QPainterPath, QPainterPath, list[QPointF]] | None = None
        # cached paint objects
        self._font = QFont(theme.FONT_FAMILY)
        self._font.setPixelSize(11)
        self._fm = QFontMetrics(self._font)
        self._bold = QFont(self._font)
        self._bold.setBold(True)
        self._line = QPen(self._color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                          Qt.PenJoinStyle.RoundJoin)
        self._fill = QBrush()
        self._pt_brush = QBrush(self._color)
        self._pt_ring = QPen(QColor(theme.CARD), 2.0)
        self._sel_ring = QPen(QColor("#ffffff"), 2.0)
        self._live_pen = QPen(QColor(theme.TEXT), 1.0, Qt.PenStyle.DashLine)
        self._live_brush = QBrush(QColor(theme.TEXT))
        self._text = QColor(theme.TEXT)
        self._muted = QColor(theme.MUTED)
        self._tip_bg = QBrush(QColor(theme.CARD_HOVER))
        self._tip_border = QPen(QColor(theme.BORDER), 1.0)
        self._disabled_line = QPen(QColor(theme.FAINT), 2.0)
        self._disabled_brush = QBrush(QColor(theme.FAINT))
        self._bold_fm = QFontMetrics(self._bold)

    def sizeHint(self) -> QSize:
        return QSize(460, 300)

    # ------------------------------------------------------------------ public API
    def set_points(self, points: Sequence[FanCurvePoint]) -> None:
        new = [[int(p.temp_c), int(p.speed_pct)] for p in points]
        if new != self._pts:
            self._pts = new
            if self._selected is not None and self._selected >= len(new):
                self._selected = None
            self.update()

    def points(self) -> tuple[FanCurvePoint, ...]:
        return tuple(FanCurvePoint(t, s) for t, s in self._pts)

    def set_max_pct(self, max_pct: int) -> None:
        if max_pct != self._max_pct:
            self._max_pct = max_pct
            self._static = None
            self.update()

    def set_editable(self, editable: bool) -> None:
        if editable != self._editable:
            self._editable = editable
            self._drag = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()

    def is_editable(self) -> bool:
        return self._editable

    def set_temp_unit(self, unit: str) -> None:
        if unit != self._unit:
            self._unit = unit
            self._static = None
            self.update()

    def set_live(self, temp_c: float | None, duty_pct: float | None) -> None:
        t = None if temp_c is None else int(round(temp_c))
        s = None if duty_pct is None else int(round(duty_pct))
        if (t, s) != (self._live_t, self._live_s):
            self._live_t, self._live_s = t, s
            self.update()

    def live(self) -> tuple[int | None, int | None]:
        return self._live_t, self._live_s

    def move_point(self, index: int, temp_c: float, speed_pct: float) -> bool:
        """Move a point with snapping and shape constraints. Emits `changed` if anything moved."""
        if not 0 <= index < len(self._pts):
            return False
        pts = self._pts
        t = int(round(temp_c))
        s = int(round(speed_pct))
        if index == 0 and self._lock_first_temp:
            t = pts[0][0]
        else:
            lo = pts[index - 1][0] + 1 if index > 0 else self._t_min
            hi = pts[index + 1][0] - 1 if index + 1 < len(pts) else self._t_max
            t = max(lo, min(hi, max(self._t_min, min(self._t_max, t))))
        s = max(0, min(self._max_pct, s))
        before = [p[:] for p in pts]
        pts[index] = [t, s]
        for j in range(index + 1, len(pts)):
            if pts[j][1] < s:
                pts[j][1] = s
        for j in range(index):
            if pts[j][1] > s:
                pts[j][1] = s
        if pts == before:
            return False
        self.update()
        self.changed.emit()
        return True

    def point_pos(self, index: int) -> QPointF:
        """Widget coordinates of a point (used by tests to simulate mouse drags)."""
        self._ensure_static()
        t, s = self._pts[index]
        return self._map(t, s)

    def data_at(self, pos: QPointF) -> tuple[float, float]:
        self._ensure_static()
        return self._unmap(pos)

    # ------------------------------------------------------------------ geometry
    def _map(self, t: float, s: float) -> QPointF:
        r = self._plot
        x = r.left() + (t - self._t_min) / (self._t_max - self._t_min) * r.width()
        y = r.bottom() - s / max(1, self._max_pct) * r.height()
        return QPointF(x, y)

    def _unmap(self, pos: QPointF) -> tuple[float, float]:
        r = self._plot
        t = self._t_min + (pos.x() - r.left()) / max(1.0, r.width()) * (self._t_max - self._t_min)
        s = (r.bottom() - pos.y()) / max(1.0, r.height()) * self._max_pct
        return t, s

    def _hit(self, pos: QPointF) -> int | None:
        best, best_d = None, _HIT_PX * _HIT_PX
        if not self._pts:
            return best
        for i, q in enumerate(self._curve_geometry()[2]):   # cached point positions (mouse moves are frequent)
            d = (q.x() - pos.x()) ** 2 + (q.y() - pos.y()) ** 2
            if d <= best_d:
                best, best_d = i, d
        return best

    def resizeEvent(self, event: QResizeEvent) -> None:
        self._static = None
        super().resizeEvent(event)

    def _ensure_static(self) -> None:
        if self._static is None or self._static.devicePixelRatio() != self.devicePixelRatioF():
            self._static = self._build_static()  # also after moving to a screen with another scale

    def _build_static(self) -> QPixmap:
        w, h = self.width(), self.height()
        left = self._fm.horizontalAdvance("100%") + 12
        self._plot = QRectF(left, 30, max(10, w - left - 14), max(10, h - 30 - 34))
        r = self._plot
        g = QLinearGradient(0, r.top(), 0, r.bottom())
        c1 = QColor(self._color)
        c1.setAlpha(70)
        c2 = QColor(self._color)
        c2.setAlpha(8)
        g.setColorAt(0, c1)
        g.setColorAt(1, c2)
        self._fill = QBrush(g)

        dpr = self.devicePixelRatioF()
        px = QPixmap(int(w * dpr), int(h * dpr))
        px.setDevicePixelRatio(dpr)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setFont(self._font)
        # high-temperature zone (safety floor applies)
        zone_l = self._map(safety.HIGH_TEMP_C, 0).x()
        zone = QColor(theme.WARNING)
        zone.setAlpha(18)
        p.fillRect(QRectF(zone_l, r.top(), r.right() - zone_l, r.height()), zone)
        floor_y = self._map(0, min(safety.HIGH_TEMP_MIN_PCT, self._max_pct)).y()
        zp = QPen(QColor(theme.WARNING), 1.0, Qt.PenStyle.DotLine)
        zone.setAlpha(110)
        zp.setColor(zone)
        p.setPen(zp)
        p.drawLine(QPointF(zone_l, floor_y), QPointF(r.right(), floor_y))
        p.drawLine(QPointF(zone_l, r.top()), QPointF(zone_l, r.bottom()))
        grid = QPen(QColor(theme.GRID), 1.0)
        for t in range(self._t_min, self._t_max + 1, 10):
            x = self._map(t, 0).x()
            p.setPen(grid)
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            p.setPen(self._muted)
            p.drawText(QRectF(x - 20, r.bottom() + 4, 40, 14), Qt.AlignmentFlag.AlignCenter,
                       fmt.temp(t, self._unit, suffix=False))
        step = 25 if self._max_pct > 100 else 20
        for s in range(0, self._max_pct + 1, step):
            y = self._map(0, s).y()
            p.setPen(grid)
            p.drawLine(QPointF(r.left(), y), QPointF(r.right(), y))
            p.setPen(self._muted)
            p.drawText(QRectF(0, y - 7, left - 6, 14), Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                       f"{s}%")
        p.drawText(QRectF(r.left(), r.bottom() + 18, r.width(), 14), Qt.AlignmentFlag.AlignCenter,
                   f"Temperature (°{self._unit})")
        p.setPen(self._text)
        p.setFont(self._bold)
        p.drawText(QPointF(r.left(), 18), self._title)
        p.end()
        return px

    def _curve_geometry(self) -> tuple[QPainterPath, QPainterPath, list[QPointF]]:
        """Step line, its fill and the point positions; rebuilt only when points or plot geometry change
        (live-marker/hover/focus repaints reuse them)."""
        pts = self._pts
        r = self._plot
        key = (tuple(map(tuple, pts)), r.left(), r.top(), r.width(), r.height(),
               self._t_min, self._t_max, self._max_pct)
        if key != self._geom_key or self._geom is None:
            positions = [self._map(t, s) for t, s in pts]
            # step path (EC semantics)
            line = QPainterPath()
            line.moveTo(self._map(self._t_min, pts[0][1]))
            for i, q in enumerate(positions):
                if i > 0:
                    prev_y = self._map(pts[i][0], pts[i - 1][1]).y()
                    line.lineTo(q.x(), prev_y)
                line.lineTo(q)
            line.lineTo(self._map(self._t_max, pts[-1][1]))
            fill = QPainterPath(line)
            fill.lineTo(r.right(), r.bottom())
            fill.lineTo(r.left(), r.bottom())
            fill.closeSubpath()
            self._geom = (line, fill, positions)
            self._geom_key = key
        return self._geom

    # ------------------------------------------------------------------ painting
    def paintEvent(self, event: QPaintEvent) -> None:
        self._ensure_static()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.drawPixmap(0, 0, self._static)
        r = self._plot
        pts = self._pts
        positions: list[QPointF] = []
        if pts:
            line, fill, positions = self._curve_geometry()
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._fill)
            p.drawPath(fill)
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(self._line if self._editable else self._disabled_line)
            p.drawPath(line)

        # live marker
        if self._live_t is not None:
            lt = max(self._t_min, min(self._t_max, self._live_t))
            x = self._map(lt, 0).x()
            p.setPen(self._live_pen)
            p.drawLine(QPointF(x, r.top()), QPointF(x, r.bottom()))
            label = f"now {fmt.temp(self._live_t, self._unit)}"
            if self._live_s is not None:
                q = self._map(lt, max(0, min(self._max_pct, self._live_s)))
                p.setPen(self._pt_ring)
                p.setBrush(self._live_brush)
                p.drawEllipse(q, 5, 5)
                label += f" · {self._live_s}%"
            p.setFont(self._font)
            p.setPen(self._muted)
            tw = self._fm.horizontalAdvance(label)
            tx = x + 6 if x + 6 + tw < r.right() else x - 6 - tw
            p.drawText(QPointF(tx, r.top() + 12), label)

        # points
        active = self._drag if self._drag is not None else self._selected
        focused = self.hasFocus()
        p.setBrush(self._pt_brush if self._editable else self._disabled_brush)
        for i, q in enumerate(positions):
            big = i == active or i == self._hover
            p.setPen(self._sel_ring if i == active and focused or i == self._drag else self._pt_ring)
            rad = 7.5 if big else 5.5
            p.drawEllipse(q, rad, rad)

        show = self._drag if self._drag is not None else self._hover
        if show is None and focused:
            show = self._selected
        if show is not None and show < len(pts):
            t, s = pts[show]
            q = positions[show]
            text = f"{fmt.temp(t, self._unit)} · {s}%"
            p.setFont(self._bold)
            w = self._bold_fm.horizontalAdvance(text) + 14
            box = QRectF(q.x() - w / 2, q.y() - 34, w, 22)
            if box.top() < 2:
                box.moveTop(q.y() + 12)
            box.moveLeft(max(r.left(), min(r.right() - w, box.left())))
            p.setPen(self._tip_border)
            p.setBrush(self._tip_bg)
            p.drawRoundedRect(box, 6, 6)
            p.setPen(self._text)
            p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)

    # ------------------------------------------------------------------ mouse
    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self._editable or event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        i = self._hit(event.position())
        if i is not None:
            self._drag = i
            self._selected = i
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._drag is not None:
            t, s = self._unmap(pos)
            self.move_point(self._drag, t, s)
            return
        if not self._editable:
            return
        h = self._hit(pos)
        if h != self._hover:
            self._hover = h
            self.setCursor(Qt.CursorShape.OpenHandCursor if h is not None else Qt.CursorShape.ArrowCursor)
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag is not None:
            self._drag = None
            self.setCursor(Qt.CursorShape.OpenHandCursor if self._hover is not None else Qt.CursorShape.ArrowCursor)
            self.update()

    def leaveEvent(self, event: object) -> None:
        if self._hover is not None:
            self._hover = None
            self.update()

    # ------------------------------------------------------------------ keyboard
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if not self._editable or not self._pts:
            return super().keyPressEvent(event)
        k = event.key()
        shift = bool(event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if self._selected is None:
            self._selected = 0
        i = self._selected
        t, s = self._pts[i]
        if k in (Qt.Key.Key_Left, Qt.Key.Key_Right) and not shift:
            self._selected = max(0, min(len(self._pts) - 1, i + (1 if k == Qt.Key.Key_Right else -1)))
            self.update()
        elif k in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            self.move_point(i, t + (1 if k == Qt.Key.Key_Right else -1), s)
        elif k in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            self.move_point(i, t, s + (1 if k == Qt.Key.Key_Up else -1))
        else:
            super().keyPressEvent(event)

    def focusInEvent(self, event: object) -> None:
        self.update()
        super().focusInEvent(event)  # type: ignore[arg-type]

    def focusOutEvent(self, event: object) -> None:
        self.update()
        super().focusOutEvent(event)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------------
# Presets

_PRESET_SPEEDS: dict[str, tuple[float, ...]] = {
    # duty at fractions 0, 1/(n-1), ... of the point list (interpolated for other point counts)
    "silent": (0, 30, 38, 46, 55, 70, 85),
    "balanced": (30, 40, 48, 56, 65, 78, 90),
    "aggressive": (40, 50, 60, 70, 80, 90, 100),
}
_PRESET_T_FIRST, _PRESET_T_LO, _PRESET_T_HI = 0, 50, 90


def _interp(anchors: tuple[float, ...], frac: float) -> float:
    pos = frac * (len(anchors) - 1)
    i = min(int(pos), len(anchors) - 2)
    return anchors[i] + (anchors[i + 1] - anchors[i]) * (pos - i)


def make_preset(name: str, n_points: int, max_pct: int = 100) -> tuple[FanCurvePoint, ...]:
    """Silent / Balanced / Aggressive curves for any point count; always pass hw.safety."""
    anchors = _PRESET_SPEEDS[name]
    if n_points <= 0:
        return ()
    if n_points == 1:
        return (FanCurvePoint(_PRESET_T_FIRST, min(max_pct, max(safety.HIGH_TEMP_MIN_PCT, int(anchors[-1])))),)
    floor = min(safety.HIGH_TEMP_MIN_PCT, max_pct)
    pts: list[FanCurvePoint] = []
    prev_s = 0
    for i in range(n_points):
        frac = i / (n_points - 1)
        if i == 0:
            t = _PRESET_T_FIRST
        else:
            t = round(_PRESET_T_LO + (_PRESET_T_HI - _PRESET_T_LO) * (i - 1) / max(1, n_points - 2))
        s = int(round(_interp(anchors, frac) * max_pct / 100))
        if t >= safety.HIGH_TEMP_C or i == n_points - 1:
            s = max(s, floor)
        s = max(prev_s, min(max_pct, s))
        prev_s = s
        pts.append(FanCurvePoint(int(t), s))
    # The EC steps: the point at or below HIGH_TEMP_C that is reached last is what runs at 85 C,
    # so it (and everything after it) must already meet the floor. hw.safety also requires that
    # without the last point (it may be ignored by the EC), so look for it before the last point.
    head = pts[:-1] if len(pts) >= 2 else pts
    gov = max((i for i, p in enumerate(head) if i == 0 or p.temp_c <= safety.HIGH_TEMP_C), default=0)
    return tuple(p if i < gov else FanCurvePoint(p.temp_c, max(p.speed_pct, floor)) for i, p in enumerate(pts))


PRESET_NAMES = ("silent", "balanced", "aggressive")
