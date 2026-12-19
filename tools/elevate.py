"""`make run-admin`: start the app elevated (one UAC prompt) on the real backend.

Reading MSI's firmware interface (MSI_ACPI in root\\WMI) needs administrator rights. This uses
ShellExecuteW "runas" with the venv's python.exe, so a console window shows the log. Extra
arguments are passed through: `uv run python tools/elevate.py --minimized`.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from msi_laptop_control_center.app import relaunch_args, relaunch_as_admin  # noqa: E402

if __name__ == "__main__":
    ok = relaunch_as_admin(relaunch_args(sys.argv[1:], "auto"), console=True)
    print("elevated instance started" if ok else "elevation cancelled or failed")
    sys.exit(0 if ok else 1)
