# MSI Laptop Control Center: architecture and rules

Target machine: **MSI Katana 15 B13VGK** (i7-13xxxH + RTX 4070 Laptop), Windows 11.
Stack: Python 3.12, PySide6-Essentials, psutil, managed with **uv** and driven with **make**.

## HARD SAFETY RULES (apply to every agent, no exceptions)

1. **Never touch the real hardware or system settings.** Do not run anything that invokes MSI WMI methods,
   writes/reads the EC, changes power plans (`powercfg`, `powrprof` calls), creates/queries scheduled tasks
   (`schtasks`), runs MSI tools, or launches the app with the real backend. Do not run `nvidia-smi` or NVML
   either. All runs/tests use `MockBackend` (`--mock` / `MSILCC_BACKEND=mock`, which also uses
   `MockPowerPlans`, never elevates and has no autostart) and Qt in offscreen mode (`QT_QPA_PLATFORM=offscreen`).
2. Allowed commands: `uv add/sync/run`, `make lint|test|check`, `pytest`, `python -m compileall`,
   import checks, offscreen Qt smoke tests with the mock backend, web research.
3. Real-backend code must be written defensively. Hardware writes are **on by default by the user's
   choice** (`hw_writes_enabled=True`), but every write still needs `Capabilities.can_write` (known EC map
   for the model/firmware), is validated against `hw/safety.py` and verified by read-back; the user can
   turn writes off in Settings. Fan curve writes stay experimental and off. Restore firmware AUTO fan mode
   on close/crash (atexit + Qt aboutToQuit). Startup may re-apply only the remembered performance mode.
4. Auto-elevation (`main(auto_elevate=True)` from the entry points, `uac_admin` in the spec), the
   "Start with Windows" logon task (`autostart.py`) and power plan switching (`powerplan.py`) are
   user-requested features: their system calls happen only at runtime on the real backend (power plan switch and
   startup task create/delete only on user action). Tests never elevate (`main()` defaults to `auto_elevate=False`), and use
   injected fakes (`Autostart(runner=...)`, `WindowsPowerPlans(powrprof=..., kernel32=...)`,
   `MockPowerPlans`, `WindowsProcessorTuning(powrprof=..., kernel32=...)`, `MockProcessorTuning`). No registry writes; no network calls at runtime.

## Layout (src/msi_laptop_control_center/)

