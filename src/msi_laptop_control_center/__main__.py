"""``python -m msi_laptop_control_center`` / PyInstaller entry point. See `app.main` for the CLI."""
import time

_T0 = time.perf_counter()   # before any heavy import: startup time is measured from here

import os  # noqa: E402
import sys  # noqa: E402
from collections.abc import Callable  # noqa: E402

APP_TITLE = "MSI Laptop Control Center"
QT_PLUGIN_MISSING_TEXT = (
    "MSI Laptop Control Center cannot start: its Qt display plugin (platforms\\qwindows.dll) is missing "
    "from the program folder.\n\nThe installation is incomplete or was changed (for example by an antivirus "
    "quarantine or an interrupted update). Copy the whole build folder again.")


def qt_platform_plugin_missing(frozen: bool | None = None, base: str | None = None) -> bool:
    """Frozen Windows build only: True when the bundle has no qwindows.dll. Qt would abort the process
    (no Python exception, no dialog) when the QApplication is created without it. Never True in
    development or tests (PySide6 from site-packages)."""
    frozen = bool(getattr(sys, "frozen", False)) if frozen is None else frozen
    if not frozen or sys.platform != "win32":
        return False
    base = base or getattr(sys, "_MEIPASS", None) or os.path.dirname(sys.executable)
    candidates = [os.path.join(base, "PySide6", "plugins", "platforms", "qwindows.dll"),
                  os.path.join(base, "PySide6", "Qt", "plugins", "platforms", "qwindows.dll")]
    return not any(os.path.isfile(p) for p in candidates)


def _native_message_box(title: str, text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10)   # MB_ICONERROR
    except Exception:  # noqa: BLE001 - nothing else left to tell the user with
        if sys.stderr is not None:
            sys.stderr.write(f"{title}: {text}\n")


def _run(message_box: Callable[[str, str], None] = _native_message_box) -> int:
    if qt_platform_plugin_missing():
        message_box(APP_TITLE, QT_PLUGIN_MISSING_TEXT)
        return 3
    # Elevated: ignore user-controlled Qt plugin env vars (HKCU\\Environment) before PySide6 is imported
    from msi_laptop_control_center.winpaths import scrub_qt_env
    scrub_qt_env()
    from msi_laptop_control_center.app import main
    return main(start_time=_T0, auto_elevate=True)


if __name__ == "__main__":
    sys.exit(_run())
