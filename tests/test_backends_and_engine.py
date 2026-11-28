"""Unit tests for kbd-flash-notify core engine, CLI, and non-Logitech backends."""

from __future__ import annotations

import io
import json
import socket
import struct
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from typing import Any
from unittest import mock

# Ensure src/ is importable when running unittest directly without editable install
SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from kbd_flash_notify import cli
from kbd_flash_notify.backends.base import KeyboardBackend, KeyboardDevice
from kbd_flash_notify.backends.lock_leds import LockLedsBackend
from kbd_flash_notify.backends.openrgb import (
    DEVICE_TYPE_KEYBOARD,
    HEADER_STRUCT,
    OPENRGB_MAGIC,
    PKT_REQUEST_CONTROLLER_COUNT,
    PKT_REQUEST_CONTROLLER_DATA,
    PKT_REQUEST_PROTOCOL_VERSION,
    PKT_SET_CLIENT_NAME,
    PKT_UPDATE_LEDS,
    OpenRGBBackend,
    pack_packet,
    pack_update_leds_payload,
    parse_controller_data,
    unpack_header,
)
from kbd_flash_notify.backends.qmk_via import (
    QMK_PACKET_SIZE,
    VIA_CMD_LIGHTING_GET_VALUE,
    VIA_CMD_LIGHTING_SET_VALUE,
    QmkViaBackend,
    _ViaDeviceInfo,
    build_via_get_brightness,
    build_via_set_brightness,
    parse_via_brightness_response,
)
from kbd_flash_notify.backends.razer_chroma import RazerChromaBackend, _rgb_to_bgr_int
from kbd_flash_notify.backends.steelseries import (
    GAMESENSE_EVENT_ID,
    GAMESENSE_GAME_ID,
    SteelSeriesGameSenseBackend,
)
from kbd_flash_notify.backends.sysfs import SysfsBacklightBackend
from kbd_flash_notify.engine import (
    CrossProcessMutex,
    _tick_delta_ms,
    discover_all,
    flicker_all,
)


class _FakeBackend(KeyboardBackend):
    def __init__(
        self,
        name: str,
        devices: list[KeyboardDevice],
        *,
        is_fallback: bool = False,
        fail_on_step: int | None = None,
    ) -> None:
        self.name = name
        self.is_fallback = is_fallback
        self._devices = devices
        self._fail_on_step = fail_on_step
        self.events: list[tuple[str, str, Any]] = []
        self._step = 0
        self.closed = False

    def discover(self) -> list[KeyboardDevice]:
        return list(self._devices)

    def snapshot(self, device: KeyboardDevice) -> Any:
        self.events.append(("snapshot", device.id, None))
        return {"saved": f"state-{device.id}"}

    def set_level(
        self, device: KeyboardDevice, on: bool, level: float | None = None
    ) -> None:
        self._step += 1
        self.events.append(("set_level", device.id, on))
        if self._fail_on_step is not None and self._step == self._fail_on_step:
            raise RuntimeError("simulated HID write error")

    def restore(self, device: KeyboardDevice, state: Any) -> None:
        self.events.append(("restore", device.id, state))

    def close(self) -> None:
        self.closed = True


class _BusyMutex(CrossProcessMutex):
    def acquire(self) -> bool:
        return False

    def release(self) -> None:
        return None


class _AllowMutex(CrossProcessMutex):
    def __init__(self) -> None:
        super().__init__()
        self.released = False

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        self.released = True


