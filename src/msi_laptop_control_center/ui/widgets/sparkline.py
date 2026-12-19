"""Live line graph over `telemetry.History` (last ~120 s of wall-clock time).

Samples are placed by their timestamp, not their index: while the window is hidden the poller
runs at 5 s, so the history is not evenly spaced and an index axis would mislabel "last 2 min".

The grid/axis layer is cached in a pixmap and only rebuilt on resize or when the y-range changes.
Per paint: one `History.series()` read per series (a 120-float list), one polyline + one fill
per series. Hovering shows a crosshair with the values at that sample.
"""
from __future__ import annotations

import bisect
import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
    QResizeEvent,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from ...telemetry import History
from .. import theme

#: Consecutive samples further apart than this are not joined by a line (suspend, sleep, stall).
GAP_S = 25.0


@dataclass(frozen=True)
class Series:
    key: str            # History metric key
    label: str
    color: str


class LiveGraph(QWidget):
    def __init__(
        self,
        history_getter: Callable[[], History],
        series: Sequence[Series],
        *,
        y_min: float = 0.0,
        y_max: float | None = None,     # None => auto (nice-rounded max of the visible data)
        fmt: Callable[[float | None], str] = lambda v: "–" if v is None else f"{v:.0f}",
        axis_fmt: Callable[[float], str] | None = None,
        window_s: float = 120.0,
        y_max_floor: float | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(140)
        self.setMouseTracking(True)
        self._history = history_getter
        self._series = tuple(series)
        self._y_min = y_min
        self._y_fixed = y_max
        # Auto range never shrinks below this top (no data / flat data still gets a sensible axis).
        self._y_floor = y_max_floor if y_max_floor is not None else y_min + 4.0
        self._y_max = y_max if y_max is not None else self._y_floor
        self._fmt = fmt
        self._axis_fmt = axis_fmt or (lambda v: f"{v:.0f}")
        self._static: QPixmap | None = None
        self._plot = QRectF()
        self._hover_x: float | None = None
        self._font = QFont(theme.FONT_FAMILY)
        self._font.setPixelSize(11)
        self._fm = QFontMetrics(self._font)
        # Bevel joins: the raster stroker is ~40 % faster than with round joins and the difference
        # is invisible on a 2 px line.
        self._lines = [QPen(QColor(s.color), 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                            Qt.PenJoinStyle.BevelJoin) for s in self._series]
        self._dots = [QBrush(QColor(s.color)) for s in self._series]
        self._fills: list[QBrush] = []
        self._text = QColor(theme.TEXT)
        self._muted = QColor(theme.MUTED)
        self._cross = QPen(QColor(theme.FAINT), 1.0, Qt.PenStyle.DashLine)
        self._tip_bg = QBrush(QColor(theme.CARD_HOVER))
        self._tip_border = QPen(QColor(theme.BORDER), 1.0)
        self._ring = QPen(QColor(theme.CARD), 2.0)
        self._legend_h = 20
        self._window_s = float(window_s)   # x axis spans this many seconds of wall-clock time
        self._geom: tuple[list[float], list[float], int, bool] = ([], [], 0, False)

    def sizeHint(self) -> QSize:
        return QSize(420, 180)

    def set_formatters(self, fmt: Callable[[float | None], str], axis_fmt: Callable[[float], str]) -> None:
        self._fmt, self._axis_fmt = fmt, axis_fmt
        self._static = None
        self.update()

    # ------------------------------------------------------------------ geometry & static layer
    def resizeEvent(self, event: QResizeEvent) -> None:
        self._static = None
        super().resizeEvent(event)

    def _build_static(self) -> QPixmap:
        w, h = self.width(), self.height()
        left = self._fm.horizontalAdvance("8888") + 8
        self._plot = QRectF(left, self._legend_h + 8, max(10, w - left - 6), max(10, h - self._legend_h - 14))
        self._fills = []
        for s in self._series:
            g = QLinearGradient(0, self._plot.top(), 0, self._plot.bottom())
            c = QColor(s.color)
            c.setAlpha(60)
            g.setColorAt(0.0, c)
            c2 = QColor(s.color)
            c2.setAlpha(0)
            g.setColorAt(1.0, c2)
            self._fills.append(QBrush(g))
        dpr = self.devicePixelRatioF()
        px = QPixmap(int(w * dpr), int(h * dpr))
        px.setDevicePixelRatio(dpr)
        px.fill(Qt.GlobalColor.transparent)
        p = QPainter(px)
        p.setFont(self._font)
        grid = QPen(QColor(theme.GRID), 1.0)
        for i, text in enumerate(self.axis_labels()):
            y = self._plot.top() + self._plot.height() * i / 4
            p.setPen(grid)
            p.drawLine(QPointF(self._plot.left(), y), QPointF(self._plot.right(), y))
            if text:
                p.setPen(self._muted)
                p.drawText(QRectF(0, y - 8, left - 6, 16),
                           Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, text)
        p.end()
        return px

    def axis_labels(self) -> list[str]:
        """Five grid labels, top to bottom; a label equal to the one above it is left blank."""
        out: list[str] = []
        prev = None
        for i in range(5):
            text = self._axis_fmt(self._y_max - (self._y_max - self._y_min) * i / 4)
            out.append("" if text == prev else text)
            prev = text
        return out

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _nice_ceiling(v: float) -> float:
        if v <= 0:
            return 1.0
        exp = 10 ** math.floor(math.log10(v))
        for m in (1, 2, 4, 6, 8, 10):  # /4 grid lines stay round
            if v <= m * exp:
                return m * exp
        return 10 * exp

    def _auto_range(self, data: list[list[float]]) -> None:
        if self._y_fixed is not None:
            return
        top = 0.0
        for arr in data:
            for v in arr:
                if v == v and v > top:  # NaN-safe
                    top = v
        new = max(self._nice_ceiling(top * 1.1) if top > self._y_min else 0.0, self._y_floor)
        if new != self._y_max:
            self._y_max = new
            self._static = None

    # ------------------------------------------------------------------ painting
    def _x_positions(self, times: list[float], cap: int) -> tuple[list[float], int, bool]:
        """x for every sample, index of the first sample inside the time window, and whether the
        x axis is real time (samples are not evenly spaced: the poller slows to 5 s while hidden).

        Falls back to even spacing when the timestamps are unusable (tests, clock jumps backwards)."""
        plot = self._plot
        n = len(times)
        right = plot.right()
        if n == 0:
            return [], 0, False
        t_last, t_first = times[-1], times[0]
        if n == 1 or (t_last == t_last and t_first == t_first and t_last > t_first):
            k = plot.width() / self._window_s
            xs = [right - (t_last - t) * k for t in times]
            first = max(0, bisect.bisect_left(times, t_last - self._window_s) - 1)  # one point past the edge
            return xs, first, True
        dx = plot.width() / max(1, cap - 1)
        x0 = right - (n - 1) * dx
        return [x0 + i * dx for i in range(n)], 0, False

    @staticmethod
    def _runs(arr: list[float], first: int, cuts: list[int]) -> list[tuple[int, int]]:
        """[start, end) index ranges of NaN-free samples from `first` on; a run also ends before
        every index in `cuts` (a time gap between that sample and the one before it)."""
        n = len(arr)
        if first >= n:
            return []
        nans = [i for i in range(first, n) if arr[i] != arr[i]]
        if not nans and not cuts:
            return [(first, n)]          # the usual case: one unbroken line
        # (index, is_nan): a cut ends the run before i and starts a new one at i; a NaN sample is skipped.
        events = sorted([(i, False) for i in cuts if i < n] + [(i, True) for i in nans])
        runs: list[tuple[int, int]] = []
        start = first
        for i, is_nan in events:
            if i > start:
                runs.append((start, i))
            if is_nan:
                start = i + 1
            elif i > start:
                start = i
        if start < n:
            runs.append((start, n))
        return runs

    def paintEvent(self, event: QPaintEvent) -> None:
        hist = self._history()
        data = [hist.series(s.key) for s in self._series]
        times = hist.timestamps()
        self._auto_range(data)
        if self._static is None or self._static.devicePixelRatio() != self.devicePixelRatioF():
            self._static = self._build_static()  # also after moving to a screen with another scale
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.drawPixmap(0, 0, self._static)
        plot = self._plot
        xs, first, timed = self._x_positions(times, hist.capacity)
        self._geom = (xs, times, first, timed)
        span = (self._y_max - self._y_min) or 1.0
        bottom = plot.bottom()

        # Hot path (2 series x 2 graphs per snapshot): one list of QPointF per NaN-free run, drawn
        # as a polygon (fill) + polyline, with the y mapping inlined instead of a call per sample.
        # A run also ends at a time gap (app suspended, machine asleep) so no line bridges it.
        y_lo, y_hi, k = self._y_min, self._y_max, plot.height() / span
        no_pen, no_brush = Qt.PenStyle.NoPen, Qt.BrushStyle.NoBrush
        # Time gaps are the same for every series: find them once (none on an even-spaced axis).
        cuts = ([i for i in range(first + 1, len(times)) if times[i] - times[i - 1] > GAP_S]
                if timed else [])
        p.save()
        p.setClipRect(plot.adjusted(-2, -2, 2, 2))
        for idx, arr in enumerate(data):
            runs = self._runs(arr, first, cuts)
            if not runs:
                continue
            fill, line = self._fills[idx], self._lines[idx]
            for start, end in runs:
                sx = xs[start:end]
                ys = [bottom - ((y_lo if v < y_lo else y_hi if v > y_hi else v) - y_lo) * k for v in arr[start:end]]
                m = end - start
                if m > 2:
                    # Drop the inner points of flat stretches (integer temps, idle fans): A-B-C on one
                    # horizontal line draws exactly like A-C, with far fewer vertices to stroke.
                    keep = [j for j in range(1, m - 1)
                            if not (ys[j - 1] == ys[j] == ys[j + 1] and sx[j - 1] <= sx[j] <= sx[j + 1])]
                    if len(keep) < m - 2:
                        pts = [QPointF(sx[0], ys[0]), *[QPointF(sx[j], ys[j]) for j in keep],
                               QPointF(sx[-1], ys[-1])]
                    else:
                        pts = [QPointF(x, y) for x, y in zip(sx, ys)]
                else:
                    pts = [QPointF(x, y) for x, y in zip(sx, ys)]
                p.setPen(no_pen)
                p.setBrush(fill)
                p.drawPolygon([*pts, QPointF(sx[-1], bottom), QPointF(sx[0], bottom)])
                p.setBrush(no_brush)
                p.setPen(line)
                if m > 1:
                    p.drawPolyline(pts)
                else:
                    p.drawPoint(pts[0])
        p.restore()

        # legend: dot + label + latest value (text in text ink, identity in the dot)
        p.setFont(self._font)
        x = plot.left()
        for idx, s in enumerate(self._series):
            arr = data[idx]
            latest = arr[-1] if arr and arr[-1] == arr[-1] else None
            text = f"{s.label}  {self._fmt(latest)}"
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self._dots[idx])
            p.drawEllipse(QRectF(x, 6, 8, 8))
            p.setPen(self._text)
            p.drawText(QPointF(x + 13, 14), text)
            x += 13 + self._fm.horizontalAdvance(text) + 18

        if self._hover_x is not None and data and data[0]:
            span_ = span
            self._paint_hover(p, data, lambda v: bottom - (min(max(v, y_lo), y_hi) - y_lo) / span_ * plot.height())

    def _paint_hover(self, p: QPainter, data: list[list[float]], y_of: Callable[[float], float]) -> None:
        xs, times, first, timed = self._geom
        n = len(xs)
        if n == 0 or self._hover_x is None:
            return
        j = bisect.bisect_left(xs, self._hover_x, lo=first)   # xs is ascending
        cands = [i for i in (j - 1, j) if first <= i < n]
        if not cands:
            return
        i = min(cands, key=lambda m: abs(xs[m] - self._hover_x))
        x = xs[i]
        plot = self._plot
        if x < plot.left() - 1:
            return
        p.setPen(self._cross)
        p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
        lines = []
        for idx, s in enumerate(self._series):
            v = data[idx][i]
            if v == v:
                p.setPen(self._ring)
                p.setBrush(self._dots[idx])
                p.drawEllipse(QPointF(x, y_of(v)), 4.5, 4.5)
            lines.append(f"{s.label}: {self._fmt(v if v == v else None)}")
        if timed:
            age = times[-1] - times[i]
            lines.append(f"{age:.0f} s ago" if age >= 0.5 else "now")
        else:
            age_n = n - 1 - i
            lines.append(f"{age_n} samples ago" if age_n else "now")
        w = max(self._fm.horizontalAdvance(t) for t in lines) + 16
        h = len(lines) * 16 + 10
        tx = x + 10 if x + 10 + w < plot.right() else x - 10 - w
        box = QRectF(tx, plot.top() + 4, w, h)
        p.setPen(self._tip_border)
        p.setBrush(self._tip_bg)
        p.drawRoundedRect(box, 6, 6)
        p.setPen(self._text)
        for k, t in enumerate(lines):
            p.drawText(QPointF(box.left() + 8, box.top() + 18 + k * 16), t)

    # ------------------------------------------------------------------ hover
    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        x = event.position().x()
        self._hover_x = x if self._plot.left() <= x <= self._plot.right() else None
        self.update()

    def leaveEvent(self, event: object) -> None:
        self._hover_x = None
        self.update()
