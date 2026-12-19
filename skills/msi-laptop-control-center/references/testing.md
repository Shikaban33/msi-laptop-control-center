# Testing without touching the machine

Read this before writing the first test, and whenever you add a hardware-facing feature. The rule
is absolute: **tests never call real WMI, the EC, powrprof, schtasks, NVML or nvidia-smi, never
elevate, and never write to the real `%APPDATA%`.** Every system dependency is injectable and has a fake.

## Setup

`tests/conftest.py` (copy this pattern):

```python
import os, tempfile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")          # no window ever appears
os.environ["MSILCC_CONFIG_DIR"] = tempfile.mkdtemp(prefix="msilcc-test-")   # import-time default
import pytest

@pytest.fixture(scope="session", autouse=True)
def _qt_application():
    from PySide6.QtWidgets import QApplication   # one QApplication for the whole session
    yield QApplication.instance() or QApplication([])

@pytest.fixture(autouse=True)
def config_dir(tmp_path, monkeypatch):
    d = tmp_path / "cfg"
    monkeypatch.setenv("MSILCC_CONFIG_DIR", str(d))  # settings + logs + instance lock per test
    return d
```

`pyproject.toml`: `[tool.pytest.ini_options] testpaths = ["tests"]`; ruff `known-local-folder =
["fakes"]` so `import fakes` sorts correctly.

## Shared fakes (`tests/fakes.py`, contains no tests)

- `FakeBackend(Backend)` - fixed `HwReadings`, optional `fail=True` to raise on `read()`, counts reads.
- `FakeClock` - callable returning `t`, with `advance(dt)`; inject as `clock=` everywhere time matters
  (poller, GPU backoff, preset auto-switch debounce, error gates).
- `make_fake_psutil(**overrides)` - a `SimpleNamespace` with `cpu_percent` (asserts `interval is None`:
  the sensor must never block), `cpu_freq`, `cpu_count`, `virtual_memory`, `disk_usage`,
  `net_io_counters`, `sensors_battery`, `process_iter`.
- `FakeNvmlDll` - mimics the `nvml.dll` entry points, writes results through `byref()` arguments,
  counts calls per function, can mark functions unsupported (returns 3) or fail `nvmlInit_v2`.
- `safe_collector(backend, policy)` - a `Collector` with fake psutil, `GpuMonitor(policy=OFF,
  nvml=NvmlLib(loader=lambda: None), probe=lambda: None)` and no top-process sensor. Use it as the
  `collector_factory` for every UI/app test.

## Fake EC (the most important fake)

Put it in the backend test module. It models the SWbem object model just enough for the real
`ComEcTransport` to run unchanged:

- `_Prop(Value)`, `_Props.Item(name)`, `_Obj(*names)` with `Properties_` and `SpawnInstance_()`,
  `_Methods.Item(name)` whose `InParameters` is an `_Obj("Data")`.
- `FakeEc`: `mem = bytearray(256)` pre-filled with realistic values (your model's map: temps, duty,
  shift `0xD2=0xC1`, fan mode `0xD4=0x0D`, the factory curve, the firmware string at `0xA0`),
  `calls` (method names), `writes` (list of `(addr, value)`), `readonly` (set of addresses that
  ignore writes, to test read-back verification), `fail` (raise an `OSError` like a COM failure).
  `exec("Get_EC")` returns status 1 + firmware + date/time; `Get_Data` returns `[1, mem[addr], 0...]`;
  `Set_Data` records and stores.
- `FakeInstance.ExecMethod_` -> `FakeEc.exec`; `FakeServices.InstancesOf("MSI_ACPI")` (optionally
  empty to test "class missing") and `Get("Package_32")`.
- Factory: `MsiWmiBackend(allow_writes=..., transport_factory=lambda: ComEcTransport(FakeServices(ec)),
  register_atexit=False, experimental_curve_writes=...)`.

## What to test (the reference suite has tests for each of these)

EC backend against the fake EC:
- open detects the model from the firmware; unknown firmware -> read-only even with `allow_writes=True`,
  and cannot be write-enabled at runtime.
