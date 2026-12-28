# grundfos-ble

[![CI](https://github.com/83noit/grundfos-ble/actions/workflows/ci.yml/badge.svg)](https://github.com/83noit/grundfos-ble/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/grundfos-ble)](https://pypi.org/project/grundfos-ble/)
[![Python](https://img.shields.io/pypi/pyversions/grundfos-ble)](https://pypi.org/project/grundfos-ble/)
[![License: MIT](https://img.shields.io/github/license/83noit/grundfos-ble)](https://github.com/83noit/grundfos-ble/blob/main/LICENSE)

An async, typed Python library for Grundfos circulator pumps that talk **GENIbus over
Bluetooth LE**. GENIbus is Grundfos's own protocol for reading and setting up its pumps. The
supported pumps are the **ALPHA2 GO**, the **ALPHA HWR** (family 52, type 7, for example
an ALPHA 15-58F) and the **ALPHA3** (family 52, type 1, for example an ALPHA3 25-40 180).

The message layer doesn't care how the bytes travel, and each pump's list of values is plain
data. That should make related Grundfos Bluetooth pumps (SCALA1) easier to add later, but none
works yet.

**This is an early release.** It reads what the pump is doing and its settings. It can also change
an **ALPHA2 GO**'s settings, but only the ones you allow; by default it changes nothing. On an
ALPHA3 or ALPHA HWR it only reads until an owner's [write test](#testing-writes-on-your-pump) has
passed on that model.

It was written for the Home Assistant integration
[ha-grundfos-ble](https://github.com/83noit/ha-grundfos-ble), but it doesn't need Home
Assistant.

This project has nothing to do with Grundfos. Product names are only there to say which pumps
it works with.

**Safety.** A circulator pump is part of your heating. This library can change how the
pump runs if you let it, and wrong settings can stop the water moving. The library has been tested on one ALPHA2 GO, on ALPHA HWRs of two owners and on one
owner's ALPHA3, and comes with no warranty (see the [licence](https://github.com/83noit/grundfos-ble/blob/main/LICENSE)).
Use it at your own risk.

## What it does

- Reads the pump's Bluetooth advertisement (the short broadcast it keeps sending,
  under service UUID `0xFE5D`), including the flag that says someone just pressed its
  Bluetooth button.
- Connects through [ble-bond](https://github.com/83noit/ble-bond) (built on bleak and
  bleak-retry-connector), pairs on every connection, and talks GENIbus
  over the pump's one GENI characteristic. It's been run through ESPHome Bluetooth proxies and,
  with the command line, from a Mac. On a local Linux (BlueZ) adapter it registers the pairing
  agent BlueZ needs when a new bond is expected (`BleTransport(..., pairing=True)`); nobody
  has tried that on a real pump yet. On Windows, a failed pairing isn't recognised as
  `PairingRequired` and shows up as `GrundfosConnectionError` instead.
- GENIbus replies don't say which request they answer, so the library matches each reply to
  its request by its shape. If a request doesn't get its reply, it closes the connection, so a
  late answer can't be mistaken for the next one.
- Reads flow, head, power, voltage, current, speed, electronics temperature, control and
  operation mode, setpoint, factory limits, the panel setting, flow limiters, AutoNight, alarms,
  warnings and, if the pump has them, statistics, temperatures and energy. There's no typed
  reader for the stored panel presets: fetch them with `GrundfosPump.get_object` and
  `registry.alpha2go.panel_preset`.
- Records a session for a support request or a test fixture (`grundfos_ble.capture`): the
  identity, every object it knows and the probe, with every frame, leaving out the serial
  number, production code and the pump's name by default.
- Changes an ALPHA2 GO's control mode, setpoints, flow limiters and AutoNight, and starts and stops
  it, if you allow it. On the other pumps the write methods raise `NotSupported`. See Known
  limitations below.

## Install

```sh
pip install grundfos-ble
```

You need Python 3.13 or newer. It pulls in `ble-bond>=1.0,<2` and `bleak>=3.0.2`; ble-bond
brings `bleak-retry-connector` (and `dbus-fast` on Linux).

## Usage

```python
import asyncio

from bleak import BleakScanner

from grundfos_ble import BleTransport, GrundfosPump, PairingRequired


async def main() -> None:
    device = await BleakScanner.find_device_by_address("AA:BB:CC:DD:EE:FF")
    if device is None:
        raise SystemExit("Pump not found")

    transport = BleTransport(device, name="My pump")
    pump = GrundfosPump(transport)

    try:
        await transport.connect()  # pairs (encrypts) every time
    except PairingRequired:
        print("Press the pump's Bluetooth button and connect again within 3 seconds")
        raise

    try:
        identity = await pump.read_identity()
        values = await pump.read_measurements()
        print(identity.model, values.flow_m3h, "m³/h", values.head_m, "m", values.power_w, "W")
    finally:
        await transport.disconnect()


asyncio.run(main())
```

`BleTransport` also works as an async context manager: `async with BleTransport(device) as
transport:` connects on the way in and disconnects on the way out.

The library never scans by itself; you hand it a `BLEDevice`. Under Home Assistant, that
device comes from the Bluetooth integration, and Home Assistant picks the proxy.

## Command line

`grundfos-ble` talks to a pump through your computer's own Bluetooth adapter. (It can't use an
ESPHome proxy: only Home Assistant can reach those.) Every command except `write-test` only
reads, and none sends raw bytes you type in.

```console
$ grundfos-ble scan                      # pumps nearby, with their advertisement flags
$ grundfos-ble scan --watch --seconds 300 # every change of a pump's advertisement
$ grundfos-ble pair AA:BB:CC:DD:EE:FF    # waits for the Bluetooth button, then pairs
$ grundfos-ble info AA:BB:CC:DD:EE:FF    # identity, model and software versions
$ grundfos-ble read AA:BB:CC:DD:EE:FF --json
$ grundfos-ble probe AA:BB:CC:DD:EE:FF   # which optional objects answer, and their versions
$ grundfos-ble get AA:BB:CC:DD:EE:FF 88/25
$ grundfos-ble watch AA:BB:CC:DD:EE:FF --interval 60 --verbose-timings
$ grundfos-ble capture AA:BB:CC:DD:EE:FF session.hex --note "display: 1.0 m3/h"
```

`pair` adds a new bond (a saved pairing) on the pump. The pump has kept at least three at once,
but nobody knows its limit and it has no way to forget one, so only pair computers you'll keep
using. `info` and `capture` leave out the serial number, production code and the name you gave
the pump unless you add `--include-private`, so you can share what they print. `capture` writes
the same file format that `grundfos_ble.testing` reads. Put `-v` before the command to log every
frame. To ask for a pump this library doesn't support yet, see [Asking for a new
pump](https://github.com/83noit/ha-grundfos-ble/blob/main/docs/new-pump.md).

On a Mac, the address is a CoreBluetooth UUID, not a MAC address: copy it from `scan`. Your
terminal needs Bluetooth permission (System Settings → Privacy & Security → Bluetooth), and
during `pair` macOS asks whether to connect to the pump: say yes before the button window
closes. The pump only takes one connection at a time, so close the GO app and pause Home
Assistant (disable the integration entry) while you use the command line.

### Testing writes on your pump

`write-test` checks that your pump accepts changes, and helps this library support more pumps. **It
changes how the pump runs for a few minutes**, then puts every setting back and checks that the
motor turns:

```console
$ grundfos-ble write-test AA:BB:CC:DD:EE:FF report.txt
$ grundfos-ble write-test AA:BB:CC:DD:EE:FF report.txt --include-stop
$ grundfos-ble write-test AA:BB:CC:DD:EE:FF report.txt --restore   # if a test was cut short
```

Only run it when nothing depends on the pump: turn off, and let cool, every heat source that needs
it to carry heat away. The command starts with the full warning, reads the pump, lists each change
and waits for you to type `TEST`. It moves each setpoint by a twentieth of its range (up
when it can), tries each control mode, the flow limiters and AutoNight, and with `--include-stop`
stops and starts the pump. It all happens in one go, and you don't have to cut the pump's power.

If something fails or you press Ctrl-C, it still puts the settings back. If it can't, because the
pump is out of range for example, it tells you so and `--restore` does it later. The report holds
the readings and every message sent and received. It leaves out the serial number, production
code, the pump's name and its address, so you can share it. Don't share the `.settings.json` file
that appears next to it while the test runs: it holds the address.

An ALPHA HWR can rest by itself, between two temperatures or outside its weekly schedule. If its
motor stands still at the end, the test says so and doesn't pass: run it again when the pump turns.

## Pairing, in one paragraph

The pump drops any connection that isn't encrypted within about two seconds, and it only
accepts a new pairing for about three seconds after you press its Bluetooth button. The bond
then lives on the adapter or proxy that paired. In testing, the pump kept at least three bonds
at once: a phone, an ESPHome proxy and a Mac. Every connection still has to call `pair()`;
with a bond, that's just a quick re-encrypt. You get `PairingRequired` when the pump turns the
pairing down (ESP-IDF reason 82 through an ESPHome proxy, or BlueZ `AuthenticationFailed`). If
a connection comes up but the pump never answers, `reply_seen` stays false; outside pairing
that points at the radio, not the bond, so don't re-pair because of it. Nobody has seen a pump
lose a bond yet, so we don't know what that looks like. A local BlueZ adapter would keep
reconnecting with the old bond and never pair again, so call `remove_bluez_bond(device)` before
re-pairing through one, after pressing the button. If an ESPHome proxy's firmware can't pair,
you get `PairingUnsupported`; the pump only answers encrypted connections, so that proxy needs
a newer ESPHome. `BleTransport.last_source` names the adapter or proxy the last attempt went
through, so you can tell which path a refusal came from.

## Protocol

A GENIbus telegram looks like `SD LEN DA SA APDU… CRC16` (CRC-16/CCITT, start value 0xFFFF,
inverted). Requests start `27 … E7 F8`, replies `24 … F8 E7`, and frames go out in 20-byte
pieces. Most values live in class-10 "data objects", addressed by `(id, sub-id)`. Their replies
start with a `status type version size` header and carry big-endian floats. The full list, with
where each item comes from, is in
[docs/protocol.md](https://github.com/83noit/grundfos-ble/blob/main/docs/protocol.md).

## Known limitations

**Writing is new, and only switched on for the ALPHA2 GO.** One XX-75 passed the whole write test on
2026-12-23. The ALPHA3 and ALPHA HWR writes come from other projects' recordings and measurements,
and have only been tried against a simulated pump here, so their write methods raise `NotSupported`
until an owner's test passes. Starting and stopping are switched on separately, once a test with
`--include-stop` has passed. A pump only takes the changes you allow, so upgrading never starts
writes by itself:

    pump = GrundfosPump(
        transport,
        permissions=WritePermissions(
            modes={
                ControlMode.CONSTANT_CURVE: 2500,  # never below 2500 rpm
                ControlMode.CP_AUTOADAPT: None,    # has no setpoint, so no minimum
            },
            start=True,
        ),
    )
    await pump.read_identity()  # nothing is written before the library knows which pump it is

Flow limiters, AutoNight, start and stop each have their own permission. A mode with a setpoint
needs a minimum, in the pump's own units (Pa, rpm or m³/s): lower setpoints are refused, and so is
switching to a mode whose stored setpoint is lower. These checks live in `GrundfosPump` only: `BleTransport.request()` and the
GENIbus encoders send whatever you give them.

How the write methods behave:

- Each pump's profile says what may be written. The ALPHA2 GO takes control modes, setpoints, flow
  limiters, AutoNight, start and stop; the ALPHA3 takes control modes, the constant-pressure
  setpoint and AutoNight; the ALPHA HWR takes control modes, setpoints, flow
  limiters, start and stop. No pump takes alarm reset.
- A constant-flow setpoint past a flow limiter that is on is refused, and so is switching to
  constant flow with such a setpoint stored. Pressure and speed setpoints can't be compared with a
  flow limit; the pump applies its limiter by itself.
- **A stopped pump stays stopped, even after a power cut** (measured on an ALPHA2 GO, 75 s without
  power). Don't stop it this way if a relay or thermostat powers it when circulation is needed: it
  would have power and not turn. `start()` or a button on its panel starts it again.
- Choosing a setting on the panel overwrites the setpoint stored for that control mode.
- The value must be inside the range the pump itself reports. If the range can't be read, or the
  pump is stopped or under another control source, you get `WriteRefused` and nothing is sent.
  Its `reason` says why, with the values involved, so a program can explain it in its own words.
- A setpoint also selects its control mode. With `only_if_running=True` it is refused instead when
  the pump runs another mode, for example because someone chose one on the panel.
- A write is sent once and never repeated. If the acknowledgement is lost, the library reconnects
  and reads what the pump holds.
- The result comes from reading the pump back: applied, or adjusted when the pump holds or runs
  another value. Otherwise you get `WriteFailed`, whose `outcome` says whether the pump refused it,
  changed only the control mode, took a value below your minimum, or couldn't be confirmed.
- If a new control mode would be left running below your minimum, the library goes back to the
  previous mode, unless someone stopped the pump or chose another mode meanwhile.
  `WriteFailed.may_be_below_minimum` says when the pump may still run too low. If you cancel
  such a write, it finishes first, which can take some seconds. After cancelling any other write,
  read the pump before trying again.

Reads have a limit too: the advertisement parser only checks the length, not the `03 01 00`
prefix.

## Development

```sh
nix develop          # or: uv sync --group dev && source .venv/bin/activate
ruff check . && ruff format --check .
mypy
pytest --cov
```

Measurements, operation state, statistics and the other optional objects are tested against
frames recorded from a real ALPHA2 GO (`src/grundfos_ble/testdata/`, which other projects can
use as `grundfos_ble.testing.FIXTURES`). Identity and string reads are only tested on
hand-built or ALPHA HWR frames, and the Bluetooth connection (`establish_connection`) is always
mocked. If you add recordings, use the same format (`>` request, `<` notification pieces)
rather than building frames by hand.

## Status

Alpha. The process and motor values were checked against the display of one ALPHA2
GO. That pump also gave sensible-looking answers for the operation state, panel setting, flow
limiters, AutoNight, alarms, warnings, statistics, temperatures and energy, with no fault
active. The other objects come from recorded traffic or from documentation for related pumps.
A recording from one ALPHA HWR (an ALPHA 15-58F) matches what the Grundfos GO app showed for
it, and its owner has it running in Home Assistant. Recordings from two more ALPHA HWRs, on older
and newer pump software, cover both versions of the motor-state object (2 and 3), which share one
layout. A recording from one ALPHA3 (a 25-40 180) matches what the GO app showed for flow, head,
power, speed, energy and operating hours, and its owner has it running in Home Assistant.
Recordings from an ALPHA3 25-60 180 show the same objects, but haven't been checked against the
app. The ALPHA3 keeps flow and pressure in its own object
(93/289) and has no temperatures, panel or flow-limiter objects. Nothing has been tried on other
pump families.

## Acknowledgements

This library was written from the GENIbus specification and from frames recorded on real
pumps. The Bluetooth link, including the BlueZ pairing agent adapted from alpha-hwr, lives in
[ble-bond](https://github.com/83noit/ble-bond), which carries alpha-hwr's MIT notice. No code
from the projects below is used here, but their published protocol research made this
possible:

- [esphome-alpha2go](https://github.com/Birkemosen/esphome-alpha2go) (GPL-3.0): ALPHA2 GO traffic captures and object layouts
- [alpha-hwr](https://eman.github.io/alpha-hwr/) (MIT): ALPHA HWR protocol documentation
- [gofree](https://github.com/tatutsa888/gofree) (MIT): SCALA1 protocol documentation
- [esphome-grundfos-alpha3](https://github.com/Seba65439/esphome-grundfos-alpha3) (MIT): ALPHA3 decoders

## Licence

MIT, see [LICENSE](https://github.com/83noit/grundfos-ble/blob/main/LICENSE).
