#!/usr/bin/env python3
"""Shared USB protocol, device discovery, and OTP helpers for Goodix 27c6:581a."""

from dataclasses import dataclass
import hashlib
import struct
import sys
import time
from typing import Optional

try:
    import usb.core
    import usb.util
except ImportError:  # pragma: no cover - optional for pure unit tests
    usb = None  # type: ignore[assignment]

VENDOR_ID = 0x27C6
PRODUCT_ID = 0x581A

FLAGS_MESSAGE_PROTOCOL = 0xA0

CMD_NOP = 0x00
CMD_WRITE_SENSOR_REG = 0x80
CMD_READ_SENSOR_REG = 0x82
CMD_RESET = 0xA2
CMD_READ_OTP = 0xA6
CMD_FIRMWARE = 0xA8
CMD_ACK = 0xB0
CMD_SET_EC_CTRL = 0xAE
CMD_PRESET_PSK_WRITE = 0xE0
CMD_PRESET_PSK_READ = 0xE4

PRESET_PSK_TAG_READ = 0xBB020001
PRESET_PSK_TAG_WRITE = 0xBB010003

ZERO_PSK = bytes(32)
ZERO_PSK_DIGEST = hashlib.sha256(ZERO_PSK).digest()

# Classic Goodix 5xx key and erased-flash pattern (driver candidates).
PSK_5XX = bytes(16) + bytes.fromhex("a0b0c0d0e0f00102030405060708090a")

KNOWN_DIGESTS = {
    hashlib.sha256(ZERO_PSK).hexdigest(): "all-zero (driver key)",
    hashlib.sha256(PSK_5XX).hexdigest(): "Goodix 5xx",
    hashlib.sha256(bytes([0xFF]) * 32).hexdigest(): "erased flash",
}

# Known sensor IDs from Wbdi.dll FindSensorByChipId (chip_id >> 8).
KNOWN_CHIP_NAMES = {
    0x000000: "none (SPI dead / no sensor response)",
    0x002202: "GF3208",
    0x002205: "GF3288",
    0x002208: "GF3206",
    0x00220C: "GF3268 / GF5288",
    0x00220E: "GF3226",
    0x00220F: "GF3258 DN2 / GF5298",
    0x002504: "GF3658 DN3",
    0x002507: "GF3626",
    0x00FFFF: "GXFP****",
}


class USBError(RuntimeError):
    """Raised when pyusb is missing or USB communication fails."""


def _require_usb() -> None:
    if usb is None:
        print("[-] pyusb is required: pip install pyusb", file=sys.stderr)
        raise SystemExit(1)


def _is_usb_timeout(exc: BaseException) -> bool:
    if usb is not None and isinstance(exc, usb.core.USBTimeoutError):
        return True
    return "timeout" in type(exc).__name__.lower()


def encode_message_pack(payload: bytes, flags: int = FLAGS_MESSAGE_PROTOCOL) -> bytes:
    """Wrap an inner command pack in the Goodix 0xA0 transport frame."""
    header = struct.pack("<BH", flags, len(payload))
    header += bytes([sum(header) & 0xFF])
    return header + payload


def encode_cmd(cmd: int, payload: bytes = b"", checksum: bool = True) -> bytes:
    """Encode a Goodix protocol command with its 0xAA-complement checksum."""
    data = struct.pack("<BH", cmd, len(payload) + 1) + payload
    data += bytes([(0xAA - sum(data)) & 0xFF if checksum else 0x88])
    return encode_message_pack(data)


def write_packet(ep_out, data: bytes, timeout_ms: int = 1000) -> None:
    """Send a framed command out in 64-byte full-speed bulk chunks."""
    for offset in range(0, len(data), 64):
        ep_out.write(data[offset:offset + 64], timeout=timeout_ms)


def read_packet(ep_in, timeout_ms: int = 1000):
    """Return (flag, payload) for one USB packet, or (None, None) on timeout."""
    try:
        raw = bytes(ep_in.read(64, timeout=timeout_ms))
    except Exception as exc:
        if _is_usb_timeout(exc):
            return None, None
        raise

    if len(raw) < 4:
        return None, raw

    flag = raw[0]
    total = struct.unpack("<H", raw[1:3])[0] + 4
    buf = bytearray(raw)
    deadline = time.time() + timeout_ms / 1000.0

    while len(buf) < total and time.time() < deadline:
        try:
            chunk = bytes(ep_in.read(min(total - len(buf), 16384), timeout=timeout_ms))
        except Exception as exc:
            if _is_usb_timeout(exc):
                break
            raise
        if not chunk:
            break
        buf.extend(chunk)

    return flag, bytes(buf[4:total])


