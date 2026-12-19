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
import stat
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

APP_DIR_NAME = "MSILaptopControlCenter"
#: Folder used before the rename to "MSI Laptop Control Center"; its settings are copied over once.
OLD_APP_DIR_NAME = "MSI" + "ControlCenter"
ENV_CONFIG_DIR = "MSILCC_CONFIG_DIR"
SETTINGS_FILE = "settings.json"
SAVE_DELAY_MS = 500
#: A settings file larger than this is treated as corrupted without being parsed.
MAX_SETTINGS_BYTES = 1024 * 1024
#: Longest logged representation of a settings key/value (a hostile file cannot flood the log).
_LOG_VALUE_CHARS = 200

#: FOLDERID_RoamingAppData (%APPDATA%), see `known_folder`.
FOLDERID_ROAMING_APP_DATA = "{3EB685DB-65F9-4CF6-A03A-E3EF65729F3D}"


# --- elevation-safe locations ----------------------------------------------------------------------

@lru_cache(maxsize=1)
def _process_elevated() -> bool:
    """True when this process runs as administrator (Windows). Cached: it cannot change at runtime."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def known_folder(folder_id: str) -> str | None:
    """``SHGetKnownFolderPath`` for a FOLDERID GUID string; None off Windows or on failure.

    Unlike environment variables, the result cannot be steered by whoever started the process."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes
        from ctypes import wintypes

        class _GUID(ctypes.Structure):
            _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort),
                        ("d4", ctypes.c_ubyte * 8)]

        guid = _GUID()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(folder_id), ctypes.byref(guid))
        out = ctypes.c_wchar_p()
        get = ctypes.windll.shell32.SHGetKnownFolderPath
        get.argtypes = [ctypes.POINTER(_GUID), wintypes.DWORD, wintypes.HANDLE, ctypes.POINTER(ctypes.c_wchar_p)]
        get.restype = ctypes.c_long
        hr = get(ctypes.byref(guid), 0, None, ctypes.byref(out))
        try:
            return out.value if hr == 0 and out.value else None
        finally:
            ctypes.windll.ole32.CoTaskMemFree(out)
    except Exception:  # noqa: BLE001
        return None


_warned_env_ignored = False


def config_dir() -> Path:
    """Directory for settings and logs (not created here).

    When elevated, $MSILCC_CONFIG_DIR is ignored and %APPDATA% comes from the shell's known folder,
    so the environment of whoever started the process cannot redirect the elevated file operations."""
    global _warned_env_ignored
    elevated = _process_elevated()
    env = os.environ.get(ENV_CONFIG_DIR)
    if env and not elevated:
        return Path(env)
    if env and not _warned_env_ignored:
        _warned_env_ignored = True
        log.warning("settings: ignoring $%s while running as administrator", ENV_CONFIG_DIR)
    if sys.platform == "win32":
        base = (known_folder(FOLDERID_ROAMING_APP_DATA) if elevated else None) or os.environ.get("APPDATA")
    else:
        base = os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config") / APP_DIR_NAME


