#!/usr/bin/env python3
"""Provision the TLS PSK of a Goodix 27c6:581a (Xiaomi GM168).

Factory and Windows-provisioned sensors store a random per-device PSK. The
sensor exposes only SHA256(PSK) (command 0xE4, tag 0xbb020001), which cannot be
turned back into the key, so a unit whose digest the driver does not recognise
has to be re-keyed. This tool writes the all-zero key (the key the driver uses)
with command 0xE0 in normal application mode, then verifies the result by
reading the digest again.

The write is the same sequence used by the Goodix Windows driver
(`Wbdi.dll`, PresetPskWriteG): a whitebox-encrypted key blob under TLV
0xbb010003, wrapped in the GM168 preset-PSK framing. It does not erase or
reflash firmware, and it never sends 0xA4 (McuEraseApp).

WARNING: re-keying the sensor changes the key Windows Hello stored. If Windows
is installed on this machine, Windows will no longer recognise the sensor until
it re-pairs it (which changes the key again). Prefer extracting the
Windows-provisioned key if you need both operating systems.

Usage:
    uv sync                                             # once, installs pyusb
    sudo systemctl stop fprintd
    sudo .venv/bin/python tools/provision_psk_581a.py            # read-only
    sudo .venv/bin/python tools/provision_psk_581a.py --write    # re-key
    sudo systemctl start fprintd

pyusb is already a dependency of this repository, so `uv sync` puts it in
`.venv`. Running the venv interpreter directly keeps the dependency available
under sudo.
"""

import argparse
import hashlib
import struct
import sys
import time

try:
    import usb.core
    import usb.util
except ImportError:  # pragma: no cover - dependency hint
    print("[-] pyusb is required: pip install pyusb", file=sys.stderr)
    raise SystemExit(1)

VENDOR_ID = 0x27C6
PRODUCT_ID = 0x581A

FLAGS_MESSAGE_PROTOCOL = 0xA0

CMD_NOP = 0x00
CMD_FIRMWARE = 0xA8
CMD_PRESET_PSK_WRITE = 0xE0
CMD_PRESET_PSK_READ = 0xE4

PRESET_PSK_TAG_READ = 0xBB020001
PRESET_PSK_TAG_WRITE = 0xBB010003

# Wbdi.dll prefixes 0xE0 writes with this 10-byte header.
PRE_FLAGS = bytes.fromhex("56a5bb956b7c8d9e0000")

# Whitebox-encrypted all-zero 32-byte PSK (SecWhiteEncrypt output).
PSK_WHITE_BOX = bytes.fromhex(
    "ec35ae3abb45ed3f12c4751f1e5c2cc05b3c5452e9104d9f2a3118644f37a04b"
    "6fd66b1d97cf80f1345f76c84f03ff30bb51bf308f2a9875c41e6592cd2a2f9e"
    "60809b17b5316037b69bb2fa5d4c8ac31edb3394046ec06bbdacc57da6a756c5"
)

ZERO_PSK = bytes(32)
ZERO_PSK_DIGEST = hashlib.sha256(ZERO_PSK).digest()

# Keys the driver knows; used only to explain the current digest.
PSK_5XX = bytes(16) + bytes.fromhex("a0b0c0d0e0f00102030405060708090a")

KNOWN_DIGESTS = {
    hashlib.sha256(ZERO_PSK).hexdigest(): "all-zero (driver key)",
    hashlib.sha256(PSK_5XX).hexdigest(): "Goodix 5xx",
    hashlib.sha256(bytes([0xFF]) * 32).hexdigest(): "erased flash",
}


def encode_message_pack(payload: bytes, flags: int = FLAGS_MESSAGE_PROTOCOL) -> bytes:
    header = struct.pack("<BH", flags, len(payload))
    header += bytes([sum(header) & 0xFF])
    return header + payload


def encode_cmd(cmd: int, payload: bytes = b"", checksum: bool = True) -> bytes:
    data = struct.pack("<BH", cmd, len(payload) + 1) + payload
    data += bytes([(0xAA - sum(data)) & 0xFF if checksum else 0x88])
    return encode_message_pack(data)


def write_packet(ep_out, data: bytes, timeout_ms: int = 1000) -> None:
    for offset in range(0, len(data), 64):
        ep_out.write(data[offset:offset + 64], timeout=timeout_ms)


def read_packet(ep_in, timeout_ms: int = 1000):
    """Return (flag, payload) for one USB packet.

    Only the outer 0xA0 transport header is stripped. The payload still starts
    with the inner pack header (flag, length); see unwrap_pack().
    """
    try:
        raw = bytes(ep_in.read(64, timeout=timeout_ms))
    except usb.core.USBTimeoutError:
        return None, None

    if len(raw) < 4:
        return None, raw

    flag = raw[0]
    total = struct.unpack("<H", raw[1:3])[0] + 4
    buf = bytearray(raw)
    deadline = time.time() + timeout_ms / 1000.0

    while len(buf) < total and time.time() < deadline:
        try:
            chunk = bytes(ep_in.read(min(total - len(buf), 16384),
                                     timeout=timeout_ms))
        except usb.core.USBTimeoutError:
            break
        if not chunk:
            break
        buf.extend(chunk)

    return flag, bytes(buf[4:total])


def unwrap_pack(payload):
    """Strip the inner pack header (flag, length) and the trailing checksum.

    GM168 replies nest a pack inside the 0xA0 transport: the pack length counts
    the command-specific data plus one checksum byte.
    """
    if not payload or len(payload) < 4:
        return None

    length = struct.unpack("<H", payload[1:3])[0]
    if length < 1 or len(payload) < 3 + length:
        return None

    return payload[3:3 + length - 1]


