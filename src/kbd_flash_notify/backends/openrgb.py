"""Clean-room MIT OpenRGB SDK TCP client backend (127.0.0.1:6742).

Speaks the binary OpenRGB SDK wire protocol directly over stdlib ``socket``
with zero third-party or GPL dependencies.
"""

from __future__ import annotations

import logging
import socket
import struct
from dataclasses import dataclass
from typing import Any

from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice

logger = logging.getLogger(__name__)

OPENRGB_MAGIC = b"ORGB"
OPENRGB_DEFAULT_HOST = "127.0.0.1"
OPENRGB_DEFAULT_PORT = 6742
OPENRGB_CONNECT_TIMEOUT = 0.3

# Packet IDs (OpenRGB Network Protocol)
PKT_REQUEST_CONTROLLER_COUNT = 0
PKT_REQUEST_CONTROLLER_DATA = 1
PKT_REQUEST_PROTOCOL_VERSION = 40
PKT_SET_CLIENT_NAME = 50
PKT_UPDATE_LEDS = 1050

# Device types (RGBController.h)
DEVICE_TYPE_KEYBOARD = 3

HEADER_STRUCT = struct.Struct("<4sIII")


def pack_packet(dev_id: int, pkt_id: int, payload: bytes = b"") -> bytes:
    """Pack an OpenRGB SDK packet with its 16-byte little-endian header."""
    return HEADER_STRUCT.pack(OPENRGB_MAGIC, dev_id, pkt_id, len(payload)) + payload


def unpack_header(data: bytes) -> tuple[bytes, int, int, int]:
    """Unpack a 16-byte OpenRGB SDK packet header."""
    if len(data) != HEADER_STRUCT.size:
        raise ValueError(f"Expected {HEADER_STRUCT.size} header bytes, got {len(data)}")
    magic, dev_id, pkt_id, pkt_size = HEADER_STRUCT.unpack(data)
    if magic != OPENRGB_MAGIC:
        raise ValueError(f"Invalid OpenRGB magic: {magic!r}")
    return magic, dev_id, pkt_id, pkt_size


def pack_update_leds_payload(colors: list[tuple[int, int, int]]) -> bytes:
    """Build payload for ``PKT_UPDATE_LEDS``: uint32 size + uint16 count + RGB0."""
    body = bytearray()
    body += struct.pack("<H", len(colors))
    for r, g, b in colors:
        body += struct.pack("<BBBB", r & 0xFF, g & 0xFF, b & 0xFF, 0)
    total_size = 4 + len(body)
    return struct.pack("<I", total_size) + bytes(body)


def _read_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("OpenRGB server closed connection unexpectedly")
        buf.extend(chunk)
    return bytes(buf)


def _read_string(buf: bytes, offset: int) -> tuple[str, int]:
    (length,) = struct.unpack_from("<H", buf, offset)
    offset += 2
    raw = buf[offset : offset + length]
    offset += length
    return raw.rstrip(b"\x00").decode("utf-8", errors="replace"), offset


@dataclass
class _OpenRGBControllerInfo:
    dev_id: int
    device_type: int
    name: str
    colors: list[tuple[int, int, int]]


def parse_controller_data(
    dev_id: int, data: bytes, protocol_version: int = 3
) -> _OpenRGBControllerInfo:
    """Parse ``PKT_REQUEST_CONTROLLER_DATA`` payload enough to extract type, name, and colors."""
    offset = 0
    if len(data) < 8:
        raise ValueError("Controller data payload too short")

    _data_size, device_type = struct.unpack_from("<Ii", data, offset)
    offset += 8

    name, offset = _read_string(data, offset)
    if protocol_version >= 1:
        _vendor, offset = _read_string(data, offset)
    _description, offset = _read_string(data, offset)
    _version, offset = _read_string(data, offset)
    _serial, offset = _read_string(data, offset)
    _location, offset = _read_string(data, offset)

    # Modes
    (num_modes, _active_mode) = struct.unpack_from("<Hi", data, offset)
    offset += 6
    for _ in range(num_modes):
        _m_name, offset = _read_string(data, offset)
        # value, flags, speed_min, speed_max, [brightness_min, brightness_max if v>=3],
        # colors_min, colors_max, speed, [brightness if v>=3], direction, color_mode
        if protocol_version >= 3:
            offset += 11 * 4
        else:
            offset += 8 * 4
        (num_mode_colors,) = struct.unpack_from("<H", data, offset)
        offset += 2 + num_mode_colors * 4

    # Zones
    (num_zones,) = struct.unpack_from("<H", data, offset)
    offset += 2
    for _ in range(num_zones):
        _z_name, offset = _read_string(data, offset)
        # type, leds_min, leds_max, leds_count, matrix_len
        _z_type, _lmin, _lmax, _lcnt, matrix_len = struct.unpack_from("<iIIIH", data, offset)
        offset += 18 + matrix_len
        if protocol_version >= 4:
            (num_segments,) = struct.unpack_from("<H", data, offset)
            offset += 2
            for _ in range(num_segments):
                _s_name, offset = _read_string(data, offset)
                offset += 12  # type, start_idx, leds_count
            # flags (uint32) in v4? Some builds omit; guard via bounds.

    # LEDs
    (num_leds,) = struct.unpack_from("<H", data, offset)
    offset += 2
    for _ in range(num_leds):
        _l_name, offset = _read_string(data, offset)
        offset += 4  # value

    # Colors
    (num_colors,) = struct.unpack_from("<H", data, offset)
    offset += 2
    colors: list[tuple[int, int, int]] = []
    for _ in range(num_colors):
        r, g, b, _ = struct.unpack_from("<BBBB", data, offset)
        offset += 4
        colors.append((r, g, b))

    return _OpenRGBControllerInfo(
        dev_id=dev_id,
        device_type=device_type,
        name=name or f"OpenRGB Keyboard #{dev_id}",
        colors=colors,
    )


