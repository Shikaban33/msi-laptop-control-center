# Windows power APIs: power plans, power mode overlay, processor tuning, CPU topology

Read this before writing `powerplan.py` or `cputune.py`. Everything is `ctypes` against
`powrprof.dll` / `kernel32.dll` - no `powercfg` subprocess, no registry writes. These are ordinary
per-user Windows settings, not firmware writes, so the reference app does not gate them behind the
"hardware writes" switch; they still happen **only on user action** (or a preset the user applied).
During development, tests use fakes/mocks only - never call these on the developer's machine.

## GUID handling

```python
import ctypes, uuid

class GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]

def to_guid(s: str) -> GUID:
    g = GUID()
    ctypes.memmove(ctypes.byref(g), uuid.UUID(s).bytes_le, 16)   # bytes_le, not bytes
    return g

def from_guid(g: GUID) -> str:
    return str(uuid.UUID(bytes_le=bytes(ctypes.string_at(ctypes.byref(g), 16))))
```

Normalise every GUID string with `str(uuid.UUID(s.strip("{} ")))` (lower case, hyphenated).

## Power plans (documented API)

| Call | How the reference uses it |
|---|---|
| `PowerEnumerate(None, None, None, ACCESS_SCHEME=16, index, byref(guid), byref(size))` | loop `index = 0..` until `ERROR_NO_MORE_ITEMS` (259); any other non-zero = error; sanity bound 64 |
| `PowerReadFriendlyName(None, byref(guid), None, None, buf, byref(size))` | call once with `buf=None` to get the size (`ERROR_MORE_DATA` 234 is fine), then again; decode UTF-16-LE, strip NULs |
| `PowerGetActiveScheme(None, byref(POINTER(GUID)()))` | returns a pointer allocated by Windows: **free it with `kernel32.LocalFree(ptr)`** |
| `PowerSetActiveScheme(None, byref(guid))` | switch plan; reject GUIDs that are not in the enumerated list (re-enumerate once before rejecting, a plan may have just been created) |
| Power Options window | `%SystemRoot%\System32\control.exe /name Microsoft.PowerOptions` |

Built-in plan GUIDs: Balanced `381b4222-f694-41f0-9685-ff5bb260df2e`, High performance
`8c5e7fda-e8bf-4a96-9a85-a6e23a8c635c`, Power saver `a1841308-3540-4fab-bc81-82c43e8d0f3c`.

**Cache the listing** (reference: `LIST_CACHE_S = 2.0` s). `PowerEnumerate` re-scans every scheme
key for each index; a machine with many leftover (even invalid) plans - e.g. hundreds of duplicated
"Ultimate Performance" copies - makes one listing take 100 ms+. The app asks several times in a row
(startup, window shown, page shown, switch + re-read); the cache merges those bursts. Never cache the
*active* plan. Never delete or create plans - they belong to the user.

## Windows 11 power mode overlay (undocumented)

The Settings > System > Power > "Power mode" selector is an **overlay** applied on top of Balanced
(or a plan derived from it). It overrides EPP, the heterogeneous P/E scheduling policies, core
parking etc., but **not** boost mode or max processor state.

| Export | Signature as used |
|---|---|
| `PowerGetEffectiveOverlayScheme(GUID*)` | `argtypes=[POINTER(GUID)]`, `restype=c_ulong`; 0 = success |
| `PowerSetActiveOverlayScheme(GUID)` | **GUID passed by value**: `argtypes=[GUID]`, `restype=c_ulong` (on x64 ctypes passes it through a hidden pointer correctly) |

Overlay GUIDs: Best power efficiency `961cc777-2547-4f9d-8174-7d86181b8a7a`, Balanced
`00000000-0000-0000-0000-000000000000`, Best performance `ded574b5-45a0-4f42-8737-46345c09c238`.

Rules:
- Look the exports up with `getattr` and report `supports_overlay = False` if either is missing
  (Windows 10 before 1709 / unusual builds). Declare prototypes only on a real `_CFuncPtr`, so test
  fakes still work.
- `PowerSetActiveOverlayScheme` changes the mode for the **current power source only** (AC or
  battery), like the Settings page. The per-source values live in HKLM
  `SYSTEM\CurrentControlSet\Control\Power\User\PowerSchemes` (`ActiveOverlayAcPowerScheme` /
  `ActiveOverlayDcPowerScheme`); the reference app does **not** write them. Say "current power
  source only" in the UI and in preset summaries.
- **Modern Standby laptops: keep Balanced as the base plan.** Activating High performance there hides
  / breaks the Windows power-mode slider; use the overlay instead for "more performance". All
  reference presets use the Balanced plan and set the overlay.
- Re-read the overlay after every set and snap the UI to the real value.

## Processor tuning (documented settings of the active plan)

Subgroup Processor power management: `SUB_PROCESSOR = 54533251-82be-4824-96c1-47b60b740d00`.

