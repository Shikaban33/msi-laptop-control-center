"""Always-on-top stats overlay (a small OSD window, like the MSI Afterburner / RTSS overlay, minus FPS).

- `StatsOverlay`: frameless, translucent, always-on-top tool window (no taskbar entry) with compact
  "LABEL  value unit" rows grouped under CPU / GPU / Fans / System headers. Rows are only rebuilt when
  the metric list, headers or font change; a snapshot only sets the texts that changed.
- `OverlaySettingsDialog`: live customisation (metrics + order, font size, background opacity,
  headers, lock, click-through, reset position) and named layouts (built-in + user, see
  `ui.overlay_config.BUILTIN_LAYOUTS`): apply, save as, update, rename, delete.
- `OverlayManager`: owns both, follows `settings["overlay"]` (the single source of truth, see
  `ui.overlay_config`) and tells the controller when the overlay is on screen so telemetry keeps its
  normal rate while the main window is hidden in the tray.

FPS is deliberately not shown: it needs hooking into the game's present calls (what RTSS does).
Being a normal top-level window, the overlay only stays above borderless/windowed games, not
exclusive-fullscreen ones.
"""
from __future__ import annotations

import os
from typing import Any

from PySide6.QtCore import QObject, QPoint, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QAction,
    QActionGroup,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QGuiApplication,
    QHideEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QShowEvent,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..telemetry import Snapshot
from . import fmt, theme
from .overlay_config import (
    BUILTIN_LAYOUTS,
    FONT_RANGE,
    METRIC_NAMES,
    NAME_MAX,
    OPACITY_RANGE,
    OVERLAY_METRICS,
    all_layouts,
    clean_layout_name,
    find_layout,
    is_builtin_layout,
    layout_from,
    layout_modified,
    layout_name_error,
    sanitize_overlay,
    with_layout,
)

FONT_FAMILY = "Consolas"
SCREEN_MARGIN = 20
_OWN_PID = os.getpid()
_MODE_NAMES = {"eco": "Eco", "silent": "Silent", "balanced": "Balanced", "performance": "Performance"}
#: Characters reserved for the value column (monospaced), so changing numbers never resize the window.
_VALUE_CHARS = {"top_process": 12, "perf_mode": 11}
_DEFAULT_VALUE_CHARS = 6

Values = tuple[str, str]


def update_overlay(controller: Any, **changes: Any) -> None:
    """Change some overlay settings (goes through Controller.update_settings, so it is sanitised and saved)."""
    cfg = dict(controller.settings["overlay"])
    cfg.update(changes)
    controller.set_setting("overlay", cfg)


def set_overlay_enabled(controller: Any, on: bool) -> None:
    update_overlay(controller, enabled=bool(on))


# --- named layouts (all go through update_overlay, so they are sanitised and saved) -----------------

def apply_overlay_layout(controller: Any, name: str, enable: bool = False) -> bool:
    """Apply a built-in or user layout (live) and make it the active one. False if it does not exist."""
    cfg = controller.settings["overlay"]
    layout = find_layout(cfg, name)
    if layout is None:
        return False
    new = with_layout(cfg, name, layout)
    if enable:
        new["enabled"] = True
    controller.set_setting("overlay", new)
    return True


def save_overlay_layout(controller: Any, name: str, include_position: bool = False) -> str:
    """Save the current appearance as a new user layout (made active). Raises ValueError for a bad name."""
    cfg = controller.settings["overlay"]
    error = layout_name_error(cfg, name)
    if error:
        raise ValueError(error)
    clean = clean_layout_name(name) or name
    layouts = dict(cfg["layouts"])
    layouts[clean] = layout_from(cfg, include_position)
    update_overlay(controller, layouts=layouts, active_layout=clean)
    return clean


def update_overlay_layout(controller: Any, name: str) -> None:
    """Overwrite user layout `name` with the current appearance (a saved position is updated too)."""
    cfg = controller.settings["overlay"]
    if name not in cfg["layouts"]:
        raise ValueError("Built-in layouts cannot be changed; use Save as." if is_builtin_layout(name)
                         else f"No layout named \"{name}\".")
    layouts = dict(cfg["layouts"])
    layouts[name] = layout_from(cfg, include_position="position" in layouts[name])
    update_overlay(controller, layouts=layouts, active_layout=name)


def rename_overlay_layout(controller: Any, old: str, new: str) -> str:
    cfg = controller.settings["overlay"]
    if old not in cfg["layouts"]:
        raise ValueError("Built-in layouts cannot be renamed." if is_builtin_layout(old)
                         else f"No layout named \"{old}\".")
    error = layout_name_error(cfg, new, replacing=old)
    if error:
        raise ValueError(error)
    clean = clean_layout_name(new) or new
    layouts = {(clean if k == old else k): v for k, v in cfg["layouts"].items()}   # keeps the order
    active = clean if cfg["active_layout"] == old else cfg["active_layout"]
    update_overlay(controller, layouts=layouts, active_layout=active)
    return clean


