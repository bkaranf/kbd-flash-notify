"""Logitech HID++ 2.0 BACKLIGHT2 (0x1982) backend for MX Keys S / MX Keys / Craft / MX Mechanical.

Supports Bluetooth LE (UsagePage 0xFF43, Usage 0x0202, dev_idx=0xFF) as well as
Logi Bolt (PID 0xC548) and Unifying (PID 0xC52B) receivers (UsagePage 0xFF00, Usage 0x0002, dev_idx=1..6).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
import struct
import threading
import time
from typing import Any

from . import hid_win32
from .base import KeyboardBackend, KeyboardDevice

LOG = logging.getLogger(__name__)

LOGITECH_VID = 0x046D
PID_UNIFYING = 0xC52B
PID_BOLT = 0xC548

HIDPP_LONG_REPORT_ID = 0x11
HIDPP_LONG_LEN = 20
HIDPP_SW_ID = 0x0A
HIDPP_ERROR_TAGS = (0x8F, 0xFF)
HIDPP_FEAT_DEVICE_NAME = 0x0005
HIDPP_FEAT_BACKLIGHT2 = 0x1982

BACKLIGHT_EFFECT_UNCHANGED = 0xFF

BLE_WAKEUP_TIMEOUT_MS = 1400
BLE_WAKEUP_RETRIES = 2
RECEIVER_PROBE_TIMEOUT_MS = 160


@dataclass(frozen=True)
class HidppTarget:
    info: hid_win32.HidDeviceInfo
    dev_idx: int
    feat_idx: int
    feat_ver: int
    name: str


@dataclass(frozen=True)
class HidppBacklightState:
    enabled: int
    options: int
    mode: int
    flags: int
    level: int
    max_level: int
    perm_supported: bool
    dho: int
    dhi: int
    dpow: int


def _pad_hidpp(req: bytes) -> bytes:
    if len(req) == HIDPP_LONG_LEN:
        return req
    return req.ljust(HIDPP_LONG_LEN, b"\x00")[:HIDPP_LONG_LEN]


def _hidpp_xfer(handle: int, req: bytes, timeout_ms: int = 500) -> bytes | None:
    padded = _pad_hidpp(req)
    dev_idx = padded[1]
    feat_idx = padded[2]
    sw_id = padded[3] & 0x0F

    def _matches(data: bytes) -> bool:
        if len(data) < 4 or data[1] != dev_idx:
            return False
        if data[2] in HIDPP_ERROR_TAGS:
            return True
        return data[2] == feat_idx and (data[3] & 0x0F) == sw_id

    return hid_win32.xfer_overlapped(handle, padded, HIDPP_LONG_LEN, _matches, timeout_ms=timeout_ms)


def _hidpp_get_feature(
    handle: int, dev_idx: int, feature_id: int, timeout_ms: int, retries: int = 1
) -> tuple[int, int] | None:
    req = bytes(
        [
            HIDPP_LONG_REPORT_ID,
            dev_idx,
            0x00,
            HIDPP_SW_ID,
            (feature_id >> 8) & 0xFF,
            feature_id & 0xFF,
        ]
    )
    for attempt in range(max(1, retries)):
        resp = _hidpp_xfer(handle, req, timeout_ms=timeout_ms)
        if resp and len(resp) >= 7 and resp[2] not in HIDPP_ERROR_TAGS and resp[4] != 0:
            return resp[4], resp[6]
        if attempt + 1 < retries:
            time.sleep(0.05)
    return None


def _hidpp_get_device_name(handle: int, dev_idx: int, timeout_ms: int = 500) -> str:
    feat = _hidpp_get_feature(handle, dev_idx, HIDPP_FEAT_DEVICE_NAME, timeout_ms=timeout_ms, retries=1)
    if not feat:
        return f"Logitech HID++ Keyboard (idx={dev_idx})"
    feat_idx, _ = feat
    d = _hidpp_xfer(
        handle, bytes([HIDPP_LONG_REPORT_ID, dev_idx, feat_idx, 0x00 | HIDPP_SW_ID]), timeout_ms
    )
    if not d or d[2] in HIDPP_ERROR_TAGS or len(d) < 5:
        return f"Logitech HID++ Keyboard (idx={dev_idx})"
    nlen = d[4]
    chars = bytearray()
    while len(chars) < nlen:
        d2 = _hidpp_xfer(
            handle,
            bytes([HIDPP_LONG_REPORT_ID, dev_idx, feat_idx, 0x10 | HIDPP_SW_ID, len(chars)]),
            timeout_ms,
        )
        if not d2 or d2[2] in HIDPP_ERROR_TAGS:
            break
        chunk = d2[4 : 4 + min(16, nlen - len(chars))]
        if not chunk:
            break
        chars.extend(chunk)
    return chars.decode("utf-8", errors="replace").strip() or f"Logitech HID++ Keyboard (idx={dev_idx})"


def parse_backlight2_config(resp: bytes, max_level: int = 7) -> HidppBacklightState:
    """Unpack HID++ 2.0 0x1982 fn0 (getBacklightConfig) 20-byte response."""
    if len(resp) < 16:
        raise ValueError(f"Expected >=16-byte BACKLIGHT2 response, got {len(resp)}")
    enabled, options, supported, _effects, level, dho, dhi, dpow = struct.unpack(
        "<BBBHBHHH", resp[4:16]
    )
    return HidppBacklightState(
        enabled=enabled,
        options=options,
        mode=(options >> 3) & 0x03,
        flags=options & 0x07,
        level=level,
        max_level=max_level,
        perm_supported=bool(supported & 0x20),
        dho=dho,
        dhi=dhi,
        dpow=dpow,
    )


def pack_backlight2_config(
    state: HidppBacklightState,
    enabled: int,
    mode: int,
    level: int,
    *,
    effect: int = 0xFF,
    flags: int | None = None,
) -> bytes:
    """Pack HID++ 2.0 0x1982 fn1 (setBacklightConfig) 10-byte parameter payload."""
    eff_flags = state.flags if flags is None else (flags & 0x07)
    opts = eff_flags | ((mode & 0x03) << 3)
    lvl = level if mode == 3 else 0
    return struct.pack(
        "<BBBBHHH",
        enabled & 0xFF,
        opts & 0xFF,
        effect & 0xFF,
        lvl & 0xFF,
        state.dho,
        state.dhi,
        state.dpow,
    )


class LogitechHidppBackend(KeyboardBackend):
    """Controls Logitech HID++ 2.0 backlit keyboards exposing feature 0x1982 (BACKLIGHT2)."""

    name = "logitech-hidpp"
    is_fallback = False

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._targets: dict[str, HidppTarget] = {}
        self._handles: dict[str, int] = {}
        self._snapshots: dict[str, HidppBacklightState] = {}

    def discover(self) -> list[KeyboardDevice]:
        if not hid_win32.IS_WINDOWS:
            return []

        candidates: list[hid_win32.HidDeviceInfo] = []
        for info in hid_win32.enumerate_hid(vid_filter=LOGITECH_VID):
            is_ble = (
                info.usage_page == 0xFF43
                and info.usage == 0x0202
                and info.out_len == HIDPP_LONG_LEN
            )
            is_receiver = (
                info.usage_page == 0xFF00
                and info.usage == 0x0002
                and info.out_len == HIDPP_LONG_LEN
                and info.pid in (PID_UNIFYING, PID_BOLT)
            )
            if is_ble or is_receiver:
                candidates.append(info)

        found_targets: list[HidppTarget] = []
        seen: set[tuple[str, int]] = set()
        probe_lock = threading.Lock()

        def _probe_iface(info: hid_win32.HidDeviceInfo) -> None:
            is_ble = info.usage_page == 0xFF43
            indices = [0xFF] if is_ble else [1, 2, 3, 4, 5, 6]
            timeout_ms = BLE_WAKEUP_TIMEOUT_MS if is_ble else RECEIVER_PROBE_TIMEOUT_MS
            retries = BLE_WAKEUP_RETRIES if is_ble else 1

            h = hid_win32.open_hid(info.path, overlapped=True)
            if h is None:
                return
            try:
                for dev_idx in indices:
                    feat = _hidpp_get_feature(
                        h, dev_idx, HIDPP_FEAT_BACKLIGHT2, timeout_ms=timeout_ms, retries=retries
                    )
                    if feat is None:
                        continue
                    feat_idx, feat_ver = feat
                    name = _hidpp_get_device_name(h, dev_idx, timeout_ms=500)
                    key = (info.path.lower(), dev_idx)
                    with probe_lock:
                        if key not in seen:
                            seen.add(key)
                            found_targets.append(
                                HidppTarget(
                                    info=info,
                                    dev_idx=dev_idx,
                                    feat_idx=feat_idx,
                                    feat_ver=feat_ver,
                                    name=name,
                                )
                            )
            finally:
                hid_win32.close_hid(h)

        threads = [threading.Thread(target=_probe_iface, args=(c,), daemon=True) for c in candidates]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        devices: list[KeyboardDevice] = []
        for target in found_targets:
            dev_id = f"{target.info.path}#idx={target.dev_idx}"
            with self._lock:
                self._targets[dev_id] = target
            devices.append(
                KeyboardDevice(
                    backend=self.name,
                    id=dev_id,
                    name=target.name,
                    supports_brightness=True,
                    is_fallback=False,
                )
            )
        return devices

    def _get_target_and_handle(self, device: KeyboardDevice) -> tuple[HidppTarget, int]:
        with self._lock:
            target = self._targets.get(device.id)
            if target is None:
                raise RuntimeError(f"Unknown HID++ device id: {device.id}")
            handle = self._handles.get(device.id)
            if handle is not None:
                return target, handle

        handle = hid_win32.open_hid(target.info.path, overlapped=True)
        if handle is None:
            raise RuntimeError(f"Failed to open HID++ interface for {target.name}")
        with self._lock:
            self._handles[device.id] = handle
        return target, handle

    def _write_config(
        self,
        target: HidppTarget,
        handle: int,
        state: HidppBacklightState,
        enabled: int,
        mode: int,
        level: int,
        *,
        effect: int = BACKLIGHT_EFFECT_UNCHANGED,
        flags: int | None = None,
    ) -> None:
        payload = pack_backlight2_config(
            state, enabled=enabled, mode=mode, level=level, effect=effect, flags=flags
        )
        req = bytes([HIDPP_LONG_REPORT_ID, target.dev_idx, target.feat_idx, 0x10 | HIDPP_SW_ID]) + payload
        resp = _hidpp_xfer(handle, req, timeout_ms=600)
        if not resp or resp[2] in HIDPP_ERROR_TAGS:
            raise RuntimeError(
                f"{target.name}: setBacklightConfig(en={enabled}, mode={mode}, lvl={level}) failed: {resp!r}"
            )

    def snapshot(self, device: KeyboardDevice) -> HidppBacklightState:
        target, handle = self._get_target_and_handle(device)
        cfg_resp = _hidpp_xfer(
            handle,
            bytes([HIDPP_LONG_REPORT_ID, target.dev_idx, target.feat_idx, 0x00 | HIDPP_SW_ID]),
            timeout_ms=1200,
        )
        if not cfg_resp or cfg_resp[2] in HIDPP_ERROR_TAGS or len(cfg_resp) < 16:
            raise RuntimeError(f"{target.name}: getBacklightConfig (fn0) failed: {cfg_resp!r}")

        max_level = 7
        info_resp = _hidpp_xfer(
            handle,
            bytes([HIDPP_LONG_REPORT_ID, target.dev_idx, target.feat_idx, 0x20 | HIDPP_SW_ID]),
            timeout_ms=500,
        )
        if info_resp and info_resp[2] not in HIDPP_ERROR_TAGS and len(info_resp) >= 6 and info_resp[4] > 0:
            max_level = info_resp[4] - 1

        state = parse_backlight2_config(cfg_resp, max_level=max_level)
        with self._lock:
            self._snapshots[device.id] = state
        LOG.debug(
            "%s: snapshot enabled=%d mode=%d level=%d max=%d perm=%s dho=%d dhi=%d dpow=%d",
            target.name,
            state.enabled,
            state.mode,
            state.level,
            state.max_level,
            state.perm_supported,
            state.dho,
            state.dhi,
            state.dpow,
        )
        return state

    def set_level(self, device: KeyboardDevice, on: bool, level: float | None = None) -> None:
        target, handle = self._get_target_and_handle(device)
        with self._lock:
            state = self._snapshots.get(device.id)
        if state is None:
            state = self.snapshot(device)

        flicker_mode = 3 if state.perm_supported else state.mode
        # Keep enabled=1, preserve state.flags (WOW wake bit), and pass effect=0xFF (unchanged).
        # Pulse between dimmest non-zero level (1) and max_level so we NEVER extinguish the
        # proximity/wake timer (sending enabled=0, level=0, or effect=0x01 can leave battery-
        # powered MX Keys S dark until hands return).
        if not on:
            dim_level = 1 if state.max_level >= 1 else 0
            self._write_config(
                target,
                handle,
                state,
                enabled=1,
                mode=flicker_mode,
                level=dim_level,
                effect=BACKLIGHT_EFFECT_UNCHANGED,
                flags=state.flags,
            )
            return

        if level is None:
            hw_level = state.max_level
        else:
            clamped = max(0.0, min(1.0, float(level)))
            hw_level = max(1, round(clamped * state.max_level)) if state.max_level >= 1 else 0
        self._write_config(
            target,
            handle,
            state,
            enabled=1,
            mode=flicker_mode,
            level=hw_level,
            effect=BACKLIGHT_EFFECT_UNCHANGED,
            flags=state.flags,
        )

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        if not isinstance(state, HidppBacklightState):
            return
        target, handle = self._get_target_and_handle(device)
        self._write_config(
            target,
            handle,
            state,
            enabled=state.enabled,
            mode=state.mode,
            level=state.level,
            effect=BACKLIGHT_EFFECT_UNCHANGED,
            flags=state.flags,
        )
        LOG.debug(
            "%s: restored enabled=%d mode=%d level=%d",
            target.name,
            state.enabled,
            state.mode,
            state.level,
        )

    def close(self) -> None:
        with self._lock:
            handles = list(self._handles.values())
            self._handles.clear()
            self._snapshots.clear()
        for h in handles:
            hid_win32.close_hid(h)
