"""QMK / VIA Raw HID backend (Usage Page 0xFF60, Usage 0x61).

Clean-room MIT implementation of the VIA lighting get/set brightness commands
using Win32 HID via stdlib ``ctypes`` (no external ``hidapi`` wheel required).
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

QMK_RAW_USAGE_PAGE = 0xFF60
QMK_RAW_USAGE = 0x61
QMK_PACKET_SIZE = 32

# VIA lighting protocol command IDs
VIA_CMD_LIGHTING_SET_VALUE = 0x07
VIA_CMD_LIGHTING_GET_VALUE = 0x08

# VIA lighting value IDs (V2/V3 QMK)
# Channels: 0x01=Backlight, 0x02=RGBLight, 0x03=RGB Matrix
# Property 0x01 = Brightness
VIA_LIGHTING_CHANNELS: tuple[int, ...] = (0x03, 0x01, 0x02)
VIA_PROP_BRIGHTNESS = 0x01


def build_via_get_brightness(channel: int, packet_size: int = QMK_PACKET_SIZE) -> bytes:
    """Build a VIA raw HID report (with leading 0x00 report ID) to read brightness."""
    cmd = bytes([VIA_CMD_LIGHTING_GET_VALUE, channel & 0xFF, VIA_PROP_BRIGHTNESS])
    return b"\x00" + cmd.ljust(packet_size, b"\x00")


def build_via_set_brightness(
    channel: int, brightness: int, packet_size: int = QMK_PACKET_SIZE
) -> bytes:
    """Build a VIA raw HID report (with leading 0x00 report ID) to set brightness."""
    cmd = bytes(
        [
            VIA_CMD_LIGHTING_SET_VALUE,
            channel & 0xFF,
            VIA_PROP_BRIGHTNESS,
            brightness & 0xFF,
        ]
    )
    return b"\x00" + cmd.ljust(packet_size, b"\x00")


def parse_via_brightness_response(response: bytes, channel: int) -> int | None:
    """Extract brightness byte (0..255) from a VIA ``GET_VALUE`` response packet."""
    if not response:
        return None
    # Windows ReadFile prepends report ID 0x00
    payload = response[1:] if response[0] == 0x00 and len(response) > 4 else response
    if (
        len(payload) >= 4
        and payload[0] == VIA_CMD_LIGHTING_GET_VALUE
        and payload[1] == (channel & 0xFF)
        and payload[2] == VIA_PROP_BRIGHTNESS
    ):
        return int(payload[3])
    return None


@dataclass
class _ViaDeviceInfo:
    path: str
    vid: int
    pid: int
    name: str
    report_len: int = QMK_PACKET_SIZE


def _enumerate_win32_via_devices() -> list[_ViaDeviceInfo]:
    """Enumerate HID interfaces matching Usage Page 0xFF60 / Usage 0x61 on Windows."""
    if sys.platform != "win32":
        return []

    # Minimal self-contained Win32 SetupAPI + HidD enumeration
    DIGCF_PRESENT = 0x00000002
    DIGCF_DEVICEINTERFACE = 0x00000010
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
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

    hid = ctypes.WinDLL("hid")
    setupapi = ctypes.WinDLL("setupapi")
    kernel32 = ctypes.WinDLL("kernel32")

    hid.HidD_GetHidGuid.argtypes = [ctypes.POINTER(GUID)]
    hid.HidD_GetAttributes.argtypes = [wintypes.HANDLE, ctypes.POINTER(HIDD_ATTRIBUTES)]
    hid.HidD_GetAttributes.restype = wintypes.BOOLEAN
    hid.HidD_GetPreparsedData.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
    hid.HidD_GetPreparsedData.restype = wintypes.BOOLEAN
    hid.HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]
    hid.HidD_FreePreparsedData.restype = wintypes.BOOLEAN
    hid.HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(HIDP_CAPS)]
    hid.HidP_GetCaps.restype = wintypes.LONG
    hid.HidD_GetProductString.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]
    hid.HidD_GetProductString.restype = wintypes.BOOLEAN

    setupapi.SetupDiGetClassDevsW.argtypes = [
        ctypes.POINTER(GUID),
        wintypes.LPCWSTR,
        wintypes.HWND,
        wintypes.DWORD,
    ]
    setupapi.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    setupapi.SetupDiEnumDeviceInterfaces.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        wintypes.DWORD,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
    ]
    setupapi.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
        ctypes.c_void_p,
    ]
    setupapi.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    setupapi.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]

    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    hid_guid = GUID()
    hid.HidD_GetHidGuid(ctypes.byref(hid_guid))
    dev_info = setupapi.SetupDiGetClassDevsW(
        ctypes.byref(hid_guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE
    )
    if not dev_info or dev_info == INVALID_HANDLE_VALUE:
        return []

    found: list[_ViaDeviceInfo] = []
    try:
        idx = 0
        while True:
            iface_data = SP_DEVICE_INTERFACE_DATA()
            iface_data.cbSize = ctypes.sizeof(SP_DEVICE_INTERFACE_DATA)
            if not setupapi.SetupDiEnumDeviceInterfaces(
                dev_info, None, ctypes.byref(hid_guid), idx, ctypes.byref(iface_data)
            ):
                break
            idx += 1

            req_size = wintypes.DWORD(0)
            setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info, ctypes.byref(iface_data), None, 0, ctypes.byref(req_size), None
            )
            if req_size.value == 0:
                continue

            buf = ctypes.create_string_buffer(req_size.value)
            cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            ctypes.memmove(buf, ctypes.byref(wintypes.DWORD(cb_size)), 4)
            if not setupapi.SetupDiGetDeviceInterfaceDetailW(
                dev_info,
                ctypes.byref(iface_data),
                buf,
                req_size.value,
                None,
                None,
            ):
                continue

            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            handle = kernel32.CreateFileW(
                path,
                GENERIC_READ | GENERIC_WRITE,
                FILE_SHARE_READ | FILE_SHARE_WRITE,
                None,
                OPEN_EXISTING,
                0,
                None,
            )
            if handle == INVALID_HANDLE_VALUE:
                continue
            try:
                preparsed = ctypes.c_void_p()
                if not hid.HidD_GetPreparsedData(handle, ctypes.byref(preparsed)):
                    continue
                try:
                    caps = HIDP_CAPS()
                    if hid.HidP_GetCaps(preparsed, ctypes.byref(caps)) != 0x00110000:
                        continue
                finally:
                    hid.HidD_FreePreparsedData(preparsed)

                if caps.UsagePage != QMK_RAW_USAGE_PAGE or caps.Usage != QMK_RAW_USAGE:
                    continue

                attrs = HIDD_ATTRIBUTES()
                attrs.Size = ctypes.sizeof(HIDD_ATTRIBUTES)
                vid, pid = 0, 0
                if hid.HidD_GetAttributes(handle, ctypes.byref(attrs)):
                    vid, pid = attrs.VendorID, attrs.ProductID

                prod_buf = ctypes.create_unicode_buffer(128)
                name = f"QMK/VIA Keyboard ({vid:04X}:{pid:04X})"
                if hid.HidD_GetProductString(handle, prod_buf, ctypes.sizeof(prod_buf)):
                    if prod_buf.value.strip():
                        name = prod_buf.value.strip()

                out_len = max(QMK_PACKET_SIZE, int(caps.OutputReportByteLength) - 1)
                found.append(
                    _ViaDeviceInfo(
                        path=path,
                        vid=vid,
                        pid=pid,
                        name=name,
                        report_len=out_len,
                    )
                )
            finally:
                kernel32.CloseHandle(handle)
    finally:
        setupapi.SetupDiDestroyDeviceInfoList(dev_info)
    return found


def _win32_hid_exchange(path: str, packet: bytes, read_reply: bool = True) -> bytes:
    """Write a raw HID output report on Windows and optionally read the reply."""
    if sys.platform != "win32":
        return b""

    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    FILE_SHARE_READ = 0x00000001
    FILE_SHARE_WRITE = 0x00000002
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value

    kernel32 = ctypes.WinDLL("kernel32")
    handle = kernel32.CreateFileW(
        path,
        GENERIC_READ | GENERIC_WRITE,
        FILE_SHARE_READ | FILE_SHARE_WRITE,
        None,
        OPEN_EXISTING,
        0,
        None,
    )
    if handle == INVALID_HANDLE_VALUE:
        raise OSError(f"Cannot open QMK/VIA HID device: {path}")
    try:
        written = wintypes.DWORD(0)
        ok = kernel32.WriteFile(
            handle, packet, len(packet), ctypes.byref(written), None
        )
        if not ok:
            raise OSError("WriteFile failed on QMK/VIA HID device")
        if not read_reply:
            return b""
        buf = ctypes.create_string_buffer(len(packet))
        read_bytes = wintypes.DWORD(0)
        ok = kernel32.ReadFile(handle, buf, len(packet), ctypes.byref(read_bytes), None)
        return bytes(buf.raw[: read_bytes.value]) if ok else b""
    finally:
        kernel32.CloseHandle(handle)


class QmkViaBackend(KeyboardBackend):
    """Controls QMK/VIA keyboards via Raw HID (Usage Page 0xFF60, Usage 0x61)."""

    name = "qmk-via"
    is_fallback = False

    def __init__(self) -> None:
        self._devices: dict[str, _ViaDeviceInfo] = {}
        self._active_channel: dict[str, int] = {}

    def discover(self) -> list[KeyboardDevice]:
        self._devices.clear()
        devices: list[KeyboardDevice] = []
        try:
            for info in _enumerate_win32_via_devices():
                dev_id = f"qmk-via:{info.vid:04x}:{info.pid:04x}:{len(self._devices)}"
                self._devices[dev_id] = info
                devices.append(
                    KeyboardDevice(
                        backend=self.name,
                        id=dev_id,
                        name=info.name,
                        supports_brightness=True,
                        is_fallback=False,
                    )
                )
        except Exception as exc:
            logger.debug("QMK/VIA discovery failed: %s", exc)
        return devices

    def snapshot(self, device: KeyboardDevice) -> dict[str, int]:
        info = self._devices.get(device.id)
        if info is None:
            return {}
        for channel in VIA_LIGHTING_CHANNELS:
            try:
                pkt = build_via_get_brightness(channel, info.report_len)
                resp = _win32_hid_exchange(info.path, pkt, read_reply=True)
                brightness = parse_via_brightness_response(resp, channel)
                if brightness is not None:
                    self._active_channel[device.id] = channel
                    return {"channel": channel, "brightness": brightness}
            except Exception as exc:
                logger.debug("VIA probe channel %d failed: %s", channel, exc)
        # Fallback default if device accepted writes without readable brightness
        self._active_channel[device.id] = VIA_LIGHTING_CHANNELS[0]
        return {"channel": VIA_LIGHTING_CHANNELS[0], "brightness": 128}

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        info = self._devices.get(device.id)
        if info is None:
            return
        channel = self._active_channel.get(device.id, VIA_LIGHTING_CHANNELS[0])
        if on:
            brightness = 255 if level is None else int(round(max(0.0, min(1.0, level)) * 255))
        else:
            brightness = 0
        pkt = build_via_set_brightness(channel, brightness, info.report_len)
        _win32_hid_exchange(info.path, pkt, read_reply=False)

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        info = self._devices.get(device.id)
        if info is None or not isinstance(state, dict):
            return
        channel = int(state.get("channel", VIA_LIGHTING_CHANNELS[0]))
        brightness = int(state.get("brightness", 128))
        pkt = build_via_set_brightness(channel, brightness, info.report_len)
        _win32_hid_exchange(info.path, pkt, read_reply=False)
