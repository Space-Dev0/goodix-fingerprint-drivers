#!/usr/bin/env python3
"""Non-destructive USB, SPI, OTP, and reset diagnostics for Goodix 27c6:581a.

By default this script performs read-only queries matching the Windows driver's
pre-SPI activation sequence (`0x00` -> `0xA8` -> `0xE4` -> `0xA2 {05 14}` ->
`0x82` -> `0xA6`) and never sends destructive flash writes (`0xE0` or `0xA4`).

Optional hardware probes:
    --mcu-reset     Send `0xA2 {03 32}` (McuResetFpAndMcu), wait for USB
                    re-enumeration, and re-test `0xA2 {05 14}` + `0x82`.
    --probe-0xae    Temporarily toggle `0xAE` power-button isolation ON, probe
                    `0xA2`/`0x82`, then unconditionally restore `0xAE` OFF.

Usage:
    sudo systemctl stop fprintd
    sudo .venv/bin/python tools/diagnose_581a.py
    sudo .venv/bin/python tools/diagnose_581a.py --mcu-reset
    sudo systemctl start fprintd
"""

import argparse
import os
from pathlib import Path
import struct
import sys
import time
from typing import Optional

if __package__:
    from . import gm168_usb
else:
    _TOOLS_DIR = os.path.dirname(os.path.abspath(__file__))
    if _TOOLS_DIR not in sys.path:
        sys.path.insert(0, _TOOLS_DIR)
    import gm168_usb

EXTRA_SPI_REGS = (0x0020, 0x0080, 0x0106, 0x0122, 0x0126)

USB_SPEED_NAMES = {
    1: "1.5 Mbps (low)",
    2: "12 Mbps (full)",
    3: "480 Mbps (high)",
    4: "5000 Mbps (super)",
    5: "10000 Mbps (super+)",
}


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None


def find_sysfs_usb_dir(
    bus: Optional[int],
    address: Optional[int],
    sysfs_root: Path = Path("/sys/bus/usb/devices"),
) -> Optional[Path]:
    """Locate the Linux sysfs directory matching USB (bus, address)."""
    if bus is None or address is None or not sysfs_root.is_dir():
        return None
    want_bus = str(bus)
    want_dev = str(address)
    for entry in sorted(sysfs_root.iterdir()):
        if ":" in entry.name or not entry.is_dir():
            continue
        if _read_text(entry / "busnum") == want_bus and _read_text(entry / "devnum") == want_dev:
            return entry
    return None


def read_sysfs_pm(sysfs_dir: Optional[Path]) -> dict[str, str]:
    """Read sysfs USB descriptor fallbacks and runtime PM attributes."""
    if sysfs_dir is None:
        return {}
    fields = {
        "power/control": sysfs_dir / "power" / "control",
        "power/runtime_status": sysfs_dir / "power" / "runtime_status",
        "power/autosuspend_delay_ms": sysfs_dir / "power" / "autosuspend_delay_ms",
        "bcdDevice": sysfs_dir / "bcdDevice",
        "speed": sysfs_dir / "speed",
        "manufacturer": sysfs_dir / "manufacturer",
        "product": sysfs_dir / "product",
        "serial": sysfs_dir / "serial",
    }
    result: dict[str, str] = {}
    for key, path in fields.items():
        val = _read_text(path)
        if val is not None:
            result[key] = val
    return result


def _format_bcd_device(dev, sysfs_pm: dict[str, str]) -> str:
    bcd = getattr(dev, "bcdDevice", None)
    if isinstance(bcd, int):
        return f"{bcd >> 8:x}.{bcd & 0xFF:02x} (0x{bcd:04x})"
    sys_bcd = sysfs_pm.get("bcdDevice")
    if sys_bcd:
        try:
            val = int(sys_bcd, 16)
            return f"{val >> 8:x}.{val & 0xFF:02x} (0x{val:04x})"
        except ValueError:
            return sys_bcd
    return "(unknown)"


def _format_speed(dev, sysfs_pm: dict[str, str]) -> str:
    sys_speed = sysfs_pm.get("speed")
    if sys_speed:
        return f"{sys_speed} Mbps"
    speed = getattr(dev, "speed", None)
    if isinstance(speed, int):
        return USB_SPEED_NAMES.get(speed, f"code {speed}")
    return "(unknown)"


