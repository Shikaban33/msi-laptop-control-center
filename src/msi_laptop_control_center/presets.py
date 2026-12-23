"""System presets: the built-in Eco, Normal, High and Extreme, plus the user's own custom presets.

A preset sets everything that decides how hot, loud and fast the laptop runs, in one go: the Windows
power plan and power mode overlay, the processor settings of the active plan (turbo, P-/E-core max
speed, energy preference, core scheduling), the MSI performance mode, the fans (mode + CPU/GPU curves)
and Cooler Boost.

Custom presets hold the same data. Any field may be ``None`` ("leave unchanged"): a preset saved on a
machine without processor tuning only changes what it knows. They
are stored in ``settings["custom_presets"]`` as ``{name: dict}`` (see `SystemPreset.to_dict`) and are
addressed by the key ``"custom:<name>"``, so they can never collide with a built-in key.

Every write goes through the `Controller`, so the hardware safety checks, the read-only gate, the single
worker queue, the processor-settings backup per power plan and the fan memory all behave exactly as for
manual changes. `apply_preset` returns a short human summary; the caller shows it.

The key of the last applied preset is kept in ``settings["active_preset"]`` (shown as "last applied").
`PresetManager` applies the presets chosen for "on charger" / "on battery"
(``settings["auto_preset_ac"]`` / ``["auto_preset_battery"]``) when the power source changes.

Older versions had "profiles" (performance mode + fans + Cooler Boost). They are not carried over:
`drop_legacy_profiles` removes their settings keys when the settings are loaded.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from . import powerplan
from .hw.base import FanCurve, FanCurvePoint, FanMode, HwState, ShiftMode

if TYPE_CHECKING:
    from .telemetry import Snapshot
    from .ui.controller import Controller

log = logging.getLogger(__name__)

# Windows power mode overlays (Settings > System > Power > Power mode). The constants come from
# `powerplan` when it provides them; the literal GUIDs are the documented Windows values.
OVERLAY_BEST_EFFICIENCY: str = getattr(powerplan, "OVERLAY_BEST_EFFICIENCY", "961cc777-2547-4f9d-8174-7d86181b8a7a")
OVERLAY_BALANCED: str = getattr(powerplan, "OVERLAY_BALANCED", "00000000-0000-0000-0000-000000000000")
OVERLAY_BEST_PERFORMANCE: str = getattr(powerplan, "OVERLAY_BEST_PERFORMANCE",
                                        "ded574b5-45a0-4f42-8737-46345c09c238")
OVERLAY_NAMES = {OVERLAY_BEST_EFFICIENCY: "Best power efficiency", OVERLAY_BALANCED: "Balanced",
                 OVERLAY_BEST_PERFORMANCE: "Best performance"}
PLAN_NAMES = {powerplan.BALANCED: "Balanced", powerplan.HIGH_PERFORMANCE: "High performance",
              powerplan.POWER_SAVER: "Power saver"}
#: When the built-in High performance plan is not installed (OEM images often remove it), a plan with
#: one of these names (case-insensitive, first match in this order) stands in for it.
PERFORMANCE_PLAN_NAMES = ("high performance", "ultimate performance", "performance")

BOOST_NAMES = {0: "Off", 1: "On", 2: "Aggressive", 3: "Efficient", 4: "Efficient aggressive",
               5: "Aggressive at guaranteed", 6: "Efficient aggressive at guaranteed"}
SCHED_NAMES = {0: "All cores", 1: "Performance cores", 2: "Prefer performance cores", 3: "Efficient cores",
               4: "Prefer efficient cores", 5: "Automatic"}

#: Key prefix of custom presets ("custom:<name>").
CUSTOM_PREFIX = "custom:"
MAX_CUSTOM_PRESETS = 16
MAX_NAME_LEN = 40
#: The charger state must hold this long before the AC/battery preset is applied, so a noisy
#: "plugged" signal (loose connector, weak USB-C PD source) cannot make the writes flap.
AUTO_SWITCH_STABLE_S = 3.0
#: Inclusive ranges of the processor fields (same as cputune.RANGES for the matching aliases).
INT_RANGES: dict[str, tuple[int, int]] = {"boost_mode": (0, 6), "max_p": (0, 100), "max_e": (0, 100),
                                          "epp": (0, 100), "sched": (0, 5), "short_sched": (0, 5)}
#: Settings keys of the old "profiles" feature (dropped on load, never migrated).
LEGACY_KEYS = ("profiles", "auto_profile_ac", "auto_profile_battery")


def _pts(*pairs: tuple[int, int]) -> tuple[FanCurvePoint, ...]:
    return tuple(FanCurvePoint(t, s) for t, s in pairs)


def _curve_text(pts: tuple[FanCurvePoint, ...]) -> str:
    return " ".join(f"{p.temp_c}°/{p.speed_pct}%" for p in pts)


def curve_to_dict(curve: FanCurve) -> dict[str, list[list[int]]]:
    return {"cpu": [[p.temp_c, p.speed_pct] for p in curve.cpu],
            "gpu": [[p.temp_c, p.speed_pct] for p in curve.gpu]}


def curve_from_dict(raw: Any) -> FanCurve:
    """Parse a stored curve ({"cpu": [[t, pct], ...], "gpu": [...]}). Raises ValueError when malformed."""
    if not isinstance(raw, dict):
        raise ValueError("curve must be an object")

    def pts(key: str) -> tuple[FanCurvePoint, ...]:
        v = raw.get(key)
        if not isinstance(v, list) or not 1 <= len(v) <= 16:
            raise ValueError(f"curve.{key} must be a list of 1-16 points")
        out = []
        for p in v:
            if (not isinstance(p, list) or len(p) != 2
                    or not all(isinstance(x, int) and not isinstance(x, bool) for x in p)):
                raise ValueError(f"bad curve point {p!r}")
            if not (0 <= p[0] <= 110 and 0 <= p[1] <= 150):
                raise ValueError(f"curve point out of range {p!r}")
            out.append(FanCurvePoint(p[0], p[1]))
        return tuple(out)

    return FanCurve(cpu=pts("cpu"), gpu=pts("gpu"))


def _guid(v: Any, what: str) -> str:
    if not isinstance(v, str):
        raise ValueError(f"{what} must be a GUID string")
    try:
        return powerplan.normalize_guid(v)
    except powerplan.PowerPlanError as e:
        raise ValueError(f"{what}: {e}") from e


def _pct_or_dash(v: int | None) -> str:
    return "–" if v is None else f"{v}%"


@dataclass(frozen=True, slots=True)
class SystemPreset:
    """A built-in or custom preset. ``None`` in any setting field means "leave unchanged"."""
    key: str
    name: str
    description: str
    shift_mode: ShiftMode | None
    cooler_boost: bool | None
    curve: FanCurve | None               # applied with FanMode.ADVANCED (AUTO when curves are unavailable)
    boost_mode: int | None               # PERFBOOSTMODE
    max_p: int | None                    # P-core max processor state % (PROCTHROTTLEMAX1)
    max_e: int | None                    # E-core max processor state % (PROCTHROTTLEMAX)
    epp: int | None                      # energy performance preference (PERFEPP / PERFEPP1)
    sched: int | None                    # SCHEDPOLICY (long threads)
    short_sched: int | None              # SHORTSCHEDPOLICY (short threads)
    power_plan: str | None = powerplan.BALANCED
    overlay: str | None = field(default=OVERLAY_BALANCED)
    fan_mode: FanMode | None = FanMode.ADVANCED

    @property
    def is_custom(self) -> bool:
        return self.key.startswith(CUSTOM_PREFIX)

    @property
    def has_msi_parts(self) -> bool:
        return self.shift_mode is not None or self.fan_mode is not None or self.cooler_boost is not None

    def cpu_values(self) -> dict[str, int]:
        """Processor settings to write ({powercfg alias: value}, same on charger and battery); fields
        that are None are left out."""
        pairs = (("PERFBOOSTMODE", self.boost_mode), ("PROCTHROTTLEMAX1", self.max_p),
                 ("PROCTHROTTLEMAX", self.max_e), ("PERFEPP", self.epp), ("PERFEPP1", self.epp),
                 ("SCHEDPOLICY", self.sched), ("SHORTSCHEDPOLICY", self.short_sched))
        return {k: v for k, v in pairs if v is not None}

    def _fans_text(self) -> list[str]:
        if self.fan_mode is None:
            return ["Fans: unchanged"]
        if self.fan_mode is FanMode.ADVANCED and self.curve is not None:
            return [f"Fans: {self.fan_mode.value} (custom curve)",
                    f"  CPU curve: {_curve_text(self.curve.cpu)}",
                    f"  GPU curve: {_curve_text(self.curve.gpu)}"]
        if self.fan_mode is FanMode.ADVANCED:
            return ["Fans: advanced (curve unchanged)"]
        return [f"Fans: {self.fan_mode.value}"]

    def details(self) -> str:
        """Multi-line list of every value (tooltips); "unchanged" for fields that are not set."""
        u = "unchanged"

        def pct(v: int | None) -> str:
            return u if v is None else f"{v} %"

        def sched(v: int | None) -> str:
            return u if v is None else str(SCHED_NAMES.get(v, v))

        plan = u if self.power_plan is None else PLAN_NAMES.get(self.power_plan, self.power_plan)
        overlay = u if self.overlay is None else OVERLAY_NAMES.get(self.overlay, self.overlay)
        boost = u if self.boost_mode is None else BOOST_NAMES.get(self.boost_mode, self.boost_mode)
        return "\n".join((
            f"{self.name}: {self.description}" if self.description else self.name,
            f"MSI mode: {self.shift_mode.value.capitalize() if self.shift_mode else u}",
            f"Cooler Boost: {u if self.cooler_boost is None else ('on' if self.cooler_boost else 'off')}",
            *self._fans_text(),
            f"Turbo boost: {boost}",
            f"P-core max: {pct(self.max_p)}  ·  E-core max: {pct(self.max_e)}",
            "Energy preference: " + (u if self.epp is None else f"{self.epp} (0 = performance, 100 = efficiency)"),
            f"Core preference: long threads {sched(self.sched)}, short threads {sched(self.short_sched)}",
            f"Windows power plan: {plan}",
            f"Windows power mode: {overlay}",
        ))

    def summary(self) -> str:
        """One short line (custom preset tiles)."""
        parts = [self.shift_mode.value.capitalize() if self.shift_mode else "MSI mode unchanged",
                 f"fans {self.fan_mode.value}" if self.fan_mode else "fans unchanged"]
        if self.max_p is not None or self.max_e is not None:
            parts.append(f"P {_pct_or_dash(self.max_p)} / E {_pct_or_dash(self.max_e)}")
        if self.cooler_boost:
            parts.append("Cooler Boost")
        return " · ".join(parts)

    # ------------------------------------------------------------------ storage (custom presets)
    def to_dict(self) -> dict[str, Any]:
        return {
            "shift_mode": self.shift_mode.value if self.shift_mode else None,
            "cooler_boost": self.cooler_boost,
            "fan_mode": self.fan_mode.value if self.fan_mode else None,
            "curve": curve_to_dict(self.curve) if self.curve is not None else None,
            "boost_mode": self.boost_mode, "max_p": self.max_p, "max_e": self.max_e, "epp": self.epp,
            "sched": self.sched, "short_sched": self.short_sched,
            "power_plan": self.power_plan, "overlay": self.overlay,
        }

    @classmethod
    def from_dict(cls, name: Any, d: Any) -> SystemPreset:
        """Parse a stored custom preset. Missing keys mean "unchanged"; raises ValueError when malformed."""
        if not isinstance(d, dict):
            raise ValueError("preset must be an object")
        name = clean_name(name)

        def enum(kind: type, key: str) -> Any:
            v = d.get(key)
            if v is None:
                return None
            try:
                return kind(v)
            except ValueError:
                raise ValueError(f"{key}: unknown value {v!r}") from None

        boost = d.get("cooler_boost")
        if boost is not None and not isinstance(boost, bool):
            raise ValueError("cooler_boost must be a boolean")
        curve = None if d.get("curve") is None else curve_from_dict(d["curve"])
        ints: dict[str, int | None] = {}
        for key, (lo, hi) in INT_RANGES.items():
            v = d.get(key)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi):
                raise ValueError(f"{key}: value {v!r} out of range {lo}-{hi}")
            ints[key] = v
        plan = None if d.get("power_plan") is None else _guid(d["power_plan"], "power_plan")
        overlay = None if d.get("overlay") is None else _guid(d["overlay"], "overlay")
        if overlay is not None and overlay not in OVERLAY_NAMES:
            raise ValueError(f"overlay: unknown power mode {overlay}")
        return cls(CUSTOM_PREFIX + name, name, "", enum(ShiftMode, "shift_mode"), boost, curve,
                   ints["boost_mode"], ints["max_p"], ints["max_e"], ints["epp"], ints["sched"],
                   ints["short_sched"], power_plan=plan, overlay=overlay, fan_mode=enum(FanMode, "fan_mode"))


BUILTIN_PRESETS: tuple[SystemPreset, ...] = (
    SystemPreset(
        # Shown as "Eco Plus" so it isn't confused with MSI's own Eco performance mode; the key stays "eco".
        "eco", "Eco Plus", "Coolest and quietest. Turbo off, cores capped, E-cores first. Best on battery.",
        # MSI Balanced, not MSI Eco ("Super Battery"): Super Battery switches the GPU fan off whenever
        # the dGPU idles, whatever the curve says (seen on the real laptop: 50 % duty, 0 rpm). The
        # CPU limits of this preset (turbo off, P-cores 30 %, E-cores 50 %, EPP 80) already keep power low.
        ShiftMode.BALANCED, False,
        # 40 % up to 50 C, then a gradual ramp (user's choice). Safe because Eco runs on MSI Balanced:
        # there the fans keep spinning at low duty (20 % -> ~1600-1950 rpm), unlike MSI Super Battery.
        FanCurve(cpu=_pts((0, 40), (50, 45), (58, 52), (66, 62), (74, 75), (80, 88), (85, 100)),
                 gpu=_pts((0, 40), (50, 45), (58, 50), (66, 60), (72, 72), (78, 85), (84, 100))),
        boost_mode=0, max_p=30, max_e=50, epp=80, sched=4, short_sched=4),
    SystemPreset(
        "normal", "Normal", "Everyday use. Relaxed turbo, P-cores capped at 50 %, E-cores first.",
        ShiftMode.BALANCED, False,
        FanCurve(cpu=_pts((0, 40), (55, 52), (64, 68), (72, 80), (78, 90), (84, 100), (90, 100)),
                 gpu=_pts((0, 40), (55, 52), (61, 62), (67, 72), (73, 80), (79, 92), (84, 100))),
        boost_mode=1, max_p=50, max_e=70, epp=50, sched=4, short_sched=4),
    SystemPreset(
        "high", "High", "Gaming and heavy work. Full turbo, stronger fans.",
        ShiftMode.PERFORMANCE, False,
        FanCurve(cpu=_pts((0, 40), (50, 56), (60, 73), (68, 86), (74, 92), (80, 100), (86, 100)),
                 gpu=_pts((0, 40), (50, 56), (58, 71), (64, 81), (70, 88), (76, 100), (82, 100))),
        boost_mode=2, max_p=100, max_e=100, epp=30, sched=5, short_sched=5),
    SystemPreset(
        "extreme", "Extreme", "Maximum performance. Fans up to 115 % — loud.",
        ShiftMode.PERFORMANCE, False,
        FanCurve(cpu=_pts((0, 50), (45, 60), (55, 75), (65, 90), (74, 100), (84, 110), (88, 115)),
                 gpu=_pts((0, 50), (45, 60), (55, 75), (65, 90), (74, 100), (84, 110), (88, 115))),
        boost_mode=2, max_p=100, max_e=100, epp=0, sched=2, short_sched=2,
        power_plan=powerplan.HIGH_PERFORMANCE, overlay=OVERLAY_BEST_PERFORMANCE),
)
PRESETS_BY_KEY: dict[str, SystemPreset] = {p.key: p for p in BUILTIN_PRESETS}
#: Names a custom preset may not use (case-insensitive): the built-in names and keys.
BUILTIN_NAMES = frozenset(p.name.casefold() for p in BUILTIN_PRESETS) | frozenset(PRESETS_BY_KEY)


# ---------------------------------------------------------------------------------------------- names
def clean_name(name: Any) -> str:
    """Collapse whitespace and check the length (1-40 characters). Raises ValueError."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("the name must not be empty")
    name = " ".join(name.split())
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"the name is longer than {MAX_NAME_LEN} characters")
    return name


