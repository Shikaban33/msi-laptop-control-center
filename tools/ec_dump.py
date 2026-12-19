"""READ-ONLY EC dump through MSI's WMI interface (for verifying the EC map on real hardware).

Run this yourself on the laptop (never run by the test suite or make targets):

    uv run python tools/ec_dump.py                # prints a 256-byte hex table
    uv run python tools/ec_dump.py dump-idle.txt  # also saves it

It only issues ``Get_EC`` / ``Get_Data`` (reads). It never calls ``Set_Data``: the transport is
wrapped so that a write raises before reaching WMI. Take a dump in a few known states (e.g. fan
mode Auto vs. Advanced in MSI Center, Cooler Boost on/off) and compare them with
src/msi_laptop_control_center/hw/ec_map.py before enabling experimental fan curve writes.
May need an elevated prompt if WMI access is denied.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))


class ReadOnly:
    def __init__(self, inner):
        self._inner = inner

    def firmware(self) -> str:
        return self._inner.firmware()

    def read_byte(self, addr: int) -> int:
        return self._inner.read_byte(addr)

    def write_byte(self, addr: int, value: int) -> None:  # pragma: no cover - never called
        raise RuntimeError("ec_dump is read-only")


def main() -> int:
    import pythoncom  # type: ignore[import-not-found]

    from msi_laptop_control_center.hw.ec_map import find_map
    from msi_laptop_control_center.hw.msi_wmi import default_transport_factory

    pythoncom.CoInitialize()
    try:
        t = ReadOnly(default_transport_factory())
        fw = t.firmware()
        m = find_map(fw)
        lines = [f"EC firmware: {fw!r}  map: {m.name if m else 'unknown (read-only)'}",
                 "      " + " ".join(f"{c:02X}" for c in range(16))]
        for row in range(16):
            vals = []
            for col in range(16):
                try:
                    vals.append(f"{t.read_byte(row * 16 + col):02X}")
                except Exception:  # noqa: BLE001 - unreadable byte
                    vals.append("??")
            lines.append(f"0x{row * 16:02X}: " + " ".join(vals))
    finally:
        pythoncom.CoUninitialize()
    text = "\n".join(lines)
    print(text)
    if len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(text + "\n", encoding="utf-8")
        print(f"saved to {sys.argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
