"""Stats overlay settings schema (pure, no Qt): metric catalogue, defaults and sanitising.

The overlay keeps all its settings in one dict under ``settings["overlay"]``. Both
`ui.controller._sanitize` and `config.validate` run it through `sanitize_overlay`, so a hand-edited
or corrupted value always falls back to safe defaults (overlay hidden).

Named layouts live in the same dict: ``"layouts": {name: layout}`` (user layouts only; the built-in
`BUILTIN_LAYOUTS` are never stored) and ``"active_layout"`` (name of the last applied layout, or "").
A layout holds the appearance keys `LAYOUT_KEYS` plus an optional ``"position"``; enabled / locked /
click-through stay global.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger(__name__)

#: key -> (group header, row label). Order here is the order of the settings dialog's list.
OVERLAY_METRICS: dict[str, tuple[str, str]] = {
    "cpu_temp": ("CPU", "Temp"),
    "cpu_load": ("CPU", "Load"),
    "cpu_clock": ("CPU", "Clock"),
    "cpu_core_max": ("CPU", "Max core"),
    "top_process": ("CPU", "Top"),
    "gpu_temp": ("GPU", "Temp"),
    "gpu_load": ("GPU", "Load"),
    "gpu_clock": ("GPU", "Core"),
    "gpu_mem_clock": ("GPU", "Memory"),
    "gpu_power": ("GPU", "Power"),
    "gpu_vram": ("GPU", "VRAM"),
    "cpu_fan": ("Fans", "CPU"),
    "gpu_fan": ("Fans", "GPU"),
    "ram": ("System", "RAM"),
    "battery": ("System", "Battery"),
    "net_down": ("System", "Down"),
    "net_up": ("System", "Up"),
    "perf_mode": ("System", "Mode"),
}

#: Long names for the settings dialog.
METRIC_NAMES: dict[str, str] = {
    "cpu_temp": "CPU temperature",
    "cpu_load": "CPU load",
    "cpu_clock": "CPU clock",
    "cpu_core_max": "Busiest CPU core",
    "top_process": "Top process",
    "gpu_temp": "GPU temperature",
    "gpu_load": "GPU load",
    "gpu_clock": "GPU core clock",
    "gpu_mem_clock": "GPU memory clock",
    "gpu_power": "GPU power",
    "gpu_vram": "VRAM used",
    "cpu_fan": "CPU fan",
    "gpu_fan": "GPU fan",
    "ram": "RAM used",
    "battery": "Battery",
    "net_down": "Network download",
    "net_up": "Network upload",
    "perf_mode": "MSI performance mode",
}

DEFAULT_METRICS = ("cpu_temp", "cpu_load", "cpu_clock", "gpu_temp", "gpu_load", "gpu_power", "cpu_fan",
                   "gpu_fan", "ram")
FONT_RANGE = (9, 20)
OPACITY_RANGE = (30, 100)
_POS_LIMIT = 100_000

DEFAULT_OVERLAY: dict[str, Any] = {
    "enabled": False,
    "metrics": list(DEFAULT_METRICS),
    "font_size": 11,
    "opacity": 85,                 # % opacity of the panel background (text stays opaque)
    "position": None,              # [x, y] of the top-left corner; None = top-left of the primary screen
    "locked": False,
    "click_through": False,
    "show_headers": True,
    "layouts": {},                 # user layouts: {name: {metrics, font_size, opacity, show_headers[, position]}}
    "active_layout": "",           # last applied layout (built-in or user), "" = none
}

#: Settings a layout stores (plus an optional "position").
LAYOUT_KEYS = ("metrics", "font_size", "opacity", "show_headers")
MAX_LAYOUTS = 20
NAME_MAX = 40

#: Built-in starter layouts: always listed first, cannot be changed or deleted (copy them with "Save as").
BUILTIN_LAYOUTS: dict[str, dict[str, Any]] = {
    "Full": {"metrics": list(OVERLAY_METRICS), "font_size": 11, "opacity": 85, "show_headers": True},
    "Gaming": {"metrics": ["gpu_temp", "gpu_load", "gpu_power", "gpu_clock", "gpu_vram", "cpu_temp", "cpu_load",
                           "cpu_fan", "gpu_fan"],
               "font_size": 11, "opacity": 75, "show_headers": True},
    "Minimal": {"metrics": ["cpu_temp", "gpu_temp", "cpu_fan", "gpu_fan"],
                "font_size": 11, "opacity": 70, "show_headers": False},
}


def default_overlay() -> dict[str, Any]:
    d = dict(DEFAULT_OVERLAY)
    d["metrics"] = list(DEFAULT_METRICS)
    d["layouts"] = {}
    return d


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _clean_metrics(metrics: Any) -> list[str] | None:
    if not isinstance(metrics, (list, tuple)):
        return None
    clean: list[str] = []
    for m in metrics:
        if isinstance(m, str) and m in OVERLAY_METRICS and m not in clean:
            clean.append(m)
    return clean


def _clean_position(pos: Any) -> list[int] | None:
    if isinstance(pos, (list, tuple)) and len(pos) == 2 and all(_is_int(p) and abs(p) <= _POS_LIMIT for p in pos):
        return [pos[0], pos[1]]
    return None


def sanitize_layout(value: Any) -> dict[str, Any] | None:
    """A clean layout dict (same rules/ranges as the live settings, bad fields get defaults), or None if
    `value` is not a dict at all. "position" is kept only when valid."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {k: DEFAULT_OVERLAY[k] for k in LAYOUT_KEYS}
    out["metrics"] = _clean_metrics(value.get("metrics"))
    if out["metrics"] is None:
        out["metrics"] = list(DEFAULT_METRICS)
    if isinstance(value.get("show_headers"), bool):
        out["show_headers"] = value["show_headers"]
    for key, (lo, hi) in (("font_size", FONT_RANGE), ("opacity", OPACITY_RANGE)):
        v = value.get(key)
        if _is_int(v) and lo <= v <= hi:
            out[key] = v
    pos = _clean_position(value.get("position"))
    if pos is not None:
        out["position"] = pos
    return out


