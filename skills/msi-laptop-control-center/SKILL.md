---
name: msi-laptop-control-center
description: Build a lightweight MSI Center replacement for an MSI laptop on Windows 11 - a Python/PySide6 tray app with a live telemetry dashboard (temps, fan RPM, per-core P/E load, GPU via NVML), MSI performance modes, Cooler Boost, fan modes and custom fan curves through the EC (MSI_ACPI WMI), battery charge limit, Windows power plan / power-mode overlay / processor tuning, Eco/Normal/High/Extreme and custom presets with charger auto-switch, and an always-on-top stats overlay. Use when someone wants to create, port or extend such a fan/performance/telemetry control app for their own MSI laptop model (which may have a different EC register map), or needs to discover and verify an MSI EC map safely.
---

# MSI Laptop Control Center - build it for your own MSI laptop

This skill describes, step by step, how to rebuild a working MSI Center replacement that was
developed and verified on **the reference laptop (MSI Katana 15 B13VGK, EC firmware `1585EMS1.111`,
i7-13620H-class hybrid CPU + RTX 4070 Laptop, Windows 11)**. Your laptop is probably different. Every
EC address in here is a hypothesis for your model until **you have read it back on your own machine**.

You (the agent) write code, tests and read-only tools. **The human runs anything that touches the
real machine** (EC dumps, the real backend, builds, first writes) and reports results back to you.

Reference files next to this skill - read them when the step says so:

| File | Read it when |
|---|---|
| [references/ec-discovery.md](references/ec-discovery.md) | Before writing the WMI transport, the EC dump tool or the EC map; when the human takes dumps; before enabling any write |
| [references/windows-power-apis.md](references/windows-power-apis.md) | Before writing `powerplan.py`, `cputune.py` or the per-core view |
| [references/testing.md](references/testing.md) | Before writing the first test, and whenever you add a hardware-facing feature |

## 1. What you will build

- **Dashboard**: CPU/GPU temperature and fan gauges, 2-minute sparklines (plotted by timestamp),
  CPU/GPU load, clocks, VRAM, GPU power, RAM, disk, network, battery (% and charge/discharge watts),
  top process, and a **Cores** view with one live load bar per logical CPU grouped into P-cores and E-cores.
- **Performance page**: MSI performance modes (Eco / Silent / Balanced / Performance) and Cooler Boost;
  the last chosen mode is remembered and re-applied at startup.
- **Windows power plan card**: one button per plan, "Power Options..." link, and on Windows 11 the
  **power mode overlay** row (Best power efficiency / Balanced / Best performance, current power source only).
- **Processor tuning card**: turbo boost mode, P-core / E-core max processor state, energy performance
  preference (EPP), heterogeneous scheduling policy (long and short threads); originals backed up per
  power plan, "Restore original".
- **Fans page**: Auto / Silent / Advanced fan modes and a draggable 7-point CPU + GPU curve editor
  (curve writes behind an "Experimental" switch).
- **Battery & device page**: charge limit (if the EC has it), webcam and Fn/Win swap toggles (if mapped).
- **Presets**: built-in Eco / Normal / High / Extreme (power plan + overlay + processor tuning + MSI mode +
  fan curves + Cooler Boost in one click), up to 16 custom presets ("Save current as preset"), and
  auto-switch to a chosen preset when the charger is plugged in / removed.
- **Stats overlay**: frameless always-on-top OSD with selectable metrics, font size, opacity, headers,
  lock, click-through, saved position and named layouts (built-ins Full / Gaming / Minimal + up to 20 user layouts).
- **Tray**: temperatures in the tooltip, Presets / mode / power plan / overlay-layouts submenus,
  Cooler Boost, Quit; closing the window keeps the app in the tray.
- **Single instance** (second launch shows the first window), **autostart** elevated without a UAC prompt
  (Task Scheduler logon task), **settings persistence** (atomic, debounced JSON), rotating log.
- **Mock backend**: a thermal/fan simulator plus in-memory power plans and processor settings, so the
  whole app runs and is tested without touching the machine.

## 2. Ground rules and safety (read twice)

These rules exist because a wrong EC write can stop a fan or brick settings until a reset. They are
not optional and apply to every agent working on the project.

1. **Never write an EC register that has not been read-verified on that exact model + firmware.**
   Unknown firmware = read-only, always. The map is selected by EC firmware prefix (first 10
   characters, e.g. `1585EMS1.1`); a different prefix gets the generic read-only map.
2. **The agent never touches the real machine**: no WMI/EC calls, no `powercfg`/powrprof calls, no
   `schtasks`, no NVML or `nvidia-smi`, no MSI tools, no real-backend launches, no elevation. Run only
   `uv sync/run`, `pytest`, `ruff`, `compileall`, import checks and offscreen smoke runs with the mock
   backend (`--mock` / `MSILCC_BACKEND=mock`, `QT_QPA_PLATFORM=offscreen`). Real-system classes take
   injectable dependencies (`transport_factory=`, `powrprof=`, `kernel32=`, `runner=`, `loader=`,
   `probe=`) so tests use fakes.
3. **The human builds.** Never run PyInstaller / `make build` unless the human explicitly asks. Never commit
   unless asked.
