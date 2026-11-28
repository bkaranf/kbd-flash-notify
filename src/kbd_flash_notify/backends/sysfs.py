"""Linux sysfs keyboard backlight backend (/sys/class/leds/*kbd_backlight*)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

DEFAULT_SYSFS_LEDS_DIR = Path("/sys/class/leds")


class SysfsBacklightBackend(KeyboardBackend):
    """Controls laptop/HID keyboard backlights exposed via Linux sysfs."""

    name = "sysfs"
    is_fallback = False

    def __init__(self, leds_dir: Path = DEFAULT_SYSFS_LEDS_DIR) -> None:
        self.leds_dir = Path(leds_dir)
        self._paths: dict[str, tuple[Path, int]] = {}

    def discover(self) -> list[KeyboardDevice]:
        self._paths.clear()
        if not self.leds_dir.is_dir():
            return []

        devices: list[KeyboardDevice] = []
        try:
            for entry in sorted(self.leds_dir.glob("*kbd_backlight*")):
                brightness_file = entry / "brightness"
                max_file = entry / "max_brightness"
                if not brightness_file.is_file():
                    continue
                try:
                    max_val = int(max_file.read_text(encoding="utf-8").strip()) if max_file.is_file() else 1
                except ValueError:
                    max_val = 1
                max_val = max(1, max_val)
                dev_id = f"sysfs:{entry.name}"
                self._paths[dev_id] = (brightness_file, max_val)
                devices.append(
                    KeyboardDevice(
                        backend=self.name,
                        id=dev_id,
                        name=f"Sysfs Keyboard Backlight ({entry.name})",
                        supports_brightness=max_val > 1,
                        is_fallback=False,
                    )
                )
        except OSError as exc:
            logger.debug("Sysfs backlight discovery failed: %s", exc)
        return devices

    def snapshot(self, device: KeyboardDevice) -> int:
        entry = self._paths.get(device.id)
        if entry is None:
            return 0
        brightness_file, _ = entry
        return int(brightness_file.read_text(encoding="utf-8").strip())

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        entry = self._paths.get(device.id)
        if entry is None:
            return
        brightness_file, max_val = entry
        if on:
            frac = 1.0 if level is None else max(0.0, min(1.0, float(level)))
            target = max(1, int(round(frac * max_val))) if frac > 0 else 0
        else:
            target = 0
        brightness_file.write_text(f"{target}\n", encoding="utf-8")

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        entry = self._paths.get(device.id)
        if entry is None or state is None:
            return
        brightness_file, _ = entry
        brightness_file.write_text(f"{int(state)}\n", encoding="utf-8")