def clean_layout_name(name: Any) -> str | None:
    """Stripped name if it is a usable layout name (1..NAME_MAX chars, printable), else None."""
    if not isinstance(name, str):
        return None
    name = name.strip()
    if not 1 <= len(name) <= NAME_MAX or not name.isprintable():
        return None
    return name


def is_builtin_layout(name: str) -> bool:
    return name.casefold() in {n.casefold() for n in BUILTIN_LAYOUTS}


def _sanitize_layouts(value: Any) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    if value is None:
        return out
    if not isinstance(value, dict):
        log.warning("overlay: dropping invalid layouts %r", value)
        return out
    seen = {n.casefold() for n in BUILTIN_LAYOUTS}
    for raw_name, raw in value.items():
        name = clean_layout_name(raw_name)
        if name is None or name.casefold() in seen:
            log.warning("overlay: dropping layout with invalid or duplicate name %r", raw_name)
            continue
        if len(out) >= MAX_LAYOUTS:
            log.warning("overlay: dropping layout %r (more than %d layouts)", name, MAX_LAYOUTS)
            continue
        layout = sanitize_layout(raw)
        if layout is None:
            log.warning("overlay: dropping invalid layout %r", name)
            continue
        seen.add(name.casefold())
        out[name] = layout
    return out


def all_layouts(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Built-ins first, then the user's layouts (in saved order)."""
    return {**BUILTIN_LAYOUTS, **cfg.get("layouts", {})}


def find_layout(cfg: dict[str, Any], name: str) -> dict[str, Any] | None:
    return all_layouts(cfg).get(name)


def layout_from(cfg: dict[str, Any], include_position: bool = False) -> dict[str, Any]:
    """The current appearance of `cfg` as a layout."""
    out: dict[str, Any] = {k: cfg[k] for k in LAYOUT_KEYS}
    out["metrics"] = list(cfg["metrics"])
    if include_position and cfg.get("position") is not None:
        out["position"] = list(cfg["position"])
    return out


def with_layout(cfg: dict[str, Any], name: str, layout: dict[str, Any]) -> dict[str, Any]:
    """`cfg` with `layout` applied and `name` active; a layout without a position keeps the current one."""
    out = dict(cfg)
    for k in LAYOUT_KEYS:
        out[k] = list(layout[k]) if k == "metrics" else layout[k]
    if layout.get("position") is not None:
        out["position"] = list(layout["position"])
    out["active_layout"] = name
    return out


def layout_modified(cfg: dict[str, Any]) -> bool:
    """True when a layout is active but the live settings no longer match it."""
    layout = find_layout(cfg, cfg.get("active_layout", ""))
    if layout is None:
        return False
    if any(cfg[k] != layout[k] for k in LAYOUT_KEYS):
        return True
    return layout.get("position") is not None and cfg.get("position") != layout["position"]


def layout_name_error(cfg: dict[str, Any], name: Any, replacing: str | None = None) -> str | None:
    """Why `name` cannot be used for a new (or renamed `replacing`) user layout, or None if it can."""
    clean = clean_layout_name(name)
    if clean is None:
        return f"Use 1–{NAME_MAX} printable characters."
    if is_builtin_layout(clean):
        return f"\"{clean}\" is a built-in layout."
    layouts = cfg.get("layouts", {})
    for existing in layouts:
        if existing.casefold() == clean.casefold() and existing != replacing:
            return f"A layout named \"{existing}\" already exists."
    if replacing is None and len(layouts) >= MAX_LAYOUTS:
        return f"At most {MAX_LAYOUTS} layouts; delete one first."
    return None


def sanitize_overlay(value: Any) -> dict[str, Any]:
    """Return a fresh, valid overlay dict; anything of the wrong type or out of range gets its default."""
    out = default_overlay()
    if not isinstance(value, dict):
        return out
    for key in ("enabled", "locked", "click_through", "show_headers"):
        if isinstance(value.get(key), bool):
            out[key] = value[key]
    metrics = _clean_metrics(value.get("metrics"))
    if metrics is not None:
        out["metrics"] = metrics
    for key, (lo, hi) in (("font_size", FONT_RANGE), ("opacity", OPACITY_RANGE)):
        v = value.get(key)
        if _is_int(v) and lo <= v <= hi:
            out[key] = v
    out["position"] = _clean_position(value.get("position"))
    out["layouts"] = _sanitize_layouts(value.get("layouts"))
    active = value.get("active_layout")
    if isinstance(active, str) and active in all_layouts(out):
        out["active_layout"] = active
    elif active not in (None, ""):
        log.warning("overlay: active layout %r does not exist; cleared", active)
    return out