def print_usb_info(
    dev, ep_out, ep_in, sysfs_dir: Optional[Path], sysfs_pm: dict[str, str]
) -> None:
    """Print USB descriptor and sysfs runtime PM state."""
    bus = getattr(dev, "bus", None)
    addr = getattr(dev, "address", None)
    vid = getattr(dev, "idVendor", gm168_usb.VENDOR_ID)
    pid = getattr(dev, "idProduct", gm168_usb.PRODUCT_ID)

    print(f"[*] Device: {vid:04x}:{pid:04x} (bus={bus}, addr={addr})")
    print(f"[*] bcdDevice: {_format_bcd_device(dev, sysfs_pm)}")
    print(f"[*] Speed: {_format_speed(dev, sysfs_pm)}")

    mfg = gm168_usb.get_string_descriptor(dev, getattr(dev, "iManufacturer", None)) or sysfs_pm.get("manufacturer")
    prod = gm168_usb.get_string_descriptor(dev, getattr(dev, "iProduct", None)) or sysfs_pm.get("product")
    serial = gm168_usb.get_string_descriptor(dev, getattr(dev, "iSerialNumber", None)) or sysfs_pm.get("serial")
    print(f"[*] Strings: mfg={mfg!r}, product={prod!r}, serial={serial!r}")

    ep_out_addr = getattr(ep_out, "bEndpointAddress", None)
    ep_out_mps = getattr(ep_out, "wMaxPacketSize", None)
    ep_in_addr = getattr(ep_in, "bEndpointAddress", None)
    ep_in_mps = getattr(ep_in, "wMaxPacketSize", None)
    out_str = f"0x{ep_out_addr:02x}(mps={ep_out_mps})" if isinstance(ep_out_addr, int) else repr(ep_out_addr)
    in_str = f"0x{ep_in_addr:02x}(mps={ep_in_mps})" if isinstance(ep_in_addr, int) else repr(ep_in_addr)
    print(f"[*] Endpoints: OUT={out_str}, IN={in_str}")

    if sysfs_dir is not None:
        print(f"[*] Sysfs: {sysfs_dir}")
        for key in ("power/control", "power/runtime_status", "power/autosuspend_delay_ms"):
            print(f"[*]   {key}: {sysfs_pm.get(key, '(unreadable)')}")
    else:
        print("[*] Sysfs: (not found)")


def print_basic_mcu_state(ep_out, ep_in, label: str = "") -> str:
    """Run 0x00 NOP, 0xA8 Firmware, and 0xE4 PSK digest queries."""
    prefix = f"[{label}] " if label else ""
    nop_ok = gm168_usb.send_nop(ep_out, ep_in)
    print(f"[*] {prefix}0x00 NOP: {'ACK' if nop_ok else 'NO REPLY'}")

    firmware = gm168_usb.read_firmware(ep_out, ep_in)
    print(f"[*] {prefix}0xA8 Firmware: {firmware}")

    digest = gm168_usb.read_psk_digest(ep_out, ep_in)
    if digest is None:
        print(f"[*] {prefix}0xE4 PSK digest: (unavailable)")
    else:
        digest_hex = digest.hex()
        known = gm168_usb.KNOWN_DIGESTS.get(digest_hex, "unknown / custom key")
        print(f"[*] {prefix}0xE4 PSK digest: {digest_hex} ({known})")

    return firmware


