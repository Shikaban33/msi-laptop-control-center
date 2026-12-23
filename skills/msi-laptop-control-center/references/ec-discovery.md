# EC access and EC discovery for a new MSI model

Read this before you write `hw/msi_wmi.py` or `hw/ec_map.py`, and again before the human takes the
first EC dump. Everything here is **read-only** until the final step ("Promote to writable").

## 1. The transport: MSI_ACPI over WMI

MSI laptops expose their embedded controller (EC) through an ACPI-WMI device that MSI Center's
**NBFoundation** service registers. The reference app uses exactly this, nothing else:

| Item | Value |
|---|---|
| Namespace | `root\WMI` |
| Class | `MSI_ACPI` (instance `ACPI\PNP0C14\0_0`) |
| Buffer class | `Package_32`, property `Bytes` = `uint8[32]` |
| Method parameter name | `Data` (in and out) |
| `Get_Data` | in `Bytes[0]` = EC address; out `Bytes[0]` = status (0 = failure), `Bytes[1]` = value |
| `Set_Data` | in `Bytes[0]` = EC address, `Bytes[1]` = value |
| `Get_EC` | no input; out `Bytes[0]` = status, `Bytes[1]` = flags, `Bytes[2:]` = EC firmware string (e.g. `1585EMS1.111` followed by date and time) |
| Firmware fallback | if `Get_EC` fails, read 12 bytes at EC `0xA0..0xAB` with `Get_Data` and decode as ASCII (stop at the first 0) |
| Rights | **administrator** - a non-elevated process gets `WBEM_E_ACCESS_DENIED` (`0x80041003`) or `E_ACCESSDENIED` (`0x80070005`) |
| Presence check (cheap) | registry `HKLM\SYSTEM\CurrentControlSet\Services\WmiAcpi`, value `MofImagePath` contains `msiapcfg` |

Sources the reference code cites: Linux kernel `msi-wmi-platform` docs
(https://docs.kernel.org/wmi/devices/msi-wmi-platform.html), the msi-ec project (`msi-ec.c`,
`ec_memory_configuration.h`), YAMDCC per-model XML configs, and the GhostDeck `docs/TECHNICAL.md`.
Use them to find candidate addresses for your model, then verify every one yourself (section 3).

### Calling it from Python (pywin32)

The reference `ComEcTransport` builds all COM objects once and reuses them, so one byte read is one
`ExecMethod_` round trip:

```python
import win32com.client  # pywin32; COM must be initialised on the calling thread (pythoncom.CoInitialize())

services = win32com.client.Dispatch("WbemScripting.SWbemLocator").ConnectServer(".", "root\\WMI")
instances = list(services.InstancesOf("MSI_ACPI"))           # empty -> MSI Center never installed
inst = instances[0]
pkg = services.Get("Package_32").SpawnInstance_()
get_in = inst.Methods_.Item("Get_Data").InParameters.SpawnInstance_()

def read_byte(addr: int) -> int:
    buf = [0] * 32
    buf[0] = addr
    pkg.Properties_.Item("Bytes").Value = buf
    get_in.Properties_.Item("Data").Value = pkg
    out = inst.ExecMethod_("Get_Data", get_in)
    raw = [int(b) & 0xFF for b in out.Properties_.Item("Data").Value.Properties_.Item("Bytes").Value]
    if len(raw) < 2 or raw[0] == 0:
        raise RuntimeError(f"Get_Data(0x{addr:02X}) reported failure")
    return raw[1]
```

`Set_Data` is the same call with `Methods_.Item("Set_Data")`, `buf[1] = value`. **Do not write
`Set_Data` code until section 4.**

### Threading rules (do not skip)

- The ACPI method behind WMI is **not thread-safe**, and COM objects are apartment-bound. Run every
  WMI call on **one dedicated daemon thread** owned by the backend (the reference `_Worker`: a
  `queue.SimpleQueue` of `(fn, Future)`; `CoInitialize` at thread start, `CoUninitialize` at exit).
  Daemon thread, not `ThreadPoolExecutor`, so it is still alive while `atexit` handlers run.