def _is_reparse_point(p: Path) -> bool:
    """Junction, symlink, mount point or other reparse point (does not follow it). Missing: False."""
    try:
        st = os.lstat(p)
    except FileNotFoundError:
        return False
    except OSError:
        return True          # cannot tell: treat as unsafe
    if stat.S_ISLNK(st.st_mode):
        return True
    return bool(getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def no_reparse_points(path: Path, root: Path | None = None) -> bool:
    """True if neither `root` nor any path component from `root` down to `path` is a reparse point.

    The elevated app creates, writes, renames and deletes files in the user-writable config folder; a
    junction or symlink planted there by a non-admin process could redirect those operations to any
    file on the system. Callers skip the operation when this returns False (a warning is logged).
    `root` defaults to the config dir, or to `path`'s parent when `path` is outside it."""
    root = config_dir() if root is None else root
    try:
        rel = Path(path).relative_to(root)
    except ValueError:
        root, rel = Path(path).parent, Path(Path(path).name)
    current = Path(root)
    for part in (None, *rel.parts):
        if part is not None:
            current = current / part
        if _is_reparse_point(current):
            log.warning("refusing to touch %s: %s is a junction/symbolic link (reparse point)", path, current)
            return False
    return True


def _short(value: Any) -> str:
    text = repr(value)
    return text if len(text) <= _LOG_VALUE_CHARS else text[:_LOG_VALUE_CHARS] + "...(truncated)"


def migrate_old_config() -> bool:
    """Copy settings.json from the pre-rename folder if the new folder has none yet. Returns True if copied.

    Only for the default location (never when $MSILCC_CONFIG_DIR is set). The old folder is left as is."""
    if os.environ.get(ENV_CONFIG_DIR) and not _process_elevated():
        return False
    new = config_dir()
    old = new.with_name(OLD_APP_DIR_NAME) / SETTINGS_FILE
    target = new / SETTINGS_FILE
    if not no_reparse_points(target, new) or not no_reparse_points(old, old.parent):
        return False
    if target.exists() or not old.is_file():
        return False
    try:
        new.mkdir(parents=True, exist_ok=True)
        if not no_reparse_points(target, new):
            return False
        data = old.read_bytes()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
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


def validate(raw: Any, dropped: list[str] | None = None, extras: dict[str, Any] | None = None) -> dict[str, Any]:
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
            if extras is not None and isinstance(key, str):
                # Probably written by a newer version: not used here, but written back unchanged so
                # running an older build does not erase the newer build's settings.
                extras[key] = value
                log.info("settings: keeping unknown key %s (not used by this version)", _short(key))
            else:
                log.warning("settings: dropping unknown key %s", _short(key))
            continue
        if not _same_type(value, settings[key]):
            log.warning("settings: dropping %r=%s (expected %s)", key, _short(value), type(settings[key]).__name__)
            continue
        check = _CHECKS.get(key)
        if check is not None and not check(value):
            log.warning("settings: dropping out-of-range %r=%s", key, _short(value))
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
            log.warning("settings: %s refers to unknown preset %s; cleared", key, _short(settings[key]))
            settings[key] = ""
    return settings


# --- file IO ---------------------------------------------------------------------------------------

def _backup_corrupted(path: Path) -> None:
    bak = path.with_suffix(path.suffix + ".bak")
    if not (no_reparse_points(path) and no_reparse_points(bak)):
        log.error("settings: not backing up %s (unsafe location)", path)
        return
    try:
        os.replace(path, bak)
    except OSError as e2:
        log.error("settings: could not back up corrupted file: %s", e2)
        return
    log.error("settings: moved the corrupted file to %s", bak.name)


def load(path: Path | None = None, dropped: list[str] | None = None,
         digest: list[str] | None = None, extras: dict[str, Any] | None = None) -> dict[str, Any]:
    """Read and validate the settings file. Never raises for file content problems (anything that goes
    wrong while parsing or validating counts as a corrupted file: backup + defaults). `dropped`: see
    `validate`. `digest`: receives the SHA-256 (hex) of the bytes that were parsed, if a file was read."""
    path = path or settings_path()
    if not no_reparse_points(path):
        log.error("settings: %s is behind a junction/symbolic link; using defaults", path)
        return default_settings()
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_SETTINGS_BYTES + 1)
    except FileNotFoundError:
        log.info("settings: %s not found, using defaults", path)
        return default_settings()
    except OSError as e:
        log.error("settings: cannot read %s (%s), using defaults", path, e)
        return default_settings()
    if digest is not None:
        digest.append(_sha256(data))
    try:
        if len(data) > MAX_SETTINGS_BYTES:
            raise ValueError(f"larger than {MAX_SETTINGS_BYTES} bytes")
        # utf-8-sig: a file saved by Notepad with a BOM is still valid; undecodable bytes raise
        # UnicodeDecodeError (a ValueError) and are handled as corruption instead of crashing startup.
        raw = json.loads(data.decode("utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError("top level is not an object")
        return validate(raw, dropped, extras)
    except Exception as e:  # noqa: BLE001 - ValueError, RecursionError (deep nesting), MemoryError, ...
        log.error("settings: %s is corrupted (%s: %s); using defaults", path, type(e).__name__, _short(str(e)))
        _backup_corrupted(path)
        return default_settings()


def _sha256(data: bytes) -> str:
    import hashlib
    return hashlib.sha256(data).hexdigest()


def save(settings: dict[str, Any], path: Path | None = None) -> str:
    """Atomically write `settings` (temp file + fsync + os.replace). Returns the SHA-256 (hex) of the
    written bytes. Raises OSError on failure, also when the folder or file is a junction/symbolic link
    (nothing is written then)."""
    path = path or settings_path()
    if not no_reparse_points(path):
        raise OSError(f"{path} is behind a junction/symbolic link; not written")
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(settings, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    # Unique temp name in the same directory (same volume => os.replace is atomic). Not `tempfile`:
    # it pulls in shutil/random and costs startup time for nothing. O_EXCL: never reuse (or follow) an
    # existing file/link of that name; a fresh name is tried instead.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for n in range(100):
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{n}.tmp")
        if not no_reparse_points(tmp):
            raise OSError(f"{path.parent} is a junction/symbolic link; not written")
        try:
            fd = os.open(tmp, flags, 0o600)
            break
        except FileExistsError:
            continue
    else:
        raise OSError(f"could not create a temporary file next to {path}")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                if not no_reparse_points(path):
                    raise OSError(f"{path} is behind a junction/symbolic link; not written")
                os.replace(tmp, path)
                break
            except PermissionError:  # Windows: target briefly open (AV scanner, indexer)
                if attempt == 4:
                    raise
                time.sleep(0.05 * (attempt + 1))
    except BaseException:
        try:
            if no_reparse_points(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise
    return _sha256(payload)


# --- integrity record for risky settings -----------------------------------------------------------

#: Admin-only record of the last settings.json content the (elevated) app wrote itself.
HASH_REG_KEY = r"SOFTWARE\MSILaptopControlCenter"
HASH_REG_VALUE = "SettingsHash"
CURVE_WRITES_RESET_NOTICE = ("Experimental fan curve writes were turned off because settings.json was changed "
                             "outside the app. Turn them on again in Settings if you did this.")


class RegistryHashStore:
    """``HKLM\\SOFTWARE\\MSILaptopControlCenter`` value ``SettingsHash`` (only administrators can write
    HKLM). `get` returns None when there is no record or it cannot be read; `set` raises OSError."""

    def get(self) -> str | None:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, HASH_REG_KEY, 0, winreg.KEY_READ) as k:
                value, kind = winreg.QueryValueEx(k, HASH_REG_VALUE)
        except (OSError, ImportError):
            return None
        return value if kind == winreg.REG_SZ and isinstance(value, str) else None

    def set(self, digest: str) -> None:
        import winreg
        with winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, HASH_REG_KEY, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, HASH_REG_VALUE, 0, winreg.REG_SZ, digest)


def default_hash_store() -> Any:
    """The real record (Windows only); None elsewhere (no check)."""
    return RegistryHashStore() if sys.platform == "win32" else None


class SettingsStore:
    """Holds the last saved settings and writes changes after a short quiet period."""

    def __init__(self, path: Path | None = None, delay_ms: int = SAVE_DELAY_MS, *,
                 hash_store: Any = ..., elevated: Any = None) -> None:
        """hash_store: object with get() / set(digest) (see `RegistryHashStore`); None disables the
        integrity check; default: `default_hash_store()`. elevated: () -> bool, default: this process."""
        self.path = path or settings_path()
        self.hash_store = default_hash_store() if hash_store is ... else hash_store
        self._elevated = elevated or _process_elevated
        #: True when the last `load` turned experimental_curve_writes off (file changed outside the app).
        self.curve_writes_reset = False
        self.delay_ms = delay_ms
        self.settings: dict[str, Any] = {}
        self._saved: dict[str, Any] | None = None
        self._pending: dict[str, Any] | None = None
        #: Unknown top-level keys of the loaded file (newer app version), written back unchanged.
        self._extras: dict[str, Any] = {}
        self._timer: Any = None
        self.writes = 0
        #: Old "profiles" settings keys removed by the last `load` (the file is rewritten without them).
        self.dropped_legacy: list[str] = []

    def load(self) -> dict[str, Any]:
        dropped: list[str] = []
        digest: list[str] = []
        try:
            extras: dict[str, Any] = {}
            self.settings = load(self.path, dropped, digest, extras)
            self._extras = extras
        except Exception:  # noqa: BLE001 - settings must never stop the app from starting
            log.exception("settings: could not load %s; using defaults", self.path)
            dropped = []
            self.settings = default_settings()
        self._saved = json.loads(json.dumps(self.settings))
        self.dropped_legacy = dropped
        self.curve_writes_reset = False
        if self.settings.get("experimental_curve_writes") and not self._file_trusted(digest[-1] if digest else None):
            log.warning("settings: %s was changed outside the app; experimental fan curve writes turned off",
                        self.path)
            self.settings["experimental_curve_writes"] = False
            self.curve_writes_reset = True
        if dropped or self.curve_writes_reset:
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

    def _file_trusted(self, digest: str | None) -> bool:
        """Whether the loaded file is the one this app last wrote (per the admin-only record)."""
        if self.hash_store is None:
            return True
        try:
            recorded = self.hash_store.get()
        except Exception:  # noqa: BLE001 - unreadable record = no record
            recorded = None
        if digest is not None and recorded == digest:
            return True
        if recorded is None and digest is not None and self._elevated():
            # First run with this check (no record yet): accept the current file once.
            log.info("settings: no integrity record yet; recording the current settings file")
            self._record(digest)
            return True
        return False

    def _record(self, digest: str) -> None:
        if self.hash_store is None or not self._elevated():
            return
        try:
            self.hash_store.set(digest)
        except Exception as e:  # noqa: BLE001
            log.warning("settings: could not record the settings hash: %s", e)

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
            digest = save({**self._extras, **pending}, self.path)
        except OSError as e:
            log.error("settings: could not save %s: %s", self.path, e)
            return False
        self._record(digest)
        self._saved = json.loads(json.dumps(pending))
        self.writes += 1
        log.debug("settings saved to %s", self.path)
        return True
