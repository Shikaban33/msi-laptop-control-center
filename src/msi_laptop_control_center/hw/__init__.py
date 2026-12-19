"""Hardware backends. Use `create_backend()`; heavy modules are imported lazily."""
from __future__ import annotations

import functools
import logging
import os
import sys

from .base import Backend, BackendAccessDenied, BackendError, is_access_denied

__all__ = ["Backend", "BackendAccessDenied", "BackendError", "create_backend", "is_access_denied",
           "msi_wmi_schema_present"]

log = logging.getLogger(__name__)

ENV_VAR = "MSILCC_BACKEND"
_WMIACPI_KEY = r"SYSTEM\CurrentControlSet\Services\WmiAcpi"


@functools.cache
def msi_wmi_schema_present() -> bool:
    """Cheap check (one registry read, no WMI/EC access) for MSI's WMI schema.

    MSI Center's NBFoundation service registers ``msiapcfg.dll`` as the WmiAcpi MOF image;
    without it the ``MSI_ACPI`` class does not exist (see github.com/wygodad/ghostdeck,
    docs/MSI-WMI-SCHEMA.md). The real check happens in `MsiWmiBackend.open()`.
    """
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _WMIACPI_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "MofImagePath")
    except OSError:
        return False
    return "msiapcfg" in str(value).lower()


def create_backend(name: str | None = None, allow_writes: bool = False,
                   experimental_curve_writes: bool = False) -> Backend:
    """Create (but do not open) a backend.

    name: "mock" | "msi" | None. None => $MSILCC_BACKEND, else "msi" on Windows when the MSI
    WMI schema is present, otherwise "mock" with a warning.
    allow_writes: only honoured by the real backend, and only for a known EC model.
    experimental_curve_writes: real backend only; also allow fan *curve* writes although the
        curve register layout is unverified for the firmware (off by default, see ec_map.py).
    """
    if name is None:
        name = os.environ.get(ENV_VAR) or None
    if name is None:
        if msi_wmi_schema_present():
            name = "msi"
        else:
            log.warning("MSI WMI interface not found; falling back to the mock backend")
            name = "mock"
    name = name.strip().lower()
    if name == "mock":
        from .mock import MockBackend
        return MockBackend()
    if name == "msi":
        from .msi_wmi import MsiWmiBackend
        return MsiWmiBackend(allow_writes=allow_writes, experimental_curve_writes=experimental_curve_writes)
    raise BackendError(f"unknown backend {name!r} (expected 'mock' or 'msi')")
