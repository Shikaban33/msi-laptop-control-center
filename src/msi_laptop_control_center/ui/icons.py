"""Embedded SVG icons (stroke style, 24x24 viewBox), rendered once and cached per (name, color, size).

No asset files: everything ships inside this module, so packaging needs nothing extra.
"""
from __future__ import annotations

import functools

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtSvg import QSvgRenderer

from . import theme

_HEAD = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="{c}" '
         'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">')

_BODIES: dict[str, str] = {
    "dashboard": '<path d="M4 15a8 8 0 1 1 16 0"/><path d="M12 15l4-5"/><circle cx="12" cy="15" r="1.2"/>'
                 '<path d="M4 19h16"/>',
    "performance": '<path d="M13 2L4 14h7l-1 8 9-12h-7z"/>',
    "fans": '<circle cx="12" cy="12" r="2"/><path d="M12 10c0-4 1-7 4-7s3 4-2 7"/>'
            '<path d="M14 12c4 0 7 1 7 4s-4 3-7-2"/><path d="M12 14c0 4-1 7-4 7s-3-4 2-7"/>'
            '<path d="M10 12c-4 0-7-1-7-4s4-3 7 2"/>',
    "battery": '<rect x="2.5" y="7" width="17" height="10" rx="2"/><path d="M21.5 10.5v3"/>'
               '<path d="M6 10v4M9 10v4M12 10v4"/>',
    "settings": '<circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 '
                '2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 '
                '1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 '
                '0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 '
                '0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 '
                '2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 '
                '0-1.5 1z"/>',
    "eco": '<path d="M11 20A7 7 0 0 1 4 13c0-6 6-9 16-10-1 10-4 16-9 17z"/><path d="M4 21c3-5 6-8 10-10"/>',
    "silent": '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/>',
    "balanced": '<path d="M12 3v18"/><path d="M5 21h14"/><path d="M3 7h18"/><path d="M6 7l-3 7a3 3 0 0 0 6 0z"/>'
                '<path d="M18 7l-3 7a3 3 0 0 0 6 0z"/>',
    "turbo": '<path d="M12 22c4 0 7-3 7-7 0-5-4-7-5-12-2 2-3 4-3 7-1-1-2-2-2-4-2 2-4 5-4 9 0 4 3 7 7 7z"/>',
    "boost": '<path d="M12 2v6M12 16v6M2 12h6M16 12h6"/><path d="M5 5l3 3M16 16l3 3M19 5l-3 3M8 16l-3 3"/>',
    "warning": '<path d="M10.3 3.9L1.8 18a2 2 0 0 0 1.7 3h17a2 2 0 0 0 1.7-3L13.7 3.9a2 2 0 0 0-3.4 0z"/>'
               '<path d="M12 9v4M12 17h.01"/>',
    "lock": '<rect x="4" y="11" width="16" height="10" rx="2"/><path d="M8 11V7a4 4 0 0 1 8 0v4"/>',
    "camera": '<path d="M23 7l-7 5 7 5z"/><rect x="1" y="5" width="15" height="14" rx="2"/>',
    "keyboard": '<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10h.01M10 10h.01M14 10h.01'
                'M18 10h.01M7 14h10"/>',
    "plug": '<path d="M9 2v6M15 2v6M6 8h12v4a6 6 0 0 1-12 0z"/><path d="M12 18v4"/>',
}


@functools.cache
def pixmap(name: str, color: str = theme.TEXT, size: int = 20, dpr: float = 2.0) -> QPixmap:
    svg = (_HEAD.format(c=color) + _BODIES[name] + "</svg>").encode()
    renderer = QSvgRenderer(QByteArray(svg))
    px = QPixmap(int(size * dpr), int(size * dpr))
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    renderer.render(p)
    p.end()
    px.setDevicePixelRatio(dpr)
    return px


@functools.cache
def icon(name: str, color: str = theme.MUTED, active_color: str = theme.TEXT, size: int = 20) -> QIcon:
    ic = QIcon()
    ic.addPixmap(pixmap(name, color, size), QIcon.Mode.Normal, QIcon.State.Off)
    ic.addPixmap(pixmap(name, active_color, size), QIcon.Mode.Normal, QIcon.State.On)
    ic.addPixmap(pixmap(name, active_color, size), QIcon.Mode.Active, QIcon.State.Off)
    ic.addPixmap(pixmap(name, theme.FAINT, size), QIcon.Mode.Disabled, QIcon.State.Off)
    return ic


def app_pixmap(size: int = 64, text: str | None = None) -> QPixmap:
    """The app/tray badge ("Airflow"): three red air streams on a dark rounded square, or `text`
    (white on the red badge, for the tray's temperature mode).

    Called rarely (startup, or when the tray's integer temperature changes), not cached.
    """
    px = QPixmap(size, size)
    px.fill(Qt.GlobalColor.transparent)
    p = QPainter(px)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    r = QRectF(0, 0, size, size).adjusted(size * 0.04, size * 0.04, -size * 0.04, -size * 0.04)
    p.setPen(Qt.PenStyle.NoPen)
    if text:
        p.setBrush(QColor(theme.ACCENT))
        p.drawRoundedRect(r, size * 0.22, size * 0.22)
        f = QFont(theme.FONT_FAMILY)
        f.setBold(True)
        f.setPixelSize(int(size * (0.58 if len(text) <= 2 else 0.44)))
        p.setFont(f)
        p.setPen(QColor("#ffffff"))
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, text)
    else:
        p.setBrush(QColor(theme.BG))
        p.drawRoundedRect(r, size * 0.22, size * 0.22)
        k = size / 64   # drawn on a 64-unit grid
        path = QPainterPath()
        path.moveTo(13 * k, 24 * k)                       # top stream, curling up
        path.lineTo(38 * k, 24 * k)
        path.cubicTo(45 * k, 24 * k, 46 * k, 14 * k, 39 * k, 14 * k)
        path.moveTo(13 * k, 34 * k)                       # middle stream
        path.lineTo(50 * k, 34 * k)
        path.moveTo(13 * k, 44 * k)                       # bottom stream, curling down
        path.lineTo(36 * k, 44 * k)
        path.cubicTo(43 * k, 44 * k, 44 * k, 54 * k, 37 * k, 54 * k)
        pen = QPen(QColor(theme.ACCENT), 4.5 * k, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(path)
    p.end()
    return px


@functools.cache
def app_icon() -> QIcon:
    ic = QIcon()
    for s in (16, 24, 32, 48, 64, 128, 256):
        ic.addPixmap(app_pixmap(s))
    return ic