def unwrap_pack(payload: Optional[bytes]) -> Optional[bytes]:
    """Strip the inner pack header (cmd, length) and trailing checksum."""
    if not payload or len(payload) < 4:
        return None

    length = struct.unpack("<H", payload[1:3])[0]
    if length < 1 or len(payload) < 3 + length:
        return None

    return payload[3:3 + length - 1]


def read_reply(ep_in, timeout_ms: int = 1000) -> Optional[bytes]:
    """Read and discard the ACK, then return the command reply pack."""
    flag, first = read_packet(ep_in, timeout_ms)
    if flag is None and first is None:
        return None
    if first and len(first) >= 4 and first[0] != CMD_ACK:
        return first
    return read_packet(ep_in, timeout_ms)[1]


def send_cmd(
    ep_out,
    ep_in,
    cmd: int,
    payload: bytes = b"",
    reply: bool = True,
    timeout_ms: int = 1000,
):
    """Send a Goodix command and return either its reply pack or (flag, ack)."""
    write_packet(ep_out, encode_cmd(cmd, payload), timeout_ms=timeout_ms)
    if reply:
        return read_reply(ep_in, timeout_ms=timeout_ms)
    return read_packet(ep_in, timeout_ms=timeout_ms)


def drain_ep_in(ep_in, attempts: int = 8, timeout_ms: int = 20) -> None:
    """Drop stale bulk-IN packets left behind by a previous session."""
    for _ in range(attempts):
        try:
            ep_in.read(1024, timeout=timeout_ms)
        except Exception:
            break


def dispose_device(dev) -> None:
    """Release pyusb device resources without failing on teardown."""
    if dev is None or usb is None:
        return
    try:
        usb.util.dispose_resources(dev)
    except Exception:
        pass


def get_string_descriptor(dev, index: Optional[int]) -> Optional[str]:
    """Read an optional USB string descriptor safely."""
    if dev is None or usb is None or not index:
        return None
    try:
        return usb.util.get_string(dev, index)
    except Exception:
        return None


def find_device(exit_on_error: bool = True):
    """Locate, configure, and claim the Goodix 27c6:581a bulk interface."""
    _require_usb()
    dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
    if dev is None:
        if not exit_on_error:
            return None, None, None
        print("[-] Goodix 27c6:581a not found.", file=sys.stderr)
        raise SystemExit(2)

    try:
        if dev.is_kernel_driver_active(0):
            dev.detach_kernel_driver(0)
    except (NotImplementedError, usb.core.USBError):
        pass

    try:
        dev.set_configuration()
    except usb.core.USBError as exc:
        if not exit_on_error:
            raise USBError(str(exc)) from exc
        print(f"[-] Cannot claim the device: {exc}", file=sys.stderr)
        print("    Stop fprintd first: sudo systemctl stop fprintd", file=sys.stderr)
        raise SystemExit(2) from exc

    cfg = dev.get_active_configuration()
    intf = cfg[(0, 0)]
    ep_out = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
            usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
        ),
    )
    ep_in = usb.util.find_descriptor(
        intf,
        custom_match=lambda e: (
            usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
        ),
    )

    if ep_out is None or ep_in is None:
        if not exit_on_error:
            return None, None, None
        print("[-] Could not find the bulk endpoints.", file=sys.stderr)
        raise SystemExit(2)

    drain_ep_in(ep_in)
    return dev, ep_out, ep_in


def send_nop(ep_out, ep_in, timeout_ms: int = 1000) -> bool:
    """Send 0x00 NOP and return True if the MCU ACKed."""
    flag, ack = send_cmd(
        ep_out, ep_in, CMD_NOP, b"\x00\x00\x00\x00", reply=False, timeout_ms=timeout_ms
    )
    return flag is not None and ack is not None


