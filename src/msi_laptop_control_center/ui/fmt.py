"""Pure formatting helpers (no Qt). `None` always renders as an en dash so missing data is obvious."""
from __future__ import annotations

import html

NA = "–"


def plain_tooltip(text: str) -> str:
    """`text` as a tooltip that Qt shows literally.

    Qt tooltips auto-detect rich text, so an untrusted string (preset / layout / power plan / process name)
    could inject HTML (e.g. ``<img src="\\\\host\\x">`` makes the elevated process open an SMB connection).
    The text is escaped and wrapped in ``<qt style="white-space:pre">`` so it is always rich text with no
    markup of its own, laid out like the plain tooltip was (newlines kept, no word wrap, spaces not
    collapsed). Empty stays empty (no tooltip).
    """
    if not text:
        return ""
    return '<qt style="white-space:pre">' + html.escape(text, quote=False) + "</qt>"


def menu_text(text: str) -> str:
    """`text` for a QAction / menu / button label: '&' is a mnemonic marker there, so double it."""
    return text.replace("&", "&&")


def to_unit(temp_c: float, unit: str) -> float:
    return temp_c * 9.0 / 5.0 + 32.0 if unit == "F" else temp_c


def temp(temp_c: float | None, unit: str = "C", *, suffix: bool = True) -> str:
    if temp_c is None:
        return NA
    v = to_unit(temp_c, unit)
    return f"{v:.0f}°{unit}" if suffix else f"{v:.0f}"


def pct(v: float | None, digits: int = 0) -> str:
    return NA if v is None else f"{v:.{digits}f}%"


def rpm(v: float | None) -> str:
    return NA if v is None else f"{int(v):,} rpm".replace(",", " ")


def mhz(v: float | None) -> str:
    if v is None:
        return NA
    return f"{v / 1000:.2f} GHz" if v >= 1000 else f"{v:.0f} MHz"


def watts(v: float | None, signed: bool = False) -> str:
    if v is None:
        return NA
    return f"{v:+.1f} W" if signed else f"{v:.1f} W"


def mb_pair(used: float | None, total: float | None) -> str:
    if used is None:
        return NA
    if total:
        return f"{used / 1024:.1f} / {total / 1024:.1f} GB"
    return f"{used / 1024:.1f} GB"


def gb_pair(used: float | None, total: float | None) -> str:
    if used is None:
        return NA
    return f"{used:.0f} / {total:.0f} GB" if total else f"{used:.0f} GB"


def rate(bps: float | None) -> str:
    """Bytes per second -> human readable."""
    if bps is None:
        return NA
    for unit, div in (("GB/s", 1024**3), ("MB/s", 1024**2), ("KB/s", 1024)):
        if bps >= div:
            return f"{bps / div:.1f} {unit}"
    return f"{bps:.0f} B/s"


def duration(seconds: int | None) -> str:
    if seconds is None or seconds < 0:
        return NA
    h, rem = divmod(int(seconds), 3600)
    m = rem // 60
    return f"{h} h {m:02d} min" if h else f"{m} min"
