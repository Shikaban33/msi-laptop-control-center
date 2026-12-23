# MSI Laptop Control Center

A lightweight replacement for MSI Center on the **MSI Katana 15 B13VGK** (Windows 11), written in
Python 3.12 + PySide6. It shows live telemetry (CPU/GPU temperatures, fan speeds, clocks, power, battery)
and controls performance modes, fans, Cooler Boost, the battery charge limit and the Windows power plan
through MSI's own firmware (WMI/EC) interface and the Windows power API.

> **Have a different MSI laptop?** This repo includes an AI agent skill,
> [skills/msi-laptop-control-center/SKILL.md](skills/msi-laptop-control-center/SKILL.md), that walks
> Claude Code (or a similar coding agent) through building this same app for your own model: finding your EC
> registers safely, reading the factory fan curves, wiring up the Windows power APIs and testing everything with
> fakes before touching real hardware. Copy the `skills/msi-laptop-control-center` folder into your project's
> `.claude/skills/` (or `~/.claude/skills/`) and ask the agent to build a control center for your laptop.
> Details are in its [references](skills/msi-laptop-control-center/references/).
>
> ⚠️ EC register layouts differ between MSI models and firmware versions. Never copy this app's register values
> to another laptop without checking them first. The skill explains how to check them.

## Features

- **Dashboard**: CPU/GPU temperature and fan gauges, 2-minute graphs (plotted by timestamp), CPU/GPU load,
  clocks, VRAM, GPU power, RAM, disk, network, battery, top process, and a **Cores** view with one live
  load bar per logical CPU, grouped into P-cores and E-cores (hover for per-core %).