def delete_overlay_layout(controller: Any, name: str) -> None:
    cfg = controller.settings["overlay"]
    if name not in cfg["layouts"]:
        raise ValueError("Built-in layouts cannot be deleted." if is_builtin_layout(name)
                         else f"No layout named \"{name}\".")
    layouts = {k: v for k, v in cfg["layouts"].items() if k != name}
    active = "" if cfg["active_layout"] == name else cfg["active_layout"]
    update_overlay(controller, layouts=layouts, active_layout=active)


def fill_layouts_menu(menu: QMenu, controller: Any, enable: bool = False) -> dict[str, QAction]:
    """(Re)fill `menu` with one checkable action per layout (built-ins, separator, user layouts); the
    active one is checked. `enable`: applying also turns the overlay on (tray)."""
    menu.clear()   # deletes the actions the menu owns
    for old in menu.findChildren(QActionGroup):
        old.setParent(None)
        old.deleteLater()
    cfg = controller.settings["overlay"]
    group = QActionGroup(menu)
    group.setExclusive(True)
    actions: dict[str, QAction] = {}
    for name in all_layouts(cfg):
        if name not in BUILTIN_LAYOUTS and not any(n not in BUILTIN_LAYOUTS for n in actions):
            menu.addSeparator()
        text = name.replace("&", "&&")
        if name == cfg["active_layout"] and layout_modified(cfg):
            text += " (modified)"
        a = QAction(text, menu)
        a.setCheckable(True)
        a.setChecked(name == cfg["active_layout"])
        a.triggered.connect(lambda _=False, n=name: apply_overlay_layout(controller, n, enable=enable))
        group.addAction(a)
        menu.addAction(a)
        actions[name] = a
    return actions


def layouts_menu_key(cfg: dict[str, Any]) -> tuple:
    """Changes whenever a layouts menu would look different."""
    return tuple(cfg["layouts"]), cfg["active_layout"], layout_modified(cfg)


# --- value formatting (pure) -----------------------------------------------------------------------

def _num(v: float | None, unit: str, digits: int = 0) -> Values:
    return (fmt.NA, "") if v is None else (f"{v:.{digits}f}", unit)


def _clock(mhz: float | None) -> Values:
    if mhz is None:
        return fmt.NA, ""
    return (f"{mhz / 1000:.2f}", "GHz") if mhz >= 1000 else (f"{mhz:.0f}", "MHz")


def _rate(bps: float | None) -> Values:
    text = fmt.rate(bps)
    value, _, unit = text.partition(" ")
    return value, unit


def _fan(rpm: int | None, pct: int | None) -> Values:
    if rpm is None:
        return _num(pct, "%")
    return f"{rpm}", "rpm" if pct is None else f"rpm {pct}%"


_NA_VALUES: Values = (fmt.NA, "")
_ASLEEP: Values = ("asleep", "")
_DEGREES = {"C": "°C", "F": "°F"}


def _temp(temp_c: float | None, temp_unit: str) -> Values:
    if temp_c is None:
        return _NA_VALUES
    return f"{fmt.to_unit(temp_c, temp_unit):.0f}", _DEGREES.get(temp_unit) or f"°{temp_unit}"


def _m_top_process(s: Snapshot, _tu: str, _sm: Any) -> Values:
    tp = s.top_process
    if tp is None:
        return _NA_VALUES
    return ("this app" if tp.pid == _OWN_PID else tp.name[:12]), f"{tp.cpu_pct:.0f}%"


def _m_ram(s: Snapshot, _tu: str, _sm: Any) -> Values:
    m = s.memory
    if m.used_mb is None:
        return _NA_VALUES
    pct = m.used_pct
    return f"{m.used_mb / 1024:.1f}", "GB" if pct is None else f"GB {pct:.0f}%"


def _m_battery(s: Snapshot, _tu: str, _sm: Any) -> Values:
    b = s.battery
    if b.percent is None:
        return _NA_VALUES
    unit = "%"
    if b.rate_w is not None and abs(b.rate_w) > 0.05:
        unit = f"% {b.rate_w:+.1f}W"
    return f"{b.percent:.0f}", unit


def _m_perf_mode(_s: Snapshot, _tu: str, shift_mode: Any) -> Values:
    value = getattr(shift_mode, "value", None)
    return (_MODE_NAMES.get(value, str(value)) if value else fmt.NA), ""