- Every call has a timeout (reference: 5 s; 10 s for the restore-on-close job, 15 s for a curve
  write). A timed-out job is **not** cancelled (a multi-register write must never be abandoned half
  way); while it still runs, further calls fail fast with an error instead of each waiting 5 s.
- On any exception, drop the transport (`self._transport = None`) on the worker thread and reconnect
  lazily on the next call (the WMI provider host can be recycled). Reads retry once on a fresh session.
- After a reconnect, re-read the firmware string; if it changed, disable writes for the session.

## 2. Read-only EC dump script

The reference project has `tools/ec_dump.py`: it wraps the transport in a class whose
`write_byte` raises, prints a 16x16 hex table of `0x00..0xFF`, and optionally saves it. Create the
same script in your project **before** any backend code. Standalone version:

```python
"""READ-ONLY EC dump through MSI_ACPI (root\\WMI). Run from an elevated prompt:

    uv run python tools/ec_dump.py dumps/balanced-1.txt

Only Get_EC / Get_Data are issued. There is no Set_Data code path in this file.
"""
import sys
from pathlib import Path

import pythoncom
import win32com.client


def main() -> int:
    pythoncom.CoInitialize()
    try:
        svc = win32com.client.Dispatch("WbemScripting.SWbemLocator").ConnectServer(".", "root\\WMI")
        insts = list(svc.InstancesOf("MSI_ACPI"))
        if not insts:
            print("MSI_ACPI not found: install MSI Center once (NBFoundation registers it)")
            return 1
        inst = insts[0]
        pkg = svc.Get("Package_32").SpawnInstance_()
        get_in = inst.Methods_.Item("Get_Data").InParameters.SpawnInstance_()

        def bytes_of(out):
            return [int(b) & 0xFF for b in out.Properties_.Item("Data").Value.Properties_.Item("Bytes").Value]

        def read(addr: int) -> int:
            buf = [0] * 32
            buf[0] = addr
            pkg.Properties_.Item("Bytes").Value = buf
            get_in.Properties_.Item("Data").Value = pkg
            b = bytes_of(inst.ExecMethod_("Get_Data", get_in))
            if b[0] == 0:
                raise RuntimeError("status 0")
            return b[1]

        try:
            e = bytes_of(inst.ExecMethod_("Get_EC"))
            fw = "".join(chr(c) for c in e[2:] if 32 <= c < 127)[:12] if e[0] else "?"
        except Exception:  # noqa: BLE001
            fw = "?"
        lines = [f"EC firmware: {fw!r}", "      " + " ".join(f"{c:02X}" for c in range(16))]
        for row in range(16):
            vals = []
            for col in range(16):
                try:
                    vals.append(f"{read(row * 16 + col):02X}")
                except Exception:  # noqa: BLE001 - unreadable byte
                    vals.append("??")
            lines.append(f"0x{row * 16:02X}: " + " ".join(vals))
    finally:
        pythoncom.CoUninitialize()
    text = "\n".join(lines)
    print(text)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).parent.mkdir(parents=True, exist_ok=True)
        Path(sys.argv[1]).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
```

The agent writes this script; **the human runs it** (it needs admin and touches the real firmware
interface, even if read-only). Never run it from the test suite or a make target.

### Diff helper

```python
"""Compare EC dumps: python tools/ec_diff.py dumps/a.txt dumps/b.txt [...] -> one row per differing byte."""
import sys
from pathlib import Path


def load(p: str) -> dict[int, str]:
    mem = {}
    for line in Path(p).read_text(encoding="utf-8").splitlines():
        if line.startswith("0x") and ":" in line:
            row, vals = line.split(":", 1)
            for i, v in enumerate(vals.split()):
                mem[int(row, 16) + i] = v
    return mem


dumps = [load(p) for p in sys.argv[1:]]
print("addr  " + "  ".join(Path(p).stem[:14].ljust(14) for p in sys.argv[1:]))
for a in range(256):
    vals = [d.get(a, "--") for d in dumps]
    if len(set(vals)) > 1:
        print(f"0x{a:02X}  " + "  ".join(v.ljust(14) for v in vals))
```

