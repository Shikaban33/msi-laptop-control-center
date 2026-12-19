"""Shared pytest setup.

- Qt always runs offscreen (no window ever appears, no real display needed).
- Every test gets its own MSILCC_CONFIG_DIR, so nothing is ever written to the real %APPDATA%.
- Shared fakes live in tests/fakes.py.
"""
import os
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
# Import-time default as well (covers module-level code); per-test dirs are set by the fixture below.
os.environ["MSILCC_CONFIG_DIR"] = tempfile.mkdtemp(prefix="msilcc-test-")

import pytest  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def _qt_application():
    """Create one QApplication before any test module can create a bare QCoreApplication.

    Widgets need a QApplication, and Qt allows only one application object per process.
    """
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:  # pragma: no cover - Qt not installed
        yield None
        return
    yield QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    """Isolated settings/log directory for this test."""
    d = tmp_path / "cfg"
    monkeypatch.setenv("MSILCC_CONFIG_DIR", str(d))
    # Even from an elevated terminal: honour MSILCC_CONFIG_DIR and never read/write the real
    # HKLM settings-integrity record (tests that need it inject a fake store).
    from msi_laptop_control_center import config
    monkeypatch.setattr(config, "_process_elevated", lambda: False)
    monkeypatch.setattr(config, "default_hash_store", lambda: None)
    return d