def read_firmware(ep_out, ep_in, timeout_ms: int = 1000) -> str:
    """Query the GM168 firmware identification string (0xA8)."""
    reply = send_cmd(
        ep_out, ep_in, CMD_FIRMWARE, b"\x00\x00", reply=True, timeout_ms=timeout_ms
    )
    data = unwrap_pack(reply)
    if data is None:
        return "(no reply)"
    return data.split(b"\x00")[0].decode("ascii", errors="replace")


def read_psk_digest(ep_out, ep_in, timeout_ms: int = 1000) -> Optional[bytes]:
    """Return SHA256(PSK) from 0xE4 tag 0xbb020001, or None if unavailable."""
    payload = struct.pack("<IIII", len(ZERO_PSK), 0, PRESET_PSK_TAG_READ, 0)
    reply = send_cmd(
        ep_out, ep_in, CMD_PRESET_PSK_READ, payload, reply=True, timeout_ms=timeout_ms
    )
    data = unwrap_pack(reply)
    if data is None or len(data) < 9:
        return None
    status, flags, length = struct.unpack("<BII", data[:9])
    if status != 0x00 or flags != PRESET_PSK_TAG_READ or length != len(ZERO_PSK):
        return None
    return data[9:9 + length]


def reset_sensor(
    ep_out,
    ep_in,
    flags: int = 0x05,
    duration_ms: int = 0x14,
    timeout_ms: int = 1000,
) -> Optional[bytes]:
    """Send 0xA2 reset and return its unwrapped reply bytes (typically [status, irq_lo, irq_hi])."""
    reply = send_cmd(
        ep_out,
        ep_in,
        CMD_RESET,
        bytes([flags & 0xFF, duration_ms & 0xFF]),
        reply=True,
        timeout_ms=timeout_ms,
    )
    return unwrap_pack(reply)


def parse_reset_reply(data: Optional[bytes]) -> Optional[tuple[int, int]]:
    """Parse 3-byte 0xA2 reply into (status, irq_u16_le), or None if malformed."""
    if not data or len(data) < 3:
        return None
    status = data[0]
    irq = struct.unpack("<H", data[1:3])[0]
    return status, irq


def read_sensor_reg(
    ep_out, ep_in, addr: int, nbytes: int = 4, timeout_ms: int = 1000
) -> Optional[bytes]:
    """Read `nbytes` (even, e.g. 2 or 4) from sensor SPI register `addr` via 0x82."""
    payload = struct.pack("<BHH", 0x00, addr & 0xFFFF, nbytes & 0xFFFF)
    reply = send_cmd(
        ep_out, ep_in, CMD_READ_SENSOR_REG, payload, reply=True, timeout_ms=timeout_ms
    )
    return unwrap_pack(reply)


def describe_chip_id(data: Optional[bytes]) -> str:
    """Format a 4-byte 0x82 chip ID reply and identify the sensor family if known."""
    if not data:
        return "(no reply)"
    if len(data) < 4:
        return f"{data.hex()} (unexpected len={len(data)})"
    # GM168 returns two 16-bit big-endian words from SPI regs 0x0000/0x0002;
    # Wbdi.dll byte-swaps each u16 so chip_id = (word1 << 16) | word0.
    word0, word1 = struct.unpack(">HH", data[:4])
    chip_id = (word1 << 16) | word0
    family = KNOWN_CHIP_NAMES.get(chip_id >> 8, "unknown chip family")
    return f"{data[:4].hex(' ')} (chip_id=0x{chip_id:08x}, id>>8=0x{chip_id >> 8:06x}: {family})"


def read_otp(ep_out, ep_in, length: int = 0x40, timeout_ms: int = 1000) -> Optional[bytes]:
    """Read the 64-byte OTP block with command 0xA6."""
    payload = struct.pack("<H", length & 0xFFFF)
    reply = send_cmd(
        ep_out, ep_in, CMD_READ_OTP, payload, reply=True, timeout_ms=timeout_ms
    )
    return unwrap_pack(reply)


def set_ec_ctrl(ep_out, ep_in, isolate_on: bool, timeout_ms: int = 1000) -> Optional[bytes]:
    """Toggle MCU power-button isolation GPIO (0xAE McuSetEcCtrl)."""
    payload = bytes([0x00, 0x01 if isolate_on else 0x00, 0x00])
    reply = send_cmd(
        ep_out, ep_in, CMD_SET_EC_CTRL, payload, reply=True, timeout_ms=timeout_ms
    )
    return unwrap_pack(reply)