class TestEngine(unittest.TestCase):
    def test_flicker_all_syncs_multiple_keyboards_and_restores(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        d2 = KeyboardDevice(backend="fake-b", id="b:1", name="Board B")
        fb = KeyboardDevice(
            backend="lock-leds", id="lock:1", name="Fallback", is_fallback=True
        )
        b1 = _FakeBackend("fake-a", [d1])
        b2 = _FakeBackend("fake-b", [d2])
        b_fb = _FakeBackend("lock-leds", [fb], is_fallback=True)
        mtx = _AllowMutex()

        summary = flicker_all(
            cycles=3,
            on_ms=1,
            off_ms=1,
            extend_on_input=False,
            mutex=mtx,
            backend_instances=[b1, b2, b_fb],
        )

        self.assertFalse(summary.skipped_due_to_lock)
        self.assertEqual(summary.cycles, 3)
        self.assertEqual(len(summary.succeeded), 2)
        self.assertEqual(len(summary.failed), 0)
        self.assertTrue(mtx.released)

        # Fallback should NOT have been touched since primary keyboards existed
        self.assertEqual(b_fb.events, [])

        # Each primary board: snapshot + 3*(False, True) + restore
        for b, dev in ((b1, d1), (b2, d2)):
            self.assertEqual(b.events[0], ("snapshot", dev.id, None))
            set_ops = [e[2] for e in b.events if e[0] == "set_level"]
            self.assertEqual(set_ops, [False, True, False, True, False, True])
            self.assertEqual(b.events[-1], ("restore", dev.id, {"saved": f"state-{dev.id}"}))

    def test_automatic_fallback_when_no_backlit_keyboards(self) -> None:
        empty = _FakeBackend("fake-empty", [])
        fb_dev = KeyboardDevice(
            backend="lock-leds", id="lock:1", name="Scroll Lock", is_fallback=True
        )
        b_fb = _FakeBackend("lock-leds", [fb_dev], is_fallback=True)

        summary = flicker_all(
            cycles=2,
            on_ms=0,
            off_ms=0,
            extend_on_input=False,
            mutex=_AllowMutex(),
            backend_instances=[empty, b_fb],
        )

        self.assertEqual(len(summary.succeeded), 1)
        self.assertEqual(summary.succeeded[0].device.id, "lock:1")
        self.assertEqual(b_fb.events[-1][0], "restore")

    def test_include_lock_leds_runs_both_primary_and_fallback(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        fb_dev = KeyboardDevice(
            backend="lock-leds", id="lock:1", name="Scroll Lock", is_fallback=True
        )
        b1 = _FakeBackend("fake-a", [d1])
        b_fb = _FakeBackend("lock-leds", [fb_dev], is_fallback=True)

        summary = flicker_all(
            cycles=1,
            on_ms=0,
            off_ms=0,
            include_lock_leds=True,
            extend_on_input=False,
            mutex=_AllowMutex(),
            backend_instances=[b1, b_fb],
        )

        self.assertEqual(len(summary.succeeded), 2)

    def test_restore_called_even_when_set_level_raises(self) -> None:
        d1 = KeyboardDevice(backend="fake-err", id="err:1", name="Flaky Board")
        b1 = _FakeBackend("fake-err", [d1], fail_on_step=2)

        summary = flicker_all(
            cycles=3,
            on_ms=0,
            off_ms=0,
            extend_on_input=False,
            mutex=_AllowMutex(),
            backend_instances=[b1],
        )

        self.assertEqual(len(summary.failed), 1)
        self.assertTrue(summary.failed[0].restored)
        self.assertIn("simulated HID write error", summary.failed[0].error or "")
        self.assertEqual(b1.events[-1], ("restore", "err:1", {"saved": "state-err:1"}))

    def test_dry_run_does_not_mutate_lights(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        b1 = _FakeBackend("fake-a", [d1])

        summary = flicker_all(
            cycles=4,
            dry_run=True,
            mutex=_AllowMutex(),
            backend_instances=[b1],
        )

        self.assertEqual(len(summary.succeeded), 1)
        self.assertEqual(b1.events, [])

    def test_busy_mutex_skips_cleanly(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        b1 = _FakeBackend("fake-a", [d1])

        summary = flicker_all(
            cycles=4,
            mutex=_BusyMutex(),
            backend_instances=[b1],
        )

        self.assertTrue(summary.skipped_due_to_lock)
        self.assertEqual(summary.results, [])
        self.assertEqual(b1.events, [])

    def test_invalid_cycles_raises(self) -> None:
        with self.assertRaises(ValueError):
            flicker_all(cycles=0, mutex=_AllowMutex(), backend_instances=[])

    def test_typing_extension_no_input_runs_exact_cycles(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        b1 = _FakeBackend("fake-a", [d1])
        clock = {"now": 10_000}

        def now_fn() -> int:
            clock["now"] += 900
            return clock["now"]

        summary = flicker_all(
            cycles=4,
            on_ms=0,
            off_ms=0,
            extend_on_input=True,
            typing_grace_ms=2000,
            post_typing_cycles=3,
            max_duration_s=30.0,
            input_tick_fn=lambda: 5_000,  # constant: no new input during flicker
            now_tick_fn=now_fn,
            mutex=_AllowMutex(),
            backend_instances=[b1],
        )

        self.assertEqual(summary.cycles_completed, 4)
        self.assertFalse(summary.extended_for_input)
        self.assertEqual(len(summary.succeeded), 1)
        self.assertEqual(b1.events[-1][0], "restore")

    def test_typing_extension_extends_through_typing_grace_and_post_cycles(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        d2 = KeyboardDevice(backend="fake-b", id="b:1", name="Board B")
        b1 = _FakeBackend("fake-a", [d1])
        b2 = _FakeBackend("fake-b", [d2])

        # Advance virtual clock by 900ms on each cycle check.
        # Baseline input=1000. User types during cycles 1..3 (last_input=3000), then stops.
        # Cycle 4 ends at t=4600 (idle=1600 < 2000 -> grace, post_remaining=3) -> runs cycle 5
        # Cycle 5 ends at t=5500 (idle=2500 >= 2000 -> post #1, remaining=2) -> runs cycle 6
        # Cycle 6 ends at t=6400 (idle=3400 >= 2000 -> post #2, remaining=1) -> runs cycle 7
        # Cycle 7 ends at t=7300 (idle=4300 >= 2000 -> post #3, remaining=0) -> runs cycle 8
        # Cycle 8 ends at t=8200 (idle=5200 >= 2000 -> remaining=0 -> break!)
        # Total = 8 cycles (4 baseline + 1 grace + 3 post-typing).
        state = {"now": 1000, "last_input": 1000, "in_calls": 0}

        def input_fn() -> int:
            state["in_calls"] += 1
            if state["in_calls"] == 1:
                return 1000  # baseline
            # Advance virtual clock once per cycle (every input_fn call after baseline)
            state["now"] += 900
            if state["in_calls"] <= 4:
                state["last_input"] = 3000  # user typed up to t=3000
            return state["last_input"]

        summary = flicker_all(
            cycles=4,
            on_ms=0,
            off_ms=0,
            extend_on_input=True,
            typing_grace_ms=2000,
            post_typing_cycles=3,
            max_duration_s=30.0,
            input_tick_fn=input_fn,
            now_tick_fn=lambda: state["now"],
            mutex=_AllowMutex(),
            backend_instances=[b1, b2],
        )

        self.assertTrue(summary.extended_for_input)
        self.assertEqual(summary.cycles_completed, 8)
        self.assertEqual(len(summary.succeeded), 2)
        # Both boards ran the exact same 8 cycles (16 set_level calls) and restored
        for b in (b1, b2):
            set_ops = [e for e in b.events if e[0] == "set_level"]
            self.assertEqual(len(set_ops), 16)
            self.assertEqual(b.events[-1][0], "restore")

    def test_typing_extension_respects_max_duration_cap(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        b1 = _FakeBackend("fake-a", [d1])
        state = {"now": 1000, "calls": 0}

        def input_fn() -> int:
            state["calls"] += 1
            if state["calls"] == 1:
                return 1000
            state["now"] += 1000  # 1s per cycle, user keeps typing continuously
            return state["now"]

        summary = flicker_all(
            cycles=4,
            on_ms=0,
            off_ms=0,
            extend_on_input=True,
            typing_grace_ms=2000,
            post_typing_cycles=3,
            max_duration_s=6.0,
            input_tick_fn=input_fn,
            now_tick_fn=lambda: state["now"],
            mutex=_AllowMutex(),
            backend_instances=[b1],
        )

        self.assertTrue(summary.extended_for_input)
        self.assertEqual(summary.cycles_completed, 6)
        self.assertEqual(len(summary.succeeded), 1)
        self.assertTrue(summary.succeeded[0].restored)
        self.assertEqual(b1.events[-1][0], "restore")

    def test_extend_on_input_false_ignores_typing(self) -> None:
        d1 = KeyboardDevice(backend="fake-a", id="a:1", name="Board A")
        b1 = _FakeBackend("fake-a", [d1])
        ticks = {"t": 1000}

        def input_fn() -> int:
            ticks["t"] += 500
            return ticks["t"]

        summary = flicker_all(
            cycles=4,
            on_ms=0,
            off_ms=0,
            extend_on_input=False,
            input_tick_fn=input_fn,
            now_tick_fn=lambda: ticks["t"],
            mutex=_AllowMutex(),
            backend_instances=[b1],
        )

        self.assertEqual(summary.cycles_completed, 4)
        self.assertFalse(summary.extended_for_input)
        self.assertEqual(b1.events[-1][0], "restore")

    def test_tick_delta_32bit_wraparound(self) -> None:
        self.assertEqual(_tick_delta_ms(50, 0xFFFFFFF0), 66)


class TestOpenRGBBackend(unittest.TestCase):
    @staticmethod
    def _build_controller_blob(
        device_type: int, name: str, colors: list[tuple[int, int, int]]
    ) -> bytes:
        def _s(text: str) -> bytes:
            raw = text.encode("utf-8") + b"\x00"
            return struct.pack("<H", len(raw)) + raw

        body = bytearray()
        body += struct.pack("<i", device_type)
        body += _s(name)  # name
        body += _s("Vendor")  # vendor (v>=1)
        body += _s("Desc")  # description
        body += _s("1.0")  # version
        body += _s("SN")  # serial
        body += _s("USB")  # location
        body += struct.pack("<Hi", 0, 0)  # 0 modes, active=0
        body += struct.pack("<H", 0)  # 0 zones
        body += struct.pack("<H", len(colors))  # LEDs
        for idx in range(len(colors)):
            body += _s(f"LED {idx}")
            body += struct.pack("<I", idx)
        body += struct.pack("<H", len(colors))  # Colors
        for r, g, b in colors:
            body += struct.pack("<BBBB", r, g, b, 0)
        return struct.pack("<I", 4 + len(body)) + bytes(body)

    def test_packet_framing_and_payload(self) -> None:
        pkt = pack_packet(2, PKT_REQUEST_CONTROLLER_COUNT, b"\x01\x02")
        magic, dev_id, pkt_id, size = unpack_header(pkt[: HEADER_STRUCT.size])
        self.assertEqual(magic, OPENRGB_MAGIC)
        self.assertEqual(dev_id, 2)
        self.assertEqual(pkt_id, PKT_REQUEST_CONTROLLER_COUNT)
        self.assertEqual(size, 2)

        upd = pack_update_leds_payload([(10, 20, 30), (255, 0, 128)])
        total_size, count = struct.unpack_from("<IH", upd, 0)
        self.assertEqual(total_size, len(upd))
        self.assertEqual(count, 2)
        self.assertEqual(upd[6:10], bytes([10, 20, 30, 0]))
        self.assertEqual(upd[10:14], bytes([255, 0, 128, 0]))

    def test_parse_controller_data(self) -> None:
        blob = self._build_controller_blob(
            DEVICE_TYPE_KEYBOARD, "Mock KBD", [(1, 2, 3), (4, 5, 6)]
        )
        info = parse_controller_data(0, blob, protocol_version=3)
        self.assertEqual(info.device_type, DEVICE_TYPE_KEYBOARD)
        self.assertEqual(info.name, "Mock KBD")
        self.assertEqual(info.colors, [(1, 2, 3), (4, 5, 6)])

    def test_end_to_end_mock_tcp_server(self) -> None:
        received_updates: list[list[tuple[int, int, int]]] = []
        kb_blob = self._build_controller_blob(
            DEVICE_TYPE_KEYBOARD, "OpenRGB Test KBD", [(10, 20, 30), (40, 50, 60)]
        )
        mouse_blob = self._build_controller_blob(
            5, "OpenRGB Mouse", [(1, 1, 1)]
        )

        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(1)

        def _serve() -> None:
            conn, _ = srv.accept()
            with conn:
                while True:
                    hdr = conn.recv(HEADER_STRUCT.size)
                    if not hdr:
                        break
                    _, dev_id, pkt_id, size = unpack_header(hdr)
                    payload = conn.recv(size) if size else b""
                    if pkt_id == PKT_REQUEST_PROTOCOL_VERSION:
                        conn.sendall(
                            pack_packet(0, PKT_REQUEST_PROTOCOL_VERSION, struct.pack("<I", 3))
                        )
                    elif pkt_id == PKT_SET_CLIENT_NAME:
                        continue
                    elif pkt_id == PKT_REQUEST_CONTROLLER_COUNT:
                        conn.sendall(
                            pack_packet(0, PKT_REQUEST_CONTROLLER_COUNT, struct.pack("<I", 2))
                        )
                    elif pkt_id == PKT_REQUEST_CONTROLLER_DATA:
                        blob = kb_blob if dev_id == 0 else mouse_blob
                        conn.sendall(pack_packet(dev_id, PKT_REQUEST_CONTROLLER_DATA, blob))
                    elif pkt_id == PKT_UPDATE_LEDS:
                        _, count = struct.unpack_from("<IH", payload, 0)
                        cols = [
                            struct.unpack_from("<BBBB", payload, 6 + i * 4)[:3]
                            for i in range(count)
                        ]
                        received_updates.append(cols)
            srv.close()

        t = threading.Thread(target=_serve, daemon=True)
        t.start()

        backend = OpenRGBBackend(host="127.0.0.1", port=port, timeout=1.0)
        try:
            devs = backend.discover()
            self.assertEqual(len(devs), 1)
            self.assertEqual(devs[0].name, "OpenRGB Test KBD")
            snap = backend.snapshot(devs[0])
            self.assertEqual(snap, [(10, 20, 30), (40, 50, 60)])
            backend.set_level(devs[0], on=False)
            backend.set_level(devs[0], on=True)
            backend.restore(devs[0], snap)
        finally:
            backend.close()
            t.join(timeout=2.0)

        self.assertEqual(
            received_updates,
            [
                [(0, 0, 0), (0, 0, 0)],
                [(255, 255, 255), (255, 255, 255)],
                [(10, 20, 30), (40, 50, 60)],
            ],
        )


class _FakeHttpResponse:
    def __init__(self, body: dict[str, Any] | None = None) -> None:
        self._raw = json.dumps(body or {}).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *args: Any) -> None:
        return None


class TestRazerChromaBackend(unittest.TestCase):
    def test_rgb_to_bgr(self) -> None:
        self.assertEqual(_rgb_to_bgr_int(0x11, 0x22, 0x33), 0x00332211)

    def test_lifecycle(self) -> None:
        calls: list[tuple[str, str, Any]] = []

        def fake_urlopen(req: Any, timeout: float = 0.3) -> _FakeHttpResponse:
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            calls.append((req.get_method(), req.full_url, body))
            if req.get_method() == "GET":
                return _FakeHttpResponse({"version": "3.0.0"})
            if req.get_method() == "POST":
                return _FakeHttpResponse(
                    {"sessionid": 42, "uri": "http://localhost:54235/chromasdk/42"}
                )
            return _FakeHttpResponse({"result": 0})

        backend = RazerChromaBackend()
        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            devs = backend.discover()
            self.assertEqual(len(devs), 1)
            snap = backend.snapshot(devs[0])
            backend.set_level(devs[0], on=False)
            backend.set_level(devs[0], on=True)
            backend.restore(devs[0], snap)

        methods = [c[0] for c in calls]
        self.assertEqual(methods, ["GET", "POST", "PUT", "PUT", "DELETE"])
        self.assertEqual(calls[2][2]["param"]["color"], 0)
        self.assertEqual(calls[3][2]["param"]["color"], 0x00FFFFFF)
        self.assertEqual(calls[4][1], "http://localhost:54235/chromasdk/42")


class TestSteelSeriesBackend(unittest.TestCase):
    def test_core_props_discovery_and_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            props = Path(tmp) / "coreProps.json"
            props.write_text(json.dumps({"address": "127.0.0.1:51234"}), encoding="utf-8")

            calls: list[tuple[str, Any]] = []

            def fake_urlopen(req: Any, timeout: float = 0.3) -> _FakeHttpResponse:
                body = json.loads(req.data.decode("utf-8")) if req.data else None
                calls.append((req.full_url, body))
                if req.full_url.endswith("/game_heartbeat"):
                    raise urllib.error.HTTPError(
                        req.full_url, 400, "Bad Request", {}, io.BytesIO(b"")
                    )
                return _FakeHttpResponse({})

            backend = SteelSeriesGameSenseBackend(core_props_path=props)
            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                devs = backend.discover()
                self.assertEqual(len(devs), 1)
                snap = backend.snapshot(devs[0])
                backend.set_level(devs[0], on=False)
                backend.set_level(devs[0], on=True)
                backend.restore(devs[0], snap)

            urls = [u for u, _ in calls]
            self.assertTrue(urls[0].endswith("/game_heartbeat"))
            self.assertTrue(urls[1].endswith("/game_metadata"))
            self.assertTrue(urls[2].endswith("/bind_game_event"))
            self.assertEqual(calls[3][1]["data"]["value"], 0)
            self.assertEqual(calls[4][1]["data"]["value"], 100)
            self.assertTrue(urls[5].endswith("/remove_game"))
            self.assertEqual(calls[5][1]["game"], GAMESENSE_GAME_ID)
            self.assertEqual(calls[4][1]["event"], GAMESENSE_EVENT_ID)


class TestQmkViaBackend(unittest.TestCase):
    def test_packet_builders_and_parser(self) -> None:
        get_pkt = build_via_get_brightness(0x03)
        self.assertEqual(len(get_pkt), QMK_PACKET_SIZE + 1)
        self.assertEqual(get_pkt[:4], bytes([0x00, VIA_CMD_LIGHTING_GET_VALUE, 0x03, 0x01]))

        set_pkt = build_via_set_brightness(0x03, 180)
        self.assertEqual(len(set_pkt), QMK_PACKET_SIZE + 1)
        self.assertEqual(
            set_pkt[:5], bytes([0x00, VIA_CMD_LIGHTING_SET_VALUE, 0x03, 0x01, 180])
        )

        resp = bytes([0x00, VIA_CMD_LIGHTING_GET_VALUE, 0x03, 0x01, 180]) + b"\x00" * 28
        self.assertEqual(parse_via_brightness_response(resp, 0x03), 180)
        self.assertIsNone(parse_via_brightness_response(resp, 0x01))

    def test_snapshot_set_restore(self) -> None:
        sent: list[bytes] = []
        fake_info = _ViaDeviceInfo(path="\\\\?\\hid#mock", vid=0x3434, pid=0x0123, name="Keychron Q1")

        def fake_exchange(path: str, packet: bytes, read_reply: bool = True) -> bytes:
            sent.append(packet)
            if read_reply and packet[1] == VIA_CMD_LIGHTING_GET_VALUE and packet[2] == 0x03:
                return bytes([0x00, VIA_CMD_LIGHTING_GET_VALUE, 0x03, 0x01, 200]) + b"\x00" * 28
            return b""

        backend = QmkViaBackend()
        with (
            mock.patch(
                "kbd_flash_notify.backends.qmk_via._enumerate_win32_via_devices",
                return_value=[fake_info],
            ),
            mock.patch(
                "kbd_flash_notify.backends.qmk_via._win32_hid_exchange",
                side_effect=fake_exchange,
            ),
        ):
            devs = backend.discover()
            self.assertEqual(len(devs), 1)
            snap = backend.snapshot(devs[0])
            self.assertEqual(snap, {"channel": 0x03, "brightness": 200})
            backend.set_level(devs[0], on=False)
            backend.set_level(devs[0], on=True)
            backend.restore(devs[0], snap)

        # Last 3 writes: brightness=0, brightness=255, restore brightness=200
        self.assertEqual(sent[-3][4], 0)
        self.assertEqual(sent[-2][4], 255)
        self.assertEqual(sent[-1][4], 200)


class TestSysfsBacklightBackend(unittest.TestCase):
    def test_discover_snapshot_set_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            led_dir = Path(tmp) / "tpacpi_kbd_backlight"
            led_dir.mkdir()
            (led_dir / "max_brightness").write_text("2\n", encoding="utf-8")
            (led_dir / "brightness").write_text("1\n", encoding="utf-8")

            backend = SysfsBacklightBackend(leds_dir=Path(tmp))
            devs = backend.discover()
            self.assertEqual(len(devs), 1)
            snap = backend.snapshot(devs[0])
            self.assertEqual(snap, 1)

            backend.set_level(devs[0], on=False)
            self.assertEqual((led_dir / "brightness").read_text(encoding="utf-8").strip(), "0")
            backend.set_level(devs[0], on=True)
            self.assertEqual((led_dir / "brightness").read_text(encoding="utf-8").strip(), "2")
            backend.restore(devs[0], snap)
            self.assertEqual((led_dir / "brightness").read_text(encoding="utf-8").strip(), "1")


class TestLockLedsBackend(unittest.TestCase):
    def test_scroll_lock_restores_original_state_both_polarities(self) -> None:
        for initial in (False, True):
            state = {"scroll": initial}

            def get_state() -> bool:
                return state["scroll"]

            def toggle() -> None:
                state["scroll"] = not state["scroll"]

            backend = LockLedsBackend(
                get_state_fn=get_state,
                toggle_fn=toggle,
                platform_override="win32",
            )
            devs = backend.discover()
            self.assertEqual(len(devs), 1)
            self.assertTrue(devs[0].is_fallback)

            snap = backend.snapshot(devs[0])
            self.assertEqual(snap, initial)
            backend.set_level(devs[0], on=not initial)
            self.assertEqual(state["scroll"], not initial)
            backend.restore(devs[0], snap)
            self.assertEqual(state["scroll"], initial)


class TestCli(unittest.TestCase):
    def test_list_and_dry_run(self) -> None:
        fake_dev = KeyboardDevice(backend="fake", id="fake:0", name="Fake Board")
        with mock.patch("kbd_flash_notify.cli.discover_all", return_value=[fake_dev]):
            rc = cli.main(["--list"])
            self.assertEqual(rc, 0)

        self.assertEqual(
            cli._parse_backends(["a,b", "c"]),
            ["a", "b", "c"],
        )

        args = cli.build_parser().parse_args(
            [
                "--no-extend-on-input",
                "--typing-grace-ms",
                "1500",
                "--post-typing-cycles",
                "2",
                "--max-duration-s",
                "15.5",
            ]
        )
        self.assertTrue(args.no_extend_on_input)
        self.assertEqual(args.typing_grace_ms, 1500)
        self.assertEqual(args.post_typing_cycles, 2)
        self.assertEqual(args.max_duration_s, 15.5)


if __name__ == "__main__":
    unittest.main()
