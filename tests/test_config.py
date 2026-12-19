"""Settings persistence: defaults, validation, corruption handling, atomic + debounced writes."""
import json
import logging
import time

from msi_laptop_control_center import config
from msi_laptop_control_center.ui.controller import DEFAULT_SETTINGS


def test_config_dir_from_env(config_dir):
    assert config.config_dir() == config_dir
    assert config.settings_path() == config_dir / "settings.json"
    assert config.log_dir() == config_dir / "logs"


def test_missing_file_gives_defaults(config_dir):
    s = config.load()
    assert s == DEFAULT_SETTINGS
    s["custom_presets"]["x"] = {}                 # deep copy: defaults are never mutated
    assert DEFAULT_SETTINGS["custom_presets"] == {}


def test_roundtrip(config_dir):
    s = config.default_settings()
    s.update(refresh_ms=2000, temp_unit="F", hw_writes_enabled=True)
    config.save(s)
    assert config.load() == s
    assert [p.name for p in config_dir.iterdir()] == ["settings.json"]   # no temp files left


def test_invalid_values_dropped_with_log(config_dir, caplog):
    config_dir.mkdir()
    (config_dir / "settings.json").write_text(json.dumps({
        "refresh_ms": 50,                 # out of range
        "temp_unit": "K",                 # invalid choice
        "hw_writes_enabled": "no",        # wrong type
        "start_minimized": 1,             # int is not bool
        "gpu_policy": "off",              # valid
        "bogus": 1,                       # unknown
        "auto_preset_ac": "custom:Missing",   # unknown preset
    }))
    with caplog.at_level(logging.WARNING, logger="msi_laptop_control_center.config"):
        s = config.load()
    assert s["refresh_ms"] == DEFAULT_SETTINGS["refresh_ms"]
    assert s["temp_unit"] == "C"
    assert s["hw_writes_enabled"] is True      # the default, not the bad value
    assert s["start_minimized"] is False
    assert s["gpu_policy"] == "off"
    assert "bogus" not in s
    assert s["auto_preset_ac"] == ""
    text = caplog.text
    for key in ("refresh_ms", "temp_unit", "hw_writes_enabled", "bogus", "auto_preset_ac"):
        assert key in text


def test_invalid_custom_presets_dropped(config_dir):
    config_dir.mkdir()
    good = {"shift_mode": "silent", "fan_mode": "auto", "cooler_boost": False, "curve": None, "max_p": 40}
    (config_dir / "settings.json").write_text(json.dumps({"custom_presets": {
        "Quiet": good,
        "Broken": {"shift_mode": "warp"},
        "BadCurve": {"fan_mode": "advanced", "curve": {"cpu": [[50, 999]], "gpu": [[50, 50]]}},
        "BadCap": {"max_p": 101},
        "eco": {},                                   # built-in name
    }, "auto_preset_battery": "custom:Quiet", "active_preset": "custom:Broken"}))
    s = config.load()
    assert list(s["custom_presets"]) == ["Quiet"]
    assert s["custom_presets"]["Quiet"]["max_p"] == 40 and s["custom_presets"]["Quiet"]["epp"] is None
    assert s["auto_preset_battery"] == "custom:Quiet"
    assert s["active_preset"] == ""


def test_corrupted_file_backed_up(config_dir, caplog):
    config_dir.mkdir()
    path = config_dir / "settings.json"
    path.write_text("{not json")
    with caplog.at_level(logging.ERROR):
        s = config.load()
    assert s == DEFAULT_SETTINGS
    assert not path.exists()
    assert (config_dir / "settings.json.bak").read_text() == "{not json"
    assert "corrupted" in caplog.text


def test_non_object_is_corrupted(config_dir):
    config_dir.mkdir()
    (config_dir / "settings.json").write_text("[1, 2]")
    assert config.load() == DEFAULT_SETTINGS
    assert (config_dir / "settings.json.bak").exists()


