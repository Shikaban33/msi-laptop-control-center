# MSI Laptop Control Center

A lightweight replacement for MSI Center on the **MSI Katana 15 B13VGK** (Windows 11), written in
Python 3.12 + PySide6. It shows live telemetry (CPU/GPU temperatures, fan speeds, clocks, power, battery)
and controls performance modes, fans, Cooler Boost, the battery charge limit and the Windows power plan
through MSI's own firmware (WMI/EC) interface and the Windows power API.

## Features

- **Dashboard**: CPU/GPU temperature and fan gauges, 2-minute graphs (plotted by timestamp), CPU/GPU load,
  clocks, VRAM, GPU power, RAM, disk, network, battery, top process, and a **Cores** view with one live
  load bar per logical CPU, grouped into P-cores and E-cores (hover for per-core %).
- **Performance**: Eco / Silent / Balanced / Performance modes, Cooler Boost, and **profiles** (mode +
  fan mode/curve + Cooler Boost) with optional automatic switching when the charger is plugged in or removed.
  The last mode you chose is **remembered and re-applied at startup**, so it survives reboots without MSI Center.
- **Windows power plan**: a card on the Performance page with one button per plan (Balanced, High
  performance, ...) and **Power Options…**, which opens the Control Panel page.
- **Processor tuning** (Performance page): presets **Coolest / Cooler / Full speed** plus manual turbo boost,
  P-core / E-core max speed, energy preference and core preference. These are settings of the active Windows
  power plan (charger and battery); the originals are saved before the first change and **Restore original**
  writes them back. A warning appears when the E-cores are capped below 100 % (that pushes work onto the
  hotter P-cores); every preset sets both core types back to 100 %.
- **Fans**: Auto / Silent / Advanced fan modes and a draggable fan-curve editor (curve writes experimental).
- **Battery & device**: charge limit (e.g. 80 % for longevity), webcam and Fn/Win swap toggles.
- **Tray**: temperatures in the tooltip, quick mode switch, a **Power plan** submenu, Cooler Boost, quit.
  Closing the window keeps the app in the tray (a one-time balloon says so).
- **Runs as administrator** (needed to read the MSI firmware) and can **start with Windows**, elevated and
  minimized to the tray, without a UAC prompt (Settings → Window → *Start with Windows*).
- Low overhead: telemetry runs on a worker thread, slows to 5 s while the window is hidden, the dGPU is
  not woken up just to be polled. Starts in about 0.3 s.
- Single instance: launching it again brings the running window to the front.

## Safety model

- **Hardware writes are on by default.** The app is meant to replace MSI Center, so it can change the
  performance mode, fans, Cooler Boost and battery settings from the first start; the sidebar shows
  **"● Hardware writes ON"**. You can turn them off in *Settings → Hardware control → Enable hardware
  writes*; turning them off first hands fan control back to the firmware (AUTO fan mode, Cooler Boost off),
  exactly as quitting does. Turning them on again asks for confirmation. The switch takes effect
  immediately and is saved.
- **Remembered performance mode**: after every successful mode change the mode is saved
  (`last_shift_mode`). At startup, once the firmware state has been read, the saved mode is applied again
  if writes are possible and the firmware reports a different one (`restore_shift_mode`, on by default).
  Nothing else is re-applied at startup.
- Profile auto-switch (AC / battery) only acts while writes are enabled, never at startup, and only after
  the charger state has been stable for 3 seconds, so a flickering charger cannot cause repeated writes.
- Writes only work when the EC firmware matches a known register map (`hw/ec_map.py`); unknown firmware
  is always read-only. Every value is range-checked (`hw/safety.py`) and verified by reading it back.
  A write guard refuses any EC address that the map does not name.
- **Fan curve writes are experimental** and off by default: the curve register layout has not been
  verified on the 1585EMS1 firmware. Enable *Experimental: fan curve writes* only after verifying it
  (see the checklist).
- **Firmware AUTO fan control is restored on exit**: normal quit, tray Quit, Ctrl+C, an unhandled
  exception (crash handler) and interpreter exit all go through one "close exactly once" path that puts
  fan mode back to AUTO, switches Cooler Boost off and restores the original curve registers if they were
  changed. The performance mode stays as it is.
- **The Windows power plan** is switched through `powrprof.dll` (no `powercfg` subprocess). It is an
  ordinary Windows user setting, so it is not gated by the hardware-writes switch. With the mock backend
  an in-memory plan list is used and the real plan is never changed. **Processor tuning** works the same way
  (`PowerWriteACValueIndex`/`PowerWriteDCValueIndex` on the active plan, then `PowerSetActiveScheme`), only on
  user action; the mock backend uses in-memory values.
- **Always runs as administrator.** Windows denies non-elevated access to `MSI_ACPI`
  (WBEM_E_ACCESS_DENIED), so the built exe has a `requireAdministrator` manifest (one UAC prompt per manual
  start), and running from source relaunches itself elevated for the real backend. `--mock` never elevates;
  `--no-admin` opts out (limited telemetry, no controls, and the startup dialog offers *Restart as
  administrator*).
