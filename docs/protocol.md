# GENIbus over Bluetooth LE, as spoken by the Grundfos ALPHA2 GO

What this library speaks, and how sure we are of each part. The tables tag every item with
where it comes from:

- **measured**: this project read it from a real ALPHA2 GO and checked it against the pump's
  display or a clock.
- **answered**: a real ALPHA2 GO gave a sensible-looking value, but there was nothing to check
  it against.
- **captured**: seen in Grundfos GO app traffic that the esphome-alpha2go author recorded on an
  ALPHA2 GO 25-90. Only the facts are taken: that project is GPL, and none of its code is used
  here.
- **documented**: described for a related pump (ALPHA HWR = family 52 type 7, ALPHA3, SCALA1),
  but not yet seen on an ALPHA2 GO.

The objects the library reads or writes are defined, with the same tags, in
`grundfos_ble/registry/alpha2go.py`. The QH coefficients (93/180–184, 93/200) and the clock
(94/101) are listed here for reference only; they aren't in the registry.

The ALPHA HWR (family 52 type 7) answers the same objects, with the same types and versions. A
recording from an ALPHA 15-58F (`testdata/alpha_hwr`) matched what the Grundfos GO app showed,
except that it leaves the electronics temperature at zero bytes and turns down AutoNight
(90/8). Older ALPHA HWR software answers the motor state (87/69) as version 2 rather than 3,
with the same layout (see [ALPHA HWR motor-state versions](#alpha-hwr-motor-state-versions)).
The tags below still describe the ALPHA2 GO.

## Transport

| Item | Value | Status |
|---|---|---|
| Advertised service UUID | 0xFE5D (Bluetooth SIG member UUID of Grundfos A/S) | measured |
| Service data | `03 01 00 fam type ver mode flags tail(2)`; `fam type` = 52 6 for the ALPHA2 GO, 52 7 for the ALPHA HWR | measured (flags per SCALA1 docs) |
| Flag bits | 0x10 button pressed (~4 s, pairing window), 0x01 client connected, 0x02 alarm, 0x04 warning, 0x08 LED blinking | 0x10 measured, rest documented |
| GATT characteristic | `859cffd1-036e-432a-aa28-1a0085b87ba9`, write-without-response + notify | measured |
| Write size | ≤ 20 bytes per write, whatever the MTU | captured, documented |
| Reply size | ≤ 20 bytes per notification; reassemble to LEN + 4 | measured |
| Encryption | mandatory; unencrypted link dropped ~2 s after connect; SMP accepted ~3 s after the button; at least three bonds coexist (phone, proxy and Mac) | measured |
| While a client is connected | the pump stops advertising (none for 97.6 s while the GO app was connected); 0x01 seen only as a client disconnected | measured |
| Advertising interval | continuous; how often you hear it depends on the receiver: several times a second on a Mac, about every 8 s through Home Assistant | measured |

## Telegram

```
SD  LEN  DA  SA  APDU…  CRC-hi CRC-lo
```

- SD: 0x27 request, 0x26 message (no reply), 0x24 reply, 0x25 error reply.
- LEN: bytes from DA to the last APDU byte.
- DA/SA: pump 0xE7, client 0xF8 (requests `27 LL E7 F8`, replies `24 LL F8 E7`); broadcast 0xFF.
- CRC-16/CCITT, poly 0x1021, init 0xFFFF, result inverted, big-endian, over LEN..last APDU byte.
- APDU: `class`, `(op << 6) | len`, data (≤ 63 bytes). Request op: 0 GET, 2 SET, 3 INFO.
  Reply ack: 0 OK, 1 class unknown, 2 ID unknown, 3 illegal operation.

Everything in this section comes from the GENIbus Protocol Specification (Grundfos, 2005),
and has been measured on the ALPHA2 GO.

## Classic classes

| Class | Use here | Status |
|---|---|---|
| 2 measured data | IDs 148/149/150 = unit family/type/version (`34 06 00`) | captured; advert bytes agree (measured) |
| 3 commands | 2 reset alarm (SCALA1), 5 stop, 6 start (while stopped, 86/8 reports setpoint 0; a stop outlasts a power cut), 7 remote, 8 local, 21 constant flow, 22 constant speed, 23 proportional pressure, 24 constant pressure, 25 min, 26 max | 5, 6 measured on an ALPHA2 GO, rest documented |
| 5 reference values | ID 1 `ref_rem` answers 255 = unsupported | captured |
| 7 ASCII strings | 1 product name, 8 product number, 9 serial, 10 production code, 17 unit name, 19 model, 21 GSC file, 50 software, 58 BLE software, 100 ECU id; reply = NUL-terminated string | captured |
| INFO | head byte VI/BO/SIF, UNIT/ZERO/RANGE, Grundfos unit table | spec |

## Class-10 data objects

GET is `0A 03 id sub-hi sub-lo`, and you can chain several of those in one request. Each
object in the reply comes as `status type(2) version size(3) data(size)`. The reply names the
object's **type**, not the id you asked for, so replies are matched up by their order.

SET is `0A (0x80|len) id sub type(2) version size(3) data`, and the pump answers
`0A 01 status` (0 OK, 2 busy, 4 failed).

Floats are big-endian IEEE-754. `7F FF FF FF` means "not available" (and, in a SET, "keep what's
stored"), and `FF C0 00 00` is NaN.

| Object | Type | Layout | Status |
|---|---|---|---|
| 93/290 process values | 565 v2, 36 B | flow m³/s @0, Δp Pa @4, N/A @8 @12, media °C @16, ΔT @20, flow m³/h @24, head m @28, "kv" @32 | measured (temps N/A on a heating pump) |
| 87/69 motor state | 256 v3 (v2 on older ALPHA HWR software, same layout), 41 B | grid V @0, DC-link V @4, A @8, W @12, W @16 (shaft?), rpm @20, NaN @24 @28, electronics °C @32 | measured (v2 answered); @16/@32 meaning unconfirmed |
| 86/8 realised operation | 303, 7 B | source u8, operation mode u8, control mode u8, setpoint f32 (Pa / rpm / m³/s). In proportional pressure, the point on the curve at the present flow, not the setpoint stored in 86/18 ([below](#proportional-pressure)) | captured; answered on the ALPHA2 GO |
| 86/6 local request, 86/10 control-mode request (RW) | 303 | same; SET 86/10 as `00 06 mode 7F FF FF FF` | captured |
| 86/13,15,17,19,21,39 factory limits | 301, 28 B | default, min, max, resulting min, Kp, Ti, Td | captured; 13, 15, 17, 39 answered on the ALPHA2 GO |
| 86/14,16,18,20,22,40 user setpoint (RW) | 302, 18 B | feedback id u16, setpoint f32, Kp, Ti, Td; write = read-modify-write | captured (20/22 unverified); 14, 16, 18, 40 answered on the ALPHA2 GO |
| 86/350 panel setting | 868, 1 B | enum 0–20 | captured; answered on the ALPHA2 GO |
| 86/351–359 panel presets | 869, 5 B | mode u8, setpoint f32 | captured |
| 86/600, 86/601 flow limiters (RW) | 895, 18 B | id, enabled, limit m³/s, Kp, Ti, Td. An ALPHA HWR 15-29 switched 86/600 off while its control mode (86/10) was changed | captured; answered on the ALPHA2 GO |
| 86/620, 86/621 limiter ranges | 897 v1, 9 B | id, lower, upper (m³/s) | captured; answered on the ALPHA2 GO |
| 90/8 AutoNight (RW) | 333, 1 B | bool | captured; answered on the ALPHA2 GO |
| 90/4 PP curve | 286, 25 B | quadratic u8, foot point, ?, c0, c1, c2, foot point min | captured |
| 93/180–184, 93/200 QH coefficients | 1114 / 563 | floats | captured |
| 88/0 alarms, 88/11 warnings | 570 | uint16 codes, 0-terminated | answered on the ALPHA2 GO (no fault active yet) |
| 93/1 statistics | 248 v2, 28 B | start count u32, starts 1 h u16, starts 24 h u16, operating time s u32, running time 24 h s u32, last cycle s u32, power-ups u32, power-on time s u32 | operating time and last cycle measured; rest answered. Cumulative since commissioning; survives power loss |
| 93/300 temperatures | 534 v2, 13 B | media, PCB, ambient °C (floats), then one byte | answered on the ALPHA2 GO |
| 87/1 energy | 232 v1, 26 B | float64 joules @0; f32 @8, u16 @12, f32 @14, repeated float64 @18 unconfirmed | answered on the ALPHA2 GO |
| 94/101 clock | 322, 12 B | local wall clock | documented (HWR), not implemented |

Error codes follow the GENI ErrorCode enum (`registry/alpha2go.py::ErrorCode`). The ALPHA2 GO
manual's table maps the codes on the pump's display like this: E1 → 51, E2 → 40,
E3 → 4/72/76/85/132, E4 → 57, E9 → 25.

## Measured values (one ALPHA2 GO)

| Date | Flow | Head | Grid | DC-link | Current | Power | Speed | Temp |
|---|---|---|---|---|---|---|---|---|
| 2026-11-07 | 1.427 m³/h | 0.148 m | 235.2 V | 332.7 V | 0.038 A | 4.01 W | 1640 rpm | 44 °C |
| 2026-11-09 | 0.995 m³/h | 0.434 m | 230.6 V | 324.0 V | 0.038 A | 4.01 W | 1658 rpm | 39 °C |

On 2026-11-07 the pump's display showed 1.4 m³/h, 0.1 m, 4 W and 1640 rpm. The frames are in
`src/grundfos_ble/testdata/alpha2go/`.

## ALPHA HWR motor-state versions

Two ALPHA 15-58 165 GF 9H XT pumps (family 52 type 7) of one owner, recorded on 2026-12-02
(`src/grundfos_ble/testdata/alpha_hwr/motor-v2-2026-12-02.hex` and `motor-v3-…`). Both report
BLE software 92811431V06.00.01.00001; the pump software differs, and with it the version of
87/69:

| Pump software | 87/69 | Flow | Head | Grid | DC-link | Current | Power | @16 | Speed | @32 |
|---|---|---|---|---|---|---|---|---|---|---|
| 92601618V03.00.00.00695 | v2, 41 B | 0.990 m³/h | 2.61 m | 117.1 V | 164.6 V | 0.192 A | 16.5 W | 17.2 W | 3522 rpm | zero bytes |
| 92601618V04.01.01.02200 (a 15-29, 2027-01-02) | v2, 41 B | 0.269 m³/h | 1.68 m | 119.4 V | 167.8 V | 0.089 A | 5.81 W | 5.90 W | 2752 rpm | zero bytes |
| 92601618V04.02.01.02539 | v3, 41 B | 0.906 m³/h | 3.83 m | 116.4 V | 162.4 V | 0.238 A | 24.2 W | 24.0 W | 4162 rpm | zero bytes |

The two versions have the same size, and every v3 field reads as a plausible value at the same
offset in v2: the DC-link voltage is the rectified grid voltage (× √2 within 2 %), the power
factor (W ÷ V·A) is 0.73 and 0.87, @16 sits within 1 W of @12, and @24 to @40 are byte for
byte the same in both (NaN, NaN, zero bytes, `01 00 00 00 00`). The library therefore decodes
v2 with the v3 layout. Nobody has compared the v2 values with the GO app or the pump's display
yet, so treat v2 as **answered**, not measured. Any other version is still refused with
`ObjectVersionError`. The process values (93/290) are v2 on both pumps.

## Proportional pressure

The stored setpoint (86/18) is the top of a curve: the head rises with the flow and reaches it at
high flow. The running setpoint (86/8) is the point on the curve at the present flow. Measured with
the library's write test:

| Pump | Flow in the reading closest to it | Stored (86/18) | Running (86/8) |
|---|---|---|---|
| ALPHA HWR 15-29 | 0.26 m³/h | 29250 Pa | 13677 Pa |
| ALPHA HWR 15-29 | 0.26 m³/h | 28000 Pa | 12958 Pa |
| ALPHA3 25-60 180 | 0.57 m³/h | 29412 Pa | 17364 Pa |
| ALPHA2 GO XX-75 | 3.4 m³/h | 41912 Pa | 41912 Pa |

So a change of this setpoint can only be confirmed from 86/18.

## Open questions

- What 93/290 @8, @12 and @32, and 87/69 @16, @24 and @28 mean on the ALPHA2 GO.
- What changed between 87/69 v2 and v3: nothing visible in the data.
- Which sensor 87/69 @32 reads: it doesn't match the PCB temperature in 93/300 (42 °C against
  37 °C).
- What the alarm objects look like while a fault is active.
- Whether the alarm and warning advert flags work on the ALPHA2 GO as they do on the SCALA1.
  The "client connected" flag (0x01) is no use for spotting another client: the pump stops
  advertising while one is connected, and 0x01 has only turned up as a client disconnected.
- What a pump does after losing a bond. Nobody has seen that happen yet.
- The pairing (SMP) details. We assume Just Works (no code to type), and "no input, no output"
  works through ESPHome proxies.
