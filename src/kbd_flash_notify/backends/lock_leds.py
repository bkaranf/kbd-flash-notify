"""Universal Scroll Lock LED fallback backend (works on any keyboard).

On Windows, uses Win32 ``GetKeyState`` + ``SendInput`` via ``ctypes`` (no admin
privileges required) and guarantees the exact original Scroll Lock toggle state
is restored in ``restore()``.
"""

from __future__ import annotations

import ctypes
import logging
import sys
from ctypes import wintypes
from typing import Any, Callable

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

VK_SCROLL = 0x91
INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002


def _win32_get_scroll_lock_state() -> bool:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.GetKeyState.argtypes = [ctypes.c_int]
    user32.GetKeyState.restype = wintypes.SHORT
    return bool(user32.GetKeyState(VK_SCROLL) & 0x0001)


def _win32_toggle_scroll_lock() -> None:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("ki", KEYBDINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("_u",)
        _fields_ = [("type", wintypes.DWORD), ("_u", _INPUT_UNION)]

    inputs = (INPUT * 2)(
        INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=VK_SCROLL, wScan=0, dwFlags=0, time=0, dwExtraInfo=0)),
        INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(wVk=VK_SCROLL, wScan=0, dwFlags=KEYEVENTF_KEYUP, time=0, dwExtraInfo=0)),
    )
    sent = user32.SendInput(2, ctypes.byref(inputs), ctypes.sizeof(INPUT))
    if sent != 2:
        raise OSError(f"SendInput failed toggling Scroll Lock (sent={sent})")


class LockLedsBackend(KeyboardBackend):
    """Fallback backend that blinks the Scroll Lock indicator LED."""

    name = "lock-leds"
    is_fallback = True

    def __init__(
        self,
        get_state_fn: Callable[[], bool] | None = None,
        toggle_fn: Callable[[], None] | None = None,
        platform_override: str | None = None,
    ) -> None:
        self._platform = platform_override or sys.platform
        self._get_state = get_state_fn or _win32_get_scroll_lock_state
        self._toggle = toggle_fn or _win32_toggle_scroll_lock

    def discover(self) -> list[KeyboardDevice]:
        if self._platform != "win32":
            return []
        return [
            KeyboardDevice(
                backend=self.name,
                id="lock-leds:scroll-lock",
                name="System Keyboard Scroll Lock LED (Fallback)",
                supports_brightness=False,
                is_fallback=True,
            )
        ]

    def snapshot(self, device: KeyboardDevice) -> bool:
        return bool(self._get_state())

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        current = bool(self._get_state())
        if current != bool(on):
            self._toggle()

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        if state is None:
            return
        desired = bool(state)
        current = bool(self._get_state())
        if current != desired:
            self._toggle()