def otp_crc8(data: bytes) -> int:
    """Compute Goodix's OTP CRC-8 (poly 0x07, init 0x00, final bitwise NOT)."""
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return (~crc) & 0xFF


@dataclass
class OtpCalibration:
    ft_info_valid: bool
    ft_dac_valid: bool
    mt_info_valid: bool
    mt_dac_valid: bool
    dac_source: str
    dac: bytes
    tcode: Optional[int]
    diff: Optional[int]
    fdt_offset: Optional[int]


def decode_otp(otp: bytes) -> OtpCalibration:
    """Validate and decode a 64-byte GM168 OTP block (matches goodix581a.c)."""
    if len(otp) != 64:
        raise ValueError(f"Expected 64 OTP bytes, got {len(otp)}")

    ft_dac_nonzero = all(b != 0 for b in otp[0x32:0x36])
    mt_dac_nonzero = all(b != 0 for b in otp[0x2E:0x32])

    ft_info = otp[0x0B:0x16] + bytes([otp[0x1C]]) + otp[0x32:0x3C] + bytes([otp[0x3E]])
    ft_info_valid = ft_dac_nonzero and otp_crc8(ft_info) == otp[0x3D]
    ft_dac_valid = ft_dac_nonzero and otp_crc8(otp[0x32:0x36]) == otp[0x3E]

    mt_info = otp[0x16:0x1C] + otp[0x1D:0x24] + otp[0x28:0x32]
    mt_info_valid = mt_dac_nonzero and otp_crc8(mt_info) == otp[0x3F]
    mt_dac_valid = mt_dac_nonzero and otp_crc8(otp[0x2E:0x32]) == otp[0x16]

    dac_source = "none"
    dac = bytes(4)
    if ft_info_valid or ft_dac_valid:
        dac_source = "FT"
        dac = otp[0x32:0x36]
    elif mt_info_valid or mt_dac_valid:
        dac_source = "MT"
        dac = otp[0x2E:0x32]
    else:
        matches = sum(1 for i in range(4) if otp[0x2E + i] != 0 and otp[0x2E + i] == otp[0x32 + i])
        if matches == 4:
            dac_source = "fallback"
            dac = otp[0x32:0x36]
        elif matches == 3:
            buf = bytearray(4)
            for i in range(4):
                if otp[0x2E + i] == otp[0x32 + i]:
                    buf[i] = otp[0x2E + i]
                else:
                    buf[i] = (
                        otp[0x2E + ((i + 1) & 3)]
                        + otp[0x2E + ((i + 2) & 3)]
                        + otp[0x2E + ((i + 3) & 3)]
                    ) // 3
            if all(buf):
                dac_source = "fallback"
                dac = bytes(buf)

    raw_tcode_byte = 0
    if otp[0x2A] != 0 and otp[0x2A] == ((~otp[0x2B]) & 0xFF):
        raw_tcode_byte = otp[0x2A]
    elif otp[0x2D] != 0 and otp[0x2D] == ((~otp[0x2B]) & 0xFF):
        raw_tcode_byte = otp[0x2D]
    elif otp[0x2A] != 0 and otp[0x2D] == otp[0x2A]:
        raw_tcode_byte = otp[0x2A]

    tcode: Optional[int] = None
    diff: Optional[int] = None
    if raw_tcode_byte != 0:
        tcode = (((raw_tcode_byte >> 4) & 0x0F) + 1) << 4
        diff = ((((((raw_tcode_byte & 0x0F) + 2) * 100 * 0x100) // tcode) // 3) >> 4) & 0xFF

    v = otp[0x1B]
    a = v & 0x03
    b = (v >> 4) & 0x03
    c = ((~v & 0xFF) >> 2) & 0x03
    fdt_offset: Optional[int] = None
    if a == b or a == c:
        fdt_offset = a
    elif b == c:
        fdt_offset = b

    return OtpCalibration(
        ft_info_valid=ft_info_valid,
        ft_dac_valid=ft_dac_valid,
        mt_info_valid=mt_info_valid,
        mt_dac_valid=mt_dac_valid,
        dac_source=dac_source,
        dac=dac,
        tcode=tcode,
        diff=diff,
        fdt_offset=fdt_offset,
    )
