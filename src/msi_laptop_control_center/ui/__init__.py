"""PySide6 user interface.

Entry point for the integration layer::

    from msi_laptop_control_center import ui
    exit_code = ui.run(backend, settings, on_settings_changed=save_settings)

`build()` returns the wired objects without entering the event loop (tests, custom startup).
Qt modules are only imported when these functions are called.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from PySide6.QtWidgets import QApplication

    from ..cputune import CpuTopology, ProcessorTuning
    from ..hw.base import Backend
    from ..powerplan import PowerPlans
    from .controller import CollectorFactory, Controller
    from .main_window import MainWindow
    from .overlay import OverlayManager
    from .tray import Tray

__all__ = ["UiHandles", "build", "run"]


@dataclass
class UiHandles:
    app: QApplication
    controller: Controller
    window: MainWindow
    tray: Tray
    overlay: OverlayManager | None = None


def build(
    backend: Backend,
    settings: dict[str, Any] | None = None,
    *,
    collector_factory: CollectorFactory | None = None,
    on_settings_changed: Callable[[dict[str, Any]], None] | None = None,
    power_plans: PowerPlans | None | str = "auto",
    cpu_tuning: ProcessorTuning | None | str = "auto",
    cpu_topology: CpuTopology | None | str = "auto",
    start: bool = True,
    poll: bool = True,
) -> UiHandles:
    """Create QApplication (if needed), theme, Controller, MainWindow and tray. Does not show the window.

    The backend must already be open. `start=False` skips starting telemetry/state loading.
    `power_plans="auto"` picks the Windows power plan provider for the backend (in-memory mock for
    the mock backend); pass a provider or None to override. `cpu_tuning` / `cpu_topology` work the same
    way (processor power settings provider and P-core/E-core layout, see `cputune`).
    """
    import sys

    from PySide6.QtWidgets import QApplication

    from . import icons, theme
    from .controller import Controller
    from .main_window import MainWindow
    from .overlay import OverlayManager
    from .tray import Tray

    app = QApplication.instance() or QApplication(sys.argv)
    assert isinstance(app, QApplication)
    app.setApplicationName("MSI Laptop Control Center")
    app.setOrganizationName("msi-laptop-control-center")
    app.setWindowIcon(icons.app_icon())
    theme.apply(app)
    if power_plans == "auto":
        from ..powerplan import create_power_plans
        power_plans = create_power_plans(backend.name)
    if cpu_tuning == "auto":
        from ..cputune import create_cpu_tuning
        cpu_tuning = create_cpu_tuning(backend.name)
    if cpu_topology == "auto":
        from ..cputune import create_cpu_topology
        cpu_topology = create_cpu_topology(backend.name)
    controller = Controller(backend, settings, collector_factory=collector_factory,
                            power_plans=power_plans,  # type: ignore[arg-type]
                            cpu_tuning=cpu_tuning, cpu_topology=cpu_topology)  # type: ignore[arg-type]
    if on_settings_changed is not None:
        controller.settings_changed.connect(on_settings_changed)
    window = MainWindow(controller)
    tray = Tray(controller, window)
    window.tray = tray
    # With a tray the app must survive the window being hidden; quitting goes through Quit/close.
    app.setQuitOnLastWindowClosed(not tray.available)
    # Stats overlay (restored from settings["overlay"]["enabled"]); hidden before telemetry stops.
    overlay = OverlayManager(controller)
    controller.overlay = overlay
    app.aboutToQuit.connect(overlay.shutdown)
    app.aboutToQuit.connect(controller.shutdown)
    if start:
        controller.start(poll=poll)
    return UiHandles(app, controller, window, tray, overlay)


def run(
    backend: Backend,
    settings: dict[str, Any] | None = None,
    *,
    collector_factory: CollectorFactory | None = None,
    on_settings_changed: Callable[[dict[str, Any]], None] | None = None,
    open_backend: bool = True,
) -> int:
    """Run the GUI until quit. Opens the backend first (unless `open_backend=False`) and always
    closes it on exit, after telemetry has stopped (real backends restore AUTO fan control there)."""
    if open_backend:
        backend.open()
    try:
        h = build(backend, settings, collector_factory=collector_factory, on_settings_changed=on_settings_changed)
        h.tray.show()
        if h.controller.settings["start_minimized"]:
            if not h.tray.available:
                h.window.showMinimized()
            # else: stay hidden in the tray
        else:
            h.window.show()
        code = h.app.exec()
        if h.overlay is not None:
            h.overlay.shutdown()
        h.controller.shutdown()
        h.tray.hide()
        return code
    finally:
        try:
            backend.close()
        except Exception:  # noqa: BLE001 - never mask the exit code
            import logging
            logging.getLogger(__name__).exception("backend close failed")