def _gpu_metric(fn: Any) -> Any:
    """GPU rows: missing data on a sleeping dGPU shows "asleep"."""
    def metric(s: Snapshot, tu: str, _sm: Any) -> Values:
        gpu = s.gpu
        out = fn(gpu, tu)
        if out[0] == fmt.NA and gpu.active is False:
            return _ASLEEP
        return out
    return metric


#: metric key -> f(snapshot, temp_unit, shift_mode) -> (value, unit). Dispatch table for `metric_values`.
_METRIC_FUNCS: dict[str, Any] = {
    "cpu_temp": lambda s, tu, _sm: _temp(s.cpu.temp_c, tu),
    "cpu_load": lambda s, _tu, _sm: _num(s.cpu.usage_pct, "%"),
    "cpu_clock": lambda s, _tu, _sm: _clock(s.cpu.freq_mhz),
    "cpu_core_max": lambda s, _tu, _sm: _num(max(s.cpu.per_core_pct) if s.cpu.per_core_pct else None, "%"),
    "top_process": _m_top_process,
    "gpu_temp": _gpu_metric(lambda g, tu: _temp(g.temp_c, tu)),
    "gpu_load": _gpu_metric(lambda g, _tu: _num(g.usage_pct, "%")),
    "gpu_clock": _gpu_metric(lambda g, _tu: _clock(g.core_clock_mhz)),
    "gpu_mem_clock": _gpu_metric(lambda g, _tu: _clock(g.mem_clock_mhz)),
    "gpu_power": _gpu_metric(lambda g, _tu: _num(g.power_w, "W", 1)),
    "gpu_vram": _gpu_metric(lambda g, _tu: _num(None if g.vram_used_mb is None else g.vram_used_mb / 1024, "GB", 1)),
    "cpu_fan": lambda s, _tu, _sm: _fan(s.fans.cpu_rpm, s.fans.cpu_pct),
    "gpu_fan": lambda s, _tu, _sm: _fan(s.fans.gpu_rpm, s.fans.gpu_pct),
    "ram": _m_ram,
    "battery": _m_battery,
    "net_down": lambda s, _tu, _sm: _rate(s.net.down_bps),
    "net_up": lambda s, _tu, _sm: _rate(s.net.up_bps),
    "perf_mode": _m_perf_mode,
}


def _m_unknown(s: Snapshot, _tu: str, _sm: Any) -> Values:
    # An unknown "gpu_*" key behaved like the other GPU rows (NA, or "asleep" on a sleeping dGPU).
    return _NA_VALUES


def _metric_func(key: str) -> Any:
    fn = _METRIC_FUNCS.get(key)
    if fn is not None:
        return fn
    if key.startswith("gpu_"):
        return _gpu_metric(lambda _g, _tu: _NA_VALUES)
    return _m_unknown


def metric_values(key: str, s: Snapshot, temp_unit: str = "C", shift_mode: Any = None) -> Values:
    """(value, unit) texts of one overlay metric. Missing data is an en dash; a sleeping dGPU shows "asleep"."""
    return _metric_func(key)(s, temp_unit, shift_mode)


def row_label(key: str) -> str:
    """Self-explanatory row label for when group headers are hidden ("CPU Temp", "GPU fan", "RAM")."""
    group, label = OVERLAY_METRICS[key]
    if group == "Fans":
        return f"{label} fan"
    if group == "System":
        return label
    return f"{group} {label}"


# --- overlay window --------------------------------------------------------------------------------

def _stylesheet(font_size: int) -> str:
    return f"""
QLabel {{ font-family: "{FONT_FAMILY}"; font-size: {font_size}pt; color: {theme.TEXT}; background: transparent; }}
QLabel#OvHeader {{ color: {theme.ACCENT_HOVER}; font-weight: 700; }}
QLabel#OvLabel {{ color: {theme.TEXT}; }}
QLabel#OvValue {{ color: {theme.TEXT}; font-weight: 700; }}
QLabel#OvUnit {{ color: {theme.MUTED}; }}
"""


