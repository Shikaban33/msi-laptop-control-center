"""The version comes from git tags vX.Y.Z (versioning package); the exe reads the baked-in one."""
import importlib
import re
import sys
import types
from pathlib import Path
from unittest import mock

from versioning import current

import msi_laptop_control_center

ROOT = Path(__file__).resolve().parent.parent


def test_version_from_git_tags():
    assert msi_laptop_control_center.__version__ == current(ROOT)
    assert re.fullmatch(r"\d+\.\d+\.\d+(-dev\.\d+)?", msi_laptop_control_center.__version__)


def test_baked_version_wins():
    """What the exe sees: msi_laptop_control_center/_build_version.py, never git."""
    name = "msi_laptop_control_center._build_version"
    baked = types.ModuleType(name)
    baked.VERSION = "9.8.7"
    try:
        with mock.patch.dict(sys.modules, {name: baked}):
            assert importlib.reload(msi_laptop_control_center).__version__ == "9.8.7"
    finally:
        sys.modules.pop(name, None)
        importlib.reload(msi_laptop_control_center)
    assert msi_laptop_control_center.__version__ != "9.8.7"


def test_build_file_version():
    sys.path.insert(0, str(ROOT / "tools"))
    try:
        import build
    finally:
        sys.path.remove(str(ROOT / "tools"))
    assert build.file_version("1.1.0", 3) == "1.1.0.3"
    assert build.file_version("1.2.0-dev.5", 1) == "1.2.0.1"