## 3. Discovery procedure (human + agent together)

Preparation (human):
1. Reboot. Do **not** start your own app (or any other fan tool) in this boot: the fan table is
   shared and persistent, so a dump taken after your app (or YAMDCC, etc.) wrote a curve shows *that*
   curve, not the factory one. If any tool ever wrote curves, reset fans to default in MSI Center first.
2. Leave the laptop idle for a minute before each dump (temperatures and duty settle). Note the room
   temperature, AC/battery state and whether the dGPU is active.
3. Use MSI Center to change exactly **one** thing between two dumps.

Dumps to take (save each as `dumps/<state>.txt`; take two of the baseline to learn the noise):

| File | State set in MSI Center |
|---|---|
| `balanced-1.txt`, `balanced-2.txt` | User Scenario **Balanced**, fans Auto |
| `silent.txt` | **Silent** |
| `performance.txt` | **Extreme Performance** / Performance |
| `eco.txt` | **ECO / Super Battery** |
| `cooler-off.txt`, `cooler-on.txt` | Cooler Boost off, then on (same mode) |
| `fan-advanced.txt` | Fan mode Advanced with a curve you wrote down point by point |
| `charge-80.txt`, `charge-100.txt` | Battery charge limit "Balanced (80 %)" vs "Best for Mobility (100 %)" |
| optional `webcam-off.txt`, `fnwin-swap.txt` | the respective toggles |

Then diff (agent): `python tools/ec_diff.py dumps/balanced-1.txt dumps/balanced-2.txt` first. Every
byte that differs there is **noise** (temperatures, duty, tachometer, counters). On the reference
laptop the noisy bytes include `0x68`, `0x71`, `0x80`, `0x89`, `0xC8..0xCB` (sensors) and several
unidentified ones (e.g. `0x4A`, `0x4C`, `0x9E`, `0xDD`). Ignore those in all later diffs.

Identify each register from the remaining diffs:

- **Shift (performance) mode**: one byte that takes a distinct value per scenario. Reference: `0xD2`
  = `0xC1` Balanced, `0xC2` Eco, `0xC4` Performance; Silent kept `0xC1` - check whether *another*
  byte changed for Silent (reference: fan mode `0xD4` became `0x1D`).
- **Super Battery**: a byte/mask that changes only in Eco. Reference: `0xEB` = `0x0F` in Eco, `0x00`
  otherwise (mask `0x0F`).
- **Fan mode**: Auto vs Silent vs Advanced. Reference `0xD4`: `0x0D` auto, `0x1D` silent, `0x8D`
  advanced (`0x4D` "basic" exists per YAMDCC but its offset register is unknown, so it is not offered).
- **Cooler Boost**: a single bit. Reference `0x98`: `0x06` -> `0x86` (bit 7).
- **Charge limit**: reference `0xD7` = `0x80 | percent` (`0xD0` = 80 %); valid percents 10..100.
- **Fan curve**: compare `fan-advanced.txt` with the curve you set. Expect, per fan, a run of
  speed bytes (one per point), a run of up-threshold bytes (one fewer than speeds) and a run of
  hysteresis bytes. Reference CPU: thresholds `0x6A..0x6F`, speeds `0x72..0x78`, hysteresis
  `0x7A..0x7F`; GPU: `0x82..0x87`, `0x8A..0x90`, `0x92..0x97`.
- **Realtime sensors**: CPU/GPU temperature in C (reference `0x68` / `0x80`), realtime duty in %
  (`0x71` / `0x89`), tachometer as a big-endian 16-bit pair (high byte first) at `0xC8/0xC9` (CPU)
  and `0xCA/0xCB` (GPU); **RPM = 480000 / raw**, raw 0 = stopped. Cross-check against HWiNFO.
- Firmware string at `0xA0` (12 bytes), followed on the reference by an ASCII date and time.

