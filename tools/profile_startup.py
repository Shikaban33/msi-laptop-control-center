"""Measure cold start: mock backend + offscreen Qt + throwaway config dir (never touches hardware).

Usage: uv run python tools/profile_startup.py [runs]
Prints the in-app "startup completed" time (process start -> event loop running with the window
shown), the wall time of the whole process, and the slowest imports from -X importtime.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time

APP = [sys.executable, "-m", "msi_laptop_control_center", "--mock", "--exit-after-ms", "0", "--log-level", "INFO"]


def env(cfg: str) -> dict[str, str]:
    e = dict(os.environ)
    e.update(QT_QPA_PLATFORM="offscreen", MSILCC_CONFIG_DIR=cfg, MSILCC_BACKEND="mock")
    return e


def main() -> int:
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 5
    with tempfile.TemporaryDirectory(prefix="msilcc-profile-") as cfg:
        app_ms, wall_ms = [], []
        for _ in range(runs):
            t0 = time.perf_counter()
            r = subprocess.run(APP, env=env(cfg), capture_output=True, text=True, timeout=60)
            wall_ms.append((time.perf_counter() - t0) * 1000)
            m = re.search(r"startup completed in (\d+) ms", r.stderr)
            if r.returncode != 0 or not m:
                print(r.stderr, file=sys.stderr)
                print(f"app run failed (exit {r.returncode})", file=sys.stderr)
                return 1
            app_ms.append(int(m.group(1)))
        r = subprocess.run([sys.executable, "-X", "importtime", *APP[1:]], env=env(cfg), capture_output=True,
                           text=True, timeout=60)
    rows = []
    for line in r.stderr.splitlines():
        m = re.match(r"import time:\s+(\d+) \|\s+(\d+) \|(\s*)(\S+)", line)
        if m:
            rows.append((int(m.group(2)), int(m.group(1)), len(m.group(3)), m.group(4)))
    total_us = sum(cum for cum, _self, indent, _n in rows if indent == 1)
    print(f"runs: {runs}")
    print(f"app startup (to event loop, window shown): min {min(app_ms)} ms, median {sorted(app_ms)[runs // 2]} ms")
    print(f"process wall time incl. interpreter + exit: min {min(wall_ms):.0f} ms")
    print(f"total top-level import time: {total_us / 1000:.0f} ms")
    print("slowest imports (cumulative ms, self ms, module):")
    for cum, own, _indent, name in sorted(rows, reverse=True)[:20]:
        print(f"  {cum / 1000:7.1f} {own / 1000:7.1f}  {name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
