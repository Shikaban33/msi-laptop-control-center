"""Pages shown in the main window's stack. Each is built lazily on first visit."""
from __future__ import annotations

from collections.abc import Callable

from PySide6.QtWidgets import QWidget

from ..controller import Controller
from .base import Page


def _dashboard(c: Controller) -> Page:
    from .dashboard import DashboardPage
    return DashboardPage(c)


def _performance(c: Controller) -> Page:
    from .performance import PerformancePage
    return PerformancePage(c)


def _fans(c: Controller) -> Page:
    from .fans import FansPage
    return FansPage(c)


def _battery(c: Controller) -> Page:
    from .battery import BatteryPage
    return BatteryPage(c)


def _settings(c: Controller) -> Page:
    from .settings import SettingsPage
    return SettingsPage(c)


#: (key, nav title, icon name, factory)
PAGES: tuple[tuple[str, str, str, Callable[[Controller], Page]], ...] = (
    ("dashboard", "Dashboard", "dashboard", _dashboard),
    ("performance", "Performance", "performance", _performance),
    ("fans", "Fans", "fans", _fans),
    ("battery", "Battery & device", "battery", _battery),
    ("settings", "Settings", "settings", _settings),
)

__all__ = ["PAGES", "Page", "QWidget"]