Record each conclusion with the dump pair that proves it. Anything you could not prove goes into
`EcMap.unverified` (section 5).

## 4. Worked example: the reference laptop (MSI Katana 15 B13VGK, EC firmware `1585EMS1.111`)

All values below are from the reference `hw/ec_map.py` and its saved dumps. They are a **starting
hypothesis** for your model, never a fact about it.

| Function | Address | Values / encoding | Status in the reference map |
|---|---|---|---|
| Firmware string | `0xA0`, 12 bytes | ASCII, e.g. `1585EMS1.111` | read |
| Shift mode | `0xD2` | `0xC1` Balanced, `0xC2` Eco, `0xC4` Performance; `0xC0` read back as Balanced (alias) | write; Balanced/Silent recipes listed as unverified |
| Silent scenario | `0xD2` + `0xD4` | `0xC1` + fan mode `0x1D` | unverified (recipe) |
| Eco scenario | `0xD2` + `0xEB` | `0xC2` + super battery mask `0x0F` set | write |
| Fan mode | `0xD4` | `0x0D` auto, `0x1D` silent, `0x8D` advanced; BASIC not offered | write |
| Cooler Boost | `0x98` bit 7 | 1 = on (other bits must be preserved) | write |
| Charge limit | `0xD7` | `0x80 \| pct`; read as None unless bit 7 set and 10 <= pct <= 100 | write |
| Webcam | `0x2E` bit 1 | 1 = enabled | write |
| Fn/Win swap | `0xE8` bit 4, inverted | semantics unverified | write |
| CPU temp / GPU temp | `0x68` / `0x80` | C; plausible 1..119, else None | read |
| CPU duty / GPU duty | `0x71` / `0x89` | %; plausible 0..150 | read |
| CPU RPM / GPU RPM | `0xC8:0xC9` / `0xCA:0xCB` | BE16, RPM = 480000 // raw; 0 = stopped; > 9000 = implausible | read |
| CPU curve | thresholds `0x6A..0x6F`, speeds `0x72..0x78`, hysteresis `0x7A..0x7F` | 7 points: speed 0 applies below the first threshold | curve writes unverified (experimental gate) |
| GPU curve | thresholds `0x82..0x87`, speeds `0x8A..0x90`, hysteresis `0x92..0x97` | same layout | curve writes unverified |

Firmware prefixes the map matches: `1585EMS1.1` and `1585EMS2.1` (first 10 characters, the same
granularity as the msi-ec allow-list), covering e.g. Katana 15 B13VGK/B13VFK/B13VEK, Pulse 15 B13VGK,
Creator M16 B13VF and Katana 15 B12VEK/B12VFK/B12VGK.

### Real factory fan table (identical in Eco, Silent, Balanced and Performance)

| Fan | Point 0 (below first threshold) | Up-thresholds (C) | Speeds (%) | Hysteresis bytes |
|---|---|---|---|---|
| CPU | 20 % | 55 / 64 / 73 / 76 / 82 / 88 | 20 / 56 / 73 / 86 / 92 / 113 / 85 | 8 / 3 / 3 / 3 / 3 / 3 |
| GPU | 20 % | 55 / 61 / 67 / 73 / 79 / 83 | 20 / 56 / 71 / 81 / 88 / 150 / 85 | 8 / 3 / 3 / 3 / 3 / 2 |

Notes:
- The firmware stores values above 100 % (113, 150) at point 5 and 85 % at point 6. The reference
  map's `KATANA_FACTORY_CURVE` shows both as **100** (">100 appears to mean full speed; point 6 looks
  unused") so the factory curve itself passes the safety validator. Measured on 1585EMS1.111: a
  written 150 % is kept and IS faster than 100 % (about 7500 rpm CPU / 6000 rpm GPU, too loud), so
  `max_fan_pct = 130` and the Extreme preset writes 130 % at its last point. (msi-ec reports that
  >100 is not faster do not hold for this firmware.)
