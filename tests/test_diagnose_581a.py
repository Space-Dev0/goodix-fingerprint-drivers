#!/usr/bin/env python3
"""Unit tests for tools/gm168_usb.py, tools/diagnose_581a.py, and tools/provision_psk_581a.py."""

import argparse
from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest import mock

import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import diagnose_581a, gm168_usb, provision_psk_581a  # noqa: E402

# Real captured frames from windows_goodix_capture.pcapng (frames 212-264).
WIN_FRAME_212_FW = bytes.fromhex(
    "a01d00bda81a0047465553425f474d3136385345435f4150505f3130303332006f"
)
WIN_FRAME_214_RESET_CMD = bytes.fromhex(
    "a00600a6a203000514ec00000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000"
)
WIN_FRAME_216_RESET_ACK = bytes.fromhex("a00600a6b00300a20154")
WIN_FRAME_236_RESET_REPLY = bytes.fromhex("a00700a7a20400010008fb")
WIN_FRAME_238_CHIPID_CMD = bytes.fromhex(
    "a00900a982060000000004001e00000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000"
)
WIN_FRAME_241_CHIPID_ACK = bytes.fromhex("a00600a6b00300820174")
WIN_FRAME_244_CHIPID_REPLY = bytes.fromhex("a00800a88205000fa600224c")
WIN_FRAME_246_OTP_CMD = bytes.fromhex(
    "a00600a6a603004000c100000000000000000000000000000000000000000000"
    "0000000000000000000000000000000000000000000000000000000000000000"
)
WIN_FRAME_248_OTP_ACK = bytes.fromhex("a00600a6b00300a60150")
WIN_FRAME_264_OTP_REPLY = bytes.fromhex(
    "a04400e4a64100"
    "4e523050542e0000197f69ac76db9c0908a370ea00002b000000000cf0000000"
    "00000000990056f00c1dfa0500fa8780888587808885ea15996656a9223f2b44"
    "5c"
)

WIN_OTP_64 = bytes.fromhex(
    "4e523050542e0000197f69ac76db9c0908a370ea00002b000000000cf0000000"
    "00000000990056f00c1dfa0500fa8780888587808885ea15996656a9223f2b44"
)

# Reported by @mixmaker on PR #48 (live flash-cached MT bytes, zero FT bytes).
MIXMAKER_OTP_64 = bytes.fromhex(
    "0000000000000000000000000000000000000000000059000000000c00000000"
    "00000000000000000435f90600f98b858c87000000000000000000000000005d"
)


class FakeUSBTimeoutError(TimeoutError):
    """Matches gm168_usb._is_usb_timeout by class name containing 'timeout'."""


def make_ack_frame(cmd: int) -> bytes:
    return gm168_usb.encode_cmd(gm168_usb.CMD_ACK, bytes([cmd & 0xFF, 0x01]))


def make_reply_frame(cmd: int, payload: bytes) -> bytes:
    return gm168_usb.encode_cmd(cmd, payload)


class MockEndpointOut:
    bEndpointAddress = 0x01
    wMaxPacketSize = 64

    def __init__(self, bus):
        self.bus = bus
        self._buf = bytearray()

    def write(self, data: bytes, timeout: int = 1000) -> int:
        self._buf.extend(data)
        # Reassemble outer 0xA0 transport packets (each chunk <= 64 bytes).
        if len(self._buf) >= 4:
            total = struct.unpack("<H", self._buf[1:3])[0] + 4
            if len(self._buf) >= total:
                pkt = bytes(self._buf[:total])
                self._buf.clear()
                self.bus.handle_tx(pkt)
        return len(data)


class MockEndpointIn:
    bEndpointAddress = 0x82
    wMaxPacketSize = 64

    def __init__(self, bus):
        self.bus = bus
        self.rx_chunks: list[bytes] = []

    def push_frame(self, frame: bytes, chunk_size: int = 64) -> None:
        for i in range(0, len(frame), chunk_size):
            self.rx_chunks.append(frame[i : i + chunk_size])

    def read(self, size: int, timeout: int = 1000) -> bytes:
        if not self.rx_chunks:
            raise FakeUSBTimeoutError("timed out")
        chunk = self.rx_chunks.pop(0)
        if len(chunk) > size:
            self.rx_chunks.insert(0, chunk[size:])
            return chunk[:size]
        return chunk