class StatsOverlay(QWidget):
    """The OSD window. Configure with `apply_config(cfg)`; it never writes settings itself except through
    the `controller` (drag end, context menu)."""

    settings_requested = Signal()
    visibility_changed = Signal(bool)

    BASE_FLAGS = (Qt.WindowType.FramelessWindowHint | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool
                  | Qt.WindowType.WindowDoesNotAcceptFocus)

    def __init__(self, controller: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent, self.BASE_FLAGS)
        self.c = controller
        self.setWindowTitle("Stats overlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)   # never keeps the app alive
        self._cfg: dict[str, Any] = {}
        self._layout_key: tuple | None = None
        self._rows: dict[str, tuple[QLabel, QLabel]] = {}   # metric -> (value, unit)
        #: Per row, in order: [value function, value label, unit label, (value, unit) texts shown].
        self._row_list: list[list[Any]] = []
        self._drag_offset: QPoint | None = None
        self._bg_alpha = 255
        self.update_count = 0
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(10, 7, 10, 8)
        self.grid.setHorizontalSpacing(8)
        self.grid.setVerticalSpacing(0)
        self.grid.setSizeConstraint(QGridLayout.SizeConstraint.SetFixedSize)
        controller.snapshot.connect(self.on_snapshot)
        controller.state_changed.connect(lambda _st: self.refresh())

    # ------------------------------------------------------------------ configuration
    @property
    def config(self) -> dict[str, Any]:
        return dict(self._cfg)

    @property
    def metrics(self) -> list[str]:
        return list(self._rows)

    @property
    def background_alpha(self) -> int:
        return self._bg_alpha

    @property
    def locked(self) -> bool:
        return bool(self._cfg.get("locked"))

    @property
    def click_through(self) -> bool:
        return bool(self.windowFlags() & Qt.WindowType.WindowTransparentForInput)

    def apply_config(self, cfg: dict[str, Any]) -> None:
        cfg = sanitize_overlay(cfg)
        old, self._cfg = self._cfg, cfg
        key = (tuple(cfg["metrics"]), cfg["show_headers"], cfg["font_size"])
        if key != self._layout_key:
            self._layout_key = key
            self._rebuild()
        alpha = round(255 * cfg["opacity"] / 100)
        if alpha != self._bg_alpha:
            self._bg_alpha = alpha
            self.update()
        if cfg["click_through"] != self.click_through:
            was_visible = self.isVisible()
            self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, cfg["click_through"])
            if was_visible:
                self.show()       # changing window flags hides the window
        if self.isVisible() and cfg["position"] != old.get("position"):
            self.place()
        if cfg["locked"]:
            self._drag_offset = None

    def _rebuild(self) -> None:
        while self.grid.count():
            item = self.grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._rows = {}
        self._row_list = []
        self.setStyleSheet(_stylesheet(self._cfg["font_size"]))
        fm_font = QFont(FONT_FAMILY, self._cfg["font_size"])
        fm_font.setBold(True)
        fm = QFontMetrics(fm_font)
        r = 0
        group = None
        metrics = self._cfg["metrics"]
        if not metrics:
            hint = QLabel("No metrics: right-click > Settings…")
            hint.setObjectName("OvUnit")
            self.grid.addWidget(hint, 0, 0, 1, 3)
        for m in metrics:
            g, label = OVERLAY_METRICS[m]
            if self._cfg["show_headers"] and g != group:
                h = QLabel(g.upper())
                h.setObjectName("OvHeader")
                self.grid.addWidget(h, r, 0, 1, 3)
                r += 1
            group = g
            lab = QLabel(label if self._cfg["show_headers"] else row_label(m))
            lab.setObjectName("OvLabel")
            val = QLabel(fmt.NA)
            val.setTextFormat(Qt.TextFormat.PlainText)   # may show a process name
            val.setObjectName("OvValue")
            val.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            val.setMinimumWidth(fm.horizontalAdvance("0" * _VALUE_CHARS.get(m, _DEFAULT_VALUE_CHARS)))
            unit = QLabel("")
            unit.setTextFormat(Qt.TextFormat.PlainText)
            unit.setObjectName("OvUnit")
            unit.setMinimumWidth(fm.horizontalAdvance("0" * 3))
            self.grid.addWidget(lab, r, 0)
            self.grid.addWidget(val, r, 1)
            self.grid.addWidget(unit, r, 2)
            self._rows[m] = (val, unit)
            self._row_list.append([_metric_func(m), val, unit, (fmt.NA, "")])
            r += 1
        self.grid.setColumnStretch(0, 1)
        self.refresh()
        self.adjustSize()

    # ------------------------------------------------------------------ data
    def refresh(self) -> None:
        if self.c.latest is not None and self.isVisible():
            self.on_snapshot(self.c.latest)

    def on_snapshot(self, s: Snapshot) -> None:
        if not self.isVisible():
            return
        self.update_count += 1
        unit = self.c.temp_unit
        mode = self.c.state.shift_mode
        # The labels' texts are only ever set here, so compare against the Python-side copy (no Qt calls)
        # and only touch a label whose text really changed (each setText relayouts + repaints).
        for row in self._row_list:
            fn, val, unit_label, last = row
            new = fn(s, unit, mode)
            if new != last:
                v, u = new
                if v != last[0]:
                    val.setText(v)
                if u != last[1]:
                    unit_label.setText(u)
                row[3] = new

    def row_texts(self, key: str) -> tuple[str, str]:
        val, unit = self._rows[key]
        return val.text(), unit.text()

    # ------------------------------------------------------------------ placement
    def default_position(self) -> QPoint:
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            return QPoint(SCREEN_MARGIN, SCREEN_MARGIN)
        return screen.availableGeometry().topLeft() + QPoint(SCREEN_MARGIN, SCREEN_MARGIN)

    def clamped(self, pos: QPoint) -> QPoint:
        """Keep the whole overlay on a screen (the one under its centre, else the primary)."""
        self.adjustSize()
        rect = QRect(pos, self.size())
        screen = QGuiApplication.screenAt(rect.center()) or QGuiApplication.primaryScreen()
        if screen is None:
            return pos
        avail = screen.availableGeometry()
        x = max(avail.left(), min(rect.left(), avail.right() + 1 - rect.width()))
        y = max(avail.top(), min(rect.top(), avail.bottom() + 1 - rect.height()))
        return QPoint(x, y)

    def place(self) -> None:
        pos = self._cfg.get("position")
        target = QPoint(pos[0], pos[1]) if pos else self.default_position()
        self.move(self.clamped(target))

    def show_overlay(self) -> None:
        self.place()
        self.show()
        self.raise_()
        self.refresh()

    # ------------------------------------------------------------------ events
    def paintEvent(self, event: QPaintEvent) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(theme.qcolor(theme.BORDER, self._bg_alpha))
        p.setBrush(theme.qcolor(theme.BG, self._bg_alpha))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        p.end()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.visibility_changed.emit(True)

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self._drag_offset = None
        self.visibility_changed.emit(False)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and not self.locked:
            self._drag_offset = event.globalPosition().toPoint() - self.pos()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if self._drag_offset is not None and event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            pos = self.clamped(self.pos())
            if pos != self.pos():
                self.move(pos)
            update_overlay(self.c, position=[pos.x(), pos.y()])
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def build_menu(self) -> QMenu:
        menu = QMenu(self)
        menu.addAction("Settings…", self.settings_requested.emit)
        self.layouts_menu = QMenu("Layouts", menu)
        fill_layouts_menu(self.layouts_menu, self.c)
        menu.addMenu(self.layouts_menu)
        lock = QAction("Lock position", menu)
        lock.setCheckable(True)
        lock.setChecked(self.locked)
        lock.toggled.connect(lambda on: update_overlay(self.c, locked=on))
        menu.addAction(lock)
        ct = QAction("Click-through (undo from the tray menu or Settings)", menu)
        ct.setCheckable(True)
        ct.setChecked(self.click_through)
        ct.toggled.connect(lambda on: update_overlay(self.c, click_through=on))
        menu.addAction(ct)
        menu.addSeparator()
        menu.addAction("Close", lambda: set_overlay_enabled(self.c, False))
        return menu

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:
        menu = self.build_menu()
        menu.exec(event.globalPos())
        menu.deleteLater()


