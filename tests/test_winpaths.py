"""Security review fixes: native code paths never come from (user-writable) environment variables."""
import os
import sys

import pytest

from msi_laptop_control_center import winpaths
from msi_laptop_control_center.telemetry import gpu

win_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows API")


def test_nvml_paths_ignore_environment(monkeypatch, tmp_path):
    evil = str(tmp_path)
    for var in ("SystemRoot", "windir", "ProgramW6432", "ProgramFiles"):
        monkeypatch.setenv(var, evil)
    paths = gpu.nvml_candidate_paths()
    assert len(paths) == 2 and all(p.lower().endswith("nvml.dll") for p in paths)
    assert not any(os.path.normcase(p).startswith(os.path.normcase(evil)) for p in paths)
    assert paths[1].endswith(os.path.join("NVIDIA Corporation", "NVSMI", "nvml.dll"))


def test_nvml_paths_use_os_folders(monkeypatch):
    monkeypatch.setattr(winpaths, "system_dir", lambda: r"D:\Win\System32")
    monkeypatch.setattr(winpaths, "program_files_dir", lambda: r"D:\PF")
    assert gpu.nvml_candidate_paths() == [os.path.join(r"D:\Win\System32", "nvml.dll"),
                                         os.path.join(r"D:\PF", "NVIDIA Corporation", "NVSMI", "nvml.dll")]


def test_nvml_paths_fall_back_to_constants_not_env(monkeypatch):
    monkeypatch.setattr(winpaths, "system_dir", lambda: None)
    monkeypatch.setattr(winpaths, "program_files_dir", lambda: None)
    monkeypatch.setenv("SystemRoot", r"X:\evil")
    paths = gpu.nvml_candidate_paths()
    assert paths[0].startswith(winpaths.DEFAULT_SYSTEM_DIR)
    assert paths[1].startswith(winpaths.DEFAULT_PROGRAM_FILES_DIR)


@win_only
def test_system_folders_come_from_the_os(monkeypatch, tmp_path):
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setenv("ProgramFiles", str(tmp_path))
    monkeypatch.setenv("ProgramW6432", str(tmp_path))
    sysdir, pf = winpaths.system_dir(), winpaths.program_files_dir()
    assert sysdir and os.path.isdir(sysdir) and os.path.basename(sysdir).lower() == "system32"
    assert pf and os.path.isdir(pf)
    assert str(tmp_path).lower() not in (sysdir.lower(), pf.lower())


@win_only
def test_load_system_dll_uses_full_system32_path(monkeypatch):
    calls = []
    monkeypatch.setattr(winpaths, "system_dir", lambda: r"C:\Windows\System32")
    monkeypatch.setattr(winpaths.ctypes, "WinDLL", lambda name, **kw: calls.append((name, kw)) or name)
    winpaths.load_system_dll("iphlpapi", use_last_error=True)
    winpaths.load_system_dll("powrprof.dll")
    assert calls == [(os.path.join(r"C:\Windows\System32", "iphlpapi.dll"), {"use_last_error": True}),
                     (os.path.join(r"C:\Windows\System32", "powrprof.dll"), {})]


@win_only
def test_load_system_dll_without_system_dir_restricts_search_to_system32(monkeypatch):
    calls = []
    monkeypatch.setattr(winpaths, "system_dir", lambda: None)
    monkeypatch.setattr(winpaths.ctypes, "WinDLL", lambda name, **kw: calls.append((name, kw)) or name)
    winpaths.load_system_dll("cfgmgr32")
    assert calls == [("cfgmgr32.dll", {"winmode": winpaths.LOAD_LIBRARY_SEARCH_SYSTEM32})]


def test_load_system_dll_rejects_paths(monkeypatch):
    monkeypatch.setattr(winpaths, "_is_windows", lambda: True)
    with pytest.raises(ValueError):
        winpaths.load_system_dll(r"..\evil.dll")


def test_load_system_dll_off_windows_raises(monkeypatch):
    monkeypatch.setattr(winpaths, "_is_windows", lambda: False)
    with pytest.raises(OSError):
        winpaths.load_system_dll("powrprof.dll")
    assert winpaths.system_dir() is None and winpaths.program_files_dir() is None and not winpaths.is_elevated()


def test_powerplan_open_settings_uses_system_dir(monkeypatch):
    from msi_laptop_control_center import powerplan
    started = []
    monkeypatch.setenv("SystemRoot", r"X:\evil")
    monkeypatch.setattr(winpaths, "system_dir", lambda: r"C:\Windows\System32")
    monkeypatch.setattr("subprocess.Popen", lambda args, **kw: started.append(args))
    pp = object.__new__(powerplan.WindowsPowerPlans)   # no powrprof needed for open_settings
    pp.open_settings()
    assert started == [[os.path.join(r"C:\Windows\System32", "control.exe"), "/name", "Microsoft.PowerOptions"]]


def _env():
    return {"QT_PLUGIN_PATH": r"C:\Users\x\evil", "QT_QPA_PLATFORM_PLUGIN_PATH": r"C:\Users\x\evil",
            "QML2_IMPORT_PATH": r"C:\Users\x\qml", "QT_QPA_PLATFORM": "windows:fontengine=freetype", "PATH": "p"}


def test_scrub_qt_env_removes_plugin_vars_when_elevated():
    env = _env()
    removed = winpaths.scrub_qt_env(env, elevated=True, trusted_roots=[r"C:\App\_internal"])
    assert set(removed) == set(winpaths.QT_UNTRUSTED_ENV_VARS) and env == {"PATH": "p"}


def test_scrub_qt_env_keeps_everything_when_not_elevated():
    env = _env()
    assert winpaths.scrub_qt_env(env, elevated=False) == [] and env == _env()


def test_scrub_qt_env_keeps_bundle_paths_set_by_pyinstaller_hook(tmp_path):
    """The frozen exe's PySide6 runtime hook sets QT_PLUGIN_PATH / QML2_IMPORT_PATH to the bundle: keep those."""
    bundle = tmp_path / "_internal"
    plugins, qml = str(bundle / "PySide6" / "plugins"), str(bundle / "PySide6" / "qml")
    env = {"QT_PLUGIN_PATH": os.pathsep.join([plugins, str(tmp_path / "evil")]), "QML2_IMPORT_PATH": qml}
    removed = winpaths.scrub_qt_env(env, elevated=True, trusted_roots=[str(bundle)])
    assert removed == ["QT_PLUGIN_PATH"]
    assert env == {"QT_PLUGIN_PATH": plugins, "QML2_IMPORT_PATH": qml}
    # a sibling folder whose name merely starts with the bundle path is not trusted
    env = {"QT_PLUGIN_PATH": str(bundle) + "_evil"}
    winpaths.scrub_qt_env(env, elevated=True, trusted_roots=[str(bundle)])
    assert env == {}


def test_entry_points_scrub_qt_env_before_importing_the_app():
    import inspect

    import msi_laptop_control_center as pkg
    from msi_laptop_control_center import __main__ as entry
    for fn in (entry._run, pkg.main):
        src = inspect.getsource(fn)
        assert "scrub_qt_env()" in src and src.index("scrub_qt_env()") < src.index("app import main")
