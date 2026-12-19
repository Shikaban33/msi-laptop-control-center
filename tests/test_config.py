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