def test_save_replaces_atomically(config_dir):
    s = config.default_settings()
    config.save(s)
    s["refresh_ms"] = 500
    config.save(s)
    assert json.loads(config.settings_path().read_text())["refresh_ms"] == 500
    assert sorted(p.name for p in config_dir.iterdir()) == ["settings.json"]


def _pump(app, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def test_debounced_save(config_dir, _qt_application):
    app = _qt_application
    store = config.SettingsStore(delay_ms=80)
    s = store.load()
    for ms in range(1000, 1100):          # e.g. a slider being dragged
        store.schedule({**s, "refresh_ms": ms})
    assert store.writes == 0 and store.pending
    assert not config.settings_path().exists()
    _pump(app, 0.3)
    assert store.writes == 1 and not store.pending
    assert config.load()["refresh_ms"] == 1099


def test_flush_writes_pending_and_skips_unchanged(config_dir):
    store = config.SettingsStore(delay_ms=10_000)
    s = store.load()
    store.schedule({**s, "temp_unit": "F"})
    assert store.flush() is True
    assert config.load()["temp_unit"] == "F"
    store.schedule({**s, "temp_unit": "F"})
    assert store.flush() is False          # identical to what is on disk
    assert store.flush() is False          # nothing pending
    assert store.writes == 1


def test_review_bom_file_is_accepted(config_dir):
    """Notepad saves UTF-8 with a BOM; that used to be treated as corruption (settings lost)."""
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_bytes(b"\xef\xbb\xbf" + json.dumps({"temp_unit": "F"}).encode())
    assert config.load()["temp_unit"] == "F"
    assert not (config_dir / "settings.json.bak").exists()


def test_review_undecodable_file_is_corruption_not_a_crash(config_dir):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_bytes(b"\xff\xfe{\x00garbage\x80")
    assert config.load() == DEFAULT_SETTINGS
    assert (config_dir / "settings.json.bak").exists()


def test_review_truncated_json_and_wrong_types(config_dir):
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_text('{"hw_writes_enabled": fa', encoding="utf-8")
    assert config.load() == DEFAULT_SETTINGS      # corrupted file -> defaults
    (config_dir / "settings.json").write_text(json.dumps(
        {"hw_writes_enabled": "no", "last_shift_mode": "turbo",
         "experimental_curve_writes": 1, "refresh_ms": "1000", "custom_presets": [],
         "auto_preset_ac": "ghost", "evil": {"x": 1}}), encoding="utf-8")
    s = config.load()
    assert s == DEFAULT_SETTINGS          # wrong types / unknown values fall back to defaults


def test_old_settings_folder_migrated(tmp_path, monkeypatch):
    monkeypatch.delenv("MSILCC_CONFIG_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    old = tmp_path / config.OLD_APP_DIR_NAME
    old.mkdir()
    (old / "settings.json").write_text('{"temp_unit": "F"}', encoding="utf-8")
    assert config.migrate_old_config() is True
    assert config.load()["temp_unit"] == "F"
    assert config.migrate_old_config() is False          # only once: the new file exists now


# --- security hardening -------------------------------------------------------------------------------

import os  # noqa: E402

import pytest  # noqa: E402


def _junction(link, target):
    """Directory junction (no privilege needed); skipped where it cannot be created."""
    try:
        import _winapi
        target.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(target), str(link))
    except (ImportError, AttributeError, OSError) as e:
        pytest.skip(f"junctions unavailable: {e}")


def test_reparse_helper(tmp_path):
    root = tmp_path / "cfg"
    root.mkdir()
    assert config.no_reparse_points(root / "settings.json", root)
    assert config.no_reparse_points(root / "missing" / "x.log", root)
    _junction(root / "logs", tmp_path / "elsewhere")
    assert not config.no_reparse_points(root / "logs" / "msilcc.log", root)
    assert config.no_reparse_points(root / "settings.json", root)


def test_junction_config_dir_never_written(tmp_path, monkeypatch):
    victim = tmp_path / "victim"
    cfg = tmp_path / "cfg"
    _junction(cfg, victim)
    monkeypatch.setenv("MSILCC_CONFIG_DIR", str(cfg))
    (victim / "settings.json").write_text("not json", encoding="utf-8")
    assert config.load() == DEFAULT_SETTINGS                # not read through the junction
    assert sorted(p.name for p in victim.iterdir()) == ["settings.json"]   # no .bak rename
    with pytest.raises(OSError, match="junction"):
        config.save(config.default_settings())
    store = config.SettingsStore()
    store.load()
    store._pending = dict(store.settings, temp_unit="F")
    assert store.flush() is False                           # logged, settings stay in memory
    assert sorted(p.name for p in victim.iterdir()) == ["settings.json"]


def test_junction_settings_file_target(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _junction(cfg / "settings.json.bak", tmp_path / "bakdir")
    monkeypatch.setenv("MSILCC_CONFIG_DIR", str(cfg))
    (cfg / "settings.json").write_text("{broken", encoding="utf-8")
    assert config.load() == DEFAULT_SETTINGS
    assert (cfg / "settings.json").exists()                 # backup refused: the .bak is a junction


def test_log_dir_junction_disables_file_log(tmp_path):
    from msi_laptop_control_center import app as appmod
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    _junction(cfg / "logs", tmp_path / "elsewhere")
    try:
        assert appmod.setup_logging("INFO", cfg / "logs") is None
        logging.getLogger("x").warning("hello")
    finally:
        appmod.teardown_logging()
    assert not list((tmp_path / "elsewhere").iterdir())


def test_rotation_refuses_junctioned_backup(tmp_path):
    from msi_laptop_control_center import app as appmod
    _junction(tmp_path / "x.log.1", tmp_path / "elsewhere")
    h = appmod.SizeRotatingFileHandler(tmp_path / "x.log", max_bytes=100, backups=2)
    h.setFormatter(logging.Formatter("%(message)s"))
    for i in range(10):
        h.emit(logging.LogRecord("t", logging.INFO, __file__, 1, f"line {i} " + "x" * 30, None, None))
    h.close()
    assert not list((tmp_path / "elsewhere").iterdir())     # nothing renamed into/through the junction


def test_save_temp_file_is_exclusive(config_dir, monkeypatch):
    import threading
    config_dir.mkdir()
    first = config_dir / f".settings.json.{os.getpid()}.{threading.get_ident()}.0.tmp"
    first.write_text("someone else's file", encoding="utf-8")
    s = config.default_settings()
    s["temp_unit"] = "F"
    digest = config.save(s)
    assert config.load()["temp_unit"] == "F"
    assert first.read_text(encoding="utf-8") == "someone else's file"     # never reused or truncated
    import hashlib
    assert digest == hashlib.sha256((config_dir / "settings.json").read_bytes()).hexdigest()


@pytest.mark.parametrize("content", [
    b"[" * 100_000 + b"]" * 100_000,
    b'{"a":' * 50_000 + b"1" + b"}" * 50_000,
    b" " * (config.MAX_SETTINGS_BYTES + 1),
])
def test_hostile_files_are_corrupted(config_dir, content):
    config_dir.mkdir()
    (config_dir / "settings.json").write_bytes(content)
    assert config.load() == DEFAULT_SETTINGS
    assert (config_dir / "settings.json.bak").read_bytes() == content
    assert not (config_dir / "settings.json").exists()


def test_store_load_survives_unexpected_errors(config_dir, monkeypatch):
    config.save(config.default_settings())

    def boom(*a, **k):
        raise MemoryError("simulated")
    monkeypatch.setattr(config, "load", boom)
    assert config.SettingsStore().load() == DEFAULT_SETTINGS


def test_validation_log_values_truncated(config_dir, caplog):
    config_dir.mkdir()
    huge = "y" * 100_000
    (config_dir / "settings.json").write_text(json.dumps({"temp_unit": huge, "k" * 50_000: 1}))
    with caplog.at_level(logging.WARNING, logger="msi_laptop_control_center.config"):
        config.load()
    assert caplog.records and all(len(r.getMessage()) < 1000 for r in caplog.records)


def test_config_dir_ignores_env_when_elevated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_process_elevated", lambda: True)
    monkeypatch.setattr(config, "known_folder", lambda fid: str(tmp_path / "Roaming"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "evil"))
    assert config.config_dir() == tmp_path / "Roaming" / config.APP_DIR_NAME
    monkeypatch.setattr(config, "known_folder", lambda fid: None)            # lookup failed: old logic
    assert config.config_dir() == tmp_path / "evil" / config.APP_DIR_NAME


def test_known_folder_matches_appdata():
    import sys
    if sys.platform != "win32":
        assert config.known_folder(config.FOLDERID_ROAMING_APP_DATA) is None
        return
    real = os.environ.get("APPDATA")
    got = config.known_folder(config.FOLDERID_ROAMING_APP_DATA)
    assert got and real and os.path.normcase(got) == os.path.normcase(real)


# --- settings integrity record (experimental curve writes) -------------------------------------------

class FakeHashStore:
    def __init__(self, value=None, fail_get=False):
        self.value, self.fail_get, self.sets = value, fail_get, []

    def get(self):
        if self.fail_get:
            raise OSError("registry unavailable")
        return self.value

    def set(self, digest):
        self.sets.append(digest)
        self.value = digest


def _write_curve_settings(config_dir, curves=True):
    s = config.default_settings()
    s.update(experimental_curve_writes=curves, temp_unit="F")
    return config.save(s)


def test_curve_writes_kept_when_hash_matches(config_dir):
    digest = _write_curve_settings(config_dir)
    store = config.SettingsStore(hash_store=FakeHashStore(digest), elevated=lambda: False)
    s = store.load()
    assert s["experimental_curve_writes"] is True and not store.curve_writes_reset


def test_curve_writes_off_when_file_changed_outside(config_dir):
    _write_curve_settings(config_dir)
    hs = FakeHashStore("0" * 64)
    store = config.SettingsStore(hash_store=hs, elevated=lambda: True)
    s = store.load()
    assert s["experimental_curve_writes"] is False and store.curve_writes_reset
    assert s["temp_unit"] == "F" and s["hw_writes_enabled"] is True      # everything else kept
    assert config.load()["experimental_curve_writes"] is False          # persisted: notice is one-time
    import hashlib
    assert hs.value == hashlib.sha256((config_dir / "settings.json").read_bytes()).hexdigest()


def test_curve_writes_first_run_accepted_when_elevated(config_dir):
    digest = _write_curve_settings(config_dir)
    hs = FakeHashStore(None)
    store = config.SettingsStore(hash_store=hs, elevated=lambda: True)
    assert store.load()["experimental_curve_writes"] is True and hs.sets == [digest]


@pytest.mark.parametrize("hs", [FakeHashStore(None), FakeHashStore("x", fail_get=True)])
def test_curve_writes_off_without_record_when_not_elevated(config_dir, hs):
    _write_curve_settings(config_dir)
    store = config.SettingsStore(hash_store=hs, elevated=lambda: False)
    assert store.load()["experimental_curve_writes"] is False and store.curve_writes_reset
    assert hs.sets == []                                    # never written when not elevated


def test_hw_writes_not_checked(config_dir):
    s = config.default_settings()
    s.update(hw_writes_enabled=True, experimental_curve_writes=False)
    config.save(s)
    hs = FakeHashStore("mismatch")
    store = config.SettingsStore(hash_store=hs, elevated=lambda: False)
    assert store.load()["hw_writes_enabled"] is True and not store.curve_writes_reset


def test_flush_records_hash_only_when_elevated(config_dir):
    import hashlib
    hs = FakeHashStore(None)
    elevated = [False]
    store = config.SettingsStore(hash_store=hs, elevated=lambda: elevated[0])
    store.load()
    store._pending = dict(store.settings, temp_unit="F")
    assert store.flush() and hs.sets == []
    elevated[0] = True
    store._pending = dict(store.settings, temp_unit="C")
    assert store.flush()
    assert hs.sets == [hashlib.sha256((config_dir / "settings.json").read_bytes()).hexdigest()]
