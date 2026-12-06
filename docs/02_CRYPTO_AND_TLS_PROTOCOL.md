# Cryptography & Proprietary TLS Protocol

## 1. Background & Security Context

Modern Goodix fingerprint sensors communicate over an encrypted channel to prevent malicious USB devices or bus sniffers from intercepting raw biometric images (a vulnerability known as biometric replay attacks).

In late 2023, security researchers at **Neodyme** published research ([CVE-2023-45866](https://neodyme.io/blog/goodix/)) analyzing the Goodix Windows biometric driver stack. They discovered that:
1. The Windows driver and Goodix MCU negotiate standard **TLS 1.2** wrapped inside custom USB bulk packets.
2. The TLS handshake utilizes **TLS-PSK (Pre-Shared Key)** ciphersuites or custom ECDHE key exchanges.
3. On devices using Pre-Shared Keys, the PSK is either a known constant or a random per-device key provisioned at the factory. The sensor exposes only `SHA256(PSK)`, so the driver must already know the key before the handshake.

---

## 2. TLS Architecture over USB

The Goodix protocol encapsulates TLS records directly inside Bulk-OUT and Bulk-IN transfers:

```
+-------------------------------------------------------------------------+
|                        Goodix USB Packet Structure                      |
|                                                                         |
|  Byte 0       Byte 1       Byte 2..3 (LE)   Byte 4..N                   |
| +-----------+------------+----------------+---------------------------+ |
| | Flag      | Command    | Length         | TLS Record Payload        | |
| | 0xb0/0xb2 | 0x00       | uint16         | (RFC 5246 TLS Record)     | |
| +-----------+------------+----------------+---------------------------+ |
+-------------------------------------------------------------------------+
```

### 2.1 Packet Encapsulation Formats

1. **Control / Handshake (`Flag = 0xb0`)**:
   Used for unencrypted or initial TLS handshake exchange:
   - ClientHello
   - ServerHello
   - ServerKeyExchange
   - ClientKeyExchange
   - ChangeCipherSpec / Finished

2. **Encrypted Application Data (`Flag = 0xb2`)**:
   Used once the TLS session is established:
   - Byte 0: `0xb2` (GOODIX_FLAGS_TLS_DATA)
   - Byte 1..8: Session counter / sequence / IV token
   - Byte 9..N: OpenSSL/GnuTLS encrypted payload

---

## 3. The TLS-PSK Handshake Sequence

The driver implements the client side of the TLS 1.2 handshake using OpenSSL:

```
Host (libfprint)                                MCU (Goodix 581a)
       |                                                |
       | ------ 1. ClientHello (TLS_PSK_WITH_AES) ----->|
       |                                                |
       | <----- 2. ServerHello -------------------------|
       | <----- 3. ServerKeyExchange (PSK Identity Hint)|
       | <----- 4. ServerHelloDone ---------------------|
       |                                                |
       | ------ 5. ClientKeyExchange (PSK Identity) --->|
       | ------ 6. ChangeCipherSpec ------------------->|
       | ------ 7. Finished (HMAC encrypted) ---------->|
       |                                                |
       | <----- 8. ChangeCipherSpec --------------------|
       | <----- 9. Finished (HMAC encrypted) -----------|
       |                                                |
================ Secure TLS Session Established ================
       |                                                |
       | ------ Encrypted Command (Mode 5 Scan) ------->|
       | <----- Encrypted 7,684-byte Image Data --------|
```

### 3.1 Pre-Shared Key (PSK) Matching

During `ClientKeyExchange`, the MCU requests authentication via a Pre-Shared Key.
The GM168 does not expose the key itself: tag `0xbb020001` returns
`SHA256(PSK)`, which cannot be reversed into the key. Units have been observed
with different provisioned keys, so the driver no longer assumes a single key.

At activation the driver reads the digest and compares it with the keys it
knows (`goodix_581a_psk_candidates` in `goodix581a.c`):

| Key | Value | SHA256(PSK) |
| --- | --- | --- |
| all-zero | 32 × `0x00` | `66687aad…5f2925` |
| Goodix 5xx | 16 × `0x00`, then `a0 b0 c0 d0 e0 f0 01 02 03 04 05 06 07 08 09 0a` | `7c0df86d…06f7f1` |
| erased flash | 32 × `0xff` | `af961376…9c4051` |

The digests are computed at runtime with GLib, so adding a key only means
appending it to the table. When the digest matches, that key is handed to the
TLS server for the handshake. When it does not, the driver logs the digest and
still attempts the handshake with the legacy all-zero key; if that fails, the
error reports the digest instead of resetting the sensor, because a key
mismatch is persistent and a port reset cannot change it.

#### 3.1.1 Re-keying a sensor whose PSK is unknown

Factory-provisioned and Windows Hello units normally store a random 32-byte key,
so their digest matches no table entry and the key cannot be recovered from the
digest. There are two ways to make such a unit work:

1. **Re-key the sensor to the all-zero key** with
   `tools/provision_psk_581a.py`. This is the intended path when Windows is
   not installed on the same machine.
2. **Extract the Windows-provisioned key** from the DPAPI SYSTEM store (TLV
   `0xbb010002`) when both operating systems must keep working.

The provisioning tool sends `0xE0` (`PresetPskWrite`) in normal application
mode, using the GM168 chunked framing and the whitebox-encrypted blob for the
all-zero key. It does not erase or reflash firmware, and it never sends `0xA4`
(`McuEraseApp`). The status byte of `0xE0` is not reliable across firmware
builds, so the tool verifies the result by reading `0xE4` (tag `0xbb020001`)
again and checking that the digest is now `66687aad…5f2925`:

```sh
uv sync                                            # once, installs pyusb
sudo systemctl stop fprintd
sudo .venv/bin/python tools/provision_psk_581a.py          # read-only
sudo .venv/bin/python tools/provision_psk_581a.py --write  # re-key
sudo systemctl start fprintd
```

> **Dual-boot warning:** re-keying changes the key Windows Hello stored. Windows
> will not recognise the sensor until it re-pairs it, which changes the key
> again. Prefer extracting the Windows key if Windows must keep working.

Running the tool without `--write` only reads the firmware version and the PSK
digest, so it is safe to use for diagnostics. `--force` repeats the write even
when the digest already reports the all-zero key; it is only useful to verify
the write path and is not needed for normal provisioning.

### 3.2 Handshake Failure Handling

`SSL_accept()` runs in the TLS serve thread, so activation waits for its result
at the last handshake stage instead of assuming success. If the MCU's `Finished`
record fails decryption (for example `error:1C800066:Provider routines::cipher
operation failed`), the driver forwards the alert OpenSSL generated and reports
the handshake error. Without this check activation would continue on a dead
session, the MCU would answer the first image request with a TLS-request
command (`0xd0`), and the run would surface as `Command timed out: 0x20`.

A rejected handshake can leave the MCU without usable TLS key state, and after
a reboot the sensor otherwise derives its `Finished` record from stale key
material. GM168 firmware needs its preset-PSK read (`0xE4`, tag `0xbb020001`)
before the handshake to restore that state. The legacy 5xx and 511 drivers do
this as `ACTIVATE_CHECK_PSK`; the 581a sequence now performs the same read as
well, uses the returned SHA256 digest to select the matching key (see 3.1) and
restores the key state before the handshake. Without the read a unit
reproduced the failure after every restart, and with it the same unit
handshakes on the first activation.

If a handshake still fails, the 581a driver additionally resets the USB port
(releasing and re-claiming the interface) and retries activation once. The
sensor may need some time to recover after that reset, so an immediate retry
can still fail; in that case the error says that the sensor keeps rejecting
the handshake. A full power-off (shutdown, unplug the charger, hold the power
button for about 20 seconds) is the fallback.

That recovery only applies when the sensor's key is known. If the PSK digest
does not match any candidate, the driver reports the digest and the handshake
error without resetting the sensor: the key is genuinely different, so neither
a port reset nor a power cycle can make the handshake succeed.

---

## 4. Encrypted Data Transmission & Decryption

Once the TLS tunnel is established, raw biometric image requests are issued through the TLS socket:

1. **Issue Command**: The host encrypts `goodix_581a_get_image_mode5` (or Mode 1 for calibration) using `SSL_write()`.
2. **Transfer**: The encrypted payload is wrapped with header byte `0xb2` and sent across Bulk OUT `0x01`.
3. **Receive**: The MCU captures the image from the sensor die into internal SRAM, encrypts it with AES-GCM / AES-CBC, and transmits it via Bulk IN `0x83` in multiple 4,096-byte USB chunks.
4. **Reassembly & Decryption**:
   - The driver strips the 9-byte transport header.
   - Feeds the bytes into `SSL_read()`.
   - Produces the exact 7,684-byte decrypted binary buffer containing raw pixel data.