class MockDev:
    def __init__(self, bus: int = 3, address: int = 5, bcdDevice: int = 0x0100, speed: int = 2):
        self.bus = bus
        self.address = address
        self.idVendor = gm168_usb.VENDOR_ID
        self.idProduct = gm168_usb.PRODUCT_ID
        self.bcdDevice = bcdDevice
        self.speed = speed
        self.iManufacturer = 1
        self.iProduct = 2
        self.iSerialNumber = 3


class MockGoodixDevice:
    """Simulates GM168 command/ACK/reply sequencing for unit tests."""

    def __init__(self, responder=None):
        self.responder = responder
        self.commands: list[tuple[int, bytes]] = []
        self.ep_out = MockEndpointOut(self)
        self.ep_in = MockEndpointIn(self)

    def handle_tx(self, frame: bytes) -> None:
        inner = frame[4:]
        cmd = inner[0]
        length = struct.unpack("<H", inner[1:3])[0]
        payload = inner[3 : 3 + length - 1]
        self.commands.append((cmd, payload))

        if self.responder is not None:
            replies = self.responder(cmd, payload)
            for pkt in replies:
                self.ep_in.push_frame(pkt)


def windows_happy_responder(
    chip_bytes: bytes = bytes.fromhex("0fa60022"),
    reset_reply: bytes = bytes.fromhex("010008"),
    otp_bytes: bytes = WIN_OTP_64,
    disconnect_on_mcu_reset: bool = False,
):
    psk_reply = struct.pack("<BII", 0x00, gm168_usb.PRESET_PSK_TAG_READ, 32) + gm168_usb.ZERO_PSK_DIGEST

    def respond(cmd: int, payload: bytes) -> list[bytes]:
        if cmd == gm168_usb.CMD_NOP:
            return [make_ack_frame(cmd)]
        if cmd == gm168_usb.CMD_FIRMWARE:
            return [make_ack_frame(cmd), WIN_FRAME_212_FW]
        if cmd == gm168_usb.CMD_PRESET_PSK_READ:
            return [make_ack_frame(cmd), make_reply_frame(cmd, psk_reply)]
        if cmd == gm168_usb.CMD_RESET:
            flags = payload[0]
            if flags == 0x03 and disconnect_on_mcu_reset:
                raise RuntimeError("No such device (it may have been disconnected)")
            return [make_ack_frame(cmd), make_reply_frame(cmd, reset_reply)]
        if cmd == gm168_usb.CMD_READ_SENSOR_REG:
            _pad, addr, nbytes = struct.unpack("<BHH", payload)
            if addr == 0x0000 and nbytes == 4:
                return [make_ack_frame(cmd), make_reply_frame(cmd, chip_bytes)]
            return [make_ack_frame(cmd), make_reply_frame(cmd, bytes(nbytes))]
        if cmd == gm168_usb.CMD_READ_OTP:
            return [make_ack_frame(cmd), make_reply_frame(cmd, otp_bytes)]
        if cmd == gm168_usb.CMD_SET_EC_CTRL:
            return [make_ack_frame(cmd), make_reply_frame(cmd, bytes([0x00]))]
        raise AssertionError(f"Unexpected command 0x{cmd:02x} payload={payload.hex()}")

    return respond