4. **Hardware writes are gated.** A setting `hw_writes_enabled` plus the backend's own switch
   (`allow_writes`); writes also require `Capabilities.can_write` (known map). For a new port, **default
   `hw_writes_enabled` to False** until the human has verified reads and the first writes; the
   reference app defaults it to True only because its owner chose that after verification. Turning
   writes off at runtime first hands fan control back to the firmware.
5. **Fan-curve writes sit behind a second switch** (`experimental_curve_writes`, off by default,
   effective after a restart) for as long as the map lists the curve registers in `unverified`.
6. **Every write is validated, guarded and verified**:
   - `hw/safety.py` validators run before the setter (decorator `guarded_write(validator)`: refuse if
     read-only -> validate/normalise -> call -> wrap any foreign exception in `BackendError`).
   - A `_WriteGuard` wraps the transport: `Set_Data` is only issued for an int address 0..0xFF that the
     matched map names (curve addresses only when curve writes are enabled) and only while writes are on.
   - Every byte write is read back (`_write_verified`, with a mask for bit registers); a mismatch raises.
   - Bit registers are read-modify-write and preserve the other bits.
   - Curve writes are a transaction: snapshot all curve registers, write, roll back on any failure.
7. **Safety clamps for curves** (reference `hw/safety.py`): temperatures 0..100 C and strictly
   increasing; speeds 0..`max_fan_pct` (100) and never decreasing; exact point count; any point at
   >= 85 C must be >= 70 %; the last point must be >= 70 %; and the speed *actually in effect* at 85 C
   (the EC steps, it does not interpolate; point 0 applies from 0 C) must be >= 70 %. Battery limit 50..100 %.
   Booleans are refused where ints are expected (so `True` never becomes "1 %").
8. **Restore firmware control on every exit path.** `close()` puts fan mode back to AUTO, turns Cooler
   Boost off and restores the original curve bytes if this session changed them (each step independent,
   never raises). In `app.py` a `BackendCloser` calls `backend.close()` **exactly once** from whichever path
   comes first: normal quit, tray Quit, Ctrl+C, `atexit`, or the `CrashHandler` (installed as
   `sys.excepthook` and `threading.excepthook`, which closes the backend *before* showing the crash
   dialog). The backend also registers its own `atexit`. The performance mode is left as is.
9. **One job at a time.** All UI-initiated backend calls go through one worker (`QThreadPool` with
   `maxThreadCount = 1`), and inside the backend every WMI call runs on one dedicated COM thread. Writes
   never interleave; after each job the state is re-read and the UI snaps to the real values.
10. **Startup may re-apply only remembered settings**: the last performance mode, then the remembered
    fan mode/curve (see lesson 5). Nothing else is written at startup; preset auto-switch never fires on
    the first reading.
11. **No registry writes, no network at runtime.** Settings live in a JSON file.

## 3. Tech stack and project layout

- Python **>= 3.12** (`.python-version` = 3.12), managed with **uv**; tasks via GNU make where every
  recipe is a single `uv run ...` command (portable between cmd.exe and sh).
- Runtime deps: `psutil`, `pyside6-essentials`, `pywin32` (`sys_platform == 'win32'`).
  Dev deps: `pyinstaller`, `pytest`, `ruff`. Build backend `uv_build`.
- Ruff: line length 120, target py312, rules `E F W I B UP SIM1 T20` (no `print` in library code).
- Tests: pytest, Qt offscreen, every test with its own config dir.
- Packaging: PyInstaller **onedir**, windowed, `uac_admin=True`.

Package `src/<your_package>/` (reference names; keep the structure, rename freely):

| Module | Responsibility |
|---|---|
| `__init__.py`, `__main__.py` | `__version__`, `main()` entry (real entry points pass `auto_elevate=True`) |
| `app.py` | CLI, rotating log, auto-elevation, single instance, backend open + fallback dialog, `BackendCloser`, `CrashHandler`, main loop |
| `config.py` | settings path, validation against defaults, atomic + debounced save, corrupted-file `.bak` |
| `hw/base.py` | the contract: `ShiftMode`, `FanMode`, `FanCurvePoint`, `FanCurve`, `Capabilities`, `HwReadings`, `HwState`, `BackendError`, `BackendAccessDenied`, `is_access_denied`, abstract `Backend` |
| `hw/msi_wmi.py` | `ComEcTransport` (MSI_ACPI over COM), `_WriteGuard`, `_Worker` (single COM thread), `MsiWmiBackend` |
| `hw/ec_map.py` | `EcMap` dataclasses, per-model maps keyed by firmware prefix, factory curve, `unverified`, generic read-only map |
| `hw/safety.py` | validators + `guarded_write` decorator |
| `hw/mock.py` | `MockBackend`: seeded thermal/fan simulator with the real map's capabilities |
| `hw/null.py` | `NullBackend`: telemetry-only fallback, every setter refuses |
| `hw/__init__.py` | `create_backend(name, allow_writes, experimental_curve_writes)`, `msi_wmi_schema_present()` |
| `telemetry/` | `Collector` (one tick -> immutable `Snapshot`), `TelemetryPoller` (worker thread), sensors, NVML `GpuMonitor`, Windows battery/network/process helpers, `History` ring buffer |
| `powerplan.py` | `PowerPlans` ABC, `WindowsPowerPlans` (powrprof), `MockPowerPlans`, overlay support |
| `cputune.py` | CPU topology (P/E cores), `ProcessorTuning` ABC, `WindowsProcessorTuning`, `MockProcessorTuning`, processor presets |
| `presets.py` | `SystemPreset`, built-ins, custom preset CRUD/sanitising, `apply_preset`, `PresetManager` (charger auto-switch) |
| `autostart.py` | Task Scheduler logon task via an injectable `schtasks` runner |
| `ui/controller.py` | `Controller` view-model: owns backend + poller, single write worker, settings dict + `DEFAULT_SETTINGS`, fan/mode memory, power plan / overlay / CPU tuning calls |
| `ui/main_window.py`, `ui/pages/` | sidebar + lazily built pages: Dashboard, Performance, Fans, Battery & device, Settings |
| `ui/widgets/` | gauge, sparkline, core load view, fan curve editor, presets card, CPU tuning card, common cards |
| `ui/overlay.py`, `ui/overlay_config.py` | stats overlay window/manager; pure metric catalogue, defaults, layouts, sanitising |
| `ui/tray.py`, `ui/theme.py`, `ui/icons.py`, `ui/fmt.py` | tray, dark stylesheet, generated icons, number formatting |
| `tools/` | `ec_dump.py` (read-only), `build.py` (versioned builds), `elevate.py`, `make_icon.py`, `clean.py`, profiling scripts |
| `packaging/*.spec` | PyInstaller spec |