- `read()` values, plausibility (temps outside 1..119 -> None, RPM > 9000 -> None, raw 0 -> 0 rpm),
  RPM decimation (fetched on the first read, then every 2nd).
- each shift recipe writes the exact bytes (Silent = `0xC1`+`0x1D`; Eco = `0xC2` + `0xEB` mask set and
  fan mode back to auto; Performance clears the mask).
- curve write: exact bytes at the speed and threshold addresses, **hysteresis registers untouched**;
  rollback to the snapshot when any write fails; `close()` restores the original curve bytes.
- bit writes preserve the other bits of the byte (Cooler Boost, webcam, inverted Fn/Win).
- verify failure (address in `readonly`) raises; COM errors become `BackendError`; access-denied
  HRESULTs become `BackendAccessDenied`.
- writes disabled by default; curve writes off by default even with `allow_writes=True`; the write
  guard refuses addresses not in the map and every address while read-only.
- `close()` restores AUTO + Cooler Boost off, writes nothing when the session changed nothing, is
  idempotent; restore steps are independent (one failure does not skip the others).
- all WMI calls run on one thread; a hung call fails later calls fast instead of blocking each.
- runtime write switch: turning writes off first restores firmware control.

Safety (`hw/safety.py`): the factory curve passes; bad curves are rejected (non-increasing temps,
decreasing speeds, out-of-range values, < 70 % at >= 85 C, a fan that would be off between
thresholds up to 85 C, wrong point count); bools/floats rejected; battery 50..100; unsupported
features refused; `guarded_write` refuses on read-only, validates **before** calling, wraps foreign
exceptions.

Controller / fan memory (offscreen Qt + `MockBackend`): fan mode and curve remembered; restored at
startup; restored after a shift-mode restore; leaving Silent brings back the chosen fan mode;
Silent never remembered; old settings holding "silent" do not trap the laptop in Silent; restore
survives other queued jobs; an explicit fan write (preset) wins over the restore; curve-only writes
keep the remembered mode; disabled restore / writes off -> nothing written.

Presets: every built-in curve passes safety with the real model's capabilities; apply each preset on
the mock stack; apply order (Windows parts before MSI writes); writes off -> only Windows parts;
curves unavailable -> AUTO fallback with a note; missing Balanced plan skips the plan step; custom
preset CRUD, name rules, sanitising, round-trip; auto-switch debounce with `FakeClock`.

Power/CPU: `WindowsPowerPlans(powrprof=fake, kernel32=fake)` and `WindowsProcessorTuning(...)` with
fakes that implement the ctypes calls and write through `byref`; topology parsing from a hand-built
`GetLogicalProcessorInformationEx` byte buffer; per-plan backup and restore.

Telemetry: poller timing with a fake clock and a fake collector; GPU monitor never calls NVML when the
probe says asleep or unknown; backoff + `nvmlShutdown` after 3 idle polls (<= 3 %); sensors with fake psutil.

Config/app: corrupted settings moved to `.bak`; unknown keys dropped; atomic save; debounce (100
updates -> 1 write); `BackendCloser` closes exactly once from every exit path; `CrashHandler` closes
the backend before notifying; single instance; `main(auto_elevate=False)` in tests; autostart XML via
`Autostart(runner=fake)`.

UI smoke: build the window with `ui.build(MockBackend(), settings, collector_factory=safe_collector,
power_plans=MockPowerPlans(), cpu_tuning=MockProcessorTuning(), cpu_topology=mock_topology())`,
inject snapshots with `controller.inject_snapshot(...)`, visit each page, click controls, check the
read-only banner, close.

## Commands

```sh
uv run pytest -q                                  # make test
uv run ruff check src tests tools packaging       # make lint
uv run python -m compileall -q src tools          # part of make check
QT_QPA_PLATFORM=offscreen uv run python -m <your_package> --mock --exit-after-ms 3000   # smoke run
```

The mock run (`--mock` / `MSILCC_BACKEND=mock`) uses `MockBackend`, `MockPowerPlans`,
`MockProcessorTuning` and the mock topology, never elevates and has no autostart, so it is the only
way an agent may launch the app.
