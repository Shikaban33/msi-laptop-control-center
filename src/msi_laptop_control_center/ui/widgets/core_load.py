"""Per-logical-CPU load bars grouped into P-cores / E-cores (dashboard "Cores" card).

Painted directly; pens, brushes and fonts are created once, the bar layout is only recomputed on a
resize or topology change, and `set_loads()` repaints only when a rounded value changed.
"""
from __future__ import annotations

from collections.abc import Sequence

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QHelpEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QSizePolicy, QToolTip, QWidget

from ...cputune import CpuTopology, fallback_topology
from .. import theme

LABEL_H = 18
CORE_GAP = 4        # between bars of different cores
THREAD_GAP = 1      # between the threads of one core
GROUP_GAP = 14      # between the P-core and E-core groups


def load_color(pct: float) -> str:
    if pct >= 85:
        return theme.CRITICAL
    if pct >= 50:
        return theme.WARNING
    return theme.GOOD


class _Group:
    __slots__ = ("label", "bars", "x0", "x1")

    def __init__(self, label: str, bars: list[tuple[int, str]]) -> None:
        self.label = label
        self.bars = bars            # (logical cpu, description)
        self.x0 = 0.0
        self.x1 = 0.0


class CoreLoadView(QWidget):
    """One vertical bar per logical CPU. Threads of the same core are drawn next to each other."""

    def __init__(self, topology: CpuTopology | None = None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(110)
        self.setMouseTracking(False)
        self._topology = topology
        self._effective: CpuTopology | None = None
        self._loads: tuple[int, ...] = ()
        self._groups: list[_Group] = []
        self._rects: dict[int, QRectF] = {}   # logical cpu -> full-height bar rect
        self._layout_size = QSize()
        self._font = QFont(theme.FONT_FAMILY)
        self._font.setPixelSize(11)
        self._track = QBrush(QColor(theme.BORDER))
        self._brushes = {c: QBrush(QColor(c)) for c in (theme.GOOD, theme.WARNING, theme.CRITICAL)}
        self._text_pen = QPen(QColor(theme.MUTED))
        self.paint_count = 0

    # ------------------------------------------------------------------ data
    def set_topology(self, topology: CpuTopology | None) -> None:
        self._topology = topology
        self._effective = None
        self._relayout()

    def set_loads(self, values: Sequence[float]) -> bool:
        """New per-logical-CPU loads (psutil percpu order). Returns True if a repaint was scheduled."""
        loads = tuple(max(0, min(100, int(round(v)))) for v in values)
        if loads == self._loads:
            return False
        count_changed = len(loads) != len(self._loads)
        self._loads = loads
        if count_changed:
            self._effective = None
            self._relayout()
        self.update()
        return True

    @property
    def loads(self) -> tuple[int, ...]:
        return self._loads

    @property
    def groups(self) -> list[tuple[str, list[int]]]:
        """(label, logical cpus in drawing order) per group (tests, tooltips)."""
        self._ensure_layout()
        return [(g.label, [cpu for cpu, _ in g.bars]) for g in self._groups]

    def _topology_for_data(self) -> CpuTopology:
        n = len(self._loads)
        t = self._topology
        if t is not None and t.cores and (n == 0 or t.logical_count == n):
            return t
        return fallback_topology(n)

    def _ensure_layout(self) -> None:
        if self._effective is None or self._layout_size != self.size():
            self._relayout()

    def _relayout(self) -> None:
        topo = self._topology_for_data()
        self._effective = topo
        self._layout_size = self.size()
        groups: list[_Group] = []
        if topo.hybrid:
            parts = (("P-cores", topo.p_cores(), "P-core"), ("E-cores", topo.e_cores(), "E-core"))
        else:
            parts = (("Cores", topo.cores, "Core"),)
        for label, cores, kind in parts:
            bars: list[tuple[int, str]] = []
            for n, core in enumerate(cores, 1):
                for t, cpu in enumerate(core.logical, 1):
                    thread = f", thread {t}" if len(core.logical) > 1 else ""
                    bars.append((cpu, f"CPU {cpu} · {kind} {n}{thread}"))
            if bars:
                groups.append(_Group(label, bars))
        self._groups = groups
        # geometry: bars share the width; gaps between cores/threads/groups are fixed
        self._rects.clear()
        nbars = sum(len(g.bars) for g in groups)
        if nbars == 0:
            return
        core_gaps = sum(len({self._core_of(topo, cpu) for cpu, _ in g.bars}) - 1 for g in groups)
        thread_gaps = nbars - len(groups) - core_gaps
        fixed = core_gaps * CORE_GAP + thread_gaps * THREAD_GAP + (len(groups) - 1) * GROUP_GAP
        w = max(2.0, (self.width() - fixed) / nbars)
        h = max(10.0, self.height() - LABEL_H - 4)
        x = 0.0
        for gi, g in enumerate(groups):
            if gi:
                x += GROUP_GAP
            g.x0 = x
            prev_core = None
            for i, (cpu, _) in enumerate(g.bars):
                core = self._core_of(topo, cpu)
                if i:
                    x += THREAD_GAP if core == prev_core else CORE_GAP
                self._rects[cpu] = QRectF(x, 0, w, h)
                x += w
                prev_core = core
            g.x1 = x

    @staticmethod
    def _core_of(topo: CpuTopology, cpu: int) -> int:
        for c in topo.cores:
            if cpu in c.logical:
                return c.index
        return -1

    # ------------------------------------------------------------------ Qt
    def sizeHint(self) -> QSize:
        return QSize(320, 130)

    def resizeEvent(self, event: object) -> None:
        self._relayout()

    def paintEvent(self, event: QPaintEvent) -> None:
        self.paint_count += 1
        self._ensure_layout()
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        loads = self._loads
        for cpu, r in self._rects.items():
            p.setBrush(self._track)
            p.drawRoundedRect(r, 2, 2)
            if cpu < len(loads) and loads[cpu] > 0:
                v = loads[cpu]
                fh = max(2.0, r.height() * v / 100)
                p.setBrush(self._brushes[load_color(v)])
                p.drawRoundedRect(QRectF(r.x(), r.bottom() - fh, r.width(), fh), 2, 2)
        p.setFont(self._font)
        p.setPen(self._text_pen)
        y = self.height() - LABEL_H
        for g in self._groups:
            avg = self._group_avg(g)
            text = g.label if avg is None else f"{g.label} {avg:.0f}%"
            p.drawText(QRectF(g.x0, y, max(g.x1 - g.x0, 60), LABEL_H),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, text)

    def _group_avg(self, g: _Group) -> float | None:
        vals = [self._loads[cpu] for cpu, _ in g.bars if cpu < len(self._loads)]
        return sum(vals) / len(vals) if vals else None

    def bar_at(self, pos: QPoint) -> int | None:
        self._ensure_layout()
        for cpu, r in self._rects.items():
            if r.left() - CORE_GAP / 2 <= pos.x() <= r.right() + CORE_GAP / 2 and pos.y() <= r.bottom():
                return cpu
        return None

    def tooltip_text(self, cpu: int | None = None) -> str:
        """Hovered bar first (if any), then every core's load."""
        self._ensure_layout()
        lines: list[str] = []
        names = {c: d for g in self._groups for c, d in g.bars}
        if cpu is not None and cpu in names and cpu < len(self._loads):
            lines += [f"<b>{names[cpu]}: {self._loads[cpu]}%</b>", ""]
        for g in self._groups:
            avg = self._group_avg(g)
            lines.append(f"<b>{g.label}</b>" + ("" if avg is None else f" (average {avg:.0f}%)"))
            for c, d in g.bars:
                v = f"{self._loads[c]}%" if c < len(self._loads) else "–"
                lines.append(f"&nbsp;&nbsp;{d}: {v}")
        return "<br>".join(lines)

    def event(self, e: QEvent) -> bool:
        if e.type() == QEvent.Type.ToolTip and isinstance(e, QHelpEvent):
            if self._loads:
                QToolTip.showText(e.globalPos(), self.tooltip_text(self.bar_at(e.pos())), self)
            else:
                QToolTip.hideText()
            return True
        return super().event(e)
