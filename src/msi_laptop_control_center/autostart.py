"""Start with Windows, elevated, without a UAC prompt: a Task Scheduler logon task.

A Run-key entry cannot start an elevated app silently, so the app registers a scheduled task for
the current user with "Run with highest privileges" (creating it needs administrator rights, which
the app has after its startup elevation). The task XML also turns off the Task Scheduler defaults
that would break a tray app: no start / stop on battery, and no 72-hour execution time limit.

The task is registered through the Task Scheduler COM API with the XML passed as a string (no file a
non-admin process could swap), and only for a copy installed under Program Files (a logon task that
starts an elevated program from a user-writable folder would hand administrator rights to anyone who
replaces that program). The COM registrar, the program-location check and the ``schtasks.exe`` calls
(query / delete) are all injectable, so tests never touch the real scheduler.
"""
from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from xml.sax.saxutils import escape

log = logging.getLogger(__name__)

TASK_NAME = "MSI Laptop Control Center"
LOGON_DELAY = "PT10S"   # let Explorer create the tray before the app starts
SCHTASKS_TIMEOUT_S = 5   # a query normally takes ~0.1 s; a stuck Schedule service must not hang a worker

#: (argv) -> (returncode, combined output)
Runner = Callable[[Sequence[str]], tuple[int, str]]
#: (task name, task XML) -> None; raises on failure
Registrar = Callable[[str, str], None]
#: (program path) -> None; raises UnsafeLocationError when autostart must not use that program
LocationCheck = Callable[[str], None]

TASK_CREATE_OR_UPDATE = 6
TASK_LOGON_INTERACTIVE_TOKEN = 3
FOLDERID_PROGRAM_FILES = "{905E63B6-C1BF-494E-B29C-65B732D3D21A}"
FOLDERID_PROGRAM_FILES_X86 = "{7C5A40EF-A0FB-4BFC-874A-C0F2E0B9FA8E}"
INSTALL_HINT = r"C:\Program Files\MSILaptopControlCenter"


class AutostartError(RuntimeError):
    pass


class UnsafeLocationError(AutostartError):
    """The program is not in a folder that only administrators can change."""


def _system_dir() -> str:
    """System32 from GetSystemDirectoryW (not %SystemRoot%, which the caller's environment controls)."""
    if sys.platform == "win32":
        try:
            import ctypes
            buf = ctypes.create_unicode_buffer(260)
            n = ctypes.windll.kernel32.GetSystemDirectoryW(buf, len(buf))
            if 0 < n < len(buf):
                return buf.value
        except Exception:  # noqa: BLE001
            pass
    return r"C:\Windows\System32"


def _schtasks() -> str:
    return os.path.join(_system_dir(), "schtasks.exe")


def _default_runner(argv: Sequence[str]) -> tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=SCHTASKS_TIMEOUT_S, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def launch_command() -> tuple[str, list[str], str]:
    """(program, arguments, working directory) that start this app minimized to the tray."""
    if getattr(sys, "frozen", False):
        exe = sys.executable
        return exe, ["--minimized"], str(Path(exe).parent)
    exe = sys.executable
    if exe.lower().endswith("python.exe"):
        exe = exe[: -len("python.exe")] + "pythonw.exe"   # no console window at logon
    return exe, ["-m", __package__ or "msi_laptop_control_center", "--minimized"], os.getcwd()


def _com_error_text(e: BaseException) -> str:
    excepinfo = getattr(e, "excepinfo", None)
    if excepinfo and len(excepinfo) > 2 and excepinfo[2]:
        return str(excepinfo[2]).strip()
    return str(e) or type(e).__name__