# --- settings dialog -------------------------------------------------------------------------------

class SaveLayoutDialog(QDialog):
    """Name prompt for "Save as…": validates the name live and offers "Include position"."""

    def __init__(self, cfg: dict[str, Any], parent: QWidget | None = None, suggestion: str = "") -> None:
        super().__init__(parent)
        self.cfg = cfg
        self.setWindowTitle("Save overlay layout")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)
        lay = QVBoxLayout(self)
        lay.addWidget(QLabel("Layout name:"))
        self.name = QLineEdit(suggestion)
        self.name.setMaxLength(NAME_MAX)
        lay.addWidget(self.name)
        self.include_position = QCheckBox("Include position (applying it moves the overlay there)")
        self.include_position.setEnabled(cfg.get("position") is not None)
        lay.addWidget(self.include_position)
        self.error = QLabel("")
        self.error.setTextFormat(Qt.TextFormat.PlainText)   # errors quote the typed name
        self.error.setObjectName("Muted")
        lay.addWidget(self.error)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        lay.addWidget(self.buttons)
        self.name.textChanged.connect(self._validate)
        self._validate()

    def _validate(self) -> None:
        error = layout_name_error(self.cfg, self.name.text()) if self.name.text().strip() else ""
        self.error.setText(error or "")
        self.buttons.button(QDialogButtonBox.StandardButton.Save).setEnabled(error is None)