- **Start with Windows** (off until you turn it on) creates a Task Scheduler logon task named
  *MSI Laptop Control Center* for your user with "Run with highest privileges", so it starts elevated
  without a UAC prompt. `schtasks.exe` is only used to create or remove the task when you flip the toggle
  (and to check whether it exists when the Settings page opens). Turning the toggle off deletes the task.
- **Requires MSI's `MSI_ACPI` WMI class**, which MSI Center's NBFoundation service registers
  (`WmiAcpi` → `MofImagePath` = `msiapcfg.dll`). **Uninstalling MSI Center can remove that registration**,
  after which this app can only show basic telemetry (no fan speeds, EC temperatures or controls). See
  *Using it without MSI Center* below.
- No network access. The only system changes are the ones listed above (firmware writes, power plan,
  the optional logon task); settings live in a JSON file, not the registry.

### Using it without MSI Center

This app restores the performance mode at boot (with *Start with Windows*), so MSI Center does not need
to run. Rather than uninstalling it:

1. In MSI Center, turn off its own autostart / close its UI, and disable its startup entry in Task Manager
   → Startup apps if needed.
2. Keep the **MSI Foundation Service** (NBFoundation) installed; it provides the `MSI_ACPI` interface.
3. Turn on *Start with Windows* in this app.