def _com_register(name: str, xml: str) -> None:
    """Register (create or update) the task from its XML text via the Task Scheduler COM API."""
    import pythoncom  # type: ignore[import-not-found]
    import win32com.client  # type: ignore[import-not-found]

    # Called from the GUI thread, which Qt has normally initialised as an STA already: then this is a
    # balanced no-op (S_FALSE). A thread already in the MTA raises RPC_E_CHANGED_MODE; COM works anyway.
    try:
        pythoncom.CoInitialize()
        initialized = True
    except pythoncom.com_error:
        initialized = False
    try:
        svc = win32com.client.Dispatch("Schedule.Service")
        svc.Connect()
        svc.GetFolder("\\").RegisterTask(name, xml, TASK_CREATE_OR_UPDATE, None, None,
                                          TASK_LOGON_INTERACTIVE_TOKEN)
    finally:
        if initialized:
            pythoncom.CoUninitialize()


def _program_files_dirs() -> list[str]:
    from .config import known_folder
    return [d for d in (known_folder(FOLDERID_PROGRAM_FILES), known_folder(FOLDERID_PROGRAM_FILES_X86)) if d]


def _is_under(path: str, folder: str) -> bool:
    p, f = os.path.normcase(os.path.realpath(path)), os.path.normcase(os.path.realpath(folder))
    try:
        return os.path.commonpath([p, f]) == f and p != f
    except ValueError:      # different drives
        return False


def check_program_location(program: str, *, frozen: bool | None = None,
                           program_files: Sequence[str] | None = None) -> None:
    """Refuse autostart unless `program` is an installed build under Program Files.

    Program Files (and folders an installer creates in it) can only be changed by administrators,
    so nobody else can swap the program or its DLLs before the elevated logon task starts it. The
    folders come from SHGetKnownFolderPath, never from environment variables. A source checkout
    (not frozen) is always refused: its python.exe and package folder are user-writable."""
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    folder = os.path.dirname(os.path.realpath(program))
    advice = (f"Install the app under {INSTALL_HINT}\\ (copy the whole build folder there) and turn on "
              f"Start with Windows from that copy.")
    if not frozen:
        raise UnsafeLocationError("Start with Windows is only available for the installed app, not when "
                                  f"running from source. {advice}")
    dirs = _program_files_dirs() if program_files is None else list(program_files)
    if not any(_is_under(program, d) for d in dirs):
        raise UnsafeLocationError(
            f"Start with Windows is not available for a copy in {folder}: programs outside Program Files can "
            "be replaced without administrator rights, and this task starts the app as administrator. "
            f"{advice}")


def task_xml(program: str, args: Sequence[str], workdir: str, user: str) -> str:
    arguments = subprocess.list2cmdline(list(args))
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Starts {escape(TASK_NAME)} at logon (elevated, minimized to the tray).</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId><Delay>{LOGON_DELAY}</Delay></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>HighestAvailable</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(program)}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(workdir)}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _current_user() -> str:
    domain, user = os.environ.get("USERDOMAIN", ""), os.environ.get("USERNAME", "")
    return f"{domain}\\{user}" if domain and user else user


class Autostart:
    def __init__(self, runner: Runner | None = None, registrar: Registrar | None = None,
                 location_check: LocationCheck | None = None) -> None:
        self._run = runner or _default_runner
        self._register = registrar or _com_register
        self._check_location = location_check or check_program_location

    @property
    def supported(self) -> bool:
        return sys.platform == "win32"

    def is_enabled(self) -> bool:
        rc, _ = self._run([_schtasks(), "/Query", "/TN", TASK_NAME])
        return rc == 0

    def enable(self) -> None:
        program, args, workdir = launch_command()
        self._check_location(program)
        xml = task_xml(program, args, workdir, _current_user())
        try:
            self._register(TASK_NAME, xml)
        except Exception as e:  # noqa: BLE001 - COM errors, missing pywin32...
            raise AutostartError(f"could not create the startup task: {_com_error_text(e)}") from e
        log.info("autostart task created: %s %s", program, subprocess.list2cmdline(args))

    def disable(self) -> None:
        if not self.is_enabled():
            return
        rc, out = self._run([_schtasks(), "/Delete", "/TN", TASK_NAME, "/F"])
        if rc != 0:
            raise AutostartError(f"could not remove the startup task: {out.strip() or rc}")
        log.info("autostart task removed")