def probe_spi_and_chip_id(
    ep_out,
    ep_in,
    label: str = "",
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> tuple[Optional[tuple[int, int]], Optional[bytes], dict[int, Optional[bytes]]]:
    """Run 0xA2 {05 14} sensor reset, settle 15 ms, then sweep 0x82 registers."""
    prefix = f"[{label}] " if label else ""
    t0 = clock_fn()
    reset_raw = gm168_usb.reset_sensor(ep_out, ep_in, flags=0x05, duration_ms=0x14)
    elapsed_ms = (clock_fn() - t0) * 1000.0

    parsed_reset = gm168_usb.parse_reset_reply(reset_raw)
    if parsed_reset is not None:
        status, irq = parsed_reset
        print(
            f"[*] {prefix}0xA2 {{05 14}} reset ({elapsed_ms:.1f} ms): "
            f"raw={reset_raw.hex()} -> status=0x{status:02x}, irq=0x{irq:04x}"
        )
    else:
        raw_desc = reset_raw.hex() if reset_raw is not None else "(no reply)"
        print(f"[*] {prefix}0xA2 {{05 14}} reset ({elapsed_ms:.1f} ms): raw={raw_desc}")

    sleep_fn(0.015)

    chip_raw = gm168_usb.read_sensor_reg(ep_out, ep_in, 0x0000, 4)
    print(f"[*] {prefix}0x82 reg 0x0000 (chip ID): {gm168_usb.describe_chip_id(chip_raw)}")

    reg_values: dict[int, Optional[bytes]] = {}
    reg_parts: list[str] = []
    for addr in EXTRA_SPI_REGS:
        val = gm168_usb.read_sensor_reg(ep_out, ep_in, addr, 2)
        reg_values[addr] = val
        reg_parts.append(f"0x{addr:04x}={val.hex() if val is not None else 'none'}")
    print(f"[*] {prefix}0x82 extra regs (2B each): {', '.join(reg_parts)}")

    return parsed_reset, chip_raw, reg_values


def print_otp_report(ep_out, ep_in) -> None:
    """Query 0xA6 (64-byte OTP) and print CRC/calibration summary."""
    otp = gm168_usb.read_otp(ep_out, ep_in, 0x40)
    if otp is None:
        print("[*] 0xA6 OTP: (no reply)")
        return
    print(f"[*] 0xA6 OTP ({len(otp)} bytes): {otp.hex()}")
    if len(otp) != 64:
        return

    nonzero = sum(1 for b in otp if b != 0)
    cal = gm168_usb.decode_otp(otp)
    print(
        f"[*] OTP summary: non_zero={nonzero}/64, "
        f"FT(info={cal.ft_info_valid}, dac={cal.ft_dac_valid}, bytes={otp[0x32:0x36].hex()}), "
        f"MT(info={cal.mt_info_valid}, dac={cal.mt_dac_valid}, bytes={otp[0x2E:0x32].hex()})"
    )
    tcode_str = f"0x{cal.tcode:x}" if cal.tcode is not None else "none"
    diff_str = f"0x{cal.diff:02x}" if cal.diff is not None else "none"
    print(
        f"[*] OTP selected: source={cal.dac_source}, dac={cal.dac.hex()}, "
        f"tcode={tcode_str}, diff={diff_str}, fdt_offset={cal.fdt_offset}"
    )


def probe_ec_ctrl(
    ep_out,
    ep_in,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> tuple[Optional[tuple[int, int]], Optional[bytes], dict[int, Optional[bytes]]]:
    """Test 0xAE power-button isolation ON, then always restore OFF."""
    print("[*] Enabling 0xAE power-button isolation (ON)...")
    on_reply = gm168_usb.set_ec_ctrl(ep_out, ep_in, True)
    print(f"[*] 0xAE ON reply: {on_reply.hex() if on_reply is not None else '(no reply)'}")
    try:
        probe_spi_and_chip_id(ep_out, ep_in, label="0xAE=ON", sleep_fn=sleep_fn, clock_fn=clock_fn)
    finally:
        print("[*] Restoring 0xAE power-button isolation (OFF)...")
        off_reply = gm168_usb.set_ec_ctrl(ep_out, ep_in, False)
        print(f"[*] 0xAE OFF reply: {off_reply.hex() if off_reply is not None else '(no reply)'}")

    return probe_spi_and_chip_id(
        ep_out, ep_in, label="0xAE=OFF", sleep_fn=sleep_fn, clock_fn=clock_fn
    )


def run_mcu_reset_and_reenumerate(
    dev,
    ep_out,
    ep_in,
    device_finder=gm168_usb.find_device,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
    wait_timeout_s: float = 10.0,
):
    """Send `0xA2 {03 32}` (McuResetFpAndMcu), wait for USB detach, and re-open."""
    print("[*] Sending 0xA2 {03 32} (McuResetFpAndMcu: full sensor + MCU BOR reboot)...")
    try:
        reply = gm168_usb.send_cmd(
            ep_out, ep_in, gm168_usb.CMD_RESET, bytes([0x03, 0x32]), reply=True, timeout_ms=1000
        )
        unwrapped = gm168_usb.unwrap_pack(reply)
        desc = unwrapped.hex() if unwrapped is not None else (reply.hex() if reply else "(no reply)")
        print(f"[*] 0xA2 {{03 32}} pre-detach reply: {desc}")
    except Exception as exc:
        print(f"[*] 0xA2 {{03 32}} triggered USB detach as expected ({exc})")

    gm168_usb.dispose_device(dev)
    sleep_fn(0.8)

    deadline = clock_fn() + wait_timeout_s
    while clock_fn() < deadline:
        try:
            new_dev, new_out, new_in = device_finder(exit_on_error=False)
        except gm168_usb.USBError:
            new_dev = None
            new_out = None
            new_in = None
        if new_dev is not None and new_out is not None and new_in is not None:
            bus = getattr(new_dev, "bus", None)
            addr = getattr(new_dev, "address", None)
            print(f"[+] Device re-enumerated (bus={bus}, addr={addr})")
            return new_dev, new_out, new_in
        sleep_fn(0.25)

    return None, None, None


def _print_assessment(parsed_reset: Optional[tuple[int, int]], chip_raw: Optional[bytes]) -> None:
    irq_str = f"0x{parsed_reset[1]:04x}" if parsed_reset is not None else "unknown"
    if not chip_raw or len(chip_raw) < 4:
        print(
            f"[!] Result: 0x82 chip ID read failed ({gm168_usb.describe_chip_id(chip_raw)}) "
            f"and 0xA2 IRQ={irq_str}."
        )
        return
    if all(b == 0 for b in chip_raw[:4]):
        print(
            f"[!] Result: Sensor SPI returned zeros ({chip_raw[:4].hex(' ')}) and 0xA2 IRQ={irq_str} "
            "(MCU answered USB, but sensor die did not respond on SPI)."
        )
        return
    if all(b == 0xFF for b in chip_raw[:4]):
        print(
            f"[!] Result: Sensor SPI returned all 0xff ({chip_raw[:4].hex(' ')}) and 0xA2 IRQ={irq_str} "
            "(MISO stuck high / floating)."
        )
        return
    print(f"[+] Result: Sensor SPI responding ({gm168_usb.describe_chip_id(chip_raw)}).")


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Non-destructive USB/SPI/OTP diagnostic report for Goodix 27c6:581a."
    )
    parser.add_argument(
        "--mcu-reset",
        action="store_true",
        help="send 0xA2 {03 32} (McuResetFpAndMcu), wait for USB re-enumeration, and re-probe SPI",
    )
    parser.add_argument(
        "--probe-0xae",
        action="store_true",
        help="temporarily toggle 0xAE power-button isolation ON/OFF around 0xA2/0x82 probes",
    )
    return parser


def run_diagnostics(
    args,
    device_finder=gm168_usb.find_device,
    sysfs_root: Path = Path("/sys/bus/usb/devices"),
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
) -> int:
    """Execute the requested diagnostic probes and return process exit code."""
    dev, ep_out, ep_in = device_finder(exit_on_error=True)
    try:
        sysfs_dir = find_sysfs_usb_dir(
            getattr(dev, "bus", None), getattr(dev, "address", None), sysfs_root=sysfs_root
        )
        sysfs_pm = read_sysfs_pm(sysfs_dir)
        print_usb_info(dev, ep_out, ep_in, sysfs_dir, sysfs_pm)

        print_basic_mcu_state(ep_out, ep_in)
        parsed_reset, chip_raw, _ = probe_spi_and_chip_id(
            ep_out, ep_in, sleep_fn=sleep_fn, clock_fn=clock_fn
        )
        print_otp_report(ep_out, ep_in)

        if args.probe_0xae:
            parsed_reset, chip_raw, _ = probe_ec_ctrl(
                ep_out, ep_in, sleep_fn=sleep_fn, clock_fn=clock_fn
            )

        if args.mcu_reset:
            new_dev, new_out, new_in = run_mcu_reset_and_reenumerate(
                dev,
                ep_out,
                ep_in,
                device_finder=device_finder,
                sleep_fn=sleep_fn,
                clock_fn=clock_fn,
            )
            if new_dev is None or new_out is None or new_in is None:
                dev = None
                print("[-] Timed out waiting for 27c6:581a to re-enumerate after --mcu-reset.", file=sys.stderr)
                return 2
            dev, ep_out, ep_in = new_dev, new_out, new_in
            print_basic_mcu_state(ep_out, ep_in, label="post-MCU-reset")
            parsed_reset, chip_raw, _ = probe_spi_and_chip_id(
                ep_out, ep_in, label="post-MCU-reset", sleep_fn=sleep_fn, clock_fn=clock_fn
            )
            print_otp_report(ep_out, ep_in)

        _print_assessment(parsed_reset, chip_raw)
        return 0
    finally:
        gm168_usb.dispose_device(dev)


def main() -> int:
    parser = build_arg_parser()
    args = parser.parse_args()
    return run_diagnostics(args)


if __name__ == "__main__":
    raise SystemExit(main())
