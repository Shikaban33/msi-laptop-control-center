"""MSI Laptop Control Center: performance modes, fans, battery and telemetry for MSI laptops."""
__version__ = "0.1.0"


def main() -> int:
    """Console-script entry point (``msi-laptop-control-center``)."""
    from .winpaths import scrub_qt_env
    scrub_qt_env()   # elevated: drop user-controlled Qt plugin env vars before PySide6 is imported
    from .app import main as app_main
    return app_main(auto_elevate=True)