If MSI Center was already uninstalled and the controls disappeared (the app starts with "The MSI hardware
interface could not be opened" or telemetry only), reinstall MSI Center; after that it can be closed again.

## Install & run

Requirements: Windows 11, MSI Center's Foundation service (see above), [uv](https://docs.astral.sh/uv/),
GNU make (e.g. `choco install make`).

```sh
make sync        # create .venv and install dependencies
make run-mock    # simulated laptop: safe, try the UI first (never elevates)
make run         # real MSI backend; relaunches itself elevated (UAC prompt)
make run-admin   # real MSI backend elevated, with a console window showing the log
make build       # dist\MSILaptopControlCenter\MSILaptopControlCenter.exe (always runs as administrator)
```

Command line (`uv run python -m msi_laptop_control_center --help`):

| Option | Meaning |
|---|---|
| `--mock` | simulated backend, never touches the hardware or the power plan, never elevates |
| `--backend {auto,msi,mock}` | choose the backend (default: `$MSILCC_BACKEND`, else auto) |
| `--minimized` | start hidden in the tray (this run only; used by the startup task) |
| `--log-level {DEBUG,INFO,WARNING,ERROR}` | log verbosity |
| `--admin` | relaunch elevated (UAC prompt); already the default for the real backend |
| `--no-admin` | do not relaunch elevated (limited telemetry, no controls) |
| `--version` | print the version |

Environment: `MSILCC_BACKEND=mock|msi|auto`, `MSILCC_CONFIG_DIR=<dir>` (settings/log location).

Files: settings in `%APPDATA%\MSILaptopControlCenter\settings.json` (atomic, debounced writes; a corrupted file
is kept as `settings.json.bak`), logs in `%APPDATA%\MSILaptopControlCenter\logs\msilcc.log` (rotated, 3 × 512 KB).
On first start, `settings.json` from the old `%APPDATA%\MSIControlCenter` folder (from before the rename) is
copied over once (`config.migrate_old_config`; skipped when `MSILCC_CONFIG_DIR` is set). The old folder is
left in place. The startup task is stored in Task Scheduler, not in these files.

Other targets: `make test`, `make lint`, `make fmt`, `make check` (lint + compileall + tests),
`make build` (PyInstaller, `packaging/msi_laptop_control_center.spec`, ~58 MB onedir),
`make profile-startup`, `make clean`.

## First real run checklist

Writes are on from the first start, so the app may already apply a remembered mode (only if one was saved).
For a read-only comparison, turn writes off first.

1. `make run-mock` and click through every page so you know where things are.
2. `make run-admin` (accept the UAC prompt), then *Settings → Enable hardware writes* **off**. Compare the
   readings with MSI Center / HWiNFO: CPU and GPU temperatures, both fan RPMs, current mode on the
   Performance page, charge limit, Settings → About → EC firmware (expected `1585EMS1.1xx`). If anything
   looks wrong, stop here and leave writes off.
3. *Settings → Enable hardware writes* back on (confirm).
4. **Performance mode**: switch Silent → Balanced → Performance → Eco and back; watch the fans and power
   in the dashboard and verify MSI Center (if open) shows the same mode.
5. **Cooler Boost**: turn it on (fans go to maximum within a few seconds), then off.
6. **Battery charge limit**: set 80 %, check that charging stops around 80 %, then set it back as you like.
7. **Power plan**: switch plans from the Performance page or the tray and check Control Panel → Power
   Options shows the same plan.
8. Quit from the tray and confirm the fans return to normal automatic behaviour. Start again and check the
   last performance mode is restored.
9. Optional: *Settings → Window → Start with Windows*, sign out and in, and check the app appears in the
   tray (after about 10 s) without a UAC prompt.
10. **Leave fan curves off** until the curve registers are verified: take read-only EC dumps with
    `uv run python tools/ec_dump.py dump-auto.txt` (fan mode Auto) and again after setting a known custom
    curve in MSI Center, compare them with the curve addresses in `src/msi_laptop_control_center/hw/ec_map.py`,
    and only then enable *Experimental: fan curve writes* (takes effect after a restart).

## Architecture

```
src/msi_laptop_control_center/
  __main__.py, app.py   CLI, logging, auto-elevation, single instance, backend open/fallback, crash safety,
                        main loop
  config.py             settings.json load/validate/atomic+debounced save, one-time migration of old settings
  profiles.py           named profiles + AC/battery auto-switch (applied via the Controller)
  powerplan.py          Windows power plans via powrprof.dll (ctypes); in-memory mock for the mock backend
  cputune.py            CPU topology (P/E cores via GetLogicalProcessorInformationEx) and processor power
                        settings of the active plan (presets, backup/restore); mocks for the mock backend
  autostart.py          Start with Windows: Task Scheduler logon task (highest privileges, --minimized)
  hw/                   Backend contract (base.py), MsiWmiBackend (WMI -> EC), MockBackend,
                        NullBackend (telemetry-only fallback), EC maps, safety validation
  telemetry/            Collector (psutil + NVML + cheap Win32 APIs) -> immutable Snapshot,
                        TelemetryPoller worker thread, History ring buffer
  ui/                   Controller (view-model, single backend worker), MainWindow + lazy pages,
                        widgets (gauges, graphs, fan-curve editor, profiles card), tray, theme
tools/                  profile_startup.py, profile_tick.py, ec_dump.py (read-only), elevate.py
                        (make run-admin), make_icon.py, clean.py, dist_size.py
packaging/              PyInstaller spec (onedir, windowed, trimmed Qt, uac_admin)
tests/                  pytest: mock backend, fakes (tests/fakes.py), offscreen Qt
```

Data flow: `TelemetryPoller` (worker thread) → `Snapshot` signal → `Controller` → visible page / tray.
User actions → `Controller` → one background worker → `Backend` (safety-checked) → state re-read →
`state_changed`. Power plan changes go from the `Controller` straight to `powerplan` (fast local calls)
→ `power_plans_changed`; processor tuning likewise goes to `cputune` → `cpu_tuning_changed`. Settings changes → `settings_changed` → `config.SettingsStore` (500 ms debounce).
See `ARCHITECTURE.md` for rules and performance targets.

## Troubleshooting

- **UAC prompt on every manual start**: expected; the app always runs as administrator. Use *Start with
  Windows* to start it at logon without a prompt.
- **"Administrator rights are required to read the MSI firmware"**: the elevation was cancelled or
  `--no-admin` was used. Click *Restart as administrator*. *Continue with limited telemetry* keeps running
  without fan speeds, EC temperatures and controls.
- **"The MSI hardware interface could not be opened"** / only basic telemetry: MSI's `MSI_ACPI` class is
  not registered in `root\WMI`, typically because MSI Center (or its Foundation service) was uninstalled.
  Reinstall MSI Center (you can close it afterwards; keep the MSI Foundation Service). Meanwhile choose
  *Continue with limited telemetry*, or *Demo* for the simulated backend.
- **Controls are greyed out**: writes are disabled (Settings), or the EC firmware is not in the known map
  (Settings → About shows "read-only backend"); the banner on each page says which.
- **Performance mode is not restored at startup**: no mode was saved yet (change it once), writes are
  off, or the app did not start (check *Start with Windows* and the log).
- **Start with Windows does nothing**: check Task Scheduler for the *MSI Laptop Control Center* task. If
  you moved the exe or the project folder, turn the toggle off and on again to recreate it.
- **Power plan card / submenu missing**: the Windows power API could not be loaded (see the log).
- **Fan curve cannot be applied**: experimental curve writes are off (by design) or need a restart.
- **The window does not appear**: the app may already be running in the tray; launching it again brings it
  to the front. Check the log in `%APPDATA%\MSILaptopControlCenter\logs`.
- **Settings reset**: the file was unreadable and moved to `settings.json.bak` (see the log).
- **"Top process" shows a busy python.exe**: the dashboard labels this app itself as *this app*, so a
  `python.exe` entry is a different Python process. The value is a share of total CPU, like Task Manager.
  Profiling the real-backend tick with simulated WMI latency (`uv run python tools/profile_tick.py`) gives
  about 0.1 % of total CPU.
- **GPU shows n/a**: the dGPU is asleep (good for battery) or GPU polling is off (Settings → Monitoring).
- Start with `--log-level DEBUG` for detailed logs.
