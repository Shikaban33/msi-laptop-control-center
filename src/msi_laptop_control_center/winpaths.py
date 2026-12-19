"""Trusted Windows folders and System32 DLL loading for the elevated process.

The app runs elevated, but environment variables (``%SystemRoot%``, ``%ProgramFiles%``, ...) can be set
per user in ``HKCU\\Environment`` and are inherited by the elevated process. Paths to native code must
therefore never be built from them: `system_dir` asks the kernel (``GetSystemDirectoryW``) and
`program_files_dir` the shell (``SHGetKnownFolderPath(FOLDERID_ProgramFiles)``, stored under HKLM).

`load_system_dll` loads a Windows DLL by its full System32 path, so a same-named DLL in the current
directory, the application folder or on ``PATH`` is never picked up.

Safe to import on any OS: off Windows the folder helpers return None and `load_system_dll` raises OSError.
"""
from __future__ import annotations

import ctypes
import os
import sys
from collections.abc import MutableMapping
from typing import Any

# LoadLibraryEx flag: search only %windir%\System32 (used when the System32 path is unknown)
LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800

# Hard-coded fallbacks (never environment variables) for when the API calls fail
DEFAULT_SYSTEM_DIR = r"C:\Windows\System32"
DEFAULT_PROGRAM_FILES_DIR = r"C:\Program Files"

# Qt reads plugins / QML modules / the platform plugin from these; a non-admin user can set them in
# HKCU\Environment, so an elevated process must not honour them (attacker plugin DLL loaded as admin).
QT_UNTRUSTED_ENV_VARS = ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH", "QT_QPA_PLATFORM")


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16), ("Data3", ctypes.c_uint16),
                ("Data4", ctypes.c_ubyte * 8)]


# {905e63b6-c1bf-494e-b29c-65b732d3d21a}
_FOLDERID_PROGRAM_FILES = (0x905E63B6, 0xC1BF, 0x494E, (0xB2, 0x9C, 0x65, 0xB7, 0x32, 0xD3, 0xD2, 0x1A))


def _is_windows() -> bool:
    return os.name == "nt" and sys.platform == "win32"


def system_dir() -> str | None:
    """The System32 folder as reported by ``GetSystemDirectoryW`` (None off Windows or on failure)."""
    if not _is_windows():
        return None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)   # KnownDLL: always the real one
        fn = k32.GetSystemDirectoryW
        fn.restype = ctypes.c_uint
        fn.argtypes = [ctypes.c_wchar_p, ctypes.c_uint]
        buf = ctypes.create_unicode_buffer(260)
        n = fn(buf, len(buf))
        if n > len(buf):                       # too small: n is the required size incl. the NUL
            buf = ctypes.create_unicode_buffer(n)
            n = fn(buf, len(buf))
        if n == 0 or n > len(buf):
            return None
        return buf.value or None
    except (OSError, AttributeError):
        return None


def program_files_dir() -> str | None:
    """The native Program Files folder (``SHGetKnownFolderPath(FOLDERID_ProgramFiles)``); None on failure."""
    if not _is_windows():
        return None
    try:
        shell32 = ctypes.WinDLL(_system_path("shell32.dll"))
        ole32 = ctypes.WinDLL(_system_path("ole32.dll"))
        fn = shell32.SHGetKnownFolderPath
        fn.restype = ctypes.c_long
        fn.argtypes = [ctypes.POINTER(_GUID), ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        free = ole32.CoTaskMemFree
        free.restype = None
        free.argtypes = [ctypes.c_void_p]
        d1, d2, d3, d4 = _FOLDERID_PROGRAM_FILES
        guid = _GUID(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))
        out = ctypes.c_void_p()
        hr = fn(ctypes.byref(guid), 0, None, ctypes.byref(out))
        try:
            if hr != 0 or not out.value:
                return None
            return ctypes.wstring_at(out.value) or None
        finally:
            if out.value:
                free(out)
    except (OSError, AttributeError):
        return None


