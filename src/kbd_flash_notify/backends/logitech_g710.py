"""Logitech G710 / G710+ mechanical keyboard backlight backend (USB HID Feature Report 0x08)."""

from __future__ import annotations

from dataclasses import dataclass
import logging
import threading
from typing import Any

from . import hid_win32
from .base import KeyboardBackend, KeyboardDevice

LOG = logging.getLogger(__name__)

LOGITECH_VID = 0x046D
PID_G710 = 0xC24D
G710_USAGE_PAGE = 0xFF00
G710_REPORT_BACKLIGHT = 0x08
G710_MIN_FEAT_LEN = 13


@dataclass(frozen=True)
class G710BacklightState:
    raw: bytes
    wasd_level: int
    keys_level: int


class LogitechG710Backend(KeyboardBackend):
    """Controls Logitech G710 / G710+ white dual-zone backlighting via HID Feature Report 0x08.

    Intensity scale on Report 0x08 is inverted: 0 = 100% brightest, 4 = OFF.
    """

    name = "logitech-g710"
    is_fallback = False

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._devices: dict[str, hid_win32.HidDeviceInfo] = {}
        self._handles: dict[str, int] = {}
        self._snapshots: dict[str, G710BacklightState] = {}

    def discover(self) -> list[KeyboardDevice]:
        if not hid_win32.IS_WINDOWS:
            return []

        found: list[KeyboardDevice] = []
        seen: set[str] = set()
        for info in hid_win32.enumerate_hid(vid_filter=LOGITECH_VID):
            if info.pid != PID_G710 or info.usage_page != G710_USAGE_PAGE or info.feat_len < G710_MIN_FEAT_LEN:
                continue
            key = info.path.lower()
            if key in seen:
                continue
            seen.add(key)
            with self._lock:
                self._devices[info.path] = info
            found.append(
                KeyboardDevice(
                    backend=self.name,
                    id=info.path,
                    name=info.product or "Logitech G710+ Keyboard",
                    supports_brightness=True,
                    is_fallback=False,
                )
            )
        return found

    def _get_handle(self, device: KeyboardDevice) -> tuple[int, int]:
        with self._lock:
            info = self._devices.get(device.id)
            feat_len = max(info.feat_len, G710_MIN_FEAT_LEN) if info else G710_MIN_FEAT_LEN
            handle = self._handles.get(device.id)
            if handle is not None:
                return handle, feat_len

        handle = hid_win32.open_hid(device.id, overlapped=False)
        if handle is None:
            raise RuntimeError(f"Failed to open G710+ HID device: {device.id}")
        with self._lock:
            self._handles[device.id] = handle
        return handle, feat_len

    def snapshot(self, device: KeyboardDevice) -> G710BacklightState:
        handle, feat_len = self._get_handle(device)
        raw = hid_win32.get_feature_report(handle, G710_REPORT_BACKLIGHT, feat_len)
        if not raw or len(raw) < 3:
            raise RuntimeError(f"HidD_GetFeature(0x08) failed for {device.name}")
        state = G710BacklightState(raw=raw, wasd_level=raw[1], keys_level=raw[2])
        with self._lock:
            self._snapshots[device.id] = state
        LOG.debug("%s: snapshot wasd=%d keys=%d (0=max..4=off)", device.name, state.wasd_level, state.keys_level)
        return state

    def set_level(self, device: KeyboardDevice, on: bool, level: float | None = None) -> None:
        handle, feat_len = self._get_handle(device)
        with self._lock:
            saved = self._snapshots.get(device.id)
        base = bytearray(saved.raw) if saved and len(saved.raw) == feat_len else bytearray(feat_len)
        base[0] = G710_REPORT_BACKLIGHT

        if not on:
            hw_level = 4
        elif level is None:
            hw_level = 0
        else:
            clamped = max(0.0, min(1.0, float(level)))
            hw_level = round((1.0 - clamped) * 4)

        base[1] = hw_level
        base[2] = hw_level
        if not hid_win32.set_feature_report(handle, bytes(base)):
            raise RuntimeError(f"HidD_SetFeature(0x08, {hw_level}, {hw_level}) failed for {device.name}")

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        if not isinstance(state, G710BacklightState):
            return
        handle, _feat_len = self._get_handle(device)
        if not hid_win32.set_feature_report(handle, state.raw):
            raise RuntimeError(f"Failed to restore G710+ backlight state for {device.name}")
        LOG.debug("%s: restored wasd=%d keys=%d", device.name, state.wasd_level, state.keys_level)

    def close(self) -> None:
        with self._lock:
            handles = list(self._handles.values())
            self._handles.clear()
            self._snapshots.clear()
        for h in handles:
            hid_win32.close_hid(h)