def custom_key(name: str) -> str:
    return CUSTOM_PREFIX + name


def check_new_name(name: Any, existing: Any, *, ignore: str | None = None) -> str:
    """Clean `name` and check it is free: not a built-in name and not used by another custom preset
    (case-insensitive; `ignore` is the current name when renaming). Raises ValueError."""
    name = clean_name(name)
    if name.casefold() in BUILTIN_NAMES:
        raise ValueError(f"{name!r} is the name of a built-in preset")
    taken = {n.casefold() for n in existing if n != ignore}
    if name.casefold() in taken:
        raise ValueError(f"a preset named {name!r} already exists")
    return name


# ---------------------------------------------------------------------------------------------- settings
def sanitize_custom_presets(raw: Any) -> dict[str, Any]:
    """Validate the stored ``{name: dict}`` mapping. Invalid entries are dropped with a log line."""
    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        log.warning("custom presets: expected an object, dropping %r", type(raw).__name__)
        return out
    for name, d in raw.items():
        try:
            p = SystemPreset.from_dict(name, d)
            check_new_name(p.name, out)
        except (ValueError, TypeError) as e:
            log.warning("custom presets: dropping %r: %s", name, e)
            continue
        if len(out) >= MAX_CUSTOM_PRESETS:
            log.warning("custom presets: more than %d presets, dropping %r", MAX_CUSTOM_PRESETS, name)
            continue
        out[p.name] = p.to_dict()
    return out