class OpenRGBBackend(KeyboardBackend):
    """Controls keyboards exposed by a local OpenRGB SDK server."""

    name = "openrgb"
    is_fallback = False

    def __init__(
        self,
        host: str = OPENRGB_DEFAULT_HOST,
        port: int = OPENRGB_DEFAULT_PORT,
        timeout: float = OPENRGB_CONNECT_TIMEOUT,
    ) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock: socket.socket | None = None
        self._protocol_version: int = 3
        self._controllers: dict[str, _OpenRGBControllerInfo] = {}

    def _connect(self) -> socket.socket:
        if self._sock is not None:
            return self._sock
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        sock.settimeout(max(self.timeout, 1.0))

        # Negotiate protocol version (request v3 for wide compatibility)
        try:
            sock.sendall(
                pack_packet(0, PKT_REQUEST_PROTOCOL_VERSION, struct.pack("<I", 3))
            )
            _, _, _, size = unpack_header(_read_exact(sock, HEADER_STRUCT.size))
            payload = _read_exact(sock, size)
            if len(payload) >= 4:
                (server_ver,) = struct.unpack("<I", payload[:4])
                self._protocol_version = min(server_ver, 3)
        except Exception:
            self._protocol_version = 0

        # Identify client
        client_name = b"kbd-flash-notify\x00"
        sock.sendall(pack_packet(0, PKT_SET_CLIENT_NAME, client_name))
        self._sock = sock
        return sock

    def _request_controller(self, sock: socket.socket, dev_id: int) -> _OpenRGBControllerInfo:
        payload = struct.pack("<I", self._protocol_version)
        sock.sendall(pack_packet(dev_id, PKT_REQUEST_CONTROLLER_DATA, payload))
        _, _, _, size = unpack_header(_read_exact(sock, HEADER_STRUCT.size))
        data = _read_exact(sock, size)
        return parse_controller_data(dev_id, data, protocol_version=self._protocol_version)

    def discover(self) -> list[KeyboardDevice]:
        devices: list[KeyboardDevice] = []
        self._controllers.clear()
        try:
            sock = self._connect()
            sock.sendall(pack_packet(0, PKT_REQUEST_CONTROLLER_COUNT))
            _, _, _, size = unpack_header(_read_exact(sock, HEADER_STRUCT.size))
            payload = _read_exact(sock, size)
            if len(payload) < 4:
                return []
            (count,) = struct.unpack("<I", payload[:4])
            for dev_id in range(count):
                try:
                    info = self._request_controller(sock, dev_id)
                except Exception as exc:
                    logger.debug("OpenRGB skip controller %d: %s", dev_id, exc)
                    continue
                if info.device_type == DEVICE_TYPE_KEYBOARD and info.colors:
                    key = f"openrgb:{dev_id}"
                    self._controllers[key] = info
                    devices.append(
                        KeyboardDevice(
                            backend=self.name,
                            id=key,
                            name=info.name,
                            supports_brightness=True,
                            is_fallback=False,
                        )
                    )
        except OSError as exc:
            logger.debug("OpenRGB server not reachable at %s:%d (%s)", self.host, self.port, exc)
            self.close()
        except Exception as exc:
            logger.debug("OpenRGB discovery error: %s", exc)
            self.close()
        return devices

    def snapshot(self, device: KeyboardDevice) -> list[tuple[int, int, int]]:
        info = self._controllers.get(device.id)
        if info is None:
            return []
        try:
            sock = self._connect()
            fresh = self._request_controller(sock, info.dev_id)
            self._controllers[device.id] = fresh
            return list(fresh.colors)
        except Exception:
            return list(info.colors)

    def set_level(
        self,
        device: KeyboardDevice,
        on: bool,
        level: float | None = None,
    ) -> None:
        info = self._controllers.get(device.id)
        if info is None:
            return
        sock = self._connect()
        if on:
            brightness = 1.0 if level is None else max(0.0, min(1.0, float(level)))
            val = int(round(brightness * 255))
            colors = [(val, val, val)] * len(info.colors)
        else:
            colors = [(0, 0, 0)] * len(info.colors)
        payload = pack_update_leds_payload(colors)
        sock.sendall(pack_packet(info.dev_id, PKT_UPDATE_LEDS, payload))

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        info = self._controllers.get(device.id)
        if info is None or not isinstance(state, list) or not state:
            return
        sock = self._connect()
        payload = pack_update_leds_payload(state)
        sock.sendall(pack_packet(info.dev_id, PKT_UPDATE_LEDS, payload))

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
