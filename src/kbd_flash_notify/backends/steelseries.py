"""SteelSeries GameSense local REST backend.

Discovers the dynamic local HTTP server from SteelSeries Engine/GG
``coreProps.json``, registers a temporary event, flashes keyboard illumination,
and removes the game registration in ``restore`` to restore normal lighting.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

GAMESENSE_GAME_ID = "KBD_FLASH_NOTIFY"
GAMESENSE_EVENT_ID = "FLASH"
GAMESENSE_TIMEOUT = 0.3


def default_core_props_path() -> Path:
    if sys.platform == "win32":
        program_data = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        return Path(program_data) / "SteelSeries" / "SteelSeries Engine 3" / "coreProps.json"
    if sys.platform == "darwin":
        return Path(
            "/Library/Application Support/SteelSeries/SteelSeries Engine 3/coreProps.json"
        )
    return Path("/etc/steelseries-engine-3/coreProps.json")


class SteelSeriesGameSenseBackend(KeyboardBackend):
    """Controls SteelSeries keyboards via the local GameSense HTTP API."""

    name = "steelseries"
    is_fallback = False

    def __init__(
        self,
        core_props_path: Path | None = None,
        timeout: float = GAMESENSE_TIMEOUT,
    ) -> None:
        self.core_props_path = core_props_path or default_core_props_path()
        self.timeout = timeout
        self._base_url: str | None = None
        self._registered: bool = False

    def _read_base_url(self) -> str | None:
        try:
            if not self.core_props_path.is_file():
                return None
            data = json.loads(self.core_props_path.read_text(encoding="utf-8"))
            addr = data.get("address")
            if not addr:
                return None
            return f"http://{addr}".rstrip("/")
        except Exception as exc:
            logger.debug("Could not read SteelSeries coreProps.json: %s", exc)
            return None

    def _post_json(self, endpoint: str, payload: dict[str, Any]) -> None:
        if not self._base_url:
            raise RuntimeError("SteelSeries GameSense base URL not initialized")
        url = f"{self._base_url}{endpoint}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            resp.read()

    def discover(self) -> list[KeyboardDevice]:
        base_url = self._read_base_url()
        if not base_url:
            return []
        self._base_url = base_url
        # Quick liveness check via game_heartbeat (returns 200 or 400 when daemon is alive)
        try:
            req = urllib.request.Request(
                f"{base_url}/game_heartbeat",
                data=json.dumps({"game": GAMESENSE_GAME_ID}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                resp.read()
        except urllib.error.HTTPError:
            # An HTTP response (e.g. 400 unregistered game) proves the daemon is running.
            pass
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            logger.debug("SteelSeries GameSense daemon not responding (%s)", exc)
            self._base_url = None
            return []

        return [
            KeyboardDevice(
                backend=self.name,
                id="steelseries:keyboard",
                name="SteelSeries GameSense Keyboard",
                supports_brightness=True,
                is_fallback=False,
            )
        ]

    def snapshot(self, device: KeyboardDevice) -> dict[str, Any]:
        self._post_json(
            "/game_metadata",
            {
                "game": GAMESENSE_GAME_ID,
                "game_display_name": "kbd-flash-notify",
                "developer": "kbd-flash-notify",
            },
        )
        self._post_json(
            "/bind_game_event",
            {
                "game": GAMESENSE_GAME_ID,
                "event": GAMESENSE_EVENT_ID,
                "min_value": 0,
                "max_value": 100,
                "handlers": [
                    {
                        "device-type": "keyboard",
                        "zone": "all",
                        "mode": "color",
                        "color": {
                            "gradient": {
                                "zero": {"red": 0, "green": 0, "blue": 0},
                                "hundred": {"red": 255, "green": 255, "blue": 255},
                            }
                        },
                    }
                ],
            },
        )
        self._registered = True
        return {"game": GAMESENSE_GAME_ID}

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        if not self._registered:
            return
        if on:
            brightness = 1.0 if level is None else max(0.0, min(1.0, float(level)))
            value = int(round(brightness * 100))
        else:
            value = 0
        self._post_json(
            "/game_event",
            {
                "game": GAMESENSE_GAME_ID,
                "event": GAMESENSE_EVENT_ID,
                "data": {"value": value},
            },
        )

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        if not self._base_url:
            return
        try:
            self._post_json("/remove_game", {"game": GAMESENSE_GAME_ID})
        finally:
            self._registered = False

    def close(self) -> None:
        if self._registered and self._base_url:
            try:
                self._post_json("/remove_game", {"game": GAMESENSE_GAME_ID})
            except Exception:
                pass
            self._registered = False