class TestGm168UsbProtocol(unittest.TestCase):
    def test_command_encoding_matches_windows_capture(self):
        reset_cmd = gm168_usb.encode_cmd(gm168_usb.CMD_RESET, bytes([0x05, 0x14]))
        self.assertEqual(reset_cmd, WIN_FRAME_214_RESET_CMD[: len(reset_cmd)])

        chipid_cmd = gm168_usb.encode_cmd(
            gm168_usb.CMD_READ_SENSOR_REG, struct.pack("<BHH", 0, 0x0000, 4)
        )
        self.assertEqual(chipid_cmd, WIN_FRAME_238_CHIPID_CMD[: len(chipid_cmd)])

        otp_cmd = gm168_usb.encode_cmd(gm168_usb.CMD_READ_OTP, struct.pack("<H", 0x0040))
        self.assertEqual(otp_cmd, WIN_FRAME_246_OTP_CMD[: len(otp_cmd)])

    def test_read_reply_captured_frames_and_chunked_otp(self):
        bus = MockGoodixDevice()
        bus.ep_in.push_frame(WIN_FRAME_216_RESET_ACK)
        bus.ep_in.push_frame(WIN_FRAME_236_RESET_REPLY)
        reply = gm168_usb.read_reply(bus.ep_in)
        self.assertEqual(gm168_usb.parse_reset_reply(gm168_usb.unwrap_pack(reply)), (1, 0x0800))

        bus.ep_in.push_frame(WIN_FRAME_241_CHIPID_ACK)
        bus.ep_in.push_frame(WIN_FRAME_244_CHIPID_REPLY)
        chip_raw = gm168_usb.unwrap_pack(gm168_usb.read_reply(bus.ep_in))
        self.assertEqual(chip_raw, bytes.fromhex("0fa60022"))
        chip_desc = gm168_usb.describe_chip_id(chip_raw)
        self.assertIn("0x00220fa6", chip_desc)
        self.assertIn("GF3258 DN2 / GF5298", chip_desc)

        # Split 72-byte OTP reply at 64 bytes like full-speed USB bulk IN.
        bus.ep_in.push_frame(WIN_FRAME_248_OTP_ACK)
        bus.ep_in.push_frame(WIN_FRAME_264_OTP_REPLY, chunk_size=64)
        otp = gm168_usb.unwrap_pack(gm168_usb.read_reply(bus.ep_in))
        self.assertEqual(otp, WIN_OTP_64)

    def test_read_reply_timeout_returns_none(self):
        bus = MockGoodixDevice()
        self.assertIsNone(gm168_usb.read_reply(bus.ep_in))
        self.assertIsNone(gm168_usb.read_psk_digest(bus.ep_out, bus.ep_in))

    def test_describe_chip_id_variants(self):
        self.assertEqual(gm168_usb.describe_chip_id(None), "(no reply)")
        self.assertIn("SPI dead", gm168_usb.describe_chip_id(bytes(4)))
        self.assertIn("0x00220f", gm168_usb.describe_chip_id(bytes.fromhex("0fa60022")))
        self.assertIn("GF3258 DN2 / GF5298", gm168_usb.describe_chip_id(bytes.fromhex("0fa60022")))


class TestOtpDecoding(unittest.TestCase):
    def test_windows_capture_otp_decodes_cleanly(self):
        cal = gm168_usb.decode_otp(WIN_OTP_64)
        self.assertTrue(cal.ft_info_valid)
        self.assertTrue(cal.ft_dac_valid)
        self.assertTrue(cal.mt_info_valid)
        self.assertTrue(cal.mt_dac_valid)
        self.assertEqual(cal.dac_source, "FT")
        self.assertEqual(cal.dac, bytes.fromhex("87808885"))
        self.assertEqual(cal.tcode, 0x100)
        self.assertEqual(cal.diff, 0x19)
        self.assertEqual(cal.fdt_offset, 0)

    def test_mixmaker_mt_cached_otp(self):
        cal = gm168_usb.decode_otp(MIXMAKER_OTP_64)
        self.assertFalse(cal.ft_info_valid)
        self.assertFalse(cal.ft_dac_valid)
        self.assertTrue(cal.mt_info_valid)
        self.assertTrue(cal.mt_dac_valid)
        self.assertEqual(cal.dac_source, "MT")
        self.assertEqual(cal.dac, bytes.fromhex("8b858c87"))
        self.assertEqual(cal.tcode, 0x100)
        self.assertEqual(cal.diff, 0x16)
        self.assertEqual(cal.fdt_offset, 0)

    def test_bad_length_raises(self):
        with self.assertRaises(ValueError):
            gm168_usb.decode_otp(b"\x00" * 16)


