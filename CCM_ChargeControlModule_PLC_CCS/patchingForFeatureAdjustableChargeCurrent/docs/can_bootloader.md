# The CCM's CAN bootloader, as used by readout.py and flash.py

The CCM (NXP MPC5605B) has a resident UDS bootloader in the protected boot sector 0x0..0x7FFF.
Everything below was reconstructed from the bootloader code and confirmed on the bench.

## Transport

- CAN 500 kbit/s, 11-bit IDs. **Request 0x733** (tester → CCM), **response 0x73B**. The
  application and the bootloader use the same IDs.
- ISO-TP (ISO 15765-2), normal addressing. TransferData carries up to 128 data bytes.
- Hold a session with TesterPresent (`3E 00` / `3E 80`) every ~2 s.

## Entering the bootloader from the running application

| Request | Response | Meaning |
|---|---|---|
| `10 03` | `50 03 00 32 01 F4` | application: extended session |
| `10 02` | `50 02 00 32 01 F4` | application: programming session → **the CCM resets into the bootloader**; the cyclic 0x5E* frames stop |
| `3E 00` every 0.3 s | `7E 00` | until the bootloader answers (~1–2 s). Without requests it returns to the application after ~5 s |
| `10 02` | `50 02 00 32 13 88` | bootloader: programming session. The `13 88` (P2* 50 s) identifies the bootloader; the application answers `01 F4` |

Use `10 02` in the bootloader, not `10 03`: in session 03, the services 31/34/36/37 are refused
with NRC 0x24.

## Read-out: ReadMemoryByAddress (0x23), no security

```
23 14 <address, 4 bytes BE> <length, 1 byte>   ->   63 <data>
```

- Only the **bootloader** serves 0x23. The application answers NRC 0x11.
- No security access is needed.
- The bootloader answers only with single frames, so at most **6 bytes** per request; a request
  for 7 bytes gets no answer. The whole 768 KiB code flash needs 131072 requests, which took
  182 s on the bench.
- `readout.py` reads 0x0..0xBFFFF (boot sector included), retries a request up to 3 times, ends
  with `11 01` (reset back into the application) and writes nothing to the CCM.

## Security access (0x27): seed → key

`27 01` → `67 01 <seed, 4 bytes BE>`; `27 02 <key, 4 bytes BE>` → `67 02`. Two wrong keys lock
the access (NRC 0x35), so do not guess keys. The seed changes on each request. Primitive:
CRC-16/MODBUS (poly 0xA001 reflected, init 0xFFFF).

```
s0..s3 = seed bytes, MSB first
buf    = [0x65, 0x96, s0, s1, s2, s3, 0xAC, 0x53]
v      = ror32(seed, 1) if popcount(seed) is odd else seed
v0..v3 = bytes of v, LSB first          (v0 = v & 0xFF)
w      = s0 % 3 == 0:  v1<<24 | v0<<16 | v3<<8 | v2
         s0 % 3 == 1:  v0<<24 | v1<<16 | v2<<8 | v3      (byte-swapped v)
         s0 % 3 == 2:  v2<<24 | v3<<16 | v0<<8 | v1
key    = w XOR ((crc16(buf[0:6]) << 16) + crc16(buf[2:8]))      (32 bit)
```

Implemented in `ccmcan.key_from_seed()`. Bench example: seed `F3C15D1D` → key `8FC66D56`
(accepted). To check: `python flash.py --seed 0xF3C15D1D`.

## Flash sequence (flash.py)

| # | Request | Response | Meaning |
|---|---|---|---|
| 1 | enter the bootloader | | see above |
| 2 | `27 01` / `27 02 <key>` | `67 01 <seed>` / `67 02` | unlock |
| 3 | `31 01 FF 00 01` | (`7F 31 78`) `71 01 FF 00 …` | erase 0x8000..0xBFFFF (application region) and the valid marker; ~4.5 s |
| 4 | `34 00 44 <addr4> <size4>` | `74 20 00 82` | RequestDownload from 0x8000 |
| 5 | `36 <counter> <≤128 bytes>` … | `76 <counter>` | TransferData; the counter starts at 01 and wraps FF → 00 |

TransferData details (bootloader functions 0x309C and 0x3066): the answer carries the
bootloader's own expected counter, which it then increments. A block with the expected counter
is written. A block with the previous counter (a repeat) is answered positively but **not**
written, and the counter is still incremented. A lost answer followed by a repeat therefore moves
the bootloader's counter one ahead; `flash.py` takes the next counter from the answer and, if a
repeat's answer is lost as well (the next send gets NRC 0x73), from that NRC. Any other counter
gets NRC 0x73.

The CCM's flow control asks for 2 ms between consecutive frames. Through the car's gateway (OBD
connector) frames get lost at that rate; `flash.py` resends the block and widens the spacing
(4, 8, 16 ms, at most 20 ms).
| 6 | `37` | `77` | RequestTransferExit |
| 7 | `31 01 FF 01 01` | `71 01 FF 01 …` | **finalize**: checks the image, writes the valid marker |
| 8 | `11 01` | `51 01` | reset → the new application starts |

Bench timing: entry ~2 s, erase 4.5 s, about 2540–2830 blocks at ~60 ms each (~2.5–3 min),
finalize 0.1 s. The payload is 0x8000 up to the last non-erased byte. The bytes of the valid
marker (0x80C0..0x80C7) are sent blank, because the bootloader writes them itself at finalize.
NRCs seen: 0x22 conditions not correct, 0x24 sequence error, 0x31 out of range, 0x33 security
access denied, 0x35 invalid key, 0x72 programming failure, 0x73 wrong block sequence counter.

## Image acceptance

At finalize, the bootloader writes the valid marker (`90 48 24 42 FF FF FF FF` at 0x80C0) only
if:

1. **The compatibility header matches:** application bytes 0x8010, 0x8011, 0x8012 & 0xF0, 0x8015
   and 0x8016 equal the bootloader's bytes at 0x08, 0x09, 0x0A & 0xF0, 0x0D and 0x0E. A patch
   that does not touch the header keeps these.
2. **The segment table is valid:** u16 count at 0x801E, then `{start u32, end u32 inclusive}`
   pairs at 0x8020, all within 0x8000..0xBFFFF.
3. **The CRC matches:** CRC-16/MODBUS (poly 0xA001 reflected) with the **start value from the
   u16 at 0x8013**, run over the segments in table order, equals the u16 at **0x801C**.

There is no signature. A changed byte inside a segment requires a recomputed 0x801C, which
`patch.py` does (`ccmcan.fix_crc`). `flash.py` runs the same checks before it sends anything, and
refuses an image that fails them.

At boot, the bootloader checks only the marker. If the marker is valid, it jumps straight to the
application at 0x8000, without a CAN listening window. If not, it stays in its CAN service loop.
For what this means for recovery, see [recovery.md](recovery.md).
