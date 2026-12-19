"""Dashboard: gauges, live graphs and system stats."""
from __future__ import annotations

import os

from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QPushButton, QWidget

from ...telemetry import Snapshot
from .. import fmt, icons, theme
from ..controller import HISTORY_SECONDS, Controller
from ..overlay import set_overlay_enabled
from ..widgets.common import Card, StatTile
from ..widgets.core_load import CoreLoadView
from ..widgets.gauge import CircularGauge
from ..widgets.sparkline import LiveGraph, Series
from .base import Page

FAN_RPM_MAX = 6000
_OWN_PID = os.getpid()


class DashboardPage(Page):
    def __init__(self, controller: Controller, parent: QWidget | None = None) -> None:
        super().__init__(controller, "Dashboard", "Live temperatures, fans and system load", parent)
        c = controller

        # Stats overlay toggle (top-right of the header)
        self.overlay_button = QPushButton("Stats overlay")
        self.overlay_button.setCheckable(True)
        self.overlay_button.setIcon(icons.icon("dashboard"))
        self.overlay_button.setToolTip("Small always-on-top window with live stats. Right-click it to customise.")
        self.overlay_button.setChecked(c.settings["overlay"]["enabled"])
        self.overlay_button.clicked.connect(lambda on: set_overlay_enabled(c, on))
        c.settings_changed.connect(self._sync_overlay_button)
        self.header_actions.addWidget(self.overlay_button)

        # --- gauges ---------------------------------------------------------------------------
        gauges = QHBoxLayout()
        gauges.setSpacing(16)
        self.g_cpu_t = CircularGauge("CPU", 20, 100, theme.temp_status_color)
        self.g_gpu_t = CircularGauge("GPU", 20, 100, theme.temp_status_color)
        self.g_cpu_f = CircularGauge("CPU FAN", 0, FAN_RPM_MAX, theme.CPU)
        self.g_gpu_f = CircularGauge("GPU FAN", 0, FAN_RPM_MAX, theme.GPU)
        for g in (self.g_cpu_t, self.g_gpu_t, self.g_cpu_f, self.g_gpu_f):
            card = Card(margins=10)
            card.body.addWidget(g)
            gauges.addWidget(card, 1)
        self.layout_.addLayout(gauges)

        # --- graphs ---------------------------------------------------------------------------
        graphs = QHBoxLayout()
        graphs.setSpacing(16)
        hist = lambda: c.history  # noqa: E731 - re-read: history is replaced when the interval changes
        self.temp_graph = LiveGraph(hist, (Series("cpu_temp", "CPU", theme.CPU), Series("gpu_temp", "GPU", theme.GPU)),
                                    y_min=20, y_max=100, window_s=HISTORY_SECONDS)
        self.fan_graph = LiveGraph(hist, (Series("cpu_fan_rpm", "CPU", theme.CPU),
                                          Series("gpu_fan_rpm", "GPU", theme.GPU)),
                                   y_min=0, y_max=None, y_max_floor=FAN_RPM_MAX, fmt=fmt.rpm,
                                   window_s=HISTORY_SECONDS,
                                   axis_fmt=lambda v: f"{v / 1000:.1f}k" if v >= 1000 else f"{v:.0f}")
        self._apply_units()
        c.settings_changed.connect(lambda _s: self._apply_units())
        c.history_reset.connect(self.temp_graph.update)
        c.history_reset.connect(self.fan_graph.update)
        tcard = Card("Temperatures · last 2 min")
        tcard.body.addWidget(self.temp_graph)
        fcard = Card("Fan speed · last 2 min")
        fcard.body.addWidget(self.fan_graph)
        graphs.addWidget(tcard, 1)
        graphs.addWidget(fcard, 1)
        self.layout_.addLayout(graphs)

        # --- stats ----------------------------------------------------------------------------
        grid = QGridLayout()
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(16)

        def stat_card(title: str, names: list[str], cols: int = 2) -> tuple[Card, list[StatTile]]:
            card = Card(title)
            g = QGridLayout()
            g.setHorizontalSpacing(18)
            g.setVerticalSpacing(10)
            tiles = []
            for i, n in enumerate(names):
                t = StatTile(n)
                g.addWidget(t, i // cols, i % cols)
                tiles.append(t)
            card.body.addLayout(g)
            card.body.addStretch(1)
            return card, tiles

        cpu_card, (self.s_cpu_use, self.s_cpu_clk, self.s_cpu_top, self.s_cpu_cores) = stat_card(
            "Processor", ["Usage", "Clock", "Top process", "Busiest core"])
        self.s_cpu_top.setToolTip("Process using the most CPU over the last 5 s, as a share of total CPU "
                                  "(all logical cores, like Task Manager).")
        gpu_card, (self.s_gpu_use, self.s_gpu_clk, self.s_gpu_pwr, self.s_gpu_vram) = stat_card(
            "Graphics", ["Usage", "Core clock", "Power", "VRAM"])
        self.gpu_card = gpu_card
        mem_card, (self.s_ram, self.s_ram_pct, self.s_disk, self.s_disk_pct) = stat_card(
            "Memory & storage", ["RAM", "RAM used", "Disk", "Disk used"])
        bat_card, (self.s_bat, self.s_bat_rate, self.s_bat_time, self.s_bat_src) = stat_card(
            "Battery", ["Charge", "Rate", "Time left", "Power source"])
        net_card, (self.s_down, self.s_up) = stat_card("Network", ["Download", "Upload"])
        grid.addWidget(cpu_card, 0, 0)
        grid.addWidget(gpu_card, 0, 1)
        grid.addWidget(mem_card, 0, 2)
        grid.addWidget(bat_card, 1, 0)
        grid.addWidget(net_card, 1, 1)
        # Per-core load, grouped into P-cores / E-cores when the topology is known.
        self.cores_card = Card("Cores")
        topo = c.cpu_topology
        self.cores_info = QLabel(topo.describe() if topo is not None and topo.source != "fallback" else "")
        self.cores_info.setObjectName("Muted")
        assert self.cores_card.title_label is not None
        self.cores_card.header.addWidget(self.cores_info)
        self.cores_view = CoreLoadView(topo)
        self.cores_view.setToolTip("Load of every logical processor")
        self.cores_card.body.addWidget(self.cores_view, 1)
        grid.addWidget(self.cores_card, 1, 2)
        for col in range(3):
            grid.setColumnStretch(col, 1)
        self.layout_.addLayout(grid)
        self.layout_.addStretch(1)
        self.update_count = 0

    def _sync_overlay_button(self, s: dict) -> None:
        on = bool(s["overlay"]["enabled"])
        if self.overlay_button.isChecked() != on:
            self.overlay_button.setChecked(on)

    def _apply_units(self) -> None:
        u = self.c.temp_unit
        if u == getattr(self, "_unit", None):
            return  # another setting changed: keep the graph's cached axis layer, nothing to redraw
        self._unit = u
        self.temp_graph.set_formatters(lambda v, u=u: fmt.temp(v, u),
                                       lambda v, u=u: fmt.temp(v, u, suffix=False))
        if self.c.latest is not None and self.isVisible():
            self.on_snapshot(self.c.latest)

    def on_snapshot(self, s: Snapshot) -> None:
        self.update_count += 1
        u = self._unit
        cpu, gpu, fans = s.cpu, s.gpu, s.fans
        self.g_cpu_t.set_value(cpu.temp_c, fmt.temp(cpu.temp_c, u), f"load {fmt.pct(cpu.usage_pct)}")
        gpu_sub = "asleep" if gpu.active is False else f"load {fmt.pct(gpu.usage_pct)}"
        self.g_gpu_t.set_value(gpu.temp_c, fmt.temp(gpu.temp_c, u), gpu_sub)
        self.g_cpu_f.set_value(fans.cpu_rpm, fmt.NA if fans.cpu_rpm is None else f"{fans.cpu_rpm}",
                               f"rpm · {fmt.pct(fans.cpu_pct)}")
        self.g_gpu_f.set_value(fans.gpu_rpm, fmt.NA if fans.gpu_rpm is None else f"{fans.gpu_rpm}",
                               f"rpm · {fmt.pct(fans.gpu_pct)}")
        self.temp_graph.update()
        self.fan_graph.update()

        self.s_cpu_use.set_value(fmt.pct(cpu.usage_pct))
        self.s_cpu_clk.set_value(fmt.mhz(cpu.freq_mhz))
        tp = s.top_process
        if tp is None:
            self.s_cpu_top.set_value(fmt.NA)
        else:
            # Share of total CPU (all logical cores), like Task Manager. Our own process is marked so a
            # busy "python.exe" can be told apart from this app.
            name = "this app" if tp.pid == _OWN_PID else tp.name[:16]
            self.s_cpu_top.set_value(f"{name} {tp.cpu_pct:.0f}%")
        self.s_cpu_cores.set_value(fmt.pct(max(cpu.per_core_pct)) if cpu.per_core_pct else fmt.NA)
        self.cores_view.set_loads(cpu.per_core_pct)

        self.s_gpu_use.set_value("asleep" if gpu.active is False else fmt.pct(gpu.usage_pct))
        self.s_gpu_clk.set_value(fmt.mhz(gpu.core_clock_mhz))
        self.s_gpu_pwr.set_value(fmt.watts(gpu.power_w))
        self.s_gpu_vram.set_value(fmt.mb_pair(gpu.vram_used_mb, gpu.vram_total_mb))
        if gpu.name and self.gpu_card.title_label is not None:
            short = gpu.name.replace("NVIDIA GeForce ", "")
            if self.gpu_card.title_label.text() != short:
                self.gpu_card.title_label.setText(short)

        m = s.memory
        self.s_ram.set_value(fmt.mb_pair(m.used_mb, m.total_mb))
        self.s_ram_pct.set_value(fmt.pct(m.used_pct))
        d = s.disk
        self.s_disk.set_value(fmt.gb_pair(d.used_gb, d.total_gb))
        self.s_disk_pct.set_value(fmt.pct(100 * d.used_gb / d.total_gb) if d.used_gb is not None and d.total_gb
                                  else fmt.NA)

        b = s.battery
        self.s_bat.set_value(fmt.pct(b.percent))
        if b.rate_w is None:
            rate = fmt.NA
        elif b.rate_w > 0.05:
            rate = f"charging {b.rate_w:.1f} W"
        elif b.rate_w < -0.05:
            rate = f"draining {-b.rate_w:.1f} W"
        else:
            rate = "idle"
        self.s_bat_rate.set_value(rate)
        self.s_bat_time.set_value("on AC" if b.plugged and b.time_left_s is None else fmt.duration(b.time_left_s))
        self.s_bat_src.set_value(fmt.NA if b.plugged is None else ("AC adapter" if b.plugged else "Battery"))

        self.s_down.set_value(fmt.rate(s.net.down_bps))
        self.s_up.set_value(fmt.rate(s.net.up_bps))
