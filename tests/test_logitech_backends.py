"""Unit tests for Logitech G710+ and Logitech HID++ 2.0 (0x1982) backends (mocked Win32 HID I/O)."""

from __future__ import annotations

from pathlib import Path
import struct
import sys
import unittest
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from kbd_flash_notify.backends import hid_win32  # noqa: E402
from kbd_flash_notify.backends.logitech_g710 import (  # noqa: E402
    G710BacklightState,
    LogitechG710Backend,
)
from kbd_flash_notify.backends.logitech_hidpp import (  # noqa: E402
    HIDPP_FEAT_BACKLIGHT2,
    HIDPP_FEAT_DEVICE_NAME,
    HIDPP_LONG_REPORT_ID,
    HIDPP_SW_ID,
    HidppBacklightState,
    LogitechHidppBackend,
    pack_backlight2_config,
    parse_backlight2_config,
)


class TestLogitechG710Backend(unittest.TestCase):
    def _sample_info(self) -> hid_win32.HidDeviceInfo:
        return hid_win32.HidDeviceInfo(
            vid=0x046D,
            pid=0xC24D,
            usage_page=0xFF00,
            usage=0x0000,
            in_len=8,
            out_len=0,
            feat_len=13,
            product="Logitech G710 Keyboard",
            path=r"\\?\hid#vid_046d&pid_c24d&mi_01&col03#mock",
        )

    def test_discover_snapshot_set_restore_close(self) -> None:
        info = self._sample_info()
        orig_report = bytes([0x08, 0x00, 0x04] + [0x00] * 10)
        written_reports: list[bytes] = []

        def fake_set(handle: int, data: bytes) -> bool:
            written_reports.append(data)
            return True

        with (
            mock.patch.object(hid_win32, "IS_WINDOWS", True),
            mock.patch.object(hid_win32, "enumerate_hid", return_value=[info]),
            mock.patch.object(hid_win32, "open_hid", return_value=101),
            mock.patch.object(hid_win32, "get_feature_report", return_value=orig_report),
            mock.patch.object(hid_win32, "set_feature_report", side_effect=fake_set),
            mock.patch.object(hid_win32, "close_hid") as mock_close,
        ):
            backend = LogitechG710Backend()
            devices = backend.discover()
            self.assertEqual(len(devices), 1)
            dev = devices[0]
            self.assertEqual(dev.backend, "logitech-g710")
            self.assertEqual(dev.name, "Logitech G710 Keyboard")

            state = backend.snapshot(dev)
            self.assertIsInstance(state, G710BacklightState)
            self.assertEqual(state.wasd_level, 0)
            self.assertEqual(state.keys_level, 4)

            backend.set_level(dev, on=False)
            backend.set_level(dev, on=True)
            backend.set_level(dev, on=True, level=0.5)
            backend.restore(dev, state)
            backend.close()

            self.assertEqual(len(written_reports), 4)
            self.assertEqual(written_reports[0][:3], bytes([0x08, 4, 4]))  # OFF
            self.assertEqual(written_reports[1][:3], bytes([0x08, 0, 0]))  # MAX
            self.assertEqual(written_reports[2][:3], bytes([0x08, 2, 2]))  # 50%
            self.assertEqual(written_reports[3], orig_report)  # exact restore
            mock_close.assert_called_once_with(101)

    def test_non_windows_returns_empty(self) -> None:
        with mock.patch.object(hid_win32, "IS_WINDOWS", False):
            backend = LogitechG710Backend()
            self.assertEqual(backend.discover(), [])


