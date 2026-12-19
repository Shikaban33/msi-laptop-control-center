"""Render the app badge (ui.icons.app_pixmap) into a multi-size .ico for the Windows executable.

The ICO container holds PNG-compressed images (supported since Windows Vista), so no Qt image
plugin is needed. Used by packaging/msi_laptop_control_center.spec; runs Qt offscreen.
"""
from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

SIZES = (16, 24, 32, 48, 64, 128, 256)


def write_icon(dest: Path) -> Path:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice
    from PySide6.QtGui import QGuiApplication

    from msi_laptop_control_center.ui.icons import app_pixmap

    app = QGuiApplication.instance() or QGuiApplication([])  # noqa: F841 - pixmaps need an app
    images = []
    for size in SIZES:
        ba = QByteArray()
        buf = QBuffer(ba)
        buf.open(QIODevice.OpenModeFlag.WriteOnly)
        app_pixmap(size).save(buf, "PNG")
        buf.close()
        images.append((size, bytes(ba.data())))
    header = struct.pack("<HHH", 0, 1, len(images))
    offset = len(header) + 16 * len(images)
    entries, blobs = b"", b""
    for size, png in images:
        dim = 0 if size >= 256 else size      # 0 means 256 in the ICO directory
        entries += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(png), offset + len(blobs))
        blobs += png
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(header + entries + blobs)
    return dest


if __name__ == "__main__":
    out = write_icon(Path(sys.argv[1] if len(sys.argv) > 1 else "build/msilcc.ico"))
    print(f"wrote {out} ({out.stat().st_size} bytes)")