def _system_path(name: str) -> str:
    return os.path.join(system_dir() or DEFAULT_SYSTEM_DIR, name)


def load_system_dll(name: str, **kwargs: Any) -> Any:
    """``ctypes.WinDLL`` for a Windows DLL, loaded from System32 only (full path, never a bare name).

    `name` is a plain file name ("powrprof" or "powrprof.dll"); extra kwargs go to ``WinDLL``
    (e.g. ``use_last_error=True``). Raises OSError when it cannot be loaded or off Windows.
    """
    if not _is_windows():
        raise OSError(f"{name}: Windows only")
    if os.path.basename(name) != name or not name:
        raise ValueError(f"expected a bare DLL file name, got {name!r}")
    if not os.path.splitext(name)[1]:
        name += ".dll"
    sysdir = system_dir()
    if sysdir:
        return ctypes.WinDLL(os.path.join(sysdir, name), **kwargs)
    kwargs.setdefault("winmode", LOAD_LIBRARY_SEARCH_SYSTEM32)
    return ctypes.WinDLL(name, **kwargs)


def is_elevated() -> bool:
    """True when running on Windows with an administrator token (``IsUserAnAdmin``)."""
    if not _is_windows():
        return False
    try:
        return bool(ctypes.WinDLL(_system_path("shell32.dll")).IsUserAnAdmin())
    except (OSError, AttributeError):
        return False


def _qt_trusted_roots() -> list[str]:
    """Folders Qt may load plugins from: the PyInstaller bundle (frozen) and the installed PySide6 package.

    The PyInstaller PySide6 runtime hook itself sets QT_PLUGIN_PATH / QML2_IMPORT_PATH to the bundle
    before our entry point runs; those values are kept. Locating PySide6 does not import it.
    """
    roots = []
    meipass = getattr(sys, "_MEIPASS", None)
    if getattr(sys, "frozen", False) and meipass:
        roots.append(meipass)
    try:
        import importlib.util
        spec = importlib.util.find_spec("PySide6")
        if spec is not None and spec.submodule_search_locations:
            roots.extend(spec.submodule_search_locations)
    except (ImportError, ValueError):
        pass
    return [os.path.normcase(os.path.abspath(r)) for r in roots if r]


def _under(path: str, roots: list[str]) -> bool:
    try:
        p = os.path.normcase(os.path.abspath(path))
    except (TypeError, ValueError):
        return False
    return any(p == r or p.startswith(r.rstrip("\\/") + os.sep) for r in roots)


def scrub_qt_env(environ: MutableMapping[str, str] | None = None, elevated: bool | None = None,
                 trusted_roots: list[str] | None = None) -> list[str]:
    """When elevated, drop user-controllable Qt plugin/platform environment variables; returns the names
    changed or removed.

    Path variables keep only entries inside `trusted_roots` (default: the frozen bundle and the installed
    PySide6 package); QT_QPA_PLATFORM is always removed. Must run before anything imports PySide6.
    `environ` / `elevated` / `trusted_roots` can be injected (tests).
    """
    env = os.environ if environ is None else environ
    if elevated is None:
        elevated = is_elevated()
    if not elevated:
        return []
    present = [k for k in QT_UNTRUSTED_ENV_VARS if k in env]
    if not present:
        return []
    roots = _qt_trusted_roots() if trusted_roots is None else [os.path.normcase(os.path.abspath(r))
                                                               for r in trusted_roots]
    changed = []
    for k in present:
        value = env[k]
        kept = [] if k == "QT_QPA_PLATFORM" else [e for e in value.split(os.pathsep) if e and _under(e, roots)]
        if not kept:
            del env[k]
            changed.append(k)
        elif os.pathsep.join(kept) != value:
            env[k] = os.pathsep.join(kept)
            changed.append(k)
    return changed