class TestLogitechHidppBackend(unittest.TestCase):
    def _mx_keys_s_info(self) -> hid_win32.HidDeviceInfo:
        return hid_win32.HidDeviceInfo(
            vid=0x046D,
            pid=0xB378,
            usage_page=0xFF43,
            usage=0x0202,
            in_len=20,
            out_len=20,
            feat_len=0,
            product="",
            path=r"\\?\hid#{00001812}_dev_vid&02046d_pid&b378&col05#mock",
        )

    def test_parse_and_pack_backlight2_v3(self) -> None:
        # Real MX Keys S fn0 payload: enabled=1, options=0x0D (flags=5, mode=1 auto),
        # supported=0x3D (perm_supported=True), effects=3, level=2, dho=6, dhi=6, dpow=60
        payload = struct.pack("<BBBHBHHH", 1, 0x0D, 0x3D, 3, 2, 6, 6, 60)
        resp = bytes([0x11, 0xFF, 0x0C, 0x0A]) + payload + bytes(4)
        state = parse_backlight2_config(resp, max_level=7)

        self.assertEqual(state.enabled, 1)
        self.assertEqual(state.mode, 1)
        self.assertEqual(state.flags, 5)
        self.assertEqual(state.level, 2)
        self.assertTrue(state.perm_supported)
        self.assertEqual((state.dho, state.dhi, state.dpow), (6, 6, 60))

        # Manual MAX (mode=3, level=7): options = 5 | (3 << 3) = 29 (0x1D)
        packed_max = pack_backlight2_config(state, enabled=1, mode=3, level=7)
        self.assertEqual(packed_max, struct.pack("<BBBBHHH", 1, 0x1D, 0xFF, 7, 6, 6, 60))

        # Restore auto mode (mode=1): level byte must be 0 per HID++ BACKLIGHT2 spec
        packed_restore = pack_backlight2_config(state, enabled=1, mode=1, level=2)
        self.assertEqual(packed_restore, struct.pack("<BBBBHHH", 1, 0x0D, 0xFF, 0, 6, 6, 60))

    def test_discover_snapshot_flicker_and_restore(self) -> None:
        info = self._mx_keys_s_info()
        fn0_payload = struct.pack("<BBBHBHHH", 1, 0x0D, 0x3D, 3, 2, 6, 6, 60)
        set_calls: list[bytes] = []
        effect_calls: list[int] = []

        def fake_xfer(handle: int, req: bytes, read_len: int, predicate: object, timeout_ms: int = 500) -> bytes:
            dev_idx = req[1]
            feat_idx = req[2]
            fn = (req[3] >> 4) & 0x0F
            sw = req[3] & 0x0F

            if feat_idx == 0x00 and fn == 0x00:
                fid = (req[4] << 8) | req[5]
                if fid == HIDPP_FEAT_BACKLIGHT2:
                    return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x00, sw, 0x0C, 0x00, 0x03]).ljust(20, b"\x00")
                if fid == HIDPP_FEAT_DEVICE_NAME:
                    return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x00, sw, 0x03, 0x00, 0x00]).ljust(20, b"\x00")
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x00, sw, 0x00, 0x00, 0x00]).ljust(20, b"\x00")

            if feat_idx == 0x03 and fn == 0x00:
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x03, sw, 9]).ljust(20, b"\x00")
            if feat_idx == 0x03 and fn == 0x01:
                return (bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x03, 0x10 | sw]) + b"MX Keys S").ljust(20, b"\x00")

            if feat_idx == 0x0C and fn == 0x00:  # getBacklightConfig
                return (bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, sw]) + fn0_payload).ljust(20, b"\x00")
            if feat_idx == 0x0C and fn == 0x02:  # getBacklightInfo (8 levels: 0..7)
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, 0x20 | sw, 8, 2]).ljust(20, b"\x00")
            if feat_idx == 0x0C and fn == 0x01:  # setBacklightConfig
                set_calls.append(req[4:14])
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, 0x10 | sw]).ljust(20, b"\x00")
            if feat_idx == 0x0C and fn == 0x03:  # setBacklightEffect (RAM-only)
                effect_calls.append(req[4])
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, 0x30 | sw]).ljust(20, b"\x00")

            return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0xFF, 0x00]).ljust(20, b"\x00")

        with (
            mock.patch.object(hid_win32, "IS_WINDOWS", True),
            mock.patch.object(hid_win32, "enumerate_hid", return_value=[info]),
            mock.patch.object(hid_win32, "open_hid", return_value=202),
            mock.patch.object(hid_win32, "xfer_overlapped", side_effect=fake_xfer),
            mock.patch.object(hid_win32, "close_hid") as mock_close,
        ):
            backend = LogitechHidppBackend()
            devices = backend.discover()
            self.assertEqual(len(devices), 1)
            dev = devices[0]
            self.assertEqual(dev.backend, "logitech-hidpp")
            self.assertEqual(dev.name, "MX Keys S")

            state = backend.snapshot(dev)
            self.assertIsInstance(state, HidppBacklightState)
            self.assertEqual(state.max_level, 7)

            backend.set_level(dev, on=False)
            backend.set_level(dev, on=True)
            backend.set_level(dev, on=True, level=0.5)
            backend.restore(dev, state)
            backend.close()

            self.assertEqual(len(set_calls), 4)
            # Dim pulse keeps enabled=1, orig flags (0x1D), effect=0xFF, level=1 (never 0)
            self.assertEqual(set_calls[0], struct.pack("<BBBBHHH", 1, 0x1D, 0xFF, 1, 6, 6, 60))
            # MAX in manual mode (enabled=1, options=0x1D, effect=0xFF, level=7)
            self.assertEqual(set_calls[1], struct.pack("<BBBBHHH", 1, 0x1D, 0xFF, 7, 6, 6, 60))
            # 50% in manual mode (round(0.5 * 7) = 4, options=0x1D, effect=0xFF)
            self.assertEqual(set_calls[2], struct.pack("<BBBBHHH", 1, 0x1D, 0xFF, 4, 6, 6, 60))
            # Restored auto mode (enabled=1, mode=1 -> original options 0x0D, effect=0xFF, level=0)
            self.assertEqual(set_calls[3], struct.pack("<BBBBHHH", 1, 0x0D, 0xFF, 0, 6, 6, 60))
            self.assertEqual(effect_calls, [])
            self.assertGreaterEqual(mock_close.call_count, 2)

    def test_hidpp_error_frame_raises(self) -> None:
        info = self._mx_keys_s_info()
        fn0_payload = struct.pack("<BBBHBHHH", 1, 0x0D, 0x3D, 3, 2, 6, 6, 60)

        def fake_xfer(handle: int, req: bytes, read_len: int, predicate: object, timeout_ms: int = 500) -> bytes:
            dev_idx, feat_idx, fn, sw = req[1], req[2], (req[3] >> 4) & 0x0F, req[3] & 0x0F
            if feat_idx == 0x00 and fn == 0x00:
                fid = (req[4] << 8) | req[5]
                if fid == HIDPP_FEAT_BACKLIGHT2:
                    return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x00, sw, 0x0C, 0x00, 0x03]).ljust(20, b"\x00")
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x00, sw, 0x00, 0x00, 0x00]).ljust(20, b"\x00")
            if feat_idx == 0x0C and fn == 0x00:
                return (bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, sw]) + fn0_payload).ljust(20, b"\x00")
            if feat_idx == 0x0C and fn == 0x02:
                return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x0C, 0x20 | sw, 8, 2]).ljust(20, b"\x00")
            # Return HID++ error tag 0x8F on setBacklightConfig
            return bytes([HIDPP_LONG_REPORT_ID, dev_idx, 0x8F, 0x0C, 0x10 | HIDPP_SW_ID, 0x05]).ljust(20, b"\x00")

        with (
            mock.patch.object(hid_win32, "IS_WINDOWS", True),
            mock.patch.object(hid_win32, "enumerate_hid", return_value=[info]),
            mock.patch.object(hid_win32, "open_hid", return_value=203),
            mock.patch.object(hid_win32, "xfer_overlapped", side_effect=fake_xfer),
            mock.patch.object(hid_win32, "close_hid"),
        ):
            backend = LogitechHidppBackend()
            devices = backend.discover()
            backend.snapshot(devices[0])
            with self.assertRaises(RuntimeError):
                backend.set_level(devices[0], on=True)
            backend.close()


if __name__ == "__main__":
    unittest.main()
