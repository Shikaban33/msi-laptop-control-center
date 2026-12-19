"""MSI Laptop Control Center: performance modes, fans, battery and telemetry for MSI laptops."""
__version__ = "0.1.0"


def main() -> int:
    """Console-script entry point (``msi-laptop-control-center``)."""
    from .app import main as app_main
    return app_main(auto_elevate=True)