| Package | Owner agent | Purpose |
|---|---|---|
| `hw/base.py` | contract (given) | `Backend` ABC + dataclasses. Do not rename. |
| `hw/mock.py`, `hw/msi_wmi.py`, `hw/ec_map.py`, `hw/safety.py`, `hw/__init__.py` (`create_backend(name)`) | Agent 1: hardware backend | Device control |
| `telemetry/` (`sensors.py`, `gpu.py`, `poller.py`, `snapshot.py`) | Agent 2: telemetry | Fast, low-overhead sensor collection |
| `ui/` (`main_window.py`, `pages/`, `widgets/`, `theme.py`, `tray.py`) | Agent 3: UI | PySide6 interface |
| `app.py`, `__main__.py`, `config.py`, `Makefile`, packaging, `tests/` overall | Agent 4: integration | Wiring, elevation, persistence (incl. one-time copy from `%APPDATA%\MSIControlCenter`), packaging, final QA |
| `powerplan.py` (`PowerPlans`, `WindowsPowerPlans` via powrprof.dll/ctypes, `MockPowerPlans`, `create_power_plans`) | Agent 4: integration | Windows power plan list/switch, Power Options; Windows 11 power mode overlay (`supports_overlay`, `overlay()`, `set_overlay()` via the undocumented powrprof exports `PowerGetEffectiveOverlayScheme` / `PowerSetActiveOverlayScheme(GUID by value)`, current power source only; `supports_overlay` False when the exports are missing); used by the Performance page card and the tray submenu |
| `cputune.py` (`CpuTopology`/`read_topology` via kernel32 `GetLogicalProcessorInformationEx`, `ProcessorTuning`, `WindowsProcessorTuning` via powrprof, `MockProcessorTuning`, presets, `create_cpu_tuning`/`create_cpu_topology`) | Agent 4: integration | Per-core layout for the dashboard Cores view; processor settings of the active power plan (turbo, max state per efficiency class, EPP, scheduling policy) for the Performance page Processor tuning card. Originals saved per power plan in `cpu_tuning_backup` (`{scheme GUID: {alias: [ac, dc]}}`) before that plan's first change; restore only touches the active plan. Writes only on user action; tests use fakes (`WindowsProcessorTuning(powrprof=..., kernel32=...)`, `read_topology(kernel32=...)`) |
| `presets.py` (`SystemPreset`, `BUILTIN_PRESETS`, `PRESETS_BY_KEY`, `apply_preset(controller, key) -> PresetResult`, custom presets: `save_current_preset`/`update_preset_from_current`/`rename_preset`/`delete_preset`, `sanitize_custom_presets`, `drop_legacy_profiles`, `PresetManager`), `ui/widgets/presets_card.py` | Agent 4: integration | Built-in Eco/Normal/High/Extreme presets plus up to 16 custom presets in `settings["custom_presets"]` (`{name: SystemPreset.to_dict()}`, key `"custom:<name>"`; every field may be None = left unchanged, logged only). "Save current" captures `controller.state`, `cpu_tuning_values` (AC), `active_power_plan`, `power_overlay`. `PresetManager` (attached as `controller.presets` by `app.py`) applies `auto_preset_ac`/`auto_preset_battery` on a debounced charger change, only while `can_write`. Old `profiles`/`auto_profile_*` settings are NOT migrated (user's choice): `drop_legacy_profiles` (called first in `config.validate` and `controller._sanitize`) removes them with one info log line, and `SettingsStore.load` rewrites the file at once without them. Only Controller methods are used (order: power plan → overlay → `apply_cpu_tuning` → shift mode → `apply_fan_settings` → Cooler Boost), so the safety checks, read-only gate, worker queue, per-plan processor backup and fan memory apply. MSI parts are skipped while `read_only_reason()` is set; ADVANCED falls back to AUTO when curves cannot be written; a missing Balanced plan skips the plan step. Last applied key in `settings["active_preset"]`; the summary goes out on `Controller.info` (info toast). Shown at the top of the Performance page and as a tray submenu |
| `ui/overlay.py` (`StatsOverlay`, `OverlaySettingsDialog`, `OverlayManager`, `metric_values`, `update_overlay`/`set_overlay_enabled`), `ui/overlay_config.py` (pure: `OVERLAY_METRICS`, `DEFAULT_OVERLAY`, `sanitize_overlay`) | Agent 3: UI | Always-on-top stats OSD (frameless `Qt.Tool`, translucent, `WA_QuitOnClose` off; no FPS, borderless games only). Single source of truth is `settings["overlay"]` (one dict, sanitised by `controller._sanitize` and `config.validate`); `OverlayManager` (built in `ui.build`, attached as `controller.overlay`, hidden on `aboutToQuit`) follows `settings_changed` and builds the widget lazily. Rows are rebuilt only when metrics/headers/font change; snapshots set changed texts only, and only while visible. Toggles: Dashboard header button (`Page.header_actions`), tray action, Settings page. `Controller.set_overlay_visible` keeps the poller at `refresh_ms` while the overlay is on screen even when the window is hidden. Named layouts live in the same dict (`layouts` {name: appearance [+ position]}, `active_layout`; built-ins `BUILTIN_LAYOUTS` are not stored); helpers `apply/save/update/rename/delete_overlay_layout`, `fill_layouts_menu` (overlay context menu + tray "Overlay layouts") |
| `autostart.py` (`Autostart`, task XML) | Agent 4: integration | Start with Windows: Task Scheduler logon task, highest privileges, 10 s delay, `--minimized`; `schtasks` via an injectable runner |
| `hw/null.py` (`NullBackend`), `tools/`, `packaging/` | Agent 4: integration | Telemetry-only fallback, dev tools, PyInstaller spec |

Tests go in `tests/` (pytest), named `test_<area>_*.py`. Shared fakes: `tests/fakes.py`; `tests/conftest.py`
gives every test its own `MSILCC_CONFIG_DIR`, so tests never touch the real `%APPDATA%`.

## Performance targets
- Idle CPU usage of the app under 1% with the window open, ~0% when minimized to tray (poller slows to 5 s when hidden, unless the stats overlay is visible).
- Cold start under 1.5 s. RAM under 120 MB.
- No polling on the GUI thread; the poller runs in a worker thread and emits an immutable `Snapshot` via a Qt signal.
- No subprocess spawn per poll (no `nvidia-smi` per tick); use NVML via ctypes with a lazy load and graceful fallback.
- Lazy imports for heavy modules; avoid per-tick allocations in hot paths.
