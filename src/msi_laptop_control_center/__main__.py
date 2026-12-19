"""``python -m msi_laptop_control_center`` / PyInstaller entry point. See `app.main` for the CLI."""
import time

_T0 = time.perf_counter()   # before any heavy import: startup time is measured from here

import sys  # noqa: E402


def _run() -> int:
    from msi_laptop_control_center.app import main
    return main(start_time=_T0, auto_elevate=True)


if __name__ == "__main__":
    sys.exit(_run())
