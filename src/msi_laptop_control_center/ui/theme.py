"""Dark theme: one QSS stylesheet + a matching QPalette, plus shared colour constants.

Widgets that paint themselves (gauges, graphs, the curve editor) take their colours from the
constants below so the whole UI reads as one system. CPU/GPU series colours were checked for
colour-vision-deficiency separation and lightness against the card surface.
"""
from __future__ import annotations

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

# --- surfaces & ink --------------------------------------------------------------------------
BG = "#0f1115"
SIDEBAR = "#13161b"
CARD = "#1a1e25"
CARD_HOVER = "#20252e"
BORDER = "#272c36"
GRID = "#262b34"
TEXT = "#e8eaed"
MUTED = "#8b93a1"
FAINT = "#5c6370"

# --- accent & series -------------------------------------------------------------------------
ACCENT = "#7c3aed"          # royal violet (the Airflow logo)
ACCENT_HOVER = "#8b5cf6"
ACCENT_SOFT = "#2a1d4a"
CPU = "#ff4d5a"
GPU = "#2f9ee8"

# --- status (reserved: never used as a series colour) -------------------------------------------
GOOD = "#2ecc71"
WARNING = "#f5a623"
CRITICAL = "#ff3b30"

FONT_FAMILY = "Segoe UI"


def qcolor(hex_: str, alpha: int | None = None) -> QColor:
    c = QColor(hex_)
    if alpha is not None:
        c.setAlpha(alpha)
    return c


def temp_status_color(temp_c: float | None) -> str:
    if temp_c is None:
        return FAINT
    if temp_c >= 90:
        return CRITICAL
    if temp_c >= 80:
        return WARNING
    return GOOD


