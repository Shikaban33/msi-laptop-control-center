"""Named user profiles: performance mode + fan mode (+ curve) + Cooler Boost.

Profiles live in the settings dict (``settings["profiles"]``, name -> plain JSON dict) and are
applied through the `Controller`, so every write goes through the same worker, safety checks and
read-only gate as the rest of the UI. Optional auto-switch: when the telemetry snapshot shows the
charger being plugged in or removed, the profile chosen for AC / battery is applied, but only
while hardware writes are enabled.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .hw.base import FanCurve, FanCurvePoint, FanMode, HwState, ShiftMode

if TYPE_CHECKING:
    from .telemetry import Snapshot
    from .ui.controller import Controller

log = logging.getLogger(__name__)

MAX_PROFILES = 16
#: The charger state must hold this long before the AC/battery profile is applied, so a noisy
#: "plugged" signal (loose connector, weak USB-C PD source) cannot make the EC writes flap.
AUTO_SWITCH_STABLE_S = 3.0
MAX_NAME_LEN = 40


@dataclass(frozen=True, slots=True)
class Profile:
    name: str
    shift_mode: ShiftMode | None = None
    fan_mode: FanMode | None = None
    cooler_boost: bool | None = None
    curve: FanCurve | None = None       # only applied together with FanMode.ADVANCED

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "shift_mode": self.shift_mode.value if self.shift_mode else None,
            "fan_mode": self.fan_mode.value if self.fan_mode else None,
            "cooler_boost": self.cooler_boost,
            "curve": None,
        }
        if self.curve is not None:
            d["curve"] = {"cpu": [[p.temp_c, p.speed_pct] for p in self.curve.cpu],
                          "gpu": [[p.temp_c, p.speed_pct] for p in self.curve.gpu]}
        return d

    @classmethod
    def from_dict(cls, name: str, d: Any) -> Profile:
        """Parse a stored profile. Raises ValueError on anything malformed."""
        if not isinstance(d, dict):
            raise ValueError("profile must be an object")
        name = clean_name(name)

        def enum(kind: type, key: str) -> Any:
            v = d.get(key)
            return None if v is None else kind(v)

        boost = d.get("cooler_boost")
        if boost is not None and not isinstance(boost, bool):
            raise ValueError("cooler_boost must be a boolean")
        curve = None
        c = d.get("curve")
        if c is not None:
            if not isinstance(c, dict):
                raise ValueError("curve must be an object")

            def pts(key: str) -> tuple[FanCurvePoint, ...]:
                raw = c.get(key)
                if not isinstance(raw, list) or not 1 <= len(raw) <= 16:
                    raise ValueError(f"curve.{key} must be a list of points")
                out = []
                for p in raw:
                    if (not isinstance(p, list) or len(p) != 2
                            or not all(isinstance(x, int) and not isinstance(x, bool) for x in p)):
                        raise ValueError(f"bad curve point {p!r}")
                    if not (0 <= p[0] <= 110 and 0 <= p[1] <= 150):
                        raise ValueError(f"curve point out of range {p!r}")
                    out.append(FanCurvePoint(p[0], p[1]))
                return tuple(out)

            curve = FanCurve(cpu=pts("cpu"), gpu=pts("gpu"))
        return cls(name, enum(ShiftMode, "shift_mode"), enum(FanMode, "fan_mode"), boost, curve)

    @classmethod
    def from_state(cls, name: str, st: HwState) -> Profile:
        return cls(clean_name(name), st.shift_mode, st.fan_mode, st.cooler_boost,
                   st.fan_curve if st.fan_mode is FanMode.ADVANCED else None)

    def summary(self) -> str:
        parts = [self.shift_mode.value.capitalize() if self.shift_mode else "mode unchanged",
                 f"fans {self.fan_mode.value}" if self.fan_mode else "fans unchanged"]
        if self.cooler_boost:
            parts.append("Cooler Boost")
        return " · ".join(parts)


def clean_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("profile name must be a non-empty string")
    name = " ".join(name.split())
    if len(name) > MAX_NAME_LEN:
        raise ValueError(f"profile name longer than {MAX_NAME_LEN} characters")
    return name


def sanitize_profiles(raw: Any) -> dict[str, Any]:
    """Validate the stored profiles mapping; invalid entries are dropped with a log line."""
    out: dict[str, Any] = {}
    if not isinstance(raw, dict):
        log.warning("profiles: expected an object, dropping %r", type(raw).__name__)
        return out
    for name, d in raw.items():
        if len(out) >= MAX_PROFILES:
            log.warning("profiles: more than %d profiles, dropping %r", MAX_PROFILES, name)
            continue
        try:
            p = Profile.from_dict(name, d)
        except (ValueError, TypeError) as e:
            log.warning("profiles: dropping invalid profile %r: %s", name, e)
            continue
        out[p.name] = p.to_dict()
    return out


class ProfileManager:
    """Save/apply/delete profiles via the Controller, plus AC/battery auto-switch."""

    def __init__(self, controller: Controller, *, stable_s: float = AUTO_SWITCH_STABLE_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.c = controller
        self.stable_s = stable_s
        self._clock = clock
        self._plugged: bool | None = None      # last *accepted* (debounced) charger state
        self._changed_at: float | None = None  # when a different state was first seen
        controller.snapshot.connect(self.on_snapshot)

    # ------------------------------------------------------------------ storage
    def _stored(self) -> dict[str, Any]:
        return dict(self.c.settings["profiles"])

    def names(self) -> list[str]:
        return sorted(self._stored(), key=str.casefold)

    def get(self, name: str) -> Profile | None:
        d = self._stored().get(name)
        if d is None:
            return None
        try:
            return Profile.from_dict(name, d)
        except ValueError:
            return None

    def save(self, profile: Profile) -> None:
        stored = self._stored()
        if profile.name not in stored and len(stored) >= MAX_PROFILES:
            raise ValueError(f"at most {MAX_PROFILES} profiles")
        stored[profile.name] = profile.to_dict()
        self.c.update_settings({"profiles": stored})

    def save_current(self, name: str) -> Profile:
        """Snapshot the current hardware state as a profile (overwrites a profile of that name)."""
        if not self.c.state_loaded:
            raise ValueError("the hardware state has not been read yet")
        p = Profile.from_state(name, self.c.state)
        self.save(p)
        log.info("profile %r saved: %s", p.name, p.summary())
        return p

    def delete(self, name: str) -> None:
        stored = self._stored()
        if stored.pop(name, None) is None:
            return
        changes: dict[str, Any] = {"profiles": stored}
        for key in ("auto_profile_ac", "auto_profile_battery"):
            if self.c.settings[key] == name:
                changes[key] = ""
        self.c.update_settings(changes)

    def set_auto(self, on_ac: str, on_battery: str) -> None:
        names = set(self._stored())
        self.c.update_settings({"auto_profile_ac": on_ac if on_ac in names else "",
                                "auto_profile_battery": on_battery if on_battery in names else ""})

    # ------------------------------------------------------------------ apply
    def apply(self, name: str) -> bool:
        """Queue the writes for profile `name`. Returns False (with a toast) if nothing was queued."""
        p = self.get(name)
        if p is None:
            self.c.error.emit(f"Profile {name!r} not found")
            return False
        reason = self.c.read_only_reason()
        if reason is not None:
            self.c.error.emit(f"Profile {p.name}: {reason}")
            return False
        caps = self.c.capabilities
        log.info("applying profile %r: %s", p.name, p.summary())
        if p.shift_mode is not None and p.shift_mode in caps.shift_modes:
            self.c.set_shift_mode(p.shift_mode)
        if p.fan_mode is not None and p.fan_mode in caps.fan_modes:
            curve = p.curve if p.fan_mode is FanMode.ADVANCED else None
            err = self.c.validate_curve(curve) if curve is not None else None
            if err is not None:
                self.c.error.emit(f"Profile {p.name}: fan curve rejected ({err}); fan mode left unchanged")
            else:
                self.c.apply_fan_settings(p.fan_mode, curve)
        if p.cooler_boost is not None and caps.has_cooler_boost:
            self.c.set_cooler_boost(p.cooler_boost)
        return True

    # ------------------------------------------------------------------ auto-switch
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
        target = self.c.settings["auto_profile_ac" if plugged else "auto_profile_battery"]
        if not target:
            return
        if not self.c.can_write:
            log.info("power source changed (%s) but hardware writes are off: profile %r not applied",
                     "AC" if plugged else "battery", target)
            return
        log.info("power source changed to %s: applying profile %r", "AC" if plugged else "battery", target)
        self.apply(target)
