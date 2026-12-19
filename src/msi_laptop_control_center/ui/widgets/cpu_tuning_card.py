"""Performance page card: Windows processor power settings (turbo, max speed per core type, energy
preference, core preference) with cool-running presets and a restore of the original values."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget

from ...cputune import (
    BOOST_AGGRESSIVE,
    BOOST_DISABLED,
    BOOST_EFFICIENT,
    BOOST_ENABLED,
    PRESETS,
    PRESETS_BY_KEY,
    SCHED_AUTO,
    SCHED_PREFER_EFFICIENT,
    SCHED_PREFER_PERFORMANT,
    Tuning,
    e_core_cap,
    matching_preset,
)
from ...powerplan import OVERLAY_BALANCED, OVERLAY_NAMES
from .. import theme
from ..controller import Controller
from .common import Card, Segmented, row, set_text

TUNING_HINT = ("These settings change the active Windows power plan and apply to both charger and battery. "
               "Lower turbo and a stronger efficiency preference reduce heat and fan noise, at some cost of "
               "peak speed. Values shown are the charger values.")

BOOST_OPTIONS = ((BOOST_DISABLED, "Off"), (BOOST_EFFICIENT, "Efficient"), (BOOST_ENABLED, "On"),
                 (BOOST_AGGRESSIVE, "Aggressive"))
SCHED_OPTIONS = ((SCHED_AUTO, "Automatic"), (SCHED_PREFER_EFFICIENT, "Prefer efficient cores"),
                 (SCHED_PREFER_PERFORMANT, "Prefer performance cores"))
MAX_STATE_MIN = 5


class _Slider(QWidget):
    """Horizontal slider with a value label (and optional end captions)."""

    def __init__(self, lo: int, hi: int, suffix: str = "%", left: str = "", right: str = "") -> None:
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(8)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(lo, hi)
        self.slider.setMinimumWidth(220)
        self._suffix = suffix
        if left:
            lbl = QLabel(left)
            lbl.setObjectName("Muted")
            lay.addWidget(lbl)
        lay.addWidget(self.slider, 1)
        if right:
            lbl = QLabel(right)
            lbl.setObjectName("Muted")
            lay.addWidget(lbl)
        self.label = QLabel()
        self.label.setMinimumWidth(40)
        self.label.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        lay.addWidget(self.label)
        self.slider.valueChanged.connect(lambda v: set_text(self.label, f"{v}{self._suffix}"))
        set_text(self.label, f"{self.slider.value()}{suffix}")

    def value(self) -> int:
        return self.slider.value()

    def set_value(self, v: int | None) -> None:
        if v is not None and not -(2**31) <= v < 2**31:
            v = None    # garbage that does not even fit a Qt int: leave the slider alone
        if v is not None:
            # Show the real value even outside the usual range (e.g. a max state below MAX_STATE_MIN set
            # elsewhere): clamping it would show a change nobody made, and Apply would write it.
            if v < self.slider.minimum():
                self.slider.setMinimum(v)
            if v > self.slider.maximum():
                self.slider.setMaximum(v)
            self.slider.blockSignals(True)
            self.slider.setValue(v)
            self.slider.blockSignals(False)
            set_text(self.label, f"{self.slider.value()}{self._suffix}")


class ProcessorTuningCard(Card):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__("Processor tuning", parent)
        self.c = controller
        topo = controller.cpu_topology
        self.hybrid = bool(topo is not None and topo.hybrid)

        hint = QLabel(TUNING_HINT)
        hint.setObjectName("Muted")
        hint.setWordWrap(True)
        self.body.addWidget(hint)

        self.warning = QLabel()
        self.warning.setObjectName("Warning")
        self.warning.setWordWrap(True)
        self.warning.setStyleSheet(f"color: {theme.WARNING};")
        self.warning.hide()
        self.body.addWidget(self.warning)

        self.overlay_hint = QLabel()
        self.overlay_hint.setObjectName("Warning")
        self.overlay_hint.setWordWrap(True)
        self.overlay_hint.setStyleSheet(f"color: {theme.WARNING};")
        self.overlay_hint.hide()
        self.body.addWidget(self.overlay_hint)
        controller.power_overlay_changed.connect(self.set_overlay)
        self.set_overlay(controller.power_overlay)

        # presets
        self.presets = Segmented([(p.key, p.title) for p in PRESETS])
        for p in PRESETS:
            self.presets.buttons[p.key].setToolTip(p.description)
            self.presets.buttons[p.key].setAccessibleName(f"{p.title} processor preset")
        self.presets.selected.connect(self._apply_preset)
        self.body.addWidget(row("Preset", self.presets, "Apply a ready-made combination in one click."))

        # manual controls
        manual = QVBoxLayout()
        manual.setSpacing(2)
        self.boost = Segmented(BOOST_OPTIONS)
        self.boost.selected.connect(lambda _v: self._dirty())
        manual.addWidget(row("Turbo boost", self.boost,
                             "Short bursts above base clock. The biggest single source of heat."))
        self.max_p = _Slider(MAX_STATE_MIN, 100)
        self.max_p.slider.valueChanged.connect(lambda _v: self._dirty())
        manual.addWidget(row("P-core max speed" if self.hybrid else "Max processor speed", self.max_p,
                             "Upper limit for the fast performance cores." if self.hybrid else None))
        self.max_e = _Slider(MAX_STATE_MIN, 100)
        self.max_e.slider.valueChanged.connect(lambda _v: self._dirty())
        self.max_e_row = row("E-core max speed", self.max_e,
                             "Upper limit for the efficient cores. Keep at 100 %: capping them pushes work onto "
                             "the hotter P-cores.")
        self.max_e_row.setVisible(self.hybrid)
        manual.addWidget(self.max_e_row)
        self.epp = _Slider(0, 100, "", "Performance", "Efficiency")
        self.epp.slider.valueChanged.connect(lambda _v: self._dirty())
        manual.addWidget(row("Energy preference", self.epp,
                             "How eagerly the CPU raises its clock. Towards Efficiency runs cooler."))
        self.sched = Segmented(SCHED_OPTIONS)
        self.sched.selected.connect(lambda _v: self._dirty())
        self.sched_row = row("Core preference", self.sched, "Which cores Windows uses first.")
        self.sched_row.setVisible(self.hybrid)
        manual.addWidget(self.sched_row)
        self.body.addLayout(manual)

        buttons = QHBoxLayout()
        self.status = QLabel()
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.status.setObjectName("Muted")
        self.status.setWordWrap(True)
        buttons.addWidget(self.status, 1)
        self.restore_button = QPushButton("Restore original")
        self.restore_button.setToolTip("Write back the processor settings this power plan had before the "
                                       "first change")
        self.restore_button.clicked.connect(self._restore)
        buttons.addWidget(self.restore_button)
        self.apply_button = QPushButton("Apply")
        self.apply_button.setObjectName("Primary")
        self.apply_button.clicked.connect(self._apply_manual)
        buttons.addWidget(self.apply_button)
        self.body.addLayout(buttons)

        self._values: dict[str, tuple[int, int]] = {}
        self._loading = False
        controller.cpu_tuning_changed.connect(self.set_values)
        controller.settings_changed.connect(lambda _s: self._update_buttons())
        # another plan has its own processor settings
        controller.power_plans_changed.connect(lambda *_a: controller.refresh_cpu_tuning())
        self.set_values(controller.cpu_tuning_values)

    # ------------------------------------------------------------------ state -> widgets
    def set_values(self, values: dict[str, tuple[int, int]]) -> None:
        self._values = dict(values)
        t = Tuning.from_values(values, self.hybrid)
        self._loading = True
        try:
            self.boost.set_value(t.boost)
            self.max_p.set_value(t.max_p)
            self.max_e.set_value(t.max_e)
            self.epp.set_value(t.epp)
            self.sched.set_value(t.sched)
            self.presets.set_value(matching_preset(values, self.hybrid))
        finally:
            self._loading = False
        cap = e_core_cap(values, self.c.cpu_topology)
        if cap is not None:
            self.warning.setText(f"E-cores are capped at {cap} %, below the P-cores. That pushes work onto the "
                                 "hotter P-cores and makes the laptop run warmer. Keep the E-core cap at or above "
                                 "the P-core cap.")
        self.warning.setVisible(cap is not None)
        if values:
            ac, dc = Tuning.from_values(values, self.hybrid), Tuning.from_values(values, self.hybrid, dc=True)
            set_text(self.status, "" if ac == dc else
                     "Battery values differ from the charger values; Apply sets both to what is shown.")
        else:
            set_text(self.status, "Processor settings could not be read.")
        self._update_buttons()

    def set_overlay(self, guid: str | None) -> None:
        """Hint when a Windows power mode other than Balanced overrides EPP / core preference."""
        name = OVERLAY_NAMES.get(guid) if guid else None
        if name is not None and guid != OVERLAY_BALANCED:
            set_text(self.overlay_hint, f"Windows power mode '{name}' overrides energy preference and core "
                                        "preference; set Power mode to Balanced for these to apply.")
            self.overlay_hint.setVisible(True)
        else:
            self.overlay_hint.setVisible(False)

    def manual_tuning(self) -> Tuning:
        boost = self.boost.value()
        sched = self.sched.value()
        return Tuning(boost=boost if isinstance(boost, int) else None, max_p=self.max_p.value(),
                      max_e=self.max_e.value() if self.hybrid else None, epp=self.epp.value(),
                      sched=sched if isinstance(sched, int) and self.hybrid else None)

    def pending_changes(self) -> dict[str, int]:
        """Manual control values that differ from the current settings (charger or battery)."""
        return {k: v for k, v in self.manual_tuning().to_values(self.hybrid).items()
                if k in self._values and self._values[k] != (v, v)}

    def _dirty(self) -> None:
        if not self._loading:
            self._update_buttons()

    def _update_buttons(self) -> None:
        enabled = bool(self._values)
        for w in (self.presets, self.boost, self.max_p, self.max_e, self.epp, self.sched):
            w.setEnabled(enabled)
        self.apply_button.setEnabled(enabled and bool(self.pending_changes()))
        self.restore_button.setEnabled(self.c.has_cpu_tuning_backup)

    # ------------------------------------------------------------------ actions
    def _apply_preset(self, key: object) -> None:
        preset = PRESETS_BY_KEY.get(str(key))
        if preset is not None and not self.c.apply_cpu_tuning(preset.tuning.to_values(self.hybrid)):
            # The clicked button is checked by Qt; if the controller could not re-read (so did not emit),
            # re-sync with the values it actually has so the preset never claims something not applied.
            self.set_values(self.c.cpu_tuning_values)

    def _apply_manual(self) -> None:
        changes = self.pending_changes()
        if changes:
            self.c.apply_cpu_tuning(changes)

    def _restore(self) -> None:
        self.c.restore_cpu_tuning()
