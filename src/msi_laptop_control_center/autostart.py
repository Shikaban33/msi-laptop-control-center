"""Start with Windows, elevated, without a UAC prompt: a Task Scheduler logon task.

A Run-key entry cannot start an elevated app silently, so the app registers a scheduled task for
the current user with "Run with highest privileges" (creating it needs administrator rights, which
the app has after its startup elevation). The task XML also turns off the Task Scheduler defaults
that would break a tray app: no start / stop on battery, and no 72-hour execution time limit.

All ``schtasks.exe`` calls go through an injectable runner, so tests never touch the real scheduler.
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

#: (argv) -> (returncode, combined output)
Runner = Callable[[Sequence[str]], tuple[int, str]]


class AutostartError(RuntimeError):
    pass


def _schtasks() -> str:
    return os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "schtasks.exe")


def _default_runner(argv: Sequence[str]) -> tuple[int, str]:
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        p = subprocess.run(list(argv), capture_output=True, text=True, timeout=15, creationflags=flags)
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
    def __init__(self, runner: Runner | None = None, temp_dir: Path | None = None) -> None:
        self._run = runner or _default_runner
        self._temp_dir = temp_dir

    @property
    def supported(self) -> bool:
        return sys.platform == "win32"

    def is_enabled(self) -> bool:
        rc, _ = self._run([_schtasks(), "/Query", "/TN", TASK_NAME])
        return rc == 0

    def enable(self) -> None:
        program, args, workdir = launch_command()
        xml = task_xml(program, args, workdir, _current_user())
        from . import config
        folder = self._temp_dir or config.config_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "autostart-task.xml"
        path.write_text(xml, encoding="utf-16")
        try:
            rc, out = self._run([_schtasks(), "/Create", "/TN", TASK_NAME, "/XML", str(path), "/F"])
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        if rc != 0:
            raise AutostartError(f"could not create the startup task: {out.strip() or rc}")
        log.info("autostart task created: %s %s", program, subprocess.list2cmdline(args))

    def disable(self) -> None:
        if not self.is_enabled():
            return
        rc, out = self._run([_schtasks(), "/Delete", "/TN", TASK_NAME, "/F"])
        if rc != 0:
            raise AutostartError(f"could not remove the startup task: {out.strip() or rc}")
        log.info("autostart task removed")