- The **hysteresis bytes are step sizes in C, not absolute temperatures**. An earlier version wrote
  `threshold - 3` there (e.g. 47 C); the fans then never slowed down. The reference backend now never
  writes them; it only backs them up and restores them with the curve.
- In the reference repo the dumps `dump-auto.txt` / `dump-cooler-*.txt` contain an **app-written**
  curve (hysteresis bytes `2F 37 3F 47 4F 57` = 47/55/63/71/79/87, i.e. absolute temperatures) - the
  exact trap described in section 3 step 1. Only the per-mode dumps taken after a reset show the
  factory table above.
- Below 55 C the factory table runs both fans at 20 % duty: about 1600-1950 rpm in Silent/Balanced/
  Performance, **0 rpm in Eco** (Super Battery stops the fans). The dumps confirm it: Balanced
  `0xC8:0xC9 = 00 F5` -> 480000/245 = 1959 rpm; Eco `00 00` -> stopped, although duty reads 20 %.

## 5. Encoding the map (`hw/ec_map.py`)

Mirror the reference dataclasses (all `frozen=True, slots=True`):

- `BitReg(address, bit, invert=False)` with `mask = 1 << bit`.
- `ShiftRecipe(shift_value, fan_mode: FanMode | None = None, super_battery: bool = False)` - what
  MSI Center writes for one scenario.
- `CurveRegs(speed_addrs, temp_addrs, down_temp_addrs=None, hysteresis_c=3)`; validate
  `len(temp_addrs) == len(speed_addrs) - 1` and `len(down_temp_addrs) == len(temp_addrs)`.
- `FanRegs(temp_addr, duty_addr, rpm_addr, curve)`.
- `EcMap(name, fw_prefixes, models, cpu, gpu, shift_mode_addr, shift_recipes, shift_aliases,
  fan_mode_addr, fan_mode_values, super_battery_addr, super_battery_mask, cooler_boost, webcam,
  fn_win_swap, charge_control_addr, max_fan_pct=100, factory_curve, unverified=())`, with
  `matches(fw)` (prefix match, case-insensitive), `shift_mode_from_raw(shift_raw, fan_raw)` (if two
  recipes share a shift value, the fan mode decides; e.g. `0xC1` + `0x1D` = Silent) and
  `fan_mode_from_raw(raw)`.
- `EC_MAPS = (YOUR_MAP,)`, `find_map(fw)`, and `GENERIC_READ_ONLY` (only realtime temps/duty at
  `0x68/0x80/0x71/0x89`, no RPM, no curve, `unverified=("all",)`) used for unknown firmware.
- `capabilities_from_map(m, can_write, model, curve_writes)` builds `Capabilities`;
  `curve_writes=False` reports `curve_points=0`, which makes the curve validator refuse every curve.

### How `unverified` works

`EcMap.unverified` is a tuple of names of fields that have not been proven on the firmware. In the
reference map it is `("cpu.curve", "gpu.curve", "fn_win_swap.semantics", "shift_recipes.BALANCED",
"shift_recipes.SILENT")`.

- Only the curve entries **change behaviour**: if `unverified` contains `"all"`, `"cpu.curve"` or
  `"gpu.curve"`, curve writes are offered only when the backend was created with
  `experimental_curve_writes=True` (the user's "Experimental: fan curve writes" setting, applied
  after a restart). Otherwise `curve_points` is reported as 0.
- The other entries are informational: they are put into `HwState.extra["unverified"]` so the UI /
  log can show them. Keep them honest; remove an entry only with a dump pair that proves it.
- Unknown firmware (`find_map` returns None) is always read-only, whatever the settings say.

### Promote to writable (last step, human present)

Only after every read is verified against MSI Center/HWiNFO on that exact firmware:
1. Add the firmware prefix to `fw_prefixes`.
2. Implement `Set_Data` behind the write guard (SKILL.md, "Ground rules").
3. First write test, human watching: Cooler Boost on, read back, off. Then shift modes one by one
   and compare with MSI Center. Fan curves last, and only via the experimental toggle.
