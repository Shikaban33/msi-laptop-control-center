"""MSI Laptop Control Center: performance modes, fans, battery and telemetry for MSI laptops."""
try:  # the exe can't run git: tools/build.py bakes the version in
    from ._build_version import VERSION as __version__
except ImportError:
    from pathlib import Path

    from versioning import current

    # From git tags vX.Y.Z (project-packages/versioning): "1.1.0" on a tagged commit,
    # "1.1.0-dev.N" after it, "0.0.0" without git
    __version__ = current(Path(__file__).resolve().parent.parent.parent)


def main() -> int:
    """Console-script entry point (``msi-laptop-control-center``)."""
    from .winpaths import scrub_qt_env
    scrub_qt_env()   # elevated: drop user-controlled Qt plugin env vars before PySide6 is imported
    from .app import main as app_main
    return app_main(auto_elevate=True)
