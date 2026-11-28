"""kbd-flash-notify: Universal zero-dependency keyboard backlight flasher."""

from __future__ import annotations

from kbd_flash_notify.backends.base import (
    DeviceFlickerResult,
    FlickerSummary,
    KeyboardBackend,
    KeyboardDevice,
)
from kbd_flash_notify.engine import discover_all, flicker_all

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "DeviceFlickerResult",
    "FlickerSummary",
    "KeyboardBackend",
    "KeyboardDevice",
    "discover_all",
    "flicker_all",
]