STYLESHEET = f"""
* {{
    font-family: "{FONT_FAMILY}";
    font-size: 10pt;
    color: {TEXT};
}}
/* The page background is painted by the scroll viewport, not by the page's inner widget: same
   pixels, but a styled inner widget made every live-widget repaint ~2x more expensive. */
QMainWindow, QWidget#Root, QStackedWidget, QScrollArea, QScrollArea > QWidget#qt_scrollarea_viewport {{
    background: {BG};
}}
QToolTip {{
    background: {CARD_HOVER};
    color: {TEXT};
    border: 1px solid {BORDER};
    padding: 6px 8px;
    border-radius: 6px;
}}

/* --- sidebar -------------------------------------------------------------------- */
QFrame#Sidebar {{
    background: {SIDEBAR};
    border-right: 1px solid {BORDER};
}}
QLabel#Brand {{
    font-size: 13pt;
    font-weight: 700;
    padding: 4px 6px 14px 6px;
}}
QLabel#BrandSub {{ color: {MUTED}; font-size: 8.5pt; padding: 0 6px; }}
QLabel#WritesBadge {{ color: {WARNING}; font-size: 8.5pt; font-weight: 600; padding: 0 6px 2px 6px; }}
QPushButton#NavButton {{
    text-align: left;
    padding: 10px 14px;
    border: none;
    border-radius: 10px;
    background: transparent;
    color: {MUTED};
    font-size: 10.5pt;
}}
QPushButton#NavButton:hover {{ background: {CARD}; color: {TEXT}; }}
QPushButton#NavButton:checked {{
    background: {ACCENT_SOFT};
    color: {TEXT};
    font-weight: 600;
}}

/* --- cards & text ------------------------------------------------------------------ */
QFrame#Card {{
    background: {CARD};
    border: 1px solid {BORDER};
    border-radius: 14px;
}}
QLabel#PageTitle {{ font-size: 18pt; font-weight: 700; }}
QLabel#PageSubtitle {{ color: {MUTED}; }}
QLabel#CardTitle {{ font-size: 11pt; font-weight: 600; }}
QLabel#Muted {{ color: {MUTED}; }}
QLabel#StatValue {{ font-size: 15pt; font-weight: 600; }}
QLabel#StatLabel {{ color: {MUTED}; font-size: 8.5pt; }}
QLabel#Error {{ color: {CRITICAL}; }}
QLabel#Ok {{ color: {GOOD}; }}

/* --- banner ------------------------------------------------------------------------ */
QFrame#Banner {{
    background: #2b2111;
    border: 1px solid #5a4318;
    border-radius: 10px;
}}
QFrame#Banner QLabel {{ color: #f8d58e; }}

/* --- toast ------------------------------------------------------------------------- */
QFrame#Toast {{
    background: #2a1517;
    border: 1px solid {CRITICAL};
    border-radius: 10px;
}}
QFrame#Toast[kind="info"] {{ background: #14241b; border-color: {GOOD}; }}

/* --- buttons ----------------------------------------------------------------------- */
QPushButton {{
    background: {CARD_HOVER};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 7px 16px;
}}
QPushButton:hover {{ border-color: {FAINT}; }}
QPushButton:pressed {{ background: {BORDER}; }}
QPushButton:disabled {{ color: {FAINT}; background: {CARD}; }}
QPushButton:checked {{ background: {ACCENT_SOFT}; border-color: {ACCENT}; }}
QPushButton#Primary {{ background: {ACCENT}; border-color: {ACCENT}; font-weight: 600; }}
QPushButton#Primary:hover {{ background: {ACCENT_HOVER}; }}
QPushButton#Primary:disabled {{ background: #4a1c20; border-color: #4a1c20; color: {MUTED}; }}
QPushButton#Segment {{ border-radius: 8px; padding: 7px 14px; }}

/* --- inputs ------------------------------------------------------------------------ */
QComboBox, QSpinBox {{
    background: {CARD_HOVER};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 5px 10px;
    min-width: 120px;
}}
QComboBox:hover, QSpinBox:hover {{ border-color: {FAINT}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{
    background: {CARD_HOVER};
    border: 1px solid {BORDER};
    selection-background-color: {ACCENT_SOFT};
    outline: none;
}}
QCheckBox {{ spacing: 8px; }}
QSlider::groove:horizontal {{ height: 6px; background: {BORDER}; border-radius: 3px; }}
QSlider::sub-page:horizontal {{ background: {ACCENT}; border-radius: 3px; }}
QSlider::sub-page:horizontal:disabled {{ background: {FAINT}; }}
QSlider::handle:horizontal {{
    background: {TEXT};
    width: 16px; height: 16px;
    margin: -5px 0;
    border-radius: 8px;
}}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {BORDER}; border-radius: 4px; min-height: 30px; }}
QScrollBar::handle:vertical:hover {{ background: {FAINT}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
QMenu {{
    background: {CARD};
    border: 1px solid {BORDER};
    padding: 6px;
    border-radius: 8px;
}}
QMenu::item {{ padding: 6px 22px 6px 22px; border-radius: 6px; }}
QMenu::item:selected {{ background: {ACCENT_SOFT}; }}
QMenu::item:disabled {{ color: {FAINT}; }}
QMenu::separator {{ height: 1px; background: {BORDER}; margin: 4px 8px; }}
"""


def palette() -> QPalette:
    p = QPalette()
    role = QPalette.ColorRole
    p.setColor(role.Window, QColor(BG))
    p.setColor(role.WindowText, QColor(TEXT))
    p.setColor(role.Base, QColor(CARD))
    p.setColor(role.AlternateBase, QColor(CARD_HOVER))
    p.setColor(role.Text, QColor(TEXT))
    p.setColor(role.Button, QColor(CARD_HOVER))
    p.setColor(role.ButtonText, QColor(TEXT))
    p.setColor(role.Highlight, QColor(ACCENT))
    p.setColor(role.HighlightedText, QColor("#ffffff"))
    p.setColor(role.ToolTipBase, QColor(CARD_HOVER))
    p.setColor(role.ToolTipText, QColor(TEXT))
    p.setColor(role.PlaceholderText, QColor(FAINT))
    p.setColor(QPalette.ColorGroup.Disabled, role.Text, QColor(FAINT))
    p.setColor(QPalette.ColorGroup.Disabled, role.WindowText, QColor(FAINT))
    p.setColor(QPalette.ColorGroup.Disabled, role.ButtonText, QColor(FAINT))
    return p


def apply(app: QApplication) -> None:
    """Apply the theme once at startup (one stylesheet for the whole app = one style resolve)."""
    app.setStyle("Fusion")
    app.setPalette(palette())
    app.setFont(QFont(FONT_FAMILY, 10))
    app.setStyleSheet(STYLESHEET)
