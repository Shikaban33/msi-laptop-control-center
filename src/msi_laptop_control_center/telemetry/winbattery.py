"""Battery charge/discharge rate on Windows via the battery class driver (read-only IOCTLs).

`GetSystemPowerStatus` (what psutil uses) has no rate, and WMI `root\\wmi:BatteryStatus` needs COM
plus a WMI service round-trip per query. The battery class IOCTLs are what WMI uses underneath:
`IOCTL_BATTERY_QUERY_TAG` + `IOCTL_BATTERY_QUERY_STATUS` return `BATTERY_STATUS.Rate` in mW.
Both IOCTLs require only FILE_READ_ACCESS, so the device is opened GENERIC_READ (no write access).

The handle and tag are cached; on any failure the handle is dropped and reopened at the next call.
Everything degrades to `None` off Windows or when no battery exists.
"""
from __future__ import annotations

import ctypes
import logging
import os
import uuid
from ctypes import wintypes

from ..winpaths import load_system_dll

log = logging.getLogger(__name__)

_GUID_DEVCLASS_BATTERY = uuid.UUID("72631e54-78a4-11d0-bcf7-00aa00b7b32a")
_DIGCF_PRESENT = 0x02
_DIGCF_DEVICEINTERFACE = 0x10
_GENERIC_READ = 0x80000000
_FILE_SHARE_RW = 0x1 | 0x2
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_IOCTL_BATTERY_QUERY_TAG = 0x294040      # CTL_CODE(FILE_DEVICE_BATTERY, 0x10, METHOD_BUFFERED, FILE_READ_ACCESS)
_IOCTL_BATTERY_QUERY_STATUS = 0x29404C   # CTL_CODE(FILE_DEVICE_BATTERY, 0x13, METHOD_BUFFERED, FILE_READ_ACCESS)
_BATTERY_UNKNOWN_RATE = -0x80000000


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]

    @classmethod
    def from_uuid(cls, u: uuid.UUID) -> _GUID:
        return cls.from_buffer_copy(u.bytes_le)


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", _GUID), ("Flags", wintypes.DWORD),
                ("Reserved", ctypes.c_size_t)]


class _BATTERY_WAIT_STATUS(ctypes.Structure):
    _fields_ = [("BatteryTag", wintypes.ULONG), ("Timeout", wintypes.ULONG), ("PowerState", wintypes.ULONG),
                ("LowCapacity", wintypes.ULONG), ("HighCapacity", wintypes.ULONG)]


class _BATTERY_STATUS(ctypes.Structure):
    _fields_ = [("PowerState", wintypes.ULONG), ("Capacity", wintypes.ULONG), ("Voltage", wintypes.ULONG),
                ("Rate", wintypes.LONG)]


class WinBatteryRate:
    """Callable returning battery power in watts (+ charging, - discharging) or None."""

    def __init__(self) -> None:
        self._handle: int | None = None
        self._tag = wintypes.ULONG(0)
        self._wait = _BATTERY_WAIT_STATUS()
        self._status = _BATTERY_STATUS()
        self._returned = wintypes.DWORD(0)
        self._disabled = os.name != "nt"
        self._k32 = self._sa = None

    # -- lifecycle -------------------------------------------------------------------------------
    def _load(self) -> None:
        if self._k32 is not None:
            return
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        sa = load_system_dll("setupapi.dll", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                    wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        k32.DeviceIoControl.restype = wintypes.BOOL
        k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                                        wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                        wintypes.LPVOID]
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        sa.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        sa.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
        sa.SetupDiEnumDeviceInterfaces.argtypes = [wintypes.HANDLE, wintypes.LPVOID, ctypes.POINTER(_GUID),
                                                   wintypes.DWORD, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)]
        sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
                                                        wintypes.LPVOID, wintypes.DWORD,
                                                        ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        sa.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
        self._k32, self._sa = k32, sa

    def _device_path(self) -> str | None:
        sa = self._sa
        guid = _GUID.from_uuid(_GUID_DEVCLASS_BATTERY)
        hdev = sa.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, _DIGCF_PRESENT | _DIGCF_DEVICEINTERFACE)
        if hdev in (None, _INVALID_HANDLE):
            return None
        try:
            did = _SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(did)
            if not sa.SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), 0, ctypes.byref(did)):
                return None
            need = wintypes.DWORD(0)
            sa.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), None, 0, ctypes.byref(need), None)
            if need.value < 8:
                return None
            buf = ctypes.create_string_buffer(need.value)
            # SP_DEVICE_INTERFACE_DETAIL_DATA_W.cbSize: 8 on 64-bit, 6 on 32-bit
            ctypes.c_uint32.from_buffer(buf).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if not sa.SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), buf, need, None, None):
                return None
            return ctypes.wstring_at(ctypes.addressof(buf) + 4)
        finally:
            sa.SetupDiDestroyDeviceInfoList(hdev)

    def _open(self) -> bool:
        self._load()
        path = self._device_path()
        if not path:
            self._disabled = True  # no battery interface present: never retry
            return False
        h = self._k32.CreateFileW(path, _GENERIC_READ, _FILE_SHARE_RW, None, _OPEN_EXISTING, 0, None)
        if h in (None, _INVALID_HANDLE):
            return False
        zero = wintypes.ULONG(0)
        ok = self._k32.DeviceIoControl(h, _IOCTL_BATTERY_QUERY_TAG, ctypes.byref(zero), 4,
                                       ctypes.byref(self._tag), 4, ctypes.byref(self._returned), None)
        if not ok or self._tag.value == 0:
            self._k32.CloseHandle(h)
            return False
        self._handle = h
        self._wait.BatteryTag = self._tag.value
        return True

    def close(self) -> None:
        if self._handle is not None and self._k32 is not None:
            self._k32.CloseHandle(self._handle)
        self._handle = None

    # -- hot path --------------------------------------------------------------------------------
    def __call__(self) -> float | None:
        if self._disabled:
            return None
        if self._handle is None and not self._open():
            return None
        ok = self._k32.DeviceIoControl(self._handle, _IOCTL_BATTERY_QUERY_STATUS, ctypes.byref(self._wait),
                                       ctypes.sizeof(self._wait), ctypes.byref(self._status),
                                       ctypes.sizeof(self._status), ctypes.byref(self._returned), None)
        if not ok:
            self.close()  # tag changes when the battery is removed/re-inserted: reopen next time
            return None
        rate = self._status.Rate
        if rate == _BATTERY_UNKNOWN_RATE:
            return None
        return rate / 1000.0