def read_reply(ep_in, timeout_ms: int = 1000):
    """Read and discard the ACK, then return the command reply pack."""
    read_packet(ep_in, timeout_ms)  # ACK
    return read_packet(ep_in, timeout_ms)[1]


def send_cmd(ep_out, ep_in, cmd: int, payload: bytes = b"", reply: bool = True):
    write_packet(ep_out, encode_cmd(cmd, payload))
    return read_reply(ep_in) if reply else read_packet(ep_in)


def find_device():
    dev = usb.core.find(idVendor=VENDOR_ID, idProduct=PRODUCT_ID)
    if dev is None:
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
        print(f"[-] Cannot claim the device: {exc}", file=sys.stderr)
        print("    Stop fprintd first: sudo systemctl stop fprintd",
              file=sys.stderr)
        raise SystemExit(2)

    cfg = dev.get_active_configuration()
    intf = cfg[(0, 0)]
    ep_out = usb.util.find_descriptor(
        intf, custom_match=lambda e: usb.util.endpoint_direction(
            e.bEndpointAddress) == usb.util.ENDPOINT_OUT)
    ep_in = usb.util.find_descriptor(
        intf, custom_match=lambda e: usb.util.endpoint_direction(
            e.bEndpointAddress) == usb.util.ENDPOINT_IN)

    if ep_out is None or ep_in is None:
        print("[-] Could not find the bulk endpoints.", file=sys.stderr)
        raise SystemExit(2)

    # Drop stale packets from a previous session.
    for _ in range(8):
        try:
            ep_in.read(1024, timeout=20)
        except usb.core.USBTimeoutError:
            break

    return dev, ep_out, ep_in


def read_firmware(ep_out, ep_in) -> str:
    reply = send_cmd(ep_out, ep_in, CMD_FIRMWARE, b"\x00\x00")
    data = unwrap_pack(reply)
    if data is None:
        return "(no reply)"
    return data.split(b"\x00")[0].decode("ascii", errors="replace")


def read_psk_digest(ep_out, ep_in):
    """Return SHA256(PSK) as bytes, or None when the read failed."""
    payload = struct.pack("<IIII", len(ZERO_PSK), 0, PRESET_PSK_TAG_READ, 0)
    reply = send_cmd(ep_out, ep_in, CMD_PRESET_PSK_READ, payload)
    data = unwrap_pack(reply)

    if data is None or len(data) < 9:
        return None
    status, flags, length = struct.unpack("<BII", data[:9])
    if status != 0x00 or flags != PRESET_PSK_TAG_READ or length != len(ZERO_PSK):
        return None
    return data[9:9 + length]


def write_zero_psk(ep_out, ep_in) -> bool:
    inner = (PRE_FLAGS
             + struct.pack("<I", PRESET_PSK_TAG_WRITE)
             + struct.pack("<I", len(PSK_WHITE_BOX))
             + PSK_WHITE_BOX)
    # GM168 chunk header: total length, chunk length, offset.
    payload = struct.pack("<III", len(inner), len(inner), 0) + inner

    print("[*] Sending 0xE0 preset-PSK write (all-zero key)...")
    write_packet(ep_out, encode_cmd(CMD_PRESET_PSK_WRITE, payload))
    ack = read_packet(ep_in, 1000)
    reply = read_packet(ep_in, 1000)

    if ack[1] is None and reply[1] is None:
        print("[-] No reply to the PSK write.", file=sys.stderr)
        return False

    # The status byte differs between firmware builds (0x00 or 0x01), so the
    # digest readback below is the authoritative check.
    print(f"[*] Write reply: {reply[1].hex() if reply[1] else '(none)'}")
    return True


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read or re-key the Goodix 27c6:581a TLS PSK.")
    parser.add_argument(
        "--write", action="store_true",
        help="write the all-zero PSK (default is a read-only report)")
    parser.add_argument(
        "--force", action="store_true",
        help="write even if the sensor already reports the all-zero key")
    args = parser.parse_args()

    dev, ep_out, ep_in = find_device()
    try:
        send_cmd(ep_out, ep_in, CMD_NOP, b"\x00\x00\x00\x00", reply=False)

        firmware = read_firmware(ep_out, ep_in)
        print(f"[*] Firmware: {firmware}")

        if args.write and not firmware.startswith("GFUSB_GM168"):
            print(f"[-] Refusing to write: firmware {firmware!r} is not a "
                  f"GM168 build.", file=sys.stderr)
            return 1

        digest = read_psk_digest(ep_out, ep_in)
        if digest is None:
            print("[-] Could not read SHA256(PSK).", file=sys.stderr)
            return 1

        digest_hex = digest.hex()
        print(f"[*] Current SHA256(PSK): {digest_hex}")
        print(f"[*] Recognised key: {KNOWN_DIGESTS.get(digest_hex, 'none')}")

        if digest == ZERO_PSK_DIGEST and not args.force:
            print("[+] Sensor already uses the driver's all-zero key.")
            return 0

        if not args.write:
            print("[*] Read-only report. Pass --write to re-key to all-zero.")
            return 0

        if not write_zero_psk(ep_out, ep_in):
            return 1

        # Verify the result instead of trusting the 0xE0 status byte.
        for _ in range(5):
            time.sleep(0.2)
            new_digest = read_psk_digest(ep_out, ep_in)
            if new_digest == ZERO_PSK_DIGEST:
                print(f"[+] Readback SHA256(PSK): {new_digest.hex()} - OK")
                print("[+] Sensor re-keyed to the all-zero key.")
                print("[*] Restart fprintd and run fprintd-enroll.")
                return 0

        print("[-] The digest did not change; the write was not accepted.",
              file=sys.stderr)
        return 1
    finally:
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