- **Presets** (top of the Performance page and a tray submenu): **Eco Plus / Normal / High / Extreme** set the
  power plan, power mode, processor tuning, MSI mode, fan curves and Cooler Boost in one click, and
  **My presets** saves your own combination of all of these, with optional automatic switching when the
  charger is plugged in or removed (see [Presets](#presets)).
- **Performance**: Eco / Silent / Balanced / Performance modes and Cooler Boost.
  The last mode you chose is **remembered and re-applied at startup**, so it survives reboots without MSI Center.
- **Windows power plan**: a card on the Performance page with one button per plan (Balanced, High
  performance, ...) and **Power Options…**, which opens the Control Panel page. On Windows 11 a **Power mode**
  row (Best power efficiency / Balanced / Best performance) sets the Settings > System > Power mode for the
  current power source (charger or battery). A non-Balanced power mode overrides energy preference and core
  preference; the Processor tuning card shows a hint when that is the case.
- **Processor tuning** (Performance page): presets **Coolest / Cooler / Full speed** plus manual turbo boost,
  P-core / E-core max speed, energy preference and core preference. These are settings of the active Windows
  power plan (charger and battery); the originals are saved before the first change and **Restore original**
  writes them back. A warning appears when the E-cores are capped harder than the P-cores (that pushes work
  onto the hotter P-cores); no preset does that.
- **Fans**: Auto / Silent / Advanced fan modes and a draggable fan-curve editor (curve writes experimental).
- **Battery & device**: charge limit (e.g. 80 % for longevity), webcam and Fn/Win swap toggles.
- **Tray**: temperatures in the tooltip, a **Presets** submenu, quick mode switch, a **Power plan** submenu, Cooler Boost, quit.
  Closing the window keeps the app in the tray (a one-time balloon says so).
- **Runs as administrator** (needed to read the MSI firmware) and can **start with Windows**, elevated and
  minimized to the tray, without a UAC prompt (Settings → Window → *Start with Windows*).
- Low overhead: telemetry runs on a worker thread, slows to 5 s while the window is hidden, the dGPU is
  not woken up just to be polled. Starts in about 0.3 s.
- Single instance: launching it again brings the running window to the front.
- **Stats overlay**: a small always-on-top window with live stats (see below).

## Presets

Four built-in one-click presets. Each one sets every row of the table, in this order: Windows power plan →
Windows power mode → processor settings of the (now active) plan → MSI performance mode → fan mode + curves →
Cooler Boost. All writes go through the same safety checks and worker as manual changes; the processor
originals of the plan are saved first (so **Restore original** still works), and the chosen fans are
remembered like a manual fan change. The last applied preset is highlighted ("Last applied"); changing a
setting by hand afterwards keeps your change until you apply a preset again.

| | Eco Plus | Normal | High | Extreme |
|---|---|---|---|---|
| MSI performance mode | Balanced* | Balanced | Performance | Performance |
| Cooler Boost | off | off | off | **on** |
| Fans | Advanced (curve) | Advanced (curve) | Advanced (curve) | Advanced (curve) |
| CPU curve (°C/%) | 0/40 50/45 58/52 66/62 74/75 80/88 85/100 | 0/40 55/52 64/68 72/80 78/90 84/100 90/100 | 0/40 50/56 60/73 68/86 74/92 80/100 86/100 | 0/50 45/60 55/72 62/82 68/92 74/100 85/100 |
| GPU curve (°C/%) | 0/40 50/45 58/50 66/60 72/72 78/85 84/100 | 0/40 55/52 61/62 67/72 73/80 79/92 84/100 | 0/40 50/56 58/71 64/81 70/88 76/100 82/100 | same as CPU |
| Turbo boost (PERFBOOSTMODE) | Off (0) | On (1) | Aggressive (2) | Aggressive (2) |
| P-core / E-core max | 30 % / 50 % | 50 % / 70 % | 100 % / 100 % | 100 % / 100 % |
| Energy preference (EPP) | 80 | 50 | 30 | 10 |
| Core preference long / short threads | Prefer efficient / Prefer efficient | Prefer efficient / Prefer efficient | Automatic / Automatic | Automatic / Prefer performance |
| Windows power plan | Balanced | Balanced | Balanced | Balanced |
| Windows power mode | Balanced | Balanced | Balanced | Best performance |

\* Eco Plus uses MSI Balanced rather than MSI Eco ("Super Battery"): Super Battery switches the GPU fan off
whenever the dedicated GPU idles, regardless of the fan curve. Eco Plus keeps power low through its CPU limits instead.

Fallbacks: with hardware writes off, only the Windows parts (plan, power mode, processor) are applied and the
summary says the MSI parts were skipped. When fan-curve writes are unavailable (the default on the real
backend until *Settings > Experimental: fan curve writes* is enabled), the fans are set to **Auto** instead and
the summary says "fans: firmware auto curve (custom curves off)". When the Balanced plan does not exist, the plan step is skipped. Power mode applies to the current
power source only (charger or battery), like the Windows Settings page.

### My presets (custom presets)

Below the built-in presets, **My presets** holds up to 16 presets of your own. Set things up the way you
like them (MSI mode, P-/E-core limits, turbo, fans and curve, Cooler Boost, power plan, power mode), then
click **Save current as preset…** and give it a name (1–40 characters; not a built-in name, and not a name you
already use, ignoring case). The preset stores the current MSI mode, fan mode (plus the curve when the fans
are on Advanced), Cooler Boost, the processor settings of the active plan (charger values), the active power
plan and the power mode. Anything that cannot be read on your machine is stored as *unchanged* and is left
alone when the preset is applied. Click a preset to apply it (same order and safety rules as the built-ins);
hover it to see every value. The **⋯** button (or a right-click) offers **Update from current**, **Rename…**
and **Delete** (with confirmation). Custom presets also appear in the tray **Presets** submenu, below the
built-ins.

**On charger / On battery**: two drop-downs in the Presets card choose a preset (built-in or your own) that is
applied automatically when the charger is plugged in or removed. The new state must hold for 3 seconds, the
first reading at startup never switches, and nothing is applied while hardware writes are off.

Older versions had **profiles** (mode + fans + Cooler Boost). They are not carried over: the first start
of this version removes them (and their charger/battery auto-switch) from the settings. Save the
setups you want to keep again with **Save current as preset…**.

## Stats overlay

A small, frameless, always-on-top window with compact live stats (like the MSI Afterburner / RTSS on-screen
display), grouped under CPU / GPU / Fans / System headers. Turn it on with the **Stats overlay** button at the
top right of the Dashboard, the **Stats overlay** item in the tray menu, or *Settings → Window → Stats overlay*;
it comes back on the next start if it was on when you quit.

- **Move** it by dragging with the left mouse button (the position is saved). **Right-click** it for
  *Settings…*, *Lock position*, *Click-through* and *Close*.
- **Customise** (*Settings…*, the tray's *Overlay settings…* or *Settings → Customize…*), applied live: which
  metrics and in what order (CPU temp/load/clock/busiest core/top process; GPU temp/load/core and memory
  clock/power/VRAM; CPU and GPU fan rpm and %; RAM; battery % and rate; network down/up; MSI performance mode),
  font size (9–20 pt), background opacity (30–100 %, text stays opaque), group headers, lock, click-through,
  reset position. A sleeping dGPU shows "asleep", missing data "–".
- **Layouts**: save the current look (metrics and order, font size, opacity, headers, optionally the
  position) under a name and switch between them from the *Layout* row of the overlay settings, the overlay's
  right-click *Layouts* menu or the tray's *Overlay layouts* menu (which also turns the overlay on). Built-in
  starters *Full*, *Gaming* and *Minimal* can be applied or copied with *Save as…*; your own layouts (up to 20)
  can also be updated, renamed and deleted. After changing a setting the layout shows as "(modified)".
  Lock, click-through and on/off are not part of a layout.
- **Click-through** makes the overlay ignore the mouse completely, so it can then only be changed from the tray
  menu or the Settings page.
- While the overlay is visible, sensors keep the normal refresh interval even with the main window hidden in
  the tray (otherwise the poller slows to 5 s).
- **No FPS counter**: measuring frame rate needs hooking into the game's rendering (what RTSS does); this app
  does not inject into other processes.
- It is a normal top-level window, so it stays above **borderless / windowed** games only, not
  exclusive-fullscreen ones.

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
- Preset auto-switch (AC / battery) only acts while writes are enabled, never at startup, and only after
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
make build       # NEW folder each time: dist\MSILaptopControlCenter-<version>-b<N>\MSILaptopControlCenter.exe
                 # (always runs as administrator; earlier builds are kept; version from git tags vX.Y.Z)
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
`make profile-startup`, `make clean` (temporary files and caches only; builds in `dist\` are kept),
`make clean-builds` (also deletes every build). Each build's exe carries file version `<version>.<N>`
and its folder has a `BUILD_INFO.txt` (date, git commit). The version comes from git tags `vX.Y.Z` (the
`versioning` package from project-packages): `1.1.0` on a tagged commit, `1.1.0-dev.N` after it
(`make version` shows it). To release: commit, `git tag vX.Y.Z`, `make build`, then `make release` (zips
the newest build of that version and publishes the GitHub release; it pushes the tag itself).
If "Start with Windows" is on, turn it off and on again from the new build so it starts that build.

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
  presets.py            built-in Eco Plus/Normal/High/Extreme and custom presets (power plan, power mode,
                        processor, MSI mode, fans, Cooler Boost), applied via the Controller; AC/battery
                        auto-switch (PresetManager); old profile settings are dropped on load
  powerplan.py          Windows power plans via powrprof.dll (ctypes); in-memory mock for the mock backend
  cputune.py            CPU topology (P/E cores via GetLogicalProcessorInformationEx) and processor power
                        settings of the active plan (presets, backup/restore); mocks for the mock backend
  autostart.py          Start with Windows: Task Scheduler logon task (highest privileges, --minimized)
  hw/                   Backend contract (base.py), MsiWmiBackend (WMI -> EC), MockBackend,
                        NullBackend (telemetry-only fallback), EC maps, safety validation
  telemetry/            Collector (psutil + NVML + cheap Win32 APIs) -> immutable Snapshot,
                        TelemetryPoller worker thread, History ring buffer
  ui/                   Controller (view-model, single backend worker), MainWindow + lazy pages,
                        widgets (gauges, graphs, fan-curve editor, presets card), tray, theme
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
