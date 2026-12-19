"""LiveGraph places samples by timestamp (review follow-up: uneven spacing after a hidden period)."""
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QMouseEvent

from msi_laptop_control_center.telemetry import History, Snapshot
from msi_laptop_control_center.telemetry.snapshot import CpuStats
from msi_laptop_control_center.ui import theme
from msi_laptop_control_center.ui.widgets.sparkline import LiveGraph, Series


def _graph(hist):
    g = LiveGraph(lambda: hist, (Series("cpu_temp", "CPU", theme.CPU),), y_min=20, y_max=100, window_s=120)
    g.resize(620, 200)
    g.grab()
    return g


def _push(hist, t, v=50.0):
    hist.push(Snapshot(timestamp=t, cpu=CpuStats(temp_c=v)))


def test_hidden_period_is_not_stretched(_qt_application):
    hist = History(capacity=120)
    t = 1000.0
    for _ in range(60):          # hidden: one sample every 5 s (300 s)
        _push(hist, t)
        t += 5.0
    for _ in range(30):          # visible again: 1 s
        _push(hist, t)
        t += 1.0
    g = _graph(hist)
    times = hist.timestamps()
    xs, first, timed = g._x_positions(times, hist.capacity)
    plot = g._plot
    assert timed
    assert xs[-1] == plot.right()
    # Everything drawn (except one lead-in point) lies within the last 120 s.
    assert times[-1] - times[first + 1] <= 120.0
    assert times[-1] - times[first] > 120.0
    # A sample 59 s old sits at 59/120 of the width from the right edge, regardless of how many
    # samples follow it (with index spacing it would be at 29/119).
    i = times.index(times[-1] - 59.0)
    assert abs(xs[i] - (plot.right() - plot.width() * 59 / 120)) < 0.01


def test_gap_and_hover_label(_qt_application):
    hist = History(capacity=60)
    for k in range(10):
        _push(hist, 1000.0 + k)
    for k in range(10):          # 100 s gap (e.g. suspended): no line across it, no crash
        _push(hist, 1110.0 + k, 70.0)
    g = _graph(hist)
    assert not g.grab().isNull()
    x = g._plot.right() - g._plot.width() / 120 * 5      # ~5 s ago
    ev = QMouseEvent(QMouseEvent.Type.MouseMove, QPointF(x, 100), QPointF(x, 100), Qt.MouseButton.NoButton,
                     Qt.MouseButton.NoButton, Qt.KeyboardModifier.NoModifier)
    g.mouseMoveEvent(ev)
    assert not g.grab().isNull()
    xs, times, first, timed = g._geom
    assert timed and g._hover_x is not None


def test_unusable_timestamps_fall_back_to_even_spacing(_qt_application):
    hist = History(capacity=30)
    for v in (50.0, 55.0, 60.0):
        _push(hist, 0.0, v)      # identical timestamps
    g = _graph(hist)
    xs, first, timed = g._x_positions(hist.timestamps(), hist.capacity)
    assert not timed and first == 0 and xs[0] < xs[1] < xs[2] == g._plot.right()


def test_axis_labels_empty_and_flat_ranges(_qt_application):
    from msi_laptop_control_center.ui.pages.dashboard import FAN_RPM_MAX
    fan_fmt = lambda v: f"{v / 1000:.1f}k" if v >= 1000 else f"{v:.0f}"  # noqa: E731 - as on the dashboard
    hist = History(capacity=30)
    g = LiveGraph(lambda: hist, (Series("cpu_fan_rpm", "CPU", theme.CPU),), y_min=0, y_max=None,
                  y_max_floor=FAN_RPM_MAX, axis_fmt=fan_fmt)
    g.resize(400, 180)
    g.grab()                                            # no data at all (all None)
    assert g.axis_labels() == ["6.0k", "4.5k", "3.0k", "1.5k", "0"]
    for _ in range(5):                                  # fans stopped: flat zero
        hist.push(Snapshot(timestamp=0.0))
    g.grab()
    assert g.axis_labels() == ["6.0k", "4.5k", "3.0k", "1.5k", "0"]
    from msi_laptop_control_center.telemetry.snapshot import FanStats
    hist.push(Snapshot(timestamp=1.0, fans=FanStats(cpu_rpm=7000)))
    g.grab()
    assert g.axis_labels()[0] == "8.0k"                 # grows above the floor when needed

    # Without a floor an empty graph still has distinct labels, and duplicates are blanked.
    g2 = LiveGraph(lambda: History(capacity=5), (Series("cpu_temp", "CPU", theme.CPU),), y_min=0, y_max=None)
    g2.grab()
    labels = [t for t in g2.axis_labels() if t]
    assert len(labels) == len(set(labels)) and labels[0] == "4"
    g3 = LiveGraph(lambda: hist, (Series("cpu_temp", "CPU", theme.CPU),), y_min=0, y_max=1,
                   axis_fmt=lambda v: f"{v:.0f}")
    assert g3.axis_labels() == ["1", "", "0", "", ""]

    temp = LiveGraph(lambda: hist, (Series("cpu_temp", "CPU", theme.CPU),), y_min=20, y_max=100)
    assert temp.axis_labels() == ["100", "80", "60", "40", "20"]
