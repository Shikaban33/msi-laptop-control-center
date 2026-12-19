"""Settings persistence: ``%APPDATA%\\MSILaptopControlCenter\\settings.json``.

- The directory can be overridden with ``$MSILCC_CONFIG_DIR`` (tests, portable use).
- Writes are atomic (temp file in the same directory + ``os.replace``) and debounced, so dragging a
  slider produces one write, not a hundred.
- The schema is `ui.controller.DEFAULT_SETTINGS`: missing keys get defaults, unknown keys and values
  of the wrong type/range are dropped with a log line, a corrupted file is moved to ``.bak`` and the
  defaults are used.

Qt is only imported when a debounced save is first scheduled.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_DIR_NAME = "MSILaptopControlCenter"
#: Folder used before the rename to "MSI Laptop Control Center"; its settings are copied over once.
OLD_APP_DIR_NAME = "MSI" + "ControlCenter"
ENV_CONFIG_DIR = "MSILCC_CONFIG_DIR"
SETTINGS_FILE = "settings.json"
SAVE_DELAY_MS = 500


def config_dir() -> Path:
    """Directory for settings, logs and the instance lock (not created here)."""
    env = os.environ.get(ENV_CONFIG_DIR)
    if env:
        return Path(env)
    base = os.environ.get("APPDATA") if sys.platform == "win32" else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / APP_DIR_NAME


def migrate_old_config() -> bool:
    """Copy settings.json from the pre-rename folder if the new folder has none yet. Returns True if copied.

    Only for the default location (never when $MSILCC_CONFIG_DIR is set). The old folder is left as is."""
    if os.environ.get(ENV_CONFIG_DIR):
        return False
    new = config_dir()
    old = new.with_name(OLD_APP_DIR_NAME) / SETTINGS_FILE
    target = new / SETTINGS_FILE
    if target.exists() or not old.is_file():
        return False
    try:
        new.mkdir(parents=True, exist_ok=True)
        target.write_bytes(old.read_bytes())
    except OSError as e:
        log.warning("settings: could not copy %s to %s: %s", old, target, e)
        return False
    log.info("settings: copied %s from the previous app folder %s", SETTINGS_FILE, old.parent)
    return True


def settings_path() -> Path:
    return config_dir() / SETTINGS_FILE


def log_dir() -> Path:
    return config_dir() / "logs"


def default_settings() -> dict[str, Any]:
    from .ui.controller import DEFAULT_SETTINGS
    return json.loads(json.dumps(DEFAULT_SETTINGS))   # deep copy (nested dicts)


# --- validation ------------------------------------------------------------------------------------

def _check_refresh(v: Any) -> bool:
    return 250 <= v <= 10_000


def _check_gpu_policy(v: Any) -> bool:
    return v in ("off", "when_active", "always")


def _check_temp_unit(v: Any) -> bool:
    return v in ("C", "F")


def _check_shift_mode(v: Any) -> bool:
    return v in ("", "eco", "silent", "balanced", "performance")


def _check_fan_mode(v: Any) -> bool:
    return v in ("", "auto", "silent", "basic", "advanced")


def _check_fan_curve(v: Any) -> bool:
    if not v:
        return True
    from .ui.controller import curve_from_json
    return curve_from_json(v) is not None


_CHECKS = {"refresh_ms": _check_refresh, "gpu_policy": _check_gpu_policy, "temp_unit": _check_temp_unit,
           "last_shift_mode": _check_shift_mode, "last_fan_mode": _check_fan_mode,
           "last_fan_curve": _check_fan_curve}


def _same_type(value: Any, default: Any) -> bool:
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, int):
        return isinstance(value, int) and not isinstance(value, bool)
    return isinstance(value, type(default))


def validate(raw: Any, dropped: list[str] | None = None) -> dict[str, Any]:
    """Merge `raw` over the defaults, keeping only known keys with valid values.

    The settings of the old "profiles" feature are removed first, with one info line and no "unknown key"
    warnings (`presets.drop_legacy_profiles`); the removed keys are appended to `dropped` when given."""
    settings = default_settings()
    if not isinstance(raw, dict):
        log.warning("settings: expected a JSON object, got %s; using defaults", type(raw).__name__)
        return settings
    from .presets import drop_legacy_profiles, is_valid_key, sanitize_custom_presets
    raw, removed = drop_legacy_profiles(raw)
    if dropped is not None:
        dropped.extend(removed)
    for key, value in raw.items():
        if key not in settings:
            log.warning("settings: dropping unknown key %r", key)
            continue
        if not _same_type(value, settings[key]):
            log.warning("settings: dropping %r=%r (expected %s)", key, value, type(settings[key]).__name__)
            continue
        check = _CHECKS.get(key)
        if check is not None and not check(value):
            log.warning("settings: dropping out-of-range %r=%r", key, value)
            continue
        if key == "custom_presets":
            value = sanitize_custom_presets(value)
        if key == "cpu_tuning_backup":
            from .cputune import sanitize_backup
            clean = sanitize_backup(value)
            if clean != value:
                log.warning("settings: dropped invalid entries from cpu_tuning_backup")
            value = clean
        if key == "overlay":
            from .ui.overlay_config import sanitize_overlay
            clean = sanitize_overlay(value)
            if clean != value:
                log.warning("settings: replaced invalid entries in overlay with defaults")
            value = clean
        settings[key] = value
    for key in ("auto_preset_ac", "auto_preset_battery", "active_preset"):
        if not is_valid_key(settings[key], settings["custom_presets"]):
            log.warning("settings: %s refers to unknown preset %r; cleared", key, settings[key])
            settings[key] = ""
    return settings


# --- file IO ---------------------------------------------------------------------------------------

def load(path: Path | None = None, dropped: list[str] | None = None) -> dict[str, Any]:
    """Read and validate the settings file. Never raises for file content problems. `dropped`: see
    `validate`."""
    path = path or settings_path()
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        log.info("settings: %s not found, using defaults", path)
        return default_settings()
    except OSError as e:
        log.error("settings: cannot read %s (%s), using defaults", path, e)
        return default_settings()
    try:
        # utf-8-sig: a file saved by Notepad with a BOM is still valid; undecodable bytes raise
        # UnicodeDecodeError (a ValueError) and are handled as corruption instead of crashing startup.
        raw = json.loads(data.decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("top level is not an object")
    except ValueError as e:
        bak = path.with_suffix(path.suffix + ".bak")
        log.error("settings: %s is corrupted (%s); moved to %s, using defaults", path, e, bak.name)
        try:
            os.replace(path, bak)
        except OSError as e2:
            log.error("settings: could not back up corrupted file: %s", e2)
        return default_settings()
    return validate(raw, dropped)


def save(settings: dict[str, Any], path: Path | None = None) -> None:
    """Atomically write `settings` (temp file + fsync + os.replace). Raises OSError on failure."""
    path = path or settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(settings, indent=2, sort_keys=True, ensure_ascii=False)
    # Unique temp name in the same directory (same volume => os.replace is atomic). Not `tempfile`:
    # it pulls in shutil/random and costs startup time for nothing.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(data)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: target briefly open (AV scanner, indexer)
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class SettingsStore:
    """Holds the last saved settings and writes changes after a short quiet period."""

    def __init__(self, path: Path | None = None, delay_ms: int = SAVE_DELAY_MS) -> None:
        self.path = path or settings_path()
        self.delay_ms = delay_ms
        self.settings: dict[str, Any] = {}
        self._saved: dict[str, Any] | None = None
        self._pending: dict[str, Any] | None = None
        self._timer: Any = None
        self.writes = 0
        #: Old "profiles" settings keys removed by the last `load` (the file is rewritten without them).
        self.dropped_legacy: list[str] = []

    def load(self) -> dict[str, Any]:
        dropped: list[str] = []
        self.settings = load(self.path, dropped)
        self._saved = json.loads(json.dumps(self.settings))
        self.dropped_legacy = dropped
        if dropped:
            # Write the cleaned settings right away, so the old keys are gone for good.
            self._saved = None
            self._pending = dict(self.settings)
            self.flush()
        return dict(self.settings)

    def schedule(self, settings: dict[str, Any]) -> None:
        """Slot for `Controller.settings_changed`: save after `delay_ms` without further changes."""
        self._pending = dict(settings)
        self.settings = dict(settings)
        if self._timer is None:
            from PySide6.QtCore import QTimer
            self._timer = QTimer()
            self._timer.setSingleShot(True)
            self._timer.setInterval(self.delay_ms)
            self._timer.timeout.connect(self.flush)
        self._timer.start()   # restarts the countdown

    @property
    def pending(self) -> bool:
        return self._pending is not None

    def flush(self) -> bool:
        """Write pending changes now (also called on exit). Returns True if a file was written."""
        if self._timer is not None:
            self._timer.stop()
        pending, self._pending = self._pending, None
        if pending is None or pending == self._saved:
            return False
        try:
            save(pending, self.path)
        except OSError as e:
            log.error("settings: could not save %s: %s", self.path, e)
            return False
        self._saved = json.loads(json.dumps(pending))
        self.writes += 1
        log.debug("settings saved to %s", self.path)
        return True