class TestProvisionPskCompat(unittest.TestCase):
    def test_readonly_run_never_sends_write(self):
        mock = MockGoodixDevice(responder=windows_happy_responder())
        dev = MockDev()
        orig_find = provision_psk_581a.find_device
        orig_argv = sys.argv
        try:
            provision_psk_581a.find_device = lambda: (dev, mock.ep_out, mock.ep_in)
            sys.argv = ["provision_psk_581a.py"]
            out = io.StringIO()
            with redirect_stdout(out):
                rc = provision_psk_581a.main()
        finally:
            provision_psk_581a.find_device = orig_find
            sys.argv = orig_argv

        self.assertEqual(rc, 0)
        cmds = [c for c, _ in mock.commands]
        self.assertNotIn(gm168_usb.CMD_PRESET_PSK_WRITE, cmds)
        self.assertIn("GFUSB_GM168SEC_APP_10032", out.getvalue())
        self.assertIn("all-zero (driver key)", out.getvalue())


class TestDiagnose581a(unittest.TestCase):
    def test_sysfs_discovery_and_pm_reading(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            iface = root / "3-4:1.0"
            iface.mkdir()
            devdir = root / "3-4"
            (devdir / "power").mkdir(parents=True)
            (devdir / "busnum").write_text("3\n")
            (devdir / "devnum").write_text("5\n")
            (devdir / "bcdDevice").write_text("0100\n")
            (devdir / "speed").write_text("12\n")
            (devdir / "power" / "control").write_text("on\n")
            (devdir / "power" / "runtime_status").write_text("active\n")
            (devdir / "power" / "autosuspend_delay_ms").write_text("2000\n")

            found = diagnose_581a.find_sysfs_usb_dir(3, 5, sysfs_root=root)
            self.assertEqual(found, devdir)
            pm = diagnose_581a.read_sysfs_pm(found)
            self.assertEqual(pm["power/control"], "on")
            self.assertEqual(pm["power/runtime_status"], "active")
            self.assertEqual(pm["power/autosuspend_delay_ms"], "2000")

    def test_default_diagnostics_readonly_sequence(self):
        mock = MockGoodixDevice(
            responder=windows_happy_responder(
                chip_bytes=bytes(4),
                reset_reply=bytes.fromhex("010000"),
                otp_bytes=MIXMAKER_OTP_64,
            )
        )
        dev = MockDev(bus=3, address=7)
        args = argparse.Namespace(mcu_reset=False, probe_0xae=False)

        with tempfile.TemporaryDirectory() as tmp:
            devdir = Path(tmp) / "3-7"
            (devdir / "power").mkdir(parents=True)
            (devdir / "busnum").write_text("3\n")
            (devdir / "devnum").write_text("7\n")
            (devdir / "power" / "control").write_text("auto\n")
            (devdir / "power" / "runtime_status").write_text("active\n")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = diagnose_581a.run_diagnostics(
                    args,
                    device_finder=lambda exit_on_error=True: (dev, mock.ep_out, mock.ep_in),
                    sysfs_root=Path(tmp),
                    sleep_fn=lambda _s: None,
                    clock_fn=lambda: 100.0,
                )

        self.assertEqual(rc, 0)
        cmds = [c for c, _ in mock.commands]
        self.assertEqual(
            cmds,
            [
                gm168_usb.CMD_NOP,
                gm168_usb.CMD_FIRMWARE,
                gm168_usb.CMD_PRESET_PSK_READ,
                gm168_usb.CMD_RESET,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_SENSOR_REG,
                gm168_usb.CMD_READ_OTP,
            ],
        )
        self.assertNotIn(gm168_usb.CMD_PRESET_PSK_WRITE, cmds)
        self.assertNotIn(gm168_usb.CMD_SET_EC_CTRL, cmds)
        text = out.getvalue()
        self.assertIn("power/control: auto", text)
        self.assertIn("source=MT, dac=8b858c87", text)
        self.assertIn("Sensor SPI returned zeros", text)

    def test_probe_0xae_restores_off_even_on_error(self):
        mock_dev = MockGoodixDevice(responder=windows_happy_responder())
        orig_probe = diagnose_581a.probe_spi_and_chip_id

        def failing_on_probe(ep_out, ep_in, label="", **kwargs):
            if label == "0xAE=ON":
                raise RuntimeError("simulated mid-probe failure")
            return orig_probe(ep_out, ep_in, label=label, **kwargs)

        try:
            diagnose_581a.probe_spi_and_chip_id = failing_on_probe
            out = io.StringIO()
            with redirect_stdout(out), self.assertRaises(RuntimeError):
                diagnose_581a.probe_ec_ctrl(
                    mock_dev.ep_out, mock_dev.ep_in, sleep_fn=lambda _s: None, clock_fn=lambda: 0.0
                )
        finally:
            diagnose_581a.probe_spi_and_chip_id = orig_probe

        ae_payloads = [p for c, p in mock_dev.commands if c == gm168_usb.CMD_SET_EC_CTRL]
        self.assertEqual(ae_payloads, [b"\x00\x01\x00", b"\x00\x00\x00"])

    def test_probe_0xae_end_to_end(self):
        mock_dev = MockGoodixDevice(responder=windows_happy_responder())
        dev = MockDev(bus=3, address=5)
        args = argparse.Namespace(mcu_reset=False, probe_0xae=True)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = diagnose_581a.run_diagnostics(
                args,
                device_finder=lambda exit_on_error=True: (dev, mock_dev.ep_out, mock_dev.ep_in),
                sysfs_root=Path("/nonexistent-sysfs-dir"),
                sleep_fn=lambda _s: None,
                clock_fn=lambda: 0.0,
            )

        self.assertEqual(rc, 0)
        ae_payloads = [p for c, p in mock_dev.commands if c == gm168_usb.CMD_SET_EC_CTRL]
        self.assertEqual(ae_payloads, [b"\x00\x01\x00", b"\x00\x00\x00"])
        self.assertIn("[0xAE=ON] 0x82 reg 0x0000", out.getvalue())
        self.assertIn("[0xAE=OFF] 0x82 reg 0x0000", out.getvalue())

    def test_mcu_reset_reenumerates_and_reprobes(self):
        first = MockGoodixDevice(responder=windows_happy_responder(disconnect_on_mcu_reset=True))
        second = MockGoodixDevice(responder=windows_happy_responder())
        dev1 = MockDev(bus=3, address=5)
        dev2 = MockDev(bus=3, address=6)

        calls = {"n": 0}
        now = {"t": 0.0}

        def advance(dt: float) -> None:
            now["t"] += dt

        def fake_finder(exit_on_error: bool = True):
            calls["n"] += 1
            if calls["n"] == 1:
                return dev1, first.ep_out, first.ep_in
            if calls["n"] == 2:
                raise gm168_usb.USBError("busy enumerating")
            if calls["n"] == 3:
                return None, None, None
            return dev2, second.ep_out, second.ep_in

        args = argparse.Namespace(mcu_reset=True, probe_0xae=False)
        out = io.StringIO()
        with redirect_stdout(out):
            rc = diagnose_581a.run_diagnostics(
                args,
                device_finder=fake_finder,
                sysfs_root=Path("/nonexistent-sysfs-dir"),
                sleep_fn=advance,
                clock_fn=lambda: now["t"],
            )

        self.assertEqual(rc, 0)
        self.assertIn((gm168_usb.CMD_RESET, bytes([0x03, 0x32])), first.commands)
        self.assertIn((gm168_usb.CMD_READ_SENSOR_REG, struct.pack("<BHH", 0, 0x0000, 4)), second.commands)
        text = out.getvalue()
        self.assertIn("Device re-enumerated (bus=3, addr=6)", text)
        self.assertIn("Sensor SPI responding", text)

    def test_mcu_reset_timeout_returns_2(self):
        first = MockGoodixDevice(responder=windows_happy_responder(disconnect_on_mcu_reset=True))
        dev1 = MockDev(bus=3, address=5)
        now = {"t": 0.0}

        def advance(dt: float) -> None:
            now["t"] += dt

        def fake_finder(exit_on_error: bool = True):
            if now["t"] == 0.0:
                return dev1, first.ep_out, first.ep_in
            return None, None, None

        args = argparse.Namespace(mcu_reset=True, probe_0xae=False)
        out = io.StringIO()
        err = io.StringIO()
        with redirect_stdout(out), mock.patch("sys.stderr", err):
            rc = diagnose_581a.run_diagnostics(
                args,
                device_finder=fake_finder,
                sysfs_root=Path("/nonexistent-sysfs-dir"),
                sleep_fn=advance,
                clock_fn=lambda: now["t"],
            )

        self.assertEqual(rc, 2)
        self.assertIn("Timed out waiting", err.getvalue())


if __name__ == "__main__":
    unittest.main()
