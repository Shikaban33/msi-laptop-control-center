"""EC register maps for MSI laptops, keyed by EC firmware string.

The EC firmware string looks like ``1585EMS1.109``: the first 8 characters ("board code" +
EC line) plus the first digit after the dot identify the register layout (this is exactly how
msi-ec matches: its allow-list entries are prefixes such as ``1585EMS1.1``). A map lists the
10-character prefixes it applies to. Add a new model by appending an `EcMap` to `EC_MAPS`.

Sources (all addresses below come from at least one of these):

[MSIEC]  BeardOverflow/msi-ec, msi-ec.c, ``CONF_G2_1`` (allowed_fw lists "1585EMS1.1" =
         "Creator M16 B13VF / Katana 15 B13VGK / Pulse 15 B13VGK" and "1585EMS2.1" =
         "Katana 15 B12VEK / B12VFK / B12VGK").
         https://github.com/BeardOverflow/msi-ec/blob/main/msi-ec.c
         https://github.com/BeardOverflow/msi-ec/blob/main/ec_memory_configuration.h
         (MSI_EC_FW_VERSION_ADDRESS 0xa0, length 12)
[YAMDCC] Sparronator9999/YAMDCC, Configs/MSI-Katana-GF66-12UG.xml (EC fw 1583EMS1, which is in
         the same msi-ec CONF_G2_1 group as 1585EMS1): fan curve, RPM and threshold registers.
         https://codeberg.org/Sparronator9999/YAMDCC/src/branch/main/Configs/MSI-Katana-GF66-12UG.xml
[GHOST]  wygodad/ghostdeck docs/TECHNICAL.md: MSI Center scenario recipes measured on real
         hardware (0xD2/0xD4/0xEB), RPM = 480000 / 16-bit big-endian pair at 0xC8/0xCA.
         https://github.com/wygodad/ghostdeck/blob/main/docs/TECHNICAL.md
[KWMI]   Linux kernel msi-wmi-platform docs (Get_Fan: RPM = 480000 / BE16 reading).
         https://docs.kernel.org/wmi/devices/msi-wmi-platform.html
[I848]   MControlSuite/msi-ec issue #848 (fan curve block, 0x71/0x89 realtime duty, fan modes).
         https://github.com/MControlSuite/msi-ec/issues/848

VERIFICATION STATUS (EC reads checked on a Katana 15 B13VGK with tools/ec_dump.py; curve writes not yet):
- From msi-ec CONF_G2_1 (community-tested on that firmware group, highest confidence):
  shift mode 0xD2, fan mode 0xD4 (auto/silent/advanced), cooler boost 0x98 bit 7, charge
  control 0xD7, webcam 0x2E bit 1, fn/win 0xE8 bit 4 (inverted), super battery 0xEB mask 0x0F,
  realtime temps 0x68/0x80 and duty 0x71/0x89.
- READ-VERIFIED with tools/ec_dump.py on a real 1585EMS1.111: the curve block addresses (up
  thresholds 0x6A/0x82, speeds 0x72/0x8A, hysteresis 0x7A/0x92), the factory table (one table for
  all performance modes; the hysteresis registers hold step sizes, not temperatures), Cooler Boost
  0x98 bit 7 and the RPM pairs 0xC8/0xCA. Below 55 C the factory table runs both fans at 20 %,
  which stops them completely in Eco (0 rpm) and gives ~1600-1950 rpm in the other modes.
- UNVERIFIED for 1585EMS1: writing the fan curve addresses (from the 1583EMS1 YAMDCC config),
  the meaning of fn/win "swapped", and BALANCED = 0xC1 + fan auto (GhostDeck
  measured it on a different board). Everything unverified is listed in `EcMap.unverified`.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType

from .base import Capabilities, FanCurve, FanCurvePoint, FanMode, ShiftMode

# Common EC facts [MSIEC] ec_memory_configuration.h
FW_VERSION_ADDRESS = 0xA0
FW_VERSION_LENGTH = 12
FW_PREFIX_LENGTH = 10       # "1585EMS1.1" (same granularity as the msi-ec allow-list)
RPM_DIVISOR = 480_000       # [KWMI], [GHOST]: RPM = 480000 / BE16 raw (YAMDCC uses 478000)


@dataclass(frozen=True, slots=True)
class BitReg:
    """One bit in one EC byte. `invert=True` means bit set <=> feature logically OFF."""
    address: int
    bit: int
    invert: bool = False

    @property
    def mask(self) -> int:
        return 1 << self.bit


@dataclass(frozen=True, slots=True)
class ShiftRecipe:
    """What MSI Center writes for one 'User Scenario' [GHOST §6.3].

    `fan_mode` is written to the fan-mode register too when not None (Silent scenario sets fan
    mode 0x1D, which is what caps power). `super_battery` sets/clears the super-battery mask.
    """
    shift_value: int
    fan_mode: FanMode | None = None
    super_battery: bool = False


@dataclass(frozen=True, slots=True)
class CurveRegs:
    """Fan curve registers of one fan.

    `speed_addrs` has one entry per curve point. `temp_addrs` holds the *up* thresholds of
    points 1..n-1 (point 0 is the speed below the first threshold, so it has no temperature
    register and is reported as 0 C). `down_temp_addrs` (optional) are the hysteresis
    registers: on EC 1585EMS1 they hold step sizes in C (factory 8/3/3/3/3/3), NOT absolute
    temperatures. They are backed up and restored with the curve but never written.
    """
    speed_addrs: tuple[int, ...]
    temp_addrs: tuple[int, ...]
    down_temp_addrs: tuple[int, ...] | None = None
    hysteresis_c: int = 3

    def __post_init__(self) -> None:
        if len(self.temp_addrs) != len(self.speed_addrs) - 1:
            raise ValueError("temp_addrs must have exactly len(speed_addrs) - 1 entries")
        if self.down_temp_addrs is not None and len(self.down_temp_addrs) != len(self.temp_addrs):
            raise ValueError("down_temp_addrs must match temp_addrs")

    @property
    def points(self) -> int:
        return len(self.speed_addrs)


@dataclass(frozen=True, slots=True)
class FanRegs:
    temp_addr: int           # realtime temperature, C
    duty_addr: int           # realtime fan duty, %
    rpm_addr: int | None     # high byte of a big-endian 16-bit tach pair (low byte at +1)
    curve: CurveRegs | None


@dataclass(frozen=True, slots=True)
class EcMap:
    name: str                               # human label for the UI
    fw_prefixes: tuple[str, ...]            # EC firmware prefixes as in msi-ec, e.g. "1585EMS1.1"
    models: tuple[str, ...]                 # marketing names sharing this EC firmware
    cpu: FanRegs
    gpu: FanRegs
    shift_mode_addr: int | None = None
    shift_recipes: Mapping[ShiftMode, ShiftRecipe] = field(default_factory=lambda: MappingProxyType({}))
    # Extra raw values that should *read back* as a given mode (e.g. alternative balanced codes).
    shift_aliases: Mapping[int, ShiftMode] = field(default_factory=lambda: MappingProxyType({}))
    fan_mode_addr: int | None = None
    fan_mode_values: Mapping[FanMode, int] = field(default_factory=lambda: MappingProxyType({}))
    super_battery_addr: int | None = None
    super_battery_mask: int = 0
    cooler_boost: BitReg | None = None
    webcam: BitReg | None = None
    fn_win_swap: BitReg | None = None      # bit logically ON <=> Fn and Win swapped (see invert)
    charge_control_addr: int | None = None  # value = 0x80 | percent
    max_fan_pct: int = 100
    factory_curve: FanCurve | None = None   # firmware defaults, used by the mock and "reset"
    unverified: tuple[str, ...] = ()        # names of fields not confirmed for these firmwares

    @property
    def curve_points(self) -> int:
        return self.cpu.curve.points if self.cpu.curve else 0

    def matches(self, fw: str) -> bool:
        return bool(self.fw_prefixes) and fw.strip().upper().startswith(self.fw_prefixes)

    def shift_mode_from_raw(self, shift_raw: int, fan_raw: int | None) -> ShiftMode | None:
        """Decode the current scenario from 0xD2 (+0xD4 to tell Silent from Balanced)."""
        candidates = [m for m, r in self.shift_recipes.items() if r.shift_value == shift_raw]
        if not candidates:
            return self.shift_aliases.get(shift_raw)
        if len(candidates) == 1:
            return candidates[0]
        fan_mode = self.fan_mode_from_raw(fan_raw) if fan_raw is not None else None
        for m in candidates:
            if self.shift_recipes[m].fan_mode is not None and self.shift_recipes[m].fan_mode == fan_mode:
                return m
        for m in candidates:
            if self.shift_recipes[m].fan_mode is None:
                return m
        return candidates[0]

    def fan_mode_from_raw(self, raw: int) -> FanMode | None:
        for mode, value in self.fan_mode_values.items():
            if value == raw:
                return mode
        return None


def _curve(points: list[tuple[int, int]]) -> tuple[FanCurvePoint, ...]:
    return tuple(FanCurvePoint(t, s) for t, s in points)


KATANA_FACTORY_CURVE = FanCurve(
    # Real factory table of a Katana 15 B13VGK (EC 1585EMS1.111), identical in Eco, Silent, Balanced
    # and Performance (tools/ec_dump.py, 4 per-mode dumps). The firmware stores 113 (CPU) / 150 (GPU)
    # at point 5 and 85 at point 6; values > 100 appear to mean "full speed" and point 6 looks
    # unused, so both are shown here as 100 to stay within the safety rules.
    cpu=_curve([(0, 20), (55, 56), (64, 73), (73, 86), (76, 92), (82, 100), (88, 100)]),
    gpu=_curve([(0, 20), (55, 56), (61, 71), (67, 81), (73, 88), (79, 100), (83, 100)]),
)

KATANA_15_B13V = EcMap(
    name="MSI Katana 15 B13V (EC 1585EMS1)",
    fw_prefixes=("1585EMS1.1", "1585EMS2.1"),   # [MSIEC] ALLOWED_FW_G2_1 (re-checked by the reviewer)
    models=(
        "Katana 15 B13VGK", "Katana 15 B13VFK", "Katana 15 B13VEK", "Pulse 15 B13VGK",
        "Creator M16 B13VF", "Katana 15 B12VEK", "Katana 15 B12VFK", "Katana 15 B12VGK",
    ),
    cpu=FanRegs(
        temp_addr=0x68,       # [MSIEC] cpu.rt_temp_address
        duty_addr=0x71,       # [MSIEC] cpu.rt_fan_speed_address (percent)
        rpm_addr=0xC8,        # [YAMDCC] RPMConf ReadReg 200, BE16; [GHOST] 0xC8/0xC9
        curve=CurveRegs(
            speed_addrs=(0x72, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78),  # [YAMDCC] 114..120
            temp_addrs=(0x6A, 0x6B, 0x6C, 0x6D, 0x6E, 0x6F),         # [YAMDCC] 106..111
            down_temp_addrs=(0x7A, 0x7B, 0x7C, 0x7D, 0x7E, 0x7F),    # [YAMDCC] 122..127
        ),
    ),
    gpu=FanRegs(
        temp_addr=0x80,       # [MSIEC] gpu.rt_temp_address
        duty_addr=0x89,       # [MSIEC] gpu.rt_fan_speed_address
        rpm_addr=0xCA,        # [YAMDCC] 202, [GHOST] 0xCA/0xCB
        curve=CurveRegs(
            speed_addrs=(0x8A, 0x8B, 0x8C, 0x8D, 0x8E, 0x8F, 0x90),  # [YAMDCC] 138..144
            temp_addrs=(0x82, 0x83, 0x84, 0x85, 0x86, 0x87),         # [YAMDCC] 130..135
            down_temp_addrs=(0x92, 0x93, 0x94, 0x95, 0x96, 0x97),    # [YAMDCC] 146..151
        ),
    ),
    shift_mode_addr=0xD2,     # [MSIEC] turbo 0xC4, eco 0xC2, comfort 0xC1
    shift_recipes=MappingProxyType({
        ShiftMode.PERFORMANCE: ShiftRecipe(0xC4),                       # [MSIEC] turbo, [GHOST]
        ShiftMode.BALANCED: ShiftRecipe(0xC1),                          # [GHOST] Balanced = C1 + D4=0D
        ShiftMode.SILENT: ShiftRecipe(0xC1, fan_mode=FanMode.SILENT),   # [GHOST] Silent = C1 + D4=1D
        ShiftMode.ECO: ShiftRecipe(0xC2, super_battery=True),           # [MSIEC] eco + [GHOST] EB=0F
    }),
    shift_aliases=MappingProxyType({0xC0: ShiftMode.BALANCED}),  # [YAMDCC] "Balanced" = 192
    fan_mode_addr=0xD4,       # [MSIEC] auto 0x0D, silent 0x1D, advanced 0x8D
    fan_mode_values=MappingProxyType({
        FanMode.AUTO: 0x0D,
        FanMode.SILENT: 0x1D,
        FanMode.ADVANCED: 0x8D,
        # BASIC = 0x4D per [YAMDCC], but its offset register is unknown, so it is not offered.
    }),
    super_battery_addr=0xEB,  # [MSIEC] super_battery mask 0x0F
    super_battery_mask=0x0F,
    cooler_boost=BitReg(0x98, 7),            # [MSIEC], [YAMDCC] FullBlastConf 152 / 128
    webcam=BitReg(0x2E, 1),                  # [MSIEC] webcam.address, bit 1 (block reg 0x2F unused)
    fn_win_swap=BitReg(0xE8, 4, invert=True),  # [MSIEC] fn_win_swap invert=true (semantics UNVERIFIED)
    charge_control_addr=0xD7,                # [MSIEC], [YAMDCC] ChargeLimitConf 215, 128..228
    max_fan_pct=100,                         # [YAMDCC] MaxSpeed 100; [I848] >100 reads back 150, no faster
    factory_curve=KATANA_FACTORY_CURVE,
    unverified=(
        "cpu.curve", "gpu.curve", "fn_win_swap.semantics",
        "shift_recipes.BALANCED", "shift_recipes.SILENT",
    ),
)

# Realtime-only map used read-only for unknown MSI firmwares: these addresses are the same in
# every msi-ec CONF_G2_* block, but values are plausibility-checked by the backend anyway.
GENERIC_READ_ONLY = EcMap(
    name="Unknown MSI model (read-only)",
    fw_prefixes=(),
    models=(),
    cpu=FanRegs(temp_addr=0x68, duty_addr=0x71, rpm_addr=None, curve=None),
    gpu=FanRegs(temp_addr=0x80, duty_addr=0x89, rpm_addr=None, curve=None),
    unverified=("all",),
)

EC_MAPS: tuple[EcMap, ...] = (KATANA_15_B13V,)


def capabilities_from_map(m: EcMap, *, can_write: bool, model: str | None = None,
                          curve_writes: bool = True) -> Capabilities:
    """Build the `Capabilities` a backend reports for a given EC map.

    `curve_writes=False` reports `curve_points=0` ("fan curves not supported"), which makes
    `safety.validate_curve` refuse every curve; the real backend uses it while the curve register
    layout is unverified for the firmware.
    """
    return Capabilities(
        model=model or m.name,
        shift_modes=tuple(m.shift_recipes) if m.shift_mode_addr is not None else (),
        fan_modes=tuple(m.fan_mode_values) if m.fan_mode_addr is not None else (),
        has_cooler_boost=m.cooler_boost is not None,
        has_battery_threshold=m.charge_control_addr is not None,
        has_webcam_toggle=m.webcam is not None,
        has_fn_win_swap=m.fn_win_swap is not None,
        curve_points=m.curve_points if curve_writes else 0,
        max_fan_pct=m.max_fan_pct,
        can_write=can_write,
    )


def find_map(fw: str | None) -> EcMap | None:
    """Return the map for an EC firmware string such as '1585EMS1.109', or None if unknown."""
    if not fw:
        return None
    for m in EC_MAPS:
        if m.matches(fw.strip()):
            return m
    return None
