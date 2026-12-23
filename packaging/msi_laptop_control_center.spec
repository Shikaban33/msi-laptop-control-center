# PyInstaller spec: `make build` (uv run pyinstaller ... packaging/msi_laptop_control_center.spec).
#
# onedir + windowed (no console). `make build` (tools/build.py) writes a new versioned folder each time:
# dist/MSILaptopControlCenter-<version>-b<N>/MSILaptopControlCenter.exe (earlier builds are kept).
#
# Elevation: uac_admin=True embeds a requireAdministrator manifest, so the exe always runs elevated
# (one UAC prompt per manual start; none when started by the "Start with Windows" logon task, which
# runs with highest privileges). Reading MSI_ACPI in root\WMI requires administrator rights.
import os
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))
from make_icon import write_icon  # noqa: E402

ICON = write_icon(ROOT / "build" / "msilcc.ico")

# tools/build.py (make build) sets these for a versioned output folder; a plain `pyinstaller <spec>`
# still builds dist/MSILaptopControlCenter without version info.
BUILD_NAME = os.environ.get("MSILCC_BUILD_NAME", "MSILaptopControlCenter")
FILE_VERSION = os.environ.get("MSILCC_FILE_VERSION")


def _version_info(file_version: str):
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo)
    nums = tuple(int(x) for x in file_version.split("."))
    text = ".".join(str(n) for n in nums)
    return VSVersionInfo(
        ffi=FixedFileInfo(filevers=nums, prodvers=nums),
        kids=[
            StringFileInfo([StringTable("040904B0", [
                StringStruct("FileDescription", "MSI Laptop Control Center"),
                StringStruct("ProductName", "MSI Laptop Control Center"),
                StringStruct("FileVersion", text),
                StringStruct("ProductVersion", text),
                StringStruct("OriginalFilename", "MSILaptopControlCenter.exe"),
            ])]),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )

# Qt modules the app does not use (PySide6-Essentials ships many). Keep QtCore/Gui/Widgets/Svg/Network.
QT_EXCLUDES = [
    "PySide6.QtQml", "PySide6.QtQuick", "PySide6.QtQuickWidgets", "PySide6.QtQuickControls2",
    "PySide6.QtQuickTest", "PySide6.QtOpenGL", "PySide6.QtOpenGLWidgets", "PySide6.QtPdf",
    "PySide6.QtPdfWidgets", "PySide6.QtSql", "PySide6.QtTest", "PySide6.QtXml", "PySide6.QtDBus",
    "PySide6.QtDesigner", "PySide6.QtHelp", "PySide6.QtPrintSupport", "PySide6.QtConcurrent",
    "PySide6.QtUiTools", "PySide6.QtSvgWidgets", "PySide6.QtStateMachine", "PySide6.QtConcurrent",
    "PySide6.QtNetworkAuth", "PySide6.QtMultimedia", "PySide6.QtWebEngineCore",
]
PY_EXCLUDES = [
    "tkinter", "_tkinter", "unittest", "pydoc", "pydoc_data", "test", "lib2to3", "idlelib", "turtledemo",
    "setuptools", "pip", "distutils", "sqlite3", "_sqlite3", "curses", "pytest", "_pytest", "ruff",
    # No network/TLS at runtime: drops OpenSSL (libssl/libcrypto, ~6 MB). hashlib falls back to the
    # built-in _sha*/_md5 modules when _hashlib is missing.
    "ssl", "_ssl", "_hashlib",
    # pywin32 GUI/debug parts (only win32com/pythoncom/win32api are used by the WMI transport).
    "win32ui", "pythonwin", "win32trace", "win32uiole", "dde",
    # The exe reads its version from _build_version.py (tools/build.py); it never runs git.
    "versioning",
]

a = Analysis(
    [str(ROOT / "src" / "msi_laptop_control_center" / "__main__.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=[],
    hiddenimports=[
        # Lazily imported (inside functions); listed so the build never depends on scan details.
        "msi_laptop_control_center.app", "msi_laptop_control_center._build_version",
        "msi_laptop_control_center.hw.msi_wmi", "msi_laptop_control_center.hw.mock", "msi_laptop_control_center.hw.null",
        "msi_laptop_control_center.ui.pages.dashboard", "msi_laptop_control_center.ui.pages.performance",
        "msi_laptop_control_center.ui.pages.fans", "msi_laptop_control_center.ui.pages.battery",
        "msi_laptop_control_center.ui.pages.settings", "msi_laptop_control_center.ui.widgets.presets_card",
        "msi_laptop_control_center.telemetry.winbattery", "msi_laptop_control_center.telemetry.winsys",
        "PySide6.QtSvg", "PySide6.QtNetwork",
        "win32com.client", "pythoncom", "pywintypes", "win32api", "win32event", "winerror",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=QT_EXCLUDES + PY_EXCLUDES,
    noarchive=False,
    optimize=0,   # keep asserts: hw/msi_wmi.py uses them as defence-in-depth after safety checks
)

# Drop Qt payload the widgets app never loads (translations, QML, software OpenGL, unused plugins).
_DROP_DIRS = ("translations", "qml", "qmltooling", "sqldrivers", "designer", "vectorimageformats",
              "networkinformation", "platforminputcontexts", "tls", "generic")
_DROP_FILES = ("opengl32sw.dll", "qpdf.dll", "qtiff.dll", "qwebp.dll", "qgif.dll", "qicns.dll", "qtga.dll",
               "qwbmp.dll", "qjpeg.dll", "qminimal.dll", "qoffscreen.dll", "qdirect2d.dll",
               "libcrypto-3-x64.dll", "libssl-3-x64.dll", "libcrypto-3.dll", "libssl-3.dll")
_DROP_DLL_PREFIXES = ("qt6qml", "qt6quick", "qt6pdf", "qt6opengl", "qt6designer", "qt6sql", "qt6test",
                      "qt6labs", "qt6lottie", "qt6virtualkeyboard", "qt6printsupport", "qt6dbus")


def _keep(entry) -> bool:
    dest = entry[0].replace("\\", "/").lower()
    parts = dest.split("/")
    name = parts[-1]
    if any(d in parts for d in _DROP_DIRS):
        return False
    if name in _DROP_FILES:
        return False
    return not (name.startswith(_DROP_DLL_PREFIXES) and name.endswith(".dll"))


a.binaries = [b for b in a.binaries if _keep(b)]
a.datas = [d for d in a.datas if _keep(d)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="MSILaptopControlCenter",
    icon=str(ICON),
    console=False,
    uac_admin=True,
    debug=False,
    strip=False,
    upx=False,
    disable_windowed_traceback=False,
    version=_version_info(FILE_VERSION) if FILE_VERSION else None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=BUILD_NAME,
)
