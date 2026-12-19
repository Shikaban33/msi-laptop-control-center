"""Per-tick cost of the real-backend telemetry path, WITHOUT hardware.

MsiWmiBackend (real logic: worker thread, decimation, decoding) runs on a fake EC transport that
simulates WMI: each Get_Data sleeps `--latency-ms` (round trip to the WMI service, no CPU) and
burns `--cpu-us` of CPU in this process (win32com wrapper objects, measured ~150 us each, ~10 per
call). The collector is the app's: psutil + NtQuerySystemInformation top process, GPU polling OFF.

    uv run python tools/profile_tick.py [--seconds 10] [--latency-ms 4] [--cpu-us 1500]
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from msi_laptop_control_center.hw.ec_map import KATANA_15_B13V  # noqa: E402
from msi_laptop_control_center.hw.msi_wmi import MsiWmiBackend  # noqa: E402


class SimulatedWmiEc:
    """EcTransport with WMI-like latency and client-side CPU cost. Never touches hardware."""

    def __init__(self, latency_s: float, cpu_s: float) -> None:
        self.mem = bytearray(256)
        for a, v in {0x68: 62, 0x80: 49, 0x71: 73, 0x89: 56, 0xC8: 0x00, 0xC9: 0x5D, 0xCA: 0x00,
                     0xCB: 0x5E, 0xD4: 0x0D, 0xD2: 0xC1}.items():
            self.mem[a] = v
        fw = b"1585EMS1.109"
        self.mem[0xA0:0xA0 + len(fw)] = fw
        self.latency_s, self.cpu_s = latency_s, cpu_s
        self.reads = 0

    def firmware(self) -> str:
        return "1585EMS1.109"

    def read_byte(self, addr: int) -> int:
        self.reads += 1
        end = time.perf_counter() + self.cpu_s   # (thread_time has 15.6 ms resolution on Windows)
        while time.perf_counter() < end:
            pass
        time.sleep(self.latency_s)
        return self.mem[addr]

    def write_byte(self, addr: int, value: int) -> None:
        raise RuntimeError("profiling transport is read-only")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--latency-ms", type=float, default=4.0)
    ap.add_argument("--cpu-us", type=float, default=1500.0)
    a = ap.parse_args()
    import psutil

    from msi_laptop_control_center.telemetry import Collector, GpuMonitor, GpuPolicy
    from msi_laptop_control_center.telemetry.winsys import IfCounters, ProcessCpuTop

    ec = SimulatedWmiEc(a.latency_ms / 1000, a.cpu_us / 1e6)
    b = MsiWmiBackend(transport_factory=lambda: ec, register_atexit=False)
    b.open()
    assert b.ec_map is KATANA_15_B13V
    col = Collector(b, gpu=GpuMonitor(policy=GpuPolicy.OFF), top_source=ProcessCpuTop(psutil.cpu_count()),
                    net_counters=IfCounters())
    col.collect()
    ticks, reads0 = 0, ec.reads
    c0, t0 = time.process_time(), time.perf_counter()
    tick_ms = []
    while time.perf_counter() - t0 < a.seconds:
        s = time.perf_counter()
        col.collect()
        tick_ms.append((time.perf_counter() - s) * 1000)
        ticks += 1
        time.sleep(max(0.0, 1.0 - (time.perf_counter() - s)))
    cpu, wall = time.process_time() - c0, time.perf_counter() - t0
    b.close()
    n = psutil.cpu_count() or 1
    print(f"{ticks} ticks at 1 Hz: EC reads/tick {(ec.reads - reads0) / ticks:.1f}, "
          f"tick wall {sorted(tick_ms)[len(tick_ms) // 2]:.1f} ms median")
    print(f"process CPU: {cpu / wall * 100:.2f}% of one core = {cpu / wall * 100 / n:.3f}% of total ({n} threads)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