def is_valid_key(key: Any, custom: dict[str, Any]) -> bool:
    """True for "" (none), a built-in key or "custom:<name>" of a stored custom preset."""
    if not isinstance(key, str):
        return False
    if not key or key in PRESETS_BY_KEY:
        return True
    return key.startswith(CUSTOM_PREFIX) and key[len(CUSTOM_PREFIX):] in custom


def drop_legacy_profiles(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Remove the old ``profiles`` / ``auto_profile_ac`` / ``auto_profile_battery`` settings. They are not
    turned into custom presets (the user's choice); auto-switch starts off. Returns the new settings dict
    (`raw` is not modified) and the removed keys."""
    dropped = [k for k in LEGACY_KEYS if k in raw]
    if not dropped:
        return raw, []
    old = raw.get("profiles")
    count = len(old) if isinstance(old, dict) else 0
    log.info("settings: removed the old profile settings (%s; %d profile(s) discarded, not migrated)",
             ", ".join(dropped), count)
    return {k: v for k, v in raw.items() if k not in LEGACY_KEYS}, dropped


# ---------------------------------------------------------------------------------------------- lookup
def get_preset(key: str, custom: dict[str, Any] | None = None) -> SystemPreset | None:
    """Built-in preset `key`, or the custom preset "custom:<name>" from `custom` (the settings dict)."""
    found = PRESETS_BY_KEY.get(key)
    if found is not None or custom is None or not key.startswith(CUSTOM_PREFIX):
        return found
    name = key[len(CUSTOM_PREFIX):]
    d = custom.get(name)
    if d is None:
        return None
    try:
        return SystemPreset.from_dict(name, d)
    except (ValueError, TypeError):
        return None


def custom_presets(controller: Controller) -> list[SystemPreset]:
    """The stored custom presets, sorted by name (case-insensitive)."""
    custom = controller.settings["custom_presets"]
    out = [p for name in custom if (p := get_preset(custom_key(name), custom)) is not None]
    return sorted(out, key=lambda p: p.name.casefold())


def find_preset(controller: Controller, key: str) -> SystemPreset | None:
    return get_preset(key, controller.settings["custom_presets"])


# ---------------------------------------------------------------------------------------------- capture / CRUD
def capture_current(controller: Controller, name: str) -> SystemPreset:
    """A custom preset with the current state: MSI mode, fans (+ curve when ADVANCED), Cooler Boost, the
    processor settings of the active plan (charger values), the power plan and the power mode. Parts that
    are unknown or unavailable are stored as "unchanged". Raises ValueError when nothing is known."""
    c = controller
    name = clean_name(name)
    st = c.state if c.state_loaded else HwState()
    curve = st.fan_curve if st.fan_mode is FanMode.ADVANCED else None
    values: dict[str, tuple[int, int]] = {}
    if c.has_cpu_tuning:
        values = c.cpu_tuning_values
        if not values:
            c.refresh_cpu_tuning()
            values = c.cpu_tuning_values

    def ac(alias: str) -> int | None:
        v = values.get(alias)
        return None if v is None else v[0]

    plan = None
    if c.has_power_plans:
        if c.active_power_plan is None:
            c.refresh_power_plans()
        plan = c.active_power_plan
    overlay = c.power_overlay if c.has_power_overlay else None
    if overlay is not None and overlay not in OVERLAY_NAMES:
        overlay = None
    p = SystemPreset(custom_key(name), name, "", st.shift_mode, st.cooler_boost, curve,
                     ac("PERFBOOSTMODE"), ac("PROCTHROTTLEMAX1"), ac("PROCTHROTTLEMAX"), ac("PERFEPP"),
                     ac("SCHEDPOLICY"), ac("SHORTSCHEDPOLICY"), power_plan=plan, overlay=overlay,
                     fan_mode=st.fan_mode)
    if not p.has_msi_parts and not p.cpu_values() and plan is None and overlay is None:
        raise ValueError("nothing to save: the current settings have not been read yet")
    # Round-trip through the storage format: what is applied later is exactly what was stored.
    return SystemPreset.from_dict(name, p.to_dict())


def save_current_preset(controller: Controller, name: str) -> SystemPreset:
    """Save the current state as a new custom preset `name`. Raises ValueError (bad/taken name, limit)."""
    stored = dict(controller.settings["custom_presets"])
    name = check_new_name(name, stored)
    if len(stored) >= MAX_CUSTOM_PRESETS:
        raise ValueError(f"at most {MAX_CUSTOM_PRESETS} custom presets")
    p = capture_current(controller, name)
    stored[p.name] = p.to_dict()
    controller.update_settings({"custom_presets": stored})
    log.info("custom preset %r saved: %s", p.name, p.summary())
    return p


def _custom_or_raise(stored: dict[str, Any], key: str) -> SystemPreset:
    p = get_preset(key, stored)
    if p is None or not p.is_custom:
        raise KeyError(f"unknown custom preset {key!r}")
    return p


def update_preset_from_current(controller: Controller, key: str) -> SystemPreset:
    """Overwrite custom preset `key` with the current state. Raises KeyError/ValueError."""
    stored = dict(controller.settings["custom_presets"])
    old = _custom_or_raise(stored, key)
    p = capture_current(controller, old.name)
    stored[p.name] = p.to_dict()
    controller.update_settings({"custom_presets": stored})
    log.info("custom preset %r updated: %s", p.name, p.summary())
    return p


def _retarget(controller: Controller, old_key: str, new_key: str) -> dict[str, str]:
    """Settings changes moving "last applied" and the auto-switch targets from `old_key` to `new_key`."""
    return {k: new_key for k in ("active_preset", "auto_preset_ac", "auto_preset_battery")
            if controller.settings[k] == old_key}


def rename_preset(controller: Controller, key: str, new_name: str) -> SystemPreset:
    """Rename custom preset `key`; "last applied" and the auto-switch targets follow. Raises KeyError/ValueError."""
    stored = dict(controller.settings["custom_presets"])
    old = _custom_or_raise(stored, key)
    name = check_new_name(new_name, stored, ignore=old.name)
    if name == old.name:
        return old
    stored = {(name if n == old.name else n): d for n, d in stored.items()}
    controller.update_settings({"custom_presets": stored, **_retarget(controller, key, custom_key(name))})
    log.info("custom preset %r renamed to %r", old.name, name)
    return _custom_or_raise(stored, custom_key(name))


def delete_preset(controller: Controller, key: str) -> bool:
    """Delete custom preset `key`; "last applied" and auto-switch targets pointing at it are cleared."""
    stored = dict(controller.settings["custom_presets"])
    p = get_preset(key, stored)
    if p is None or not p.is_custom:
        return False
    stored.pop(p.name, None)
    controller.update_settings({"custom_presets": stored, **_retarget(controller, key, "")})
    log.info("custom preset %r deleted", p.name)
    return True


# ---------------------------------------------------------------------------------------------- apply
@dataclass(frozen=True, slots=True)
class PresetResult:
    preset: SystemPreset
    applied: tuple[str, ...]        # parts set (or queued, for the MSI hardware writes)
    skipped: tuple[str, ...]        # parts not set, with the reason
    notes: tuple[str, ...] = ()     # e.g. the fan fallback

    @property
    def summary(self) -> str:
        text = f"{self.preset.name} preset applied"
        if self.applied:
            text += ": " + ", ".join(self.applied)
        text += "."
        for n in self.notes:
            text += f" {n}"
        if self.skipped:
            text += " Skipped: " + "; ".join(self.skipped) + "."
        return text


def _resolve_plan(guid: str, plans: Sequence[powerplan.PowerPlan],
                  names: Sequence[str] = PERFORMANCE_PLAN_NAMES) -> str | None:
    """GUID of the installed plan to use for `guid`: itself when installed; for High performance a plan
    with one of `names` (first match in that order) when it is not; otherwise None."""
    if any(p.guid == guid for p in plans):
        return guid
    if guid == powerplan.HIGH_PERFORMANCE:
        by_name = {p.tooltip.strip().casefold(): p.guid for p in plans}
        for name in names:
            if name in by_name:
                return by_name[name]
    return None


def apply_preset(controller: Controller, preset: SystemPreset | str, *, notify: bool = True) -> PresetResult:
    """Apply `preset` (or its key: built-in or "custom:<name>") through `controller` and remember it as
    the last applied preset.

    Order: Windows power plan -> power mode overlay -> processor settings (on the plan that is now
    active; the controller saves that plan's originals first) -> MSI performance mode -> fan mode +
    curves -> Cooler Boost. Fields that are None ("unchanged") are left alone; that is only logged. The
    Windows parts are ordinary user settings and are applied even while hardware writes are off; the
    MSI parts are then skipped. The MSI writes are queued on the controller's worker, so their errors
    arrive later as error toasts. When `notify` is set, the summary is emitted through `controller.info`.
    """
    c = controller
    if isinstance(preset, str):
        found = find_preset(c, preset)
        if found is None:
            raise KeyError(f"unknown preset {preset!r}")
        preset = found
    applied: list[str] = []
    skipped: list[str] = []
    notes: list[str] = []
    unchanged: list[str] = []
    log.info("applying preset %r", preset.key)

    # 1. Windows power plan
    if preset.power_plan is None:
        unchanged.append("power plan")
    elif c.has_power_plans:
        if not c.power_plans:
            c.refresh_power_plans()
        # Before creating: the plan itself, or a High performance copy made earlier under a new GUID.
        target = _resolve_plan(preset.power_plan, c.power_plans, PERFORMANCE_PLAN_NAMES[:2])
        created = False
        if (target is None and preset.power_plan == powerplan.HIGH_PERFORMANCE
                and getattr(c, "can_create_power_plans", False)):
            # Hidden on many laptops (Modern Standby): add it from the Windows template. A copy that
            # got a new GUID keeps the name "High performance" and is found by name.
            created = c.create_high_performance_plan() is not None
        if target is None:
            target = _resolve_plan(preset.power_plan, c.power_plans)
        if target is not None:
            if c.active_power_plan != target:
                c.set_power_plan(target)
            if c.active_power_plan == target:
                applied.append("power plan (High performance plan created)" if created else "power plan")
            else:
                skipped.append("power plan (could not be switched)")
        else:
            skipped.append(f"power plan ({PLAN_NAMES.get(preset.power_plan, 'saved')} plan not found)")

    # 2. Windows power mode overlay (optional controller API)
    if preset.overlay is None:
        unchanged.append("power mode")
    elif getattr(c, "has_power_overlay", False) and callable(getattr(c, "set_power_overlay", None)):
        try:
            if getattr(c, "power_overlay", None) != preset.overlay:
                c.set_power_overlay(preset.overlay)   # reports its own errors as a toast
            ok = getattr(c, "power_overlay", None) == preset.overlay
        except Exception as e:  # noqa: BLE001 - one failed part must not stop the rest
            log.warning("setting the power mode overlay failed: %s", e)
            ok = False
        if ok:
            # PowerSetActiveOverlayScheme only changes the mode of the current power source.
            applied.append("power mode (current power source only)")
        else:
            skipped.append("power mode (could not be switched)")

    # 3. Processor settings of the (now) active plan
    cpu = preset.cpu_values()
    if not cpu:
        unchanged.append("processor settings")
    elif c.has_cpu_tuning:
        if c.apply_cpu_tuning(cpu):
            applied.append("processor settings")
        else:
            skipped.append("processor settings (write failed)")

    # 4-6. MSI hardware: performance mode, fans, Cooler Boost
    reason = c.read_only_reason()
    if not preset.has_msi_parts:
        unchanged.append("MSI mode, fans and Cooler Boost")
    elif reason is not None:
        skipped.append("MSI mode, fans and Cooler Boost (hardware writes are off)")
    else:
        caps = c.capabilities
        if preset.shift_mode is None:
            unchanged.append("MSI mode")
        elif preset.shift_mode in caps.shift_modes:
            c.set_shift_mode(preset.shift_mode)
            # Remember it now (not only when the write lands): otherwise the startup "restore the
            # remembered mode" can queue the old mode after this preset and undo it.
            c.set_setting("last_shift_mode", preset.shift_mode.value)
            applied.append(f"{preset.shift_mode.value} mode")
        else:
            skipped.append(f"{preset.shift_mode.value} mode (not supported)")

        mode = preset.fan_mode
        curve = preset.curve if mode is FanMode.ADVANCED else None
        if mode is None:
            unchanged.append("fans")
        else:
            curve_err = None if caps.curve_points > 0 else "fan curve writes are not available"
            if curve_err is None and curve is not None:
                curve_err = c.validate_curve(curve)
            if mode is FanMode.ADVANCED and (curve_err is not None or mode not in caps.fan_modes):
                mode, curve = FanMode.AUTO, None
                if caps.curve_points == 0:
                    notes.append("The preset's fan curve needs \"Experimental: fan curve writes\" in Settings.")
                else:
                    why = curve_err or "Advanced fan mode not supported"
                    notes.append(f"The preset's fan curve was not applied ({why}).")
                log.info("preset %r: fan curve not applied (%s); using AUTO", preset.key, curve_err)
            if mode in caps.fan_modes:
                c.apply_fan_settings(mode, curve)
                if curve is not None:
                    applied.append("fan curve")
                elif mode is FanMode.AUTO and notes:
                    applied.append("fans: firmware auto curve (custom curves off)")
                else:
                    applied.append(f"fans {mode.value}")
            else:
                skipped.append("fans (mode not supported)")

        if preset.cooler_boost is None:
            unchanged.append("Cooler Boost")
        elif caps.has_cooler_boost:
            c.set_cooler_boost(preset.cooler_boost)
            applied.append("Cooler Boost " + ("on" if preset.cooler_boost else "off"))

    if unchanged:
        log.info("preset %r leaves unchanged: %s", preset.key, ", ".join(unchanged))
    # Only mark the preset as applied when its MSI parts were applied too; with hardware writes off
    # (or nothing applied at all) the "Last applied" tag would be misleading.
    if applied and (reason is None or not preset.has_msi_parts):
        c.set_setting("active_preset", preset.key)
    else:
        notes.append("Not marked as the active preset: only part of it could be applied.")
    result = PresetResult(preset, tuple(applied), tuple(skipped), tuple(notes))
    log.info("%s", result.summary)
    if notify:
        info = getattr(c, "info", None)
        if info is not None:
            info.emit(result.summary)
    return result


# ---------------------------------------------------------------------------------------------- auto-switch
class PresetManager:
    """Applies the preset chosen for "on charger" / "on battery" when the power source changes.

    The first reading is only a baseline (never applies at startup); a change must hold for `stable_s`
    seconds before it is accepted; nothing is applied while hardware writes are off (logged, no toast),
    so the behaviour stays predictable even though presets also have Windows parts.
    """

    def __init__(self, controller: Controller, *, stable_s: float = AUTO_SWITCH_STABLE_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.c = controller
        self.stable_s = stable_s
        self._clock = clock
        self._plugged: bool | None = None      # last *accepted* (debounced) charger state
        self._changed_at: float | None = None  # when a different state was first seen
        controller.snapshot.connect(self.on_snapshot)

    def set_auto(self, on_ac: str, on_battery: str) -> None:
        """Choose the presets for charger / battery (keys, "" = off; unknown keys are cleared)."""
        self.c.update_settings({"auto_preset_ac": on_ac, "auto_preset_battery": on_battery})

    def on_snapshot(self, snap: Snapshot) -> None:
        plugged = snap.battery.plugged
        if plugged is None:
            return
        if self._plugged is None:
            self._plugged = plugged   # first reading (startup): baseline only, never applies
            return
        if plugged == self._plugged:
            self._changed_at = None   # bounced back before it was accepted
            return
        now = self._clock()
        if self.stable_s > 0:
            if self._changed_at is None:
                self._changed_at = now
                return
            if now - self._changed_at < self.stable_s:
                return
        self._plugged, self._changed_at = plugged, None
        source = "AC" if plugged else "battery"
        target = self.c.settings["auto_preset_ac" if plugged else "auto_preset_battery"]
        if not target:
            return
        if not self.c.can_write:
            log.info("power source changed (%s) but hardware writes are off: preset %r not applied",
                     source, target)
            return
        log.info("power source changed to %s: applying preset %r", source, target)
        try:
            apply_preset(self.c, target)
        except KeyError:
            log.warning("auto-switch preset %r no longer exists", target)
        except Exception as e:  # noqa: BLE001 - runs in the snapshot slot: an error here must not close the app
            log.exception("auto-switch preset %r failed", target)
            error = getattr(self.c, "error", None)
            if error is not None:
                error.emit(f"Automatic preset: {e}")
