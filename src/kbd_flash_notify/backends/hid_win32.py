"""Reusable Win32 HID ctypes helpers (zero external dependencies, stdlib-only).

Safely importable on non-Windows platforms (discovery returns an empty list).
"""

from __future__ import annotations

import ctypes
from dataclasses import dataclass
import sys
import time
from typing import Any

IS_WINDOWS = sys.platform == "win32"

DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x01
FILE_SHARE_WRITE = 0x02
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0x00000000


@dataclass(frozen=True)
class HidDeviceInfo:
    vid: int
    pid: int
    usage_page: int
    usage: int
    in_len: int
    out_len: int
    feat_len: int
    product: str
    path: str


if IS_WINDOWS:
    from ctypes import wintypes

    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.c_void_p),
        ]

    class HIDD_ATTRIBUTES(ctypes.Structure):
        _fields_ = [
            ("Size", wintypes.ULONG),
            ("VendorID", wintypes.USHORT),
            ("ProductID", wintypes.USHORT),
            ("VersionNumber", wintypes.USHORT),
        ]

    class HIDP_CAPS(ctypes.Structure):
        _fields_ = [
            ("Usage", wintypes.USHORT),
            ("UsagePage", wintypes.USHORT),
            ("InputReportByteLength", wintypes.USHORT),
            ("OutputReportByteLength", wintypes.USHORT),
            ("FeatureReportByteLength", wintypes.USHORT),
            ("Reserved", wintypes.USHORT * 17),
            ("NumberLinkCollectionNodes", wintypes.USHORT),
            ("NumberInputButtonCaps", wintypes.USHORT),
            ("NumberInputValueCaps", wintypes.USHORT),
            ("NumberInputDataIndices", wintypes.USHORT),
            ("NumberOutputButtonCaps", wintypes.USHORT),
            ("NumberOutputValueCaps", wintypes.USHORT),
            ("NumberOutputDataIndices", wintypes.USHORT),
            ("NumberFeatureButtonCaps", wintypes.USHORT),
            ("NumberFeatureValueCaps", wintypes.USHORT),
            ("NumberFeatureDataIndices", wintypes.USHORT),
        ]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    def _bind_win32() -> tuple[Any, Any, Any]:
        setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        hid = ctypes.WinDLL("hid", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

        setupapi.SetupDiGetClassDevsW.restype = wintypes.HANDLE
        setupapi.SetupDiGetClassDevsW.argtypes = [
            ctypes.POINTER(GUID),
            wintypes.LPCWSTR,
            wintypes.HWND,
            wintypes.DWORD,
        ]
        setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
        setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            wintypes.DWORD,
            ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ]
        setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
        setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.c_void_p,
        ]
        setupapi.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL
        setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]

        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        ]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CreateEventW.restype = wintypes.HANDLE
        kernel32.CreateEventW.argtypes = [
            ctypes.c_void_p,
            wintypes.BOOL,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        ]
        kernel32.ResetEvent.restype = wintypes.BOOL
        kernel32.ResetEvent.argtypes = [wintypes.HANDLE]
        kernel32.ReadFile.restype = wintypes.BOOL
        kernel32.ReadFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]
        kernel32.WriteFile.restype = wintypes.BOOL
        kernel32.WriteFile.argtypes = [
            wintypes.HANDLE,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(OVERLAPPED),
        ]
        kernel32.GetOverlappedResult.restype = wintypes.BOOL
        kernel32.GetOverlappedResult.argtypes = [
            wintypes.HANDLE,
            ctypes.POINTER(OVERLAPPED),
            ctypes.POINTER(wintypes.DWORD),
            wintypes.BOOL,
        ]
        kernel32.WaitForSingleObject.restype = wintypes.DWORD
        kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        kernel32.CancelIoEx.restype = wintypes.BOOL
        kernel32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.POINTER(OVERLAPPED)]

        hid.HidD_GetHidGuid.restype = None
        hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
        hid.HidD_GetAttributes.restype = wintypes.BOOL
        hid.HidD_GetAttributes.argtypes = [wintypes.HANDLE, ctypes.POINTER(HIDD_ATTRIBUTES)]
        hid.HidD_GetProductString.restype = wintypes.BOOL
        hid.HidD_GetProductString.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
        hid.HidD_GetPreparsedData.restype = wintypes.BOOL
        hid.HidD_GetPreparsedData.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
        hid.HidD_FreePreparsedData.restype = wintypes.BOOL
        hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
        hid.HidP_GetCaps.restype = wintypes.LONG
        hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
        hid.HidD_GetFeature.restype = wintypes.BOOL
        hid.HidD_GetFeature.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
        hid.HidD_SetFeature.restype = wintypes.BOOL
        hid.HidD_SetFeature.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]

        return setupapi, hid, kernel32

    SETUPAPI, HID, KERNEL32 = _bind_win32()