| powercfg alias | Setting GUID | Meaning | Range |
|---|---|---|---|
| `PERFBOOSTMODE` | `be337238-0d82-4146-a960-4f3749d470c7` | turbo mode: 0 Off, 1 On, 2 Aggressive, 3 Efficient, 4 Efficient aggressive, 5 Aggressive at guaranteed, 6 Efficient aggressive at guaranteed | 0..6 |
| `PROCTHROTTLEMAX` | `bc5038f7-23e0-4960-96da-33abaf5935ec` | max processor state %, base setting = efficiency class 0 (**E-cores** on a hybrid CPU) | 0..100 |
| `PROCTHROTTLEMAX1` | `bc5038f7-23e0-4960-96da-33abaf5935ed` | max processor state % for class 1 (**P-cores**) | 0..100 |
| `PERFEPP` | `36687f9e-e3a5-4dbf-b1dc-15eb381c6863` | energy performance preference, 0 = performance, 100 = efficiency (class 0) | 0..100 |
| `PERFEPP1` | `36687f9e-e3a5-4dbf-b1dc-15eb381c6864` | EPP for class 1 | 0..100 |
| `SCHEDPOLICY` | `93b8b6dc-0698-4d1c-9ee4-0644e900c85d` | heterogeneous policy, long-running threads | 0..5 |
| `SHORTSCHEDPOLICY` | `bae08b81-2d5e-4688-ad6a-13243356654b` | same, short-running threads | 0..5 |

Scheduling policy values: 0 All cores, 1 Performance cores, 2 Prefer performance cores, 3 Efficient
cores, 4 Prefer efficient cores, 5 Automatic.

On a hybrid CPU the `...1` variants override the base setting for class 1, so the base value then
only applies to class 0. On a non-hybrid CPU write one max-state value to **both** aliases and skip
the scheduling policies.

Calls (all return a Win32 error code, 0 = success, 2 = `ERROR_FILE_NOT_FOUND` = setting not present
on this system -> skip it, 5 = access denied -> tell the user admin rights are needed):

```python
pp.PowerReadACValueIndex(None, byref(scheme), byref(sub), byref(setting), byref(c_ulong()))
pp.PowerReadDCValueIndex(None, byref(scheme), byref(sub), byref(setting), byref(c_ulong()))
pp.PowerWriteACValueIndex(None, byref(scheme), byref(sub), byref(setting), c_ulong(value))
pp.PowerWriteDCValueIndex(None, byref(scheme), byref(sub), byref(setting), c_ulong(value))
pp.PowerSetActiveScheme(None, byref(scheme))   # re-apply so the new values take effect
```

Write procedure (reference `WindowsProcessorTuning.write`):
1. Capture the active scheme GUID **once** and pass it to both the read and the writes, so a plan
   switch in between cannot redirect the writes.
2. Validate every value against the range table; `int` = same value for AC and DC, `(ac, dc)` for a restore.
3. Read the present settings; skip (log) any alias not present.
4. Write AC then DC per setting; on the first failure stop, but **still re-apply** the plan if
   anything was written, then raise.
5. Re-apply with `PowerSetActiveScheme` only if that scheme is still the active plan.

### Per-plan backup of the originals

Before the first change to a plan, the controller stores that plan's current values in settings:
`cpu_tuning_backup = {scheme_guid: {alias: [ac, dc]}}`. "Restore original" writes the active plan's
entry back and removes only that entry; other plans' backups stay. If the first write fails and
nothing changed, drop the just-created backup again. Sanitise the stored backup on load (unknown
aliases, out-of-range values and the old flat `{alias: [ac, dc]}` format without a plan GUID are dropped).

Warn when E-cores are capped **harder** than P-cores on a hybrid CPU (`PROCTHROTTLEMAX` lower than
`PROCTHROTTLEMAX1`): that pushes work onto the hotter P-cores. The UI slider minimum for max state is 5 %.

Processor-card presets in the reference (separate from the system presets):

| Key | Boost | P max | E max | EPP | Sched |
|---|---|---|---|---|---|
| Coolest | 0 Off | 100 | 100 | 80 | 4 Prefer efficient |
| Cooler | 3 Efficient | 100 | 100 | 60 | 5 Automatic |
| Full speed | 2 Aggressive | 100 | 100 | 25 | 5 Automatic |

## CPU topology (P-cores vs E-cores) for the per-core load view

`kernel32.GetLogicalProcessorInformationEx(RelationProcessorCore=0, buf, byref(length))`: call once
with `None` to get the length, then with a buffer. Parse the raw bytes with `struct` (no ctypes
structs needed): each entry is `DWORD Relationship, DWORD Size`, then `PROCESSOR_RELATIONSHIP`:
`BYTE Flags` (offset 8), `BYTE EfficiencyClass` (offset 9), 20 reserved bytes, `WORD GroupCount`
(offset 30), `GROUP_AFFINITY[GroupCount]` at offset 32 (`KAFFINITY Mask` pointer-sized, `WORD Group`,
3 reserved WORDs). Logical CPU numbers = `group * 64 + bit` for each set bit; they match psutil's
`cpu_percent(percpu=True)` order.

**E-cores are efficiency class 0; P-cores have the highest class (1).** A CPU is hybrid when more than
one class exists. Fallbacks: a flat topology of `os.cpu_count()` single-thread cores of class 0, and
a mock topology (reference: 6 P-cores with 2 threads each = logical 0-11, plus 4 E-cores = 12-15, like
an i7-13620H).