Data flow: `TelemetryPoller` (worker thread) -> `Snapshot` signal -> `Controller` -> visible page / tray /
overlay. User action -> `Controller` -> single worker -> `Backend` (safety-checked) -> state re-read ->
`state_changed`. Power plan / overlay / CPU tuning: `Controller` -> fast local powrprof calls on the GUI
thread. Settings change -> `settings_changed(dict)` -> `SettingsStore` (500 ms debounce).

Performance targets: idle CPU < 1 % with the window open and ~0 % hidden; cold start < 1.5 s (the
reference starts in about 0.3 s); RAM < 120 MB; no polling on the GUI thread; no subprocess per tick;
lazy imports for Qt/psutil/NVML (`--version`/`--help` never import Qt).

## 4. EC access over WMI (summary)

Full details, code and the dump tool: [references/ec-discovery.md](references/ec-discovery.md).

- Namespace `root\WMI`, class `MSI_ACPI`, buffer class `Package_32` (`Bytes`: uint8[32]), method parameter
  `Data`. `Get_Data`: in `Bytes[0]` = address; out `Bytes[0]` = status (0 = failure), `Bytes[1]` = value.
  `Set_Data`: `Bytes[0]` = address, `Bytes[1]` = value. `Get_EC`: firmware string from out `Bytes[2:]`
  (fallback: 12 bytes at EC `0xA0`).
- The class exists only after MSI Center's **NBFoundation** service registered it once (`WmiAcpi\MofImagePath`
  contains `msiapcfg`). Keep the MSI Foundation Service installed; MSI Center's UI can be disabled.
- **Administrator rights are required** - non-elevated access fails with `WBEM_E_ACCESS_DENIED`.
- Detect support in this order: registry check (cheap, no WMI) -> `open()` (instances of `MSI_ACPI`,
  firmware string) -> `find_map(fw)`. Fallbacks on failure: access denied -> offer "Restart as
  administrator" / "Continue with limited telemetry" / Quit; class missing -> "Continue with limited
  telemetry" (`NullBackend`) / "Demo (simulated)" (`MockBackend`) / Quit.
- Reads per telemetry tick: CPU temp, GPU temp, CPU duty, GPU duty, plus the two RPM pairs on every 2nd
  tick (every 3rd if a read took > 40 ms). That is 6 WMI calls per tick on average instead of 8.

## 5. EC discovery for a new model (core of the port)

Do this with the human; full procedure, scripts and the worked example in
[references/ec-discovery.md](references/ec-discovery.md). Outline:

1. Write `tools/ec_dump.py` (read-only, 256-byte hex table, no `Set_Data` path) and `tools/ec_diff.py`.
2. Human: reboot, keep every fan tool closed (the fan table is shared and persistent - a dump taken after
   any tool wrote a curve shows that curve, not the factory one), then take dumps changing exactly one
   thing in MSI Center each time: Balanced x2 (noise baseline), Silent, Performance, Eco, Cooler Boost
   off/on, fan Advanced with a known curve, charge limit 80/100.
3. Agent: diff; discard noise bytes; identify shift mode, super battery, fan mode, Cooler Boost bit,
   charge limit, curve blocks, realtime temp/duty/tach; cross-check readings against HWiNFO.
4. Encode an `EcMap`; put everything not proven by a dump pair into `unverified`.
5. Run the app on the real backend **read-only** (human) and compare every value with MSI Center/HWiNFO.
6. Only then add the firmware prefix and allow writes, one feature at a time, human watching.

Worked example - reference map (verify every row on your model; values are model-specific):