else:
    INVALID_HANDLE_VALUE = -1
    SETUPAPI = HID = KERNEL32 = None


def enumerate_hid(vid_filter: int | None = None) -> list[HidDeviceInfo]:
    """Enumerate present HID device interfaces, optionally filtered by Vendor ID."""
    if not IS_WINDOWS:
        return []

    guid = GUID()
    HID.HidD_GetHidGuid(ctypes.byref(guid))
    hdev = SETUPAPI.SetupDiGetClassDevsW(
        ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if hdev == INVALID_HANDLE_VALUE:
        return []

    vid_token = f"{vid_filter:04x}" if vid_filter is not None else None
    detail_cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
    devices: list[HidDeviceInfo] = []

    try:
        idx = 0
        while True:
            did = SP_DEVICE_INTERFACE_DATA(cbSize=ctypes.sizeof(SP_DEVICE_INTERFACE_DATA))
            if not SETUPAPI.SetupDiEnumDeviceInterfaces(
                hdev, None, ctypes.byref(guid), idx, ctypes.byref(did)
            ):
                break
            idx += 1

            req = wintypes.DWORD(0)
            SETUPAPI.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(did), None, 0, ctypes.byref(req), None
            )
            if req.value <= 4:
                continue

            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = detail_cb_size
            if not SETUPAPI.SetupDiGetDeviceInterfaceDetailW(
                hdev, ctypes.byref(did), buf, req.value, None, None
            ):
                continue

            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            if vid_token and vid_token not in path.lower():
                continue

            h = KERNEL32.CreateFileW(
                path, 0, FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None
            )
            if h == INVALID_HANDLE_VALUE:
                continue
            try:
                attr = HIDD_ATTRIBUTES(Size=ctypes.sizeof(HIDD_ATTRIBUTES))
                if not HID.HidD_GetAttributes(h, ctypes.byref(attr)):
                    continue
                if vid_filter is not None and attr.VendorID != vid_filter:
                    continue

                prod = ctypes.create_unicode_buffer(128)
                HID.HidD_GetProductString(h, prod, 256)

                ppd = ctypes.c_void_p()
                caps = HIDP_CAPS()
                if HID.HidD_GetPreparsedData(h, ctypes.byref(ppd)):
                    try:
                        HID.HidP_GetCaps(ppd, ctypes.byref(caps))
                    finally:
                        HID.HidD_FreePreparsedData(ppd)

                devices.append(
                    HidDeviceInfo(
                        vid=attr.VendorID,
                        pid=attr.ProductID,
                        usage_page=caps.UsagePage,
                        usage=caps.Usage,
                        in_len=caps.InputReportByteLength,
                        out_len=caps.OutputReportByteLength,
                        feat_len=caps.FeatureReportByteLength,
                        product=prod.value,
                        path=path,
                    )
                )
            finally:
                KERNEL32.CloseHandle(h)
    finally:
        SETUPAPI.SetupDiDestroyDeviceInfoList(hdev)

    return devices


def open_hid(path: str, overlapped: bool = False) -> int | None:
    """Open a HID device path for shared read/write access (non-elevated)."""
    if not IS_WINDOWS:
        return None
    flags = FILE_FLAG_OVERLAPPED if overlapped else 0
    h = KERNEL32.CreateFileW(
        path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        flags,
        None,
    )
    if h == INVALID_HANDLE_VALUE:
        return None
    return int(h)


