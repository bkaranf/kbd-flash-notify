"""Razer Chroma REST API backend (http://localhost:54235/razer/chromasdk).

Uses stdlib ``urllib.request`` only. Deleting the Chroma session in ``restore``
automatically returns the keyboard to the user's active Razer Synapse profile.
"""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
from typing import Any

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

RAZER_BASE_URL = "http://localhost:54235/razer/chromasdk"
RAZER_TIMEOUT = 0.3


def _rgb_to_bgr_int(r: int, g: int, b: int) -> int:
    """Convert 8-bit RGB to Razer Chroma's 0x00BBGGRR integer format."""
    return ((b & 0xFF) << 16) | ((g & 0xFF) << 8) | (r & 0xFF)


class RazerChromaBackend(KeyboardBackend):
    """Controls Razer keyboards when Razer Synapse Chroma Connect is active."""

    name = "razer-chroma"
    is_fallback = False

    def __init__(
        self,
        base_url: str = RAZER_BASE_URL,
        timeout: float = RAZER_TIMEOUT,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session_uri: str | None = None

    def _http_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {}

    def discover(self) -> list[KeyboardDevice]:
        try:
            info = self._http_json("GET", self.base_url)
            if isinstance(info, dict) and ("version" in info or "core" in info):
                return [
                    KeyboardDevice(
                        backend=self.name,
                        id="razer:keyboard",
                        name="Razer Chroma Keyboard",
                        supports_brightness=True,
                        is_fallback=False,
                    )
                ]
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
            logger.debug("Razer Chroma SDK not reachable (%s)", exc)
        return []

    def snapshot(self, device: KeyboardDevice) -> dict[str, Any]:
        init_payload = {
            "title": "kbd-flash-notify",
            "description": "Keyboard flash notification utility",
            "author": {
                "name": "kbd-flash-notify",
                "contact": "https://github.com/bkaranf/kbd-flash-notify",
            },
            "device_supported": ["keyboard"],
            "category": "application",
        }
        res = self._http_json("POST", self.base_url, init_payload)
        uri = res.get("uri")
        if not uri:
            raise RuntimeError(f"Razer Chroma session init failed: {res}")
        self._session_uri = str(uri).rstrip("/")
        return {"uri": self._session_uri, "sessionid": res.get("sessionid")}

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        if not self._session_uri:
            return
        if on:
            brightness = 1.0 if level is None else max(0.0, min(1.0, float(level)))
            val = int(round(brightness * 255))
            color = _rgb_to_bgr_int(val, val, val)
        else:
            color = 0
        body = {"effect": "CHROMA_STATIC", "param": {"color": color}}
        self._http_json("PUT", f"{self._session_uri}/keyboard", body)

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        uri = None
        if isinstance(state, dict):
            uri = state.get("uri")
        uri = uri or self._session_uri
        if not uri:
            return
        try:
            self._http_json("DELETE", str(uri))
        finally:
            self._session_uri = None

    def close(self) -> None:
        if self._session_uri:
            try:
                self._http_json("DELETE", self._session_uri)
            except Exception:
                pass
            self._session_uri = None