| Function | Reference address / encoding |
|---|---|
| Shift mode | `0xD2`: `0xC1` Balanced, `0xC2` Eco, `0xC4` Performance (`0xC0` read as Balanced) |
| Silent scenario | `0xD2 = 0xC1` **and** fan mode `0xD4 = 0x1D` |
| Eco / Super Battery | `0xD2 = 0xC2` **and** `0xEB` mask `0x0F` set (cleared for other modes) |
| Fan mode | `0xD4`: `0x0D` auto, `0x1D` silent, `0x8D` advanced (BASIC `0x4D` not offered: offset register unknown) |
| Cooler Boost | `0x98` bit 7 |
| Charge limit | `0xD7 = 0x80 \| percent` |
| Webcam / Fn-Win | `0x2E` bit 1 / `0xE8` bit 4 inverted (semantics unverified) |
| Realtime temp | `0x68` CPU, `0x80` GPU (C) |
| Realtime duty | `0x71` CPU, `0x89` GPU (%) |
| Fan RPM | big-endian 16-bit at `0xC8:0xC9` CPU, `0xCA:0xCB` GPU; RPM = 480000 / raw; 0 = stopped |
| CPU curve | up-thresholds `0x6A..0x6F`, speeds `0x72..0x78` (7 points), hysteresis `0x7A..0x7F` |
| GPU curve | up-thresholds `0x82..0x87`, speeds `0x8A..0x90`, hysteresis `0x92..0x97` |
| Firmware | 12 ASCII bytes at `0xA0` |

Shift-mode write order (reference `set_shift_mode`): set/clear the super-battery mask -> write the shift
value -> if the recipe has a fan mode write it, else if the fan mode is currently silent write AUTO.
So leaving Silent always resets the fans to AUTO (see lesson 5).

What is model-specific: everything in the table. What is shared across msi-ec's `CONF_G2_*` group (and
therefore used by the generic read-only map): realtime temps `0x68/0x80` and duty `0x71/0x89` - still
plausibility-checked. `unverified` controls behaviour only for `"all"`, `"cpu.curve"`, `"gpu.curve"`
(curve writes need the experimental switch); other names are informational.

## 6. Hard-won lessons (each cost real debugging time)

1. **Hysteresis registers hold step sizes, not temperatures.** On the reference EC the bytes after each
   speed block are the firmware's down-step hysteresis in C (factory CPU 8/3/3/3/3/3, GPU 8/3/3/3/3/2).
   An earlier version wrote "threshold - 3" (e.g. 47) there and the fans never slowed down. **Do not write
   them at all**; only back them up and restore them with the curve. Test that a curve write leaves them untouched.