def close_hid(handle: int | None) -> None:
    """Close an open Win32 HID handle safely."""
    if IS_WINDOWS and handle is not None and handle != INVALID_HANDLE_VALUE:
        KERNEL32.CloseHandle(handle)


def get_feature_report(handle: int, report_id: int, length: int) -> bytes | None:
    """Read a HID feature report of `length` bytes starting with `report_id`."""
    if not IS_WINDOWS or length <= 0:
        return None
    buf = (ctypes.c_ubyte * length)()
    buf[0] = report_id & 0xFF
    if not HID.HidD_GetFeature(handle, buf, length):
        return None
    return bytes(buf)


def set_feature_report(handle: int, data: bytes) -> bool:
    """Write a HID feature report buffer (`data[0]` must be the report ID)."""
    if not IS_WINDOWS or not data:
        return False
    buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
    return bool(HID.HidD_SetFeature(handle, buf, len(data)))


def write_overlapped(handle: int, data: bytes, timeout_ms: int = 500) -> bool:
    """Write a HID output report using overlapped I/O with a bounded timeout."""
    if not IS_WINDOWS or not data:
        return False
    ev_w = KERNEL32.CreateEventW(None, True, False, None)
    if not ev_w:
        return False
    try:
        ov_w = OVERLAPPED(hEvent=ev_w)
        wbuf = ctypes.create_string_buffer(data, len(data))
        written = wintypes.DWORD(0)
        ok = KERNEL32.WriteFile(handle, wbuf, len(data), ctypes.byref(written), ctypes.byref(ov_w))
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_IO_PENDING:
                if KERNEL32.WaitForSingleObject(ev_w, timeout_ms) != WAIT_OBJECT_0:
                    KERNEL32.CancelIoEx(handle, ctypes.byref(ov_w))
                    return False
                if not KERNEL32.GetOverlappedResult(
                    handle, ctypes.byref(ov_w), ctypes.byref(written), False
                ):
                    return False
            else:
                return False
        return True
    finally:
        KERNEL32.CloseHandle(ev_w)


def read_overlapped(handle: int, length: int, timeout_ms: int = 500) -> bytes | None:
    """Read a single HID input report using overlapped I/O with a bounded timeout."""
    if not IS_WINDOWS or length <= 0:
        return None
    ev_r = KERNEL32.CreateEventW(None, True, False, None)
    if not ev_r:
        return None
    try:
        ov_r = OVERLAPPED(hEvent=ev_r)
        rbuf = ctypes.create_string_buffer(length)
        nread = wintypes.DWORD(0)
        ok = KERNEL32.ReadFile(handle, rbuf, length, ctypes.byref(nread), ctypes.byref(ov_r))
        if not ok:
            err = ctypes.get_last_error()
            if err == ERROR_IO_PENDING:
                if KERNEL32.WaitForSingleObject(ev_r, max(1, timeout_ms)) != WAIT_OBJECT_0:
                    KERNEL32.CancelIoEx(handle, ctypes.byref(ov_r))
                    return None
                if not KERNEL32.GetOverlappedResult(
                    handle, ctypes.byref(ov_r), ctypes.byref(nread), False
                ):
                    return None
            else:
                return None
        return rbuf.raw[: nread.value]
    finally:
        KERNEL32.CloseHandle(ev_r)


def xfer_overlapped(
    handle: int,
    req: bytes,
    read_len: int,
    predicate: Any,
    timeout_ms: int = 500,
) -> bytes | None:
    """Write `req` and read input reports until `predicate(data)` matches or timeout expires."""
    if not write_overlapped(handle, req, timeout_ms=timeout_ms):
        return None

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        rem = max(1, int((deadline - time.monotonic()) * 1000))
        data = read_overlapped(handle, read_len, timeout_ms=rem)
        if data is None:
            return None
        if predicate(data):
            return data
    return None
