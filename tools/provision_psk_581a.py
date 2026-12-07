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
import os
import struct
import sys
import time

if __package__:
    from . import gm168_usb
else:
    _TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    import gm168_usb

VENDOR_ID = gm168_usb.VENDOR_ID
PRODUCT_ID = gm168_usb.PRODUCT_ID

FLAGS_MESSAGE_PROTOCOL = gm168_usb.FLAGS_MESSAGE_PROTOCOL

CMD_NOP = gm168_usb.CMD_NOP
CMD_FIRMWARE = gm168_usb.CMD_FIRMWARE
CMD_PRESET_PSK_WRITE = gm168_usb.CMD_PRESET_PSK_WRITE
CMD_PRESET_PSK_READ = gm168_usb.CMD_PRESET_PSK_READ

PRESET_PSK_TAG_READ = gm168_usb.PRESET_PSK_TAG_READ
PRESET_PSK_TAG_WRITE = gm168_usb.PRESET_PSK_TAG_WRITE

# Wbdi.dll prefixes 0xE0 writes with this 10-byte header.
PRE_FLAGS = bytes.fromhex("56a5bb956b7c8d9e0000")

# Whitebox-encrypted all-zero 32-byte PSK (SecWhiteEncrypt output).
PSK_WHITE_BOX = bytes.fromhex(
    "ec35ae3abb45ed3f12c4751f1e5c2cc05b3c5452e9104d9f2a3118644f37a04b"
    "6fd66b1d97cf80f1345f76c84f03ff30bb51bf308f2a9875c41e6592cd2a2f9e"
    "60809b17b5316037b69bb2fa5d4c8ac31edb3394046ec06bbdacc57da6a756c5"
)

ZERO_PSK = gm168_usb.ZERO_PSK
ZERO_PSK_DIGEST = gm168_usb.ZERO_PSK_DIGEST
PSK_5XX = gm168_usb.PSK_5XX
KNOWN_DIGESTS = gm168_usb.KNOWN_DIGESTS

encode_message_pack = gm168_usb.encode_message_pack
encode_cmd = gm168_usb.encode_cmd
write_packet = gm168_usb.write_packet
read_packet = gm168_usb.read_packet
unwrap_pack = gm168_usb.unwrap_pack
read_reply = gm168_usb.read_reply
send_cmd = gm168_usb.send_cmd
find_device = gm168_usb.find_device
read_firmware = gm168_usb.read_firmware
read_psk_digest = gm168_usb.read_psk_digest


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
        gm168_usb.dispose_device(dev)


if __name__ == "__main__":
    raise SystemExit(main())