2. **There is one fan table shared by all MSI modes**, and it persists. The first dump you take may show a
   curve your own app (or another tool) wrote. Take discovery dumps after a reboot with all fan tools closed
   (reset fans in MSI Center if any tool ever wrote a curve). Real reference factory table: CPU thresholds
   55/64/73/76/82/88 C with speeds 20/56/73/86/92/113/85 %; GPU 55/61/67/73/79/83 C with speeds
   20/56/71/81/88/150/85 %. Values above 100 exist in factory tables (113, 150) and point 6 reads 85: the
   reference `KATANA_FACTORY_CURVE` shows points 5 and 6 as **100** (">100 means full speed, point 6 looks
   unused") so the factory curve passes the validator, and `max_fan_pct = 100` means the app never writes more than 100.
3. **MSI Eco / Super Battery switches the GPU fan off whenever the dGPU idles**, regardless of duty (seen:
   50 % duty, 0 rpm; at the factory 20 % duty both fans read 0 rpm in Eco). So the low-power **Eco preset uses
   MSI Balanced + Windows CPU limits** (turbo off, P-cores 30 %, E-cores 50 %, EPP 80), not MSI Eco.
4. **At 20 % duty the fans spin about 1600-1950 rpm** in Silent/Balanced/Performance. After the app quits,
   the firmware's factory curve takes over again (20 % below 55 C); that quieter behaviour is expected, not a bug.
5. **Fan memory**: remember fan mode (+ curve when ADVANCED) after every successful fan write, but **never
   remember or restore SILENT** (on this firmware Balanced + silent fans *is* the Silent scenario; restoring it
   would pull the laptop back into Silent), and skip the fan restore while in Silent mode. Restore order:
   after the first state read, queue the remembered **shift mode first**; set `_fan_restore_due`; restore
   fans only **once the job queue has drained** (`pending == 0`), and again after every successful
   shift-mode write (leaving Silent reset the fans to AUTO). An explicit fan write (e.g. a preset) cancels
   the pending restore. If the remembered curve is not writable now (curve writes off), restore ADVANCED
   with the curve already in the EC.
6. **Modern Standby laptops: keep Balanced as the base Windows plan.** Switching to High performance breaks
   the Windows 11 power-mode slider. Use the power-mode **overlay** API for "more performance" instead; all
   built-in presets use the Balanced plan.
7. **Leftover duplicate power plans** (e.g. hundreds of "Ultimate Performance" copies) make
   `PowerEnumerate` slow (100 ms+ per listing). Cache listings for ~2 s, never cache the active plan, and
   never delete or create the user's plans.
8. **Never wake a sleeping Optimus dGPU for telemetry.** Before any NVML call, read the adapter's PnP power
   state with `CM_Get_DevNode_PropertyW(DEVPKEY_Device_PowerData)` (no request reaches the device). D1-D3 ->
   no NVML; unknown -> no NVML either (use the EC GPU temperature). Defer `nvmlInit` until the dGPU is
   first seen awake; after 3 idle polls (utilisation <= 3 %; an awake idle dGPU shows ~2 %, not 0) back off to
   15 s and call `nvmlShutdown` so the driver can power it down. Never spawn `nvidia-smi`.
9. **P vs E cores** come from `GetLogicalProcessorInformationEx(RelationProcessorCore)`: the efficiency class
   per core, **E-cores = class 0**, P-cores = the highest class. Logical numbers match psutil's per-CPU order.
10. **A copied/moved `.venv` keeps launchers that point at the old folder path.** After moving the project,
    delete `.venv` and run `uv sync` again.
11. **Access denied is normal without elevation**; detect it by HRESULT (`-2147217405`/`0x80041003`,
    `-2147024891`/`0x80070005`) anywhere in the exception chain (pywin32 puts the WMI SCODE in
    `excepinfo[5]`) and offer a relaunch as administrator instead of a generic error.
12. **psutil's top-process fallback opens every process (~650 ms per refresh)**; use one
    `NtQuerySystemInformation(SystemProcessInformation)` call instead, on a 5 s tier. Likewise
    `psutil.net_io_counters()` walks every interface; scan with `GetIfTable2` every 30 s and read only the
    physical NICs with `GetIfEntry2` per tick.

## 7. Windows power APIs (summary)

Exact signatures, GUIDs and procedures: [references/windows-power-apis.md](references/windows-power-apis.md).

- Plans (documented powrprof via ctypes): `PowerEnumerate`, `PowerReadFriendlyName`, `PowerGetActiveScheme`
  (free with `LocalFree`), `PowerSetActiveScheme`. Balanced `381b4222-f694-41f0-9685-ff5bb260df2e`,
  High performance `8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c`, Power saver `a1841308-3540-4fab-bc81-82c43e8d0f3c`.
- Overlay (undocumented): `PowerGetEffectiveOverlayScheme(GUID*)`, `PowerSetActiveOverlayScheme(GUID)` -
  **GUID by value**, **current power source only**. Best power efficiency
  `961cc777-2547-4f9d-8174-7d86181b8a7a`, Balanced `00000000-0000-0000-0000-000000000000`, Best performance
  `ded574b5-45a0-4f42-8737-46345c09c238`.
- Processor settings (subgroup `54533251-82be-4824-96c1-47b60b740d00`) via `PowerRead/WriteAC/DCValueIndex`
  then `PowerSetActiveScheme`: `PERFBOOSTMODE` (0..6), `PROCTHROTTLEMAX` (class 0 = E-cores),
  `PROCTHROTTLEMAX1` (class 1 = P-cores), `PERFEPP`/`PERFEPP1` (0 performance .. 100 efficiency),
  `SCHEDPOLICY`/`SHORTSCHEDPOLICY` (0 all, 1 performance, 2 prefer performance, 3 efficient, 4 prefer
  efficient, 5 automatic). Back up each plan's originals in settings before its first change.

## 8. Telemetry

- `TelemetryPoller`: a plain QObject on the GUI thread with a **daemon `threading.Thread`** worker; emits a
  frozen `Snapshot` via a Qt signal (queued to the GUI thread). Fixed-rate scheduling from the scheduled tick
  start (no drift), missed ticks skipped, `set_interval`/`poll_now`/`pause`/`stop` wake the worker through an
  `Event`. The collector (psutil, NVML) is created **inside** the worker, keeping DLL loads off the GUI thread.
- Intervals: `refresh_ms` default **1000** (choices 500/1000/2000/5000, valid 250..10000) while the window
  is visible; **5000 ms** while hidden/minimised unless the stats overlay is visible. Window shown -> `poll_now()`.
- Per tick (`Collector.collect`, every source behind an `ErrorGate` so one failure yields None fields and a
  log line at most once per 60 s): backend EC read; `psutil.cpu_percent(interval=None, percpu=True)` (total =
  mean of per-core, one syscall); GPU monitor; memory; battery (psutil `sensors_battery` = GetSystemPowerStatus);
  disk; network; top process.
- Cached slow tiers: CPU frequency 5 s, disk usage 30 s, top process 5 s, battery rate 5 s (battery class
  driver `IOCTL_BATTERY_QUERY_TAG` + `IOCTL_BATTERY_QUERY_STATUS`, device opened read-only, `Rate` in mW),
  network interface rescan 30 s, GPU power limit 30 s, NVML init retry after 60 s on transient failure.
- GPU policy setting: `off` / `when_active` (default, Optimus-safe, lesson 8) / `always`. NVML is loaded
  only from absolute paths (`%SystemRoot%\System32\nvml.dll`, then `NVIDIA Corporation\NVSMI\nvml.dll`), never
  the CWD; unsupported getters are disabled for the session; output structs preallocated. If NVML has no GPU
  temperature, the EC GPU temperature is used.
- Unavailable values are `None`, never 0, so the UI shows "n/a"/"-". History ring buffer covers 120 s
  (capacity = 120 s / refresh interval, 30..1200 samples).

## 9. Presets

Built-in presets from the reference `presets.py` (all use Windows plan **Balanced**, fan mode **Advanced**;
curve points are `C/%`, 7 points, point 0 has no threshold):

| | Eco | Normal | High | Extreme |
|---|---|---|---|---|
| MSI mode | Balanced (not MSI Eco, lesson 3) | Balanced | Performance | Performance |
| Cooler Boost | off | off | off | **on** |
| CPU curve | 0/40 50/45 58/52 66/62 74/75 80/88 85/100 | 0/40 55/52 64/68 72/80 78/90 84/100 90/100 | 0/40 50/56 60/73 68/86 74/92 80/100 86/100 | 0/50 45/60 55/72 62/82 68/92 74/100 85/100 |
| GPU curve | 0/40 50/45 58/50 66/60 72/72 78/85 84/100 | 0/40 55/52 61/62 67/72 73/80 79/92 84/100 | 0/40 50/56 58/71 64/81 70/88 76/100 82/100 | same as CPU |
| Turbo (PERFBOOSTMODE) | 0 Off | 1 On | 2 Aggressive | 2 Aggressive |
| P-core / E-core max | 30 % / 50 % | 50 % / 70 % | 100 % / 100 % | 100 % / 100 % |
| EPP | 80 | 50 | 30 | 10 |
| Sched long / short | 4 / 4 (prefer efficient) | 4 / 4 | 5 / 5 (automatic) | 5 / 2 (prefer performance) |
| Power mode overlay | Balanced | Balanced | Balanced | **Best performance** |

Reasoning: low presets cap power through Windows CPU limits (cheap, reversible, no firmware risk) and keep
the fans at a 40 % floor so they never stall; High/Extreme raise the MSI mode and shift the fan curve ~5 C
earlier than factory; Extreme adds Cooler Boost and the Best-performance overlay. Every built-in curve must
pass `safety.validate_curve` with your model's capabilities (there is a test for that).

Data model `SystemPreset(key, name, description, shift_mode, cooler_boost, curve, boost_mode, max_p, max_e,
epp, sched, short_sched, power_plan=BALANCED, overlay=OVERLAY_BALANCED, fan_mode=ADVANCED)`. **Any field may
be None = leave unchanged** (only logged). Custom presets are stored in `settings["custom_presets"]` as
`{name: dict}` (`to_dict`: `shift_mode`, `cooler_boost`, `fan_mode`, `curve` `{"cpu": [[t, pct], ...],
"gpu": [...]}`, `boost_mode`, `max_p`, `max_e`, `epp`, `sched`, `short_sched`, `power_plan`, `overlay`),
addressed by the key `"custom:<name>"`; names 1..40 characters, case-insensitively unique, not a built-in
name; at most 16. "Save current" captures the controller state, the AC processor values, the active plan and
the overlay, then round-trips through `to_dict`/`from_dict` so what is applied later is exactly what was stored.

`apply_preset` order: **power plan -> overlay -> processor settings (on the now-active plan, backup first) ->
MSI shift mode -> fan mode + curve -> Cooler Boost**. Only Controller methods are used, so safety checks,
the read-only gate, the worker queue, the per-plan backup and fan memory all apply. Windows parts are applied
even with hardware writes off; MSI parts are then skipped. ADVANCED falls back to AUTO (with a note) when
curves cannot be written. A missing Balanced plan skips the plan step. Set `last_shift_mode` immediately so
the startup restore cannot undo the preset. The preset is marked "last applied" (`active_preset`) only if
its MSI parts were applied too. The summary goes to an info toast.

`PresetManager` (charger auto-switch, `auto_preset_ac` / `auto_preset_battery`): first reading is a
baseline only; a change must hold **3 s** before it is accepted; nothing is applied while hardware writes are off.

Retuning for another laptop: start from your model's factory curve (from the clean dumps), keep the >= 70 %
at 85 C rule, keep the low presets on the MSI mode whose fans keep spinning at low duty, check P/E core
counts (on a non-hybrid CPU `max_e` and the scheduling policy are skipped), and measure on the real machine
(human) before shipping new numbers.

## 10. UI (brief)

- PySide6 widgets, dark theme (background `#0f1115`, cards `#1a1e25`, accent MSI red `#e5202e`, CPU
  `#ff4d5a`, GPU `#2f9ee8`), sidebar navigation, pages built **lazily** on first visit.
- A read-only banner on each page uses `controller.read_only_reason()`; optimistic widgets snap back to the
  real state on failure; errors and preset summaries show as toasts.
- Settings page: refresh interval, GPU policy, temperature unit, start minimised, minimise to tray, start with
  Windows, hardware writes (asks for confirmation when turning on), experimental curve writes (with a
  warning; takes effect after a restart), overlay toggle + customise, About (backend, model, EC firmware).
  (`restore_shift_mode` / `restore_fan_settings` exist as settings keys without their own widgets in the reference.)
- Stats overlay: frameless `Qt.Tool`, translucent, always on top, `WA_QuitOnClose` off; one settings dict
  `settings["overlay"]` sanitised as a whole; metrics catalogue (CPU temp/load/clock/busiest core/top process,
  GPU temp/load/core/memory clock/power/VRAM, CPU/GPU fan, RAM, battery, net down/up, MSI mode); font 9..20 pt;
  opacity 30..100 %; drag to move; right-click menu (Settings, Lock, Click-through, Layouts, Close); rows
  rebuilt only when metrics/headers/font change, texts updated only when changed and only while visible. No FPS
  counter (would need injection into games); stays above borderless/windowed games only.
- Tray: `app.setQuitOnLastWindowClosed(not tray.available)`; one-time balloon "still running in the tray".

## 11. Settings

- Location `%APPDATA%\<AppDir>\settings.json` (reference `MSILaptopControlCenter`), override with
  `$MSILCC_CONFIG_DIR` (tests, portable use); logs in `<dir>\logs\msilcc.log` (512 KB x 3 rotation).
- Schema = `DEFAULT_SETTINGS` in the controller (refresh_ms, gpu_policy, start_minimized, minimize_to_tray,
  temp_unit, hw_writes_enabled, experimental_curve_writes, tray_hint_shown, last_shift_mode,
  restore_shift_mode, last_fan_mode, last_fan_curve, restore_fan_settings, overlay, custom_presets,
  auto_preset_ac, auto_preset_battery, active_preset, cpu_tuning_backup).
- Validation (`config.validate`): merge over defaults; drop unknown keys, wrong types (bool is not int) and
  out-of-range values with a log line; sanitise nested structures (custom presets, CPU backup, overlay);
  clear preset keys that point nowhere. A corrupted file (bad JSON, not an object, undecodable) is moved to
  `settings.json.bak` and defaults are used; read with `utf-8-sig` (Notepad BOM). Retired features' keys are
  deleted on load and the file is rewritten at once - not migrated.
- Writes are atomic: temp file in the same directory -> write -> `flush` + `fsync` -> `os.replace` (retry a
  few times on `PermissionError`, Windows AV/indexer), temp removed on failure. Debounced 500 ms via a
  single-shot `QTimer`; flushed on exit. Only the primary instance loads/saves settings.

## 12. Testing

Follow [references/testing.md](references/testing.md). Essentials: offscreen Qt, per-test config dir,
`tests/fakes.py` (`FakeBackend`, `FakeClock`, `make_fake_psutil`, `FakeNvmlDll`, `safe_collector`), a fake
SWbem/EC with a 256-byte memory so the real `ComEcTransport` runs unchanged, `MockBackend` for UI/controller
tests, injected fakes for powrprof/kernel32/schtasks. Test exact EC write sequences, that hysteresis bytes are
never written, rollback, restore-on-close, write guard, safety clamps, fan memory/restore order, presets,
settings validation, single close on every exit path, and a UI smoke pass over every page.
Commands: `uv run pytest -q`, `uv run ruff check src tests tools packaging`, `uv run python -m compileall -q src tools`.

## 13. Packaging (the human runs it)

- PyInstaller spec: onedir, `console=False`, **`uac_admin=True`** (requireAdministrator manifest: reading
  MSI_ACPI needs admin), `upx=False`, `optimize=0` (keep asserts), hidden imports for lazily imported modules
  (`app`, `hw.msi_wmi`, `hw.mock`, `hw.null`, each page, telemetry Windows helpers, `PySide6.QtSvg`,
  `PySide6.QtNetwork`, `win32com.client`, `pythoncom`, `pywintypes`), excludes for unused Qt modules
  (Qml/Quick/Pdf/Sql/Test/WebEngine/...), `tkinter`, `unittest`, `ssl`/`_ssl`/`_hashlib` (no network), pywin32 GUI
  parts; drop unused Qt plugins/translations/`opengl32sw.dll` from binaries. Reference result ~58 MB.
- `tools/build.py` (`make build`): version from `__init__.__version__` must equal `pyproject.toml`; each run
  writes a **new** `dist/<App>-<version>-b<N>/` (earlier builds kept), sets file version `<version>.<N>`, writes
  `BUILD_INFO.txt` (date, git commit, python).
- Elevation from source: `main(auto_elevate=True)` relaunches via `ShellExecuteW(None, "runas", exe, params,
  cwd, 1)` (result > 32 = started), using `pythonw.exe` and passing the backend explicitly (an elevated process
  does not inherit the environment). `--mock` never elevates; `--no-admin` opts out; tests keep `auto_elevate=False`.
- Autostart: Task Scheduler logon task for the current user, `RunLevel HighestAvailable`, `InteractiveToken`,
  10 s delay (`PT10S`, lets Explorer create the tray), no battery start/stop restrictions, no execution time
  limit (`PT0S`), `IgnoreNew`, action `<exe> --minimized`; created/deleted only when the user flips the toggle
  (`schtasks /Create /TN <name> /XML <file> /F`, `/Query`, `/Delete /F`), runner injectable for tests.
- Single instance: `QLockFile` in the config dir decides the primary; a `QLocalServer` (name derived from a
  CRC32 of the config dir path) lets a second launch ask the primary to show its window; stale locks removed.
- **Agent rule: never run the build.** Tell the human the command (`make build` or `uv run python tools/build.py`).

## 14. Step-by-step build plan for a new laptop

Work in phases; finish each phase's checklist (tests green, lint clean) before the next. The human does
every step marked (H).

**Phase 0 - skeleton.** `uv init`, pyproject (deps, ruff, pytest), Makefile, package layout, `hw/base.py`
contract, `config.py`, `app.py` with `--mock`, conftest + fakes.
- [ ] `uv run pytest -q` and `uv run ruff check ...` pass; offscreen `--mock --exit-after-ms` run exits 0.

**Phase 1 - read-only telemetry.** psutil sensors, `Collector`, `TelemetryPoller`, `Snapshot`/`History`,
`MockBackend`, `NullBackend`, dashboard with gauges, sparklines, per-core view (topology parser + mock), tray,
single instance, settings persistence, GPU monitor with PnP probe + NVML (fakes only).
- [ ] Poller/sensor/GPU tests with fake clock/psutil/NVML; UI smoke test.
- [ ] (H) Run with `--backend auto --no-admin`: telemetry-only dialog path works; CPU/RAM/battery plausible.

**Phase 2 - EC discovery.** Write `tools/ec_dump.py` + `tools/ec_diff.py` (read-only); (H) take the dumps;
analyse; write `hw/ec_map.py` for the model with an honest `unverified` list and the factory curve from clean dumps.
- [ ] Every map address is justified by a named dump pair; noise bytes listed; map unit tests (prefix
  matching, `shift_mode_from_raw`, curve register counts).

**Phase 3 - verified reads.** `ComEcTransport`, `_Worker`, `MsiWmiBackend` read paths (`open`, `read`,
`get_state`), plausibility checks, access-denied detection, elevation, backend fallback dialog.
- [ ] Fake-EC tests for all reads; unknown firmware -> read-only.
- [ ] (H) Real backend elevated, writes **off**: temps, RPMs, duty, mode, fan mode, charge limit, firmware match
  MSI Center/HWiNFO in every mode. Stop and fix the map if anything differs.

**Phase 4 - gated writes.** `safety.py`, `guarded_write`, `_WriteGuard`, verified writes, shift recipes, fan
modes, Cooler Boost, charge limit, restore-on-close, `BackendCloser`, `CrashHandler`, controller worker queue,
mode memory + fan memory with the restore order, Settings toggles. Curves last, behind the experimental switch.
- [ ] Fake-EC tests for exact byte sequences, guard, rollback, close/restore, crash path, restore order.
- [ ] (H) Enable writes: Cooler Boost on/off; each mode vs MSI Center; charge limit 80 %; quit -> fans back
  to firmware auto. Only after dumps prove the curve layout: experimental curve writes, one gentle curve,
  watch RPM follow it, quit and confirm the factory behaviour returns.

**Phase 5 - Windows power + presets.** `powerplan.py`, `cputune.py` (fakes only), Performance page cards,
`presets.py` with built-ins retuned for the model, custom presets, `PresetManager`.
- [ ] Tests for powrprof fakes, per-plan backup/restore, apply order, writes-off path, AUTO fallback, debounce.
- [ ] (H) Apply each preset; check Power Options, Settings > Power mode, and `powercfg /q` values by hand.

**Phase 6 - overlay.** `overlay_config.py` (pure) + `ui/overlay.py`, layouts, tray/Settings/Dashboard toggles,
poller keeps full rate while visible.
- [ ] Sanitiser and layout CRUD tests; offscreen overlay smoke test.

**Phase 7 - packaging.** Spec, `tools/build.py`, icon, autostart, README for the human.
- [ ] (H) `make build`; run the exe (UAC prompt once); Start with Windows -> sign out/in -> tray icon after ~10 s
  without a prompt; idle CPU < 1 %, RAM < 120 MB.

## 15. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "MSI hardware interface could not be opened", telemetry only | `MSI_ACPI` not registered: install MSI Center once (keep the MSI Foundation Service); check `WmiAcpi\MofImagePath` |
| "Administrator rights are required" | not elevated: relaunch as admin; the built exe has a requireAdministrator manifest |
| Controls greyed out | writes off in Settings, or firmware prefix not in `EC_MAPS` (read-only by design) |
| Fan curve cannot be applied | experimental curve writes off (by design) or not restarted after enabling |
| Fans never slow down after a curve write | hysteresis registers were written with temperatures - restore the factory step sizes (from a clean dump) and stop writing them |
| Fans at 0 rpm at low temperature | MSI Eco/Super Battery (stops fans at low duty) - use Balanced |
| Fans quieter after quitting | expected: firmware factory curve (20 % below ~55 C on the reference) is back |
| App re-enters Silent at startup | a remembered SILENT fan mode - never store/restore SILENT |
| Power-mode slider vanished in Windows Settings | High performance plan active on a Modern Standby laptop - switch back to Balanced |
| Power plan list slow | many leftover duplicate plans; cache listings; the user may clean them with `powercfg` themselves |
| dGPU never sleeps / battery drain | something polls NVML while idle (or `nvidia-smi`); use the PnP probe + backoff + `nvmlShutdown` |
| "a previous WMI call is still running" | a call timed out; wait - it fails fast until the stuck call finishes |
| Settings reset | file was corrupt and moved to `settings.json.bak` (see log) |
| `uv run` fails after moving the project | stale `.venv` launchers: delete `.venv`, `uv sync` |
| Start with Windows does nothing after moving the exe | toggle it off and on to recreate the task |
| Anything else | run with `--log-level DEBUG` and read `<config dir>\logs\msilcc.log` |