class OverlaySettingsDialog(QDialog):
    """Live customisation: every change is written to settings["overlay"] immediately."""

    def __init__(self, controller: Any, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.c = controller
        self.setWindowTitle("Stats overlay")
        self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, True)   # stay above the overlay
        self.setMinimumWidth(420)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        lay = QVBoxLayout(self)
        lay.setSpacing(10)

        # Named layouts: built-ins, separator, user layouts
        lrow = QHBoxLayout()
        lrow.addWidget(QLabel("Layout"))
        self.layout_combo = QComboBox()
        self.layout_combo.setMinimumContentsLength(16)
        self.layout_combo.currentIndexChanged.connect(lambda _i: self._update_layout_buttons())
        lrow.addWidget(self.layout_combo, 1)
        self.layout_apply = QPushButton("Apply")
        self.layout_apply.clicked.connect(self.apply_selected_layout)
        self.layout_save = QPushButton("Save as…")
        self.layout_save.clicked.connect(self.save_layout_as)
        self.layout_update = QPushButton("Update")
        self.layout_update.setToolTip("Overwrite the selected layout with the current settings")
        self.layout_update.clicked.connect(self.update_selected_layout)
        self.layout_rename = QPushButton("Rename…")
        self.layout_rename.clicked.connect(self.rename_selected_layout)
        self.layout_delete = QPushButton("Delete")
        self.layout_delete.clicked.connect(self.delete_selected_layout)
        for b in (self.layout_apply, self.layout_save, self.layout_update, self.layout_rename, self.layout_delete):
            lrow.addWidget(b)
        lay.addLayout(lrow)
        self.layout_error = QLabel("")
        self.layout_error.setTextFormat(Qt.TextFormat.PlainText)   # errors quote the layout name
        self.layout_error.setObjectName("Muted")
        self.layout_error.hide()
        lay.addWidget(self.layout_error)
        self._layouts_key: tuple | None = None

        self.enabled = QCheckBox("Show stats overlay")
        self.enabled.toggled.connect(lambda on: update_overlay(self.c, enabled=on))
        lay.addWidget(self.enabled)

        lay.addWidget(QLabel("Metrics (tick to show, reorder with the arrows):"))
        mrow = QHBoxLayout()
        self.list = QListWidget()
        self.list.setMinimumHeight(260)
        self.list.itemChanged.connect(lambda _i: self._write_metrics())
        mrow.addWidget(self.list, 1)
        btns = QVBoxLayout()
        self.up = QPushButton("Up")
        self.down = QPushButton("Down")
        self.up.clicked.connect(lambda: self.move_current(-1))
        self.down.clicked.connect(lambda: self.move_current(1))
        btns.addWidget(self.up)
        btns.addWidget(self.down)
        btns.addStretch(1)
        mrow.addLayout(btns)
        lay.addLayout(mrow)

        form = QGridLayout()
        form.setHorizontalSpacing(12)
        form.addWidget(QLabel("Font size"), 0, 0)
        self.font_size = QSpinBox()
        self.font_size.setRange(*FONT_RANGE)
        self.font_size.setSuffix(" pt")
        self.font_size.valueChanged.connect(lambda v: update_overlay(self.c, font_size=int(v)))
        form.addWidget(self.font_size, 0, 1)
        form.addWidget(QLabel("Background opacity"), 1, 0)
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(*OPACITY_RANGE)
        self.opacity_label = QLabel()
        self.opacity.valueChanged.connect(self._opacity_changed)
        orow = QHBoxLayout()
        orow.addWidget(self.opacity, 1)
        orow.addWidget(self.opacity_label)
        form.addLayout(orow, 1, 1)
        lay.addLayout(form)

        self.headers = QCheckBox("Show group headers (CPU, GPU, Fans, System)")
        self.headers.toggled.connect(lambda on: update_overlay(self.c, show_headers=on))
        self.locked = QCheckBox("Lock position (no dragging)")
        self.locked.toggled.connect(lambda on: update_overlay(self.c, locked=on))
        self.click_through = QCheckBox("Click-through (mouse clicks pass to the window below)")
        self.click_through.toggled.connect(lambda on: update_overlay(self.c, click_through=on))
        for w in (self.headers, self.locked, self.click_through):
            lay.addWidget(w)
        # Explicit line breaks: a word-wrapped label under-reports its height in a top-level dialog.
        note = QLabel("While click-through is on, the overlay ignores the mouse:\n"
                      "turn it off here, on the Settings page or from the tray menu.\n"
                      "Stays above borderless/windowed games only; no FPS counter.")
        note.setObjectName("Muted")
        lay.addWidget(note)

        bottom = QHBoxLayout()
        self.reset_pos = QPushButton("Reset position")
        self.reset_pos.clicked.connect(lambda: update_overlay(self.c, position=None))
        bottom.addWidget(self.reset_pos)
        bottom.addStretch(1)
        close = QPushButton("Close")
        close.clicked.connect(self.close)
        bottom.addWidget(close)
        lay.addLayout(bottom)

        self._syncing = False
        self.sync(controller.settings["overlay"])
        controller.settings_changed.connect(lambda s: self.sync(s["overlay"]))

    def sync(self, cfg: dict[str, Any]) -> None:
        """Show `cfg` without writing it back."""
        self._sync_layouts(cfg)
        self._syncing = True
        widgets = (self.enabled, self.font_size, self.opacity, self.headers, self.locked, self.click_through,
                   self.list)
        for w in widgets:
            w.blockSignals(True)
        try:
            self.enabled.setChecked(cfg["enabled"])
            self.font_size.setValue(cfg["font_size"])
            self.opacity.setValue(cfg["opacity"])
            self.opacity_label.setText(f"{cfg['opacity']}%")
            self.headers.setChecked(cfg["show_headers"])
            self.locked.setChecked(cfg["locked"])
            self.click_through.setChecked(cfg["click_through"])
            if self.checked_metrics() != cfg["metrics"] or self.list.count() != len(OVERLAY_METRICS):
                current = self.list.currentItem()
                current_key = current.data(Qt.ItemDataRole.UserRole) if current is not None else None
                self.list.clear()
                order = list(cfg["metrics"]) + [m for m in OVERLAY_METRICS if m not in cfg["metrics"]]
                for m in order:
                    it = QListWidgetItem(METRIC_NAMES[m])
                    it.setData(Qt.ItemDataRole.UserRole, m)
                    it.setFlags(it.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    it.setCheckState(Qt.CheckState.Checked if m in cfg["metrics"] else Qt.CheckState.Unchecked)
                    self.list.addItem(it)
                    if m == current_key:
                        self.list.setCurrentItem(it)
        finally:
            for w in widgets:
                w.blockSignals(False)
            self._syncing = False

    def checked_metrics(self) -> list[str]:
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.CheckState.Checked:
                out.append(it.data(Qt.ItemDataRole.UserRole))
        return out

    def _write_metrics(self) -> None:
        if not self._syncing:
            update_overlay(self.c, metrics=self.checked_metrics())

    def move_current(self, step: int) -> None:
        row = self.list.currentRow()
        new = row + step
        if row < 0 or not 0 <= new < self.list.count():
            return
        self.list.blockSignals(True)
        it = self.list.takeItem(row)
        self.list.insertItem(new, it)
        self.list.setCurrentRow(new)
        self.list.blockSignals(False)
        self._write_metrics()

    def _opacity_changed(self, v: int) -> None:
        self.opacity_label.setText(f"{v}%")
        update_overlay(self.c, opacity=int(v))

    # ------------------------------------------------------------------ layouts
    def _sync_layouts(self, cfg: dict[str, Any]) -> None:
        """Rebuild the combo when the layout list / active layout / modified state changed. The active
        layout is selected (shown as "<name> (modified)" once the settings differ from it)."""
        key = layouts_menu_key(cfg)
        if key == self._layouts_key:
            return
        previous = self.selected_layout()
        self._layouts_key = key
        active = cfg["active_layout"]
        combo = self.layout_combo
        combo.blockSignals(True)
        try:
            combo.clear()
            for name in all_layouts(cfg):
                if name not in BUILTIN_LAYOUTS and combo.count() == len(BUILTIN_LAYOUTS):
                    combo.insertSeparator(combo.count())
                text = f"{name} (modified)" if name == active and layout_modified(cfg) else name
                combo.addItem(text, name)
            target = active if active else previous
            idx = combo.findData(target) if target else -1
            combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            combo.blockSignals(False)
        self._update_layout_buttons()

    def selected_layout(self) -> str:
        data = self.layout_combo.currentData()
        return data if isinstance(data, str) else ""

    def _update_layout_buttons(self) -> None:
        name = self.selected_layout()
        user = bool(name) and name in self.c.settings["overlay"]["layouts"]
        self.layout_apply.setEnabled(bool(name))
        for b in (self.layout_update, self.layout_rename, self.layout_delete):
            b.setEnabled(user)
            b.setToolTip("" if user else "Built-in layouts cannot be changed; use Save as… to copy one")
        self.layout_update.setToolTip("Overwrite the selected layout with the current settings" if user
                                      else self.layout_delete.toolTip())

    def _show_error(self, text: str) -> None:
        self.layout_error.setText(text)
        self.layout_error.setVisible(bool(text))

    def _run(self, fn: Any, *args: Any) -> Any:
        try:
            result = fn(self.c, *args)
        except ValueError as e:
            self._show_error(str(e))
            return None
        self._show_error("")
        return result

    def apply_selected_layout(self) -> None:
        name = self.selected_layout()
        if name:
            self._show_error("")
            apply_overlay_layout(self.c, name)

    # The ask_* methods are the only modal prompts (tests replace them).
    def ask_new_layout(self) -> tuple[str, bool] | None:
        cfg = self.c.settings["overlay"]
        dlg = SaveLayoutDialog(cfg, self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return None
        return dlg.name.text(), dlg.include_position.isChecked()

    def ask_rename(self, old: str) -> str | None:
        text, ok = QInputDialog.getText(self, "Rename overlay layout", "New name:", QLineEdit.EchoMode.Normal, old)
        return text if ok else None

    def confirm_delete(self, name: str) -> bool:
        box = QMessageBox(QMessageBox.Icon.Question, "Delete overlay layout", f"Delete the layout \"{name}\"?",
                          QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel, self)
        box.setTextFormat(Qt.TextFormat.PlainText)   # the layout name is user-chosen: never HTML
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return box.exec() == QMessageBox.StandardButton.Yes

    def save_layout_as(self) -> str | None:
        answer = self.ask_new_layout()
        if answer is None:
            return None
        return self._run(save_overlay_layout, *answer)

    def update_selected_layout(self) -> None:
        name = self.selected_layout()
        if name:
            self._run(update_overlay_layout, name)

    def rename_selected_layout(self) -> str | None:
        old = self.selected_layout()
        if not old or old not in self.c.settings["overlay"]["layouts"]:
            return None
        new = self.ask_rename(old)
        if new is None or new.strip() == old:
            return None
        result = self._run(rename_overlay_layout, old, new)
        if result:
            idx = self.layout_combo.findData(result)
            if idx >= 0:
                self.layout_combo.setCurrentIndex(idx)
        return result

    def delete_selected_layout(self) -> bool:
        name = self.selected_layout()
        if not name or name not in self.c.settings["overlay"]["layouts"] or not self.confirm_delete(name):
            return False
        return self._run(delete_overlay_layout, name) is None and not self.layout_error.isVisible()


# --- manager ---------------------------------------------------------------------------------------

class OverlayManager(QObject):
    """Follows settings["overlay"]: builds the overlay lazily, shows/hides it, applies changes live."""

    def __init__(self, controller: Any, parent: QObject | None = None) -> None:
        super().__init__(parent or controller)
        self.c = controller
        self.widget: StatsOverlay | None = None
        self.dialog: OverlaySettingsDialog | None = None
        self._shut_down = False
        controller.settings_changed.connect(self._apply)
        self._apply(controller.settings)
        # A monitor unplugged / primary display changed: put the overlay back onto a screen that exists.
        gui = QGuiApplication.instance()
        if gui is not None:
            gui.screenRemoved.connect(self._screens_changed)
            gui.primaryScreenChanged.connect(self._screens_changed)

    def _screens_changed(self, *_screen: Any) -> None:
        # Deferred: the remaining screens' geometry is only final once the event has been handled.
        QTimer.singleShot(0, self._replace)

    def _replace(self) -> None:
        try:
            if not self._shut_down and self.widget is not None and self.widget.isVisible():
                self.widget.place()
        except RuntimeError:   # widget already deleted (app quitting)
            pass

    @property
    def enabled(self) -> bool:
        return bool(self.c.settings["overlay"]["enabled"])

    @property
    def visible(self) -> bool:
        return self.widget is not None and self.widget.isVisible()

    def set_enabled(self, on: bool) -> None:
        set_overlay_enabled(self.c, on)

    def toggle(self) -> None:
        self.set_enabled(not self.enabled)

    def _apply(self, settings: dict[str, Any]) -> None:
        if self._shut_down:
            return
        cfg = settings["overlay"]
        if cfg["enabled"]:
            if self.widget is None:
                self.widget = StatsOverlay(self.c)
                self.widget.settings_requested.connect(self.open_settings)
                self.widget.visibility_changed.connect(self.c.set_overlay_visible)
            self.widget.apply_config(cfg)
            if not self.widget.isVisible():
                self.widget.show_overlay()
            else:
                self.widget.refresh()     # e.g. temperature unit changed
        elif self.widget is not None:
            self.widget.apply_config(cfg)
            self.widget.hide()

    def open_settings(self) -> OverlaySettingsDialog:
        if self.dialog is None:
            self.dialog = OverlaySettingsDialog(self.c)
        self.dialog.show()
        self.dialog.raise_()
        self.dialog.activateWindow()
        return self.dialog

    def shutdown(self) -> None:
        """App is quitting: hide everything without touching the saved "enabled" state."""
        self._shut_down = True
        if self.dialog is not None:
            self.dialog.close()
        if self.widget is not None:
            self.widget.hide()
