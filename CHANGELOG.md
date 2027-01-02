# Changelog

Notable changes, newest first. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/). Before 1.0, a minor release (0.3 to 0.4) may break
the API or change defaults; a patch release only fixes bugs.

## [Unreleased]

## [0.9.0b3] - 2027-01-02

Beta. The library can now change an ALPHA HWR's settings too, and only the ones you allow. By default
nothing is allowed.

### Added

- Changing an ALPHA HWR's control mode, setpoints and flow limiters, and starting and stopping it.

### Changed

- `write-test` also tries constant flow and the flow limiters when a limiter is on. It makes that
  limiter a little stricter for a moment and never switches it off, and keeps constant flow inside it.

### Fixed

- Changing the proportional-pressure setpoint reported "below the minimum allowed" and went back to
  the control mode before, though the pump had taken it. In this mode the pump runs at a point on a
  curve that follows the flow, so the change is now judged by the setpoint the pump stores. An
  ALPHA HWR showed it, and an ALPHA3 reads the same way.
- Changing the control mode could leave a flow limiter off that was on: an ALPHA HWR lost its maximum
  flow limiter that way. The library now watches the limiters after a change of control mode or
  setpoint or a start and switches them on again. After a stop it only watches them, as a write might
  start the pump. `WriteResult.limiters_restored` names them. When one can't be confirmed, you get
  `WriteFailed` with `flow_limiter_may_be_off`, and the new outcome `LIMITER_LOST` if the change
  itself was applied. `write-test` checks the limiters after every step.
- `write-test` no longer refuses a pump that runs proportional pressure at low flow.

## [0.9.0b2] - 2026-12-30

Beta. The library can now change an ALPHA3's settings too, and only the ones you allow. By default
nothing is allowed. The ALPHA HWR stays read-only until an owner's `write-test` passes.

### Added

- Changing an ALPHA3's control mode, setpoints and AutoNight, and starting and stopping it. The `write-test` passed on an ALPHA3
  25-60 180 (thanks to [@prapse](https://github.com/prapse),
  [#8](https://github.com/83noit/grundfos-ble/issues/8)). Start and stop use the commands
  that [@tomwellnitz](https://github.com/tomwellnitz) found to work on an ALPHA3
  ([esphome#22652](https://github.com/esphome/esphome/pull/22652)).
- `GrundfosPump.start(force=True)` sends the start even if the pump says it already runs, for when
  its motor stands still all the same.

### Changed

- If the motor stands still at the end of a `write-test` though the pump says it runs, the test
  sends a start before it reports that the pump is not as it was.

## [0.9.0b1] - 2026-12-29

Beta, for ALPHA3 owners who want to run `write-test`: it now tries the speed too. Which pumps take
changes outside `write-test` is as in 0.8.0: the ALPHA2 GO only.

### Added

- The ALPHA3 profile also offers the constant-curve speed and the proportional-pressure setpoint,
  inside the range the pump reports, so `write-test` tries them too. Writing to an ALPHA3 stays
  switched off outside `write-test`.
- A recording of an ALPHA3 25-60 180 in `testdata/alpha3`, checked against the Grundfos GO app,
  with a test replaying it (thanks to [@lunawesley-sys](https://github.com/lunawesley-sys),
  ha-grundfos-ble#13).

## [0.8.0] - 2026-12-28

Everything in 0.8.0b1 to 0.8.0b3 below. This is the first stable release that can change a pump's
settings: an ALPHA2 GO's, and only the ones you allow. By default nothing is allowed. The ALPHA3 and
ALPHA HWR stay read-only until an owner's `write-test` passes. The write methods changed since 0.7.0:
see the breaking changes in 0.8.0b1.

## [0.8.0b3] - 2026-12-27

Beta. Copes better with slow Bluetooth proxies and links that drop early. What it can write, and to
which pumps, is as in 0.8.0b2.

### Fixed

- A reply whose pieces arrive more than half a second apart, as some Bluetooth proxies deliver them,
  is no longer thrown away. It has until the request's deadline to complete.
- A link that drops while `BleTransport.connect()` subscribes to replies raises `ConnectionLost`, no
  longer a plain `GrundfosConnectionError`, so callers can tell it from a pump they can't reach.

## [0.8.0b2] - 2026-12-23

Beta. Gives programs that control a pump, such as the Home Assistant integration, what they need to
explain a refused write and to warn their owner. It writes to the same pumps as 0.8.0b1.

### Added

- `set_setpoint(..., only_if_running=True)` is refused when the pump runs another control mode,
  instead of selecting this one. The pump is asked again just before the write.
- `WriteRefused.reason`, a `RefusalReason`, with the refused `value`, the limits `low` and `high` and
  the pump's `operation` where they apply.
- `WriteFailed.may_be_below_minimum`: the pump may be left running below the owner's minimum.

### Changed

- **Breaking:** `WriteRefused` takes its reason first, then the message.
- Starting and stopping a pump is switched on by its own `Profile.start_stop_enabled`, no longer by
  `writes_enabled`. Nothing changes for the ALPHA2 GO, which has both.

## [0.8.0b1] - 2026-12-23

Beta. This is the first release that can change a pump's settings: an ALPHA2 GO's, and only the ones
you allow. By default nothing is allowed. One ALPHA2 GO XX-75 passed the whole write test. The
ALPHA3 and ALPHA HWR stay read-only until an owner's `write-test` passes.

### Added

- `grundfos_ble.testing.SimulatedPump`, a pump that keeps state and can refuse, clamp, lag or lose a
  reply, so that projects using this library can test their writes without a real pump.
- `Profile.controls`: what may be written to each pump, and how. Anything a profile doesn't offer
  is refused. No pump offers alarm reset.
- `WriteResult` and `WriteOutcome`, returned by the write methods, and the exceptions
  `WriteRefused` (nothing was sent) and `WriteFailed` (sent, but refused, half applied or
  unconfirmed).
- `start()` and `stop()` return a `WriteResult` once the pump reports the new state. A pump stopped
  this way stays stopped, even after a power cut (measured on an ALPHA2 GO).
- `WritePermissions`: what a pump's owner allows, per control mode (each with a minimum setpoint)
  and for flow limiters, AutoNight, start and stop. Nothing is allowed by default.
- `grundfos-ble write-test`: tries each setting an ALPHA2 GO, ALPHA3 or ALPHA HWR offers, a little
  at a time, puts everything back and writes a report you can share. It warns and asks first.
- A recording of an ALPHA2 GO XX-75's setpoints, their limits and the flow limiter ranges.

### Changed

- **Breaking:** the write methods need `permissions=WritePermissions(...)`, and work on the ALPHA2 GO.
- If a new control mode would be left running below its minimum, the library goes back to the
  previous one, unless someone changed the pump meanwhile.
- Nothing is written before `read_identity()` has said which pump it is, unless you gave a profile.
- Writes are confirmed by reading the pump back, sent once and never repeated, and refused while
  the pump is stopped or under another control source.
- Setpoints and flow limits are patched into the bytes the pump sent, so its controller gains come
  back untouched. The encoders moved to `grundfos_ble.writes` and take those bytes.

### Removed

- `WRITES_ENABLED`, replaced by `Profile.writes_enabled`, so that writing is switched on pump by
  pump.
- `GrundfosPump(allow_writes=...)`, replaced by `permissions=WritePermissions(...)`.
- `GrundfosPump.command()` and `reset_alarm()`: no pump is known to take an alarm reset.
- `GrundfosPump.set_object()`, which could have written any bytes to any object, and
  `MODES_SEEN_ON_ALPHA2_GO`, replaced by the profile's controls.

### Fixed

- The setpoint range check compared whole units, so for constant flow (in m³/s) it let every
  realistic value through, zero and negative ones included. It was never reachable, as no
  release could write.
- A constant-flow setpoint past a flow limiter that is on is refused.
- A setpoint is refused when the pump's limits aren't available, and a flow limit is checked
  against the pump's range.

## [0.7.0] - 2026-12-22

Everything in 0.7.0b1 and 0.7.0b2 below. The ALPHA3 support is confirmed in Home Assistant by
the owner of the ALPHA3 25-40 180 the recording came from
([ha-grundfos-ble#13](https://github.com/83noit/ha-grundfos-ble/issues/13)). Plus:

### Added

- The recording of an ALPHA3 25-40 180 in `testdata/alpha3`, checked against the Grundfos GO
  app, with tests replaying it (thanks to [@atefcoco](https://github.com/atefcoco),
  ha-grundfos-ble#13).

## [0.7.0b2] - 2026-12-19

Beta: reads the ALPHA3 (family 52, type 1).

### Added

- `ALPHA3` profile (family 52, type 1), read-only. It reads flow and differential pressure from
  the ALPHA3's own object 93/289 (head at the pump's 9804 Pa per metre), the motor state as
  version 1, and alarms and warnings as type 233; the operation state, setpoints, statistics,
  energy and AutoNight are the ALPHA2 GO's. Checked against the Grundfos GO app with a recording
  from an ALPHA3 25-40 180 (thanks to the reporter of ha-grundfos-ble#13).
- `GrundfosPump.spec()` and `GrundfosPump.optional_objects()`: a pump's objects as its profile
  defines them.

### Changed

- `GrundfosPump` reads every object through its profile, and `read_identity()` switches to the
  pump's profile when the library has one. An object the profile lacks raises `NotSupported`
  without asking the pump. `probe_capabilities()` probes the profile's optional objects by
  default, and `decode_measurements()` takes an optional profile (the ALPHA2 GO's by default).
- The command line's `probe` and `watch` read the identity first, so they use the pump's profile.

## [0.7.0b1] - 2026-12-19

Beta, so Home Assistant can record an ALPHA3 (family 52, type 1) fully, for its new-pump
request.

### Added

- `capture.COLLECTION_OBJECTS` and `capture.read_objects()`: every object the library knows
  (the ALPHA2 GO's, plus the ALPHA3's flow and pressure object 93/289), asked once each and kept
  whatever type, version or size the pump answers with. A link lost to a silent object is
  brought up again and the rest are still asked, until three in a row go unanswered
  (`capture.MAX_SILENT_IN_A_ROW`).
- `UnexpectedReply`: a reply had the shape of the answer but was not the one asked for, such as
  another object type. It is a `RequestTimeout`, since it ends the request as the timeout it
  replaces would (link closed), and holds the frame as `raw`. `transport.UNEXPECTED_REPLY_GRACE`
  is how long the transport still waits for a matching reply after one (1 s).

### Changed

- Needs ble-bond 1.2, whose reply check can mark a frame as a mismatch and cut the wait
  short.

### Fixed

- A capture of a pump with no profile, such as an ALPHA3 (family 52, type 1), stopped after the
  operation state and held almost nothing. Such a pump keeps some known objects under another
  type (the ALPHA3 answers the alarms, 88/0, as type 233 rather than 570), which the typed reads
  took for a stray frame; the request timed out and closed the link. `record_capture()` now asks
  such a pump `COLLECTION_OBJECTS` instead of the typed reads, and no longer probes it.
- A reply of another object type than expected was skipped as a stray, so the request waited out
  its whole timeout (10 s) and lost the link. A stray or duplicated frame still is skipped, but
  when no matching reply follows within a second (ble-bond's `mismatch_grace`) the request ends
  with `UnexpectedReply` and closes the link, as a timeout does. The capability probe brings
  the link up again after one, as it does after a timeout.
- A capture of a supported pump stopped at the first read that lost the link (no answer, or now
  a reply of another type) and skipped the capability probe. It now brings the link up again
  and goes on, until three reads in a row lose it.

## [0.6.0] - 2026-12-02

Reads the motor state of ALPHA HWR pumps on older pump software, which answer it as version 2
rather than 3. Thanks to [@rvdbijl](https://github.com/rvdbijl), who found the problem on their
own pumps, worked out a fix in their fork, and recorded both versions from two of their
ALPHA 15-58 pumps.

### Added

- `ObjectSpec.compatible_versions` lists other versions an object comes in with the same
  layout, and `ObjectSpec.accepts_version()` checks one. `expect_object()` takes them as
  `compatible`, and `ObjectVersionError` names them in its message and as `compatible`.

### Changed

- The README names ble-bond as the Bluetooth layer, and lists the dependencies as they are.

### Fixed

- An ALPHA HWR on older pump software (92601618V03.00) gave no measurements: it answers the
  motor state (87/69) as version 2, which was refused with `ObjectVersionError`. Version 2 has
  the same layout as version 3 and is now decoded the same way
  ([ha-grundfos-ble#8](https://github.com/83noit/ha-grundfos-ble/issues/8)). The recordings of
  both versions are in `testdata/alpha_hwr`.
- `ObjectVersionError` survives pickling; before, unpickling it raised `TypeError`.
- `grundfos-ble probe` lists every version it accepts when it reports an unexpected one.

## [0.5.0] - 2026-11-25

Everything in 0.5.0b1 and 0.5.0b2 below. The ALPHA HWR support is confirmed in Home Assistant
by the owner of the ALPHA 15-58F the recording came from. Plus:

### Changed

- The package summary on PyPI is shorter and no longer names the models, which the README
  lists.
- The bond warning in `pair` says the pump has held at least three bonds, as the README does.
  `docs/protocol.md` said two as well.

## [0.5.0b2] - 2026-11-24

Beta, for owners of an ALPHA HWR to try before 0.5.0.

### Added

- The ALPHA HWR (family 52, type 7) is recognised, as `ALPHA_HWR`. It reads the same objects as
  the ALPHA2 GO: [alpha-hwr](https://github.com/eman/alpha-hwr)'s notes from a real ALPHA HWR
  give the same object types and versions, and a recording from an ALPHA 15-58F matches the
  Grundfos GO app's readings. The recording ships in `testdata/alpha_hwr`.
- `ControlMode` gains the GENIbus modes it was missing (17 to 24, 27 and 28), including the
  ALPHA HWR's temperature-range mode, 27. Its setpoint isn't read yet.

### Fixed

- The electronics temperature is reported as not available, not 0 °C, when the pump leaves it
  at zero bytes, as the ALPHA HWR does.

## [0.5.0b1] - 2026-11-24

Beta, so Home Assistant can record a pump this library doesn't support yet.

### Added

- `grundfos_ble.capture`: `Recorder`, `record_capture()` and `Capture`, which read the identity,
  every known object and the probe once and keep every frame, in the fixture format. The command
  line's `capture` now uses them, and so can Home Assistant, so the owner of a pump this library
  doesn't support yet can describe it without a computer. A recorder never writes. With
  `private=True`, the default, it leaves out the serial number, the production code and the
  name the owner gave the pump.

### Changed

- `info` and `capture` take `--include-private` in place of `--include-serial`, which still
  works. Without it they now also leave out the name you gave the pump.
- The README is rewritten in plainer English, along with this changelog, the security policy
  and the prose in `docs/protocol.md`. On the way, the docs now say the library has also run
  from a Mac, that the pump has kept at least three bonds at once, and that it stops
  advertising while a client is connected (so flag 0x01 can't tell you someone else is).

## [0.4.0] - 2026-11-16

### Added

- A read-only command line, `grundfos-ble`: `scan` (with `--watch`), `pair`, `info`, `read`,
  `probe`, `get`, `watch` and `capture`. It goes through your computer's own Bluetooth
  adapter, never writes to the pump, and never sends raw bytes you type in. `capture` saves a
  session in the test fixture format. `info` and `capture` leave out the serial number and
  production code unless you ask for them.

## [0.3.0] - 2026-11-16

### Changed

- The Bluetooth link now comes from [ble-bond](https://github.com/83noit/ble-bond) 1.x, which
  grundfos-ble and mira-ble share. That covers pairing, noting which proxy each attempt used,
  the BlueZ pairing agent, and sending one request at a time. `BleTransport`, its exceptions
  and `grundfos_ble.bluez` keep their names and work as before; the pump's link settings are
  in `grundfos_ble.transport.POLICY`. alpha-hwr's notice moves to ble-bond along with the
  agent.

## [0.2.0] - 2026-11-16

### Added

- Python 3.15 support, tested in CI.
- `GrundfosPump(..., allow_writes=True)`. Writes are still off in this release. Once a release
  turns them on, a pump only writes if you created it with `allow_writes=True`, so upgrading
  the library never starts writing by itself.
- `BleTransport` works as an async context manager: `async with` connects, then disconnects.
- `PairingUnsupported`, raised when an ESPHome proxy's firmware can't pair at all. Retrying or
  pressing the pump's button won't help: the proxy needs a newer ESPHome.
- `ObjectVersionError`, raised for an object when the pump answers with a version this library
  has no layout for. Every object the probe reads now has a version, taken from the real pump.
- `BleTransport.last_source`: the adapter or proxy the last connection attempt went through,
  taken from Home Assistant's choice when there is one.
- `BleTransport(..., pairing=True)`, and `Transport.request(..., expect=...)` for a check the
  reply has to pass.
- `ProbeResult.denied` and `ProbeResult.unknown`, which tell apart objects the pump says it
  doesn't have and objects that got no usable answer.
- `setpoint_wire`, the reverse of `setpoint_display`.
- `ReplayTransport` can now lag, ignore chosen requests, send stray or duplicate frames and
  answer BUSY once, and it closes the link on a timeout just like `BleTransport`.
- `THIRD_PARTY_NOTICES.md`, shipped in the wheel and the sdist, with the copyright and MIT
  notice of alpha-hwr, which the BlueZ pairing agent is adapted from. The README said no code
  from the credited projects was used; that has been wrong since 0.1.1.

### Changed

- **Breaking:** `Measurements.shaft_power_w` is now `dc_power_w`. The value at motor-state
  offset 16 is probably the DC power the GO app shows, not shaft power, but that's not
  confirmed.
- **Breaking:** `Identity.family`, `type` and `version` are `None` when the pump reports 255
  ("not available"), and an identity like that matches no profile.
- **Breaking:** the AUTOADAPT modes have no entry in `USER_SETPOINTS`. The GO app picks them
  with the control mode alone.
- Every connection now waits 0.5 s after subscribing before its first write, through a proxy
  too. ESPHome found on an ALPHA3 that requests sent within 200 ms of subscribing got lost in
  about half of all connections (esphome/esphome#22651). 0.1.3 only paused on local adapters.
- A request that's cancelled or fails to write now closes the link, as a timed-out one already
  did. A frame only counts as the reply if its data classes match the request (and, for
  objects, the type too, and for the flow limiters the limiter id). Other frames are logged and
  the wait carries on; a `RequestTimeout` says how many there were.
- If subscribing fails, it's tried once more on the same link, and it's never treated as the
  pump refusing.
- `probe_capabilities` keeps going after an object that gets no answer: it notes it as
  unknown, reconnects and probes the rest, instead of raising.
- The BlueZ pairing agent is only registered when `pairing=True`, one at a time, under its own
  path per device. An ordinary poll no longer makes it the system's default agent.
- `classic.parse_get_reply` reads two bytes per id for classes 11 to 13. INFO scaling the
  library can't do (extended precision, units missing from the table) now raises
  `NotImplementedError` instead of returning a wrongly scaled value.
- The frame assembler caps LEN at the longest reply a one-APDU request can get (71 bytes), and
  a later complete frame beats a false start, so a stray byte can't hide the reply.
- The "connected and subscribed" debug line no longer shows the MTU (the largest packet the
  link allows). On a local BlueZ adapter, reading it made bleak warn `Using default MTU value`
  and report its default of 23, not the real value. The transport writes 20-byte pieces
  whatever the MTU is.
- The README's links are absolute, so they work on the PyPI page too, and the README has a
  safety note. The package summary says the release is read-only, and the project links include
  the protocol notes.
- `bluez_pairing_agent` is annotated as returning an `AsyncGenerator`, and bleak's BlueZ types
  are only imported on Linux, so pyright and ty check the package cleanly on macOS and Windows.

### Removed

- The upper limits on `bleak` (`<4`) and `bleak-retry-connector` (`<5`). Home Assistant installs
  its own versions, and a limit would stop the integration loading when Home Assistant moves to
  a new major version. If bleak ever drops the private bus the pairing agent uses, pairing
  through a local BlueZ adapter goes ahead without the agent instead of failing.

### Fixed

- Head used 9806.65 Pa/m (g × 1000), but the pump's own factor is 9804: its frames carry both
  units, and its factory presets are whole multiples of it. Heads read about 0.03 % low, so the
  CP III preset showed as 7.498 m.
- Object status 0x81 no longer counts as "no such object". It came from reading an APDU header
  as an object status.
- Infinite floats and missing enum bytes are no longer turned into values or into zero.
- Installing the declared dependencies now gives you a library that works.
  `bleak-retry-connector` 4.0 to 4.6 leaves out `bluetooth-adapters` on Python 3.14 but still
  imports it, so the minimum is now 4.7.1 (and `bleak` 3.0.2, which it needs). `dbus-fast`,
  which the BlueZ pairing agent imports, is now a declared dependency on Linux, at 4.0 or later;
  older versions don't have `dbus_fast.annotations`.
- `BleTransport.request(..., timeout=0)` waited for the transport's default timeout instead of
  timing out straight away.

## [0.1.3] - 2026-11-15

### Changed

- On a local BlueZ adapter, the transport now waits for BlueZ to finish discovering the pump's
  services before subscribing, instead of using bleak's own cache. With the cache, the
  connection was handed over before bluetoothd had finished setting up GATT (the list of what
  the pump offers over Bluetooth). Proxies still use their cache.
- On a local BlueZ adapter, the transport waits 0.5 s after subscribing before its first write.
  Home Assistant re-tunes the link just as the connection completes, and a first request sent
  in the middle of that went unanswered in most connections. Proxies don't need the pause.
- A `RequestTimeout` now says what came back for the request: nothing, or the pieces of a
  reply that never finished. That tells a silent pump apart from lost notifications.
- Requests wait up to 10 s for a reply instead of 8 s. The link supervision timeout (how long
  the link waits before it gives up on a quiet partner) on Home Assistant and ESPHome proxies
  is 8 s, not the ~6 s we'd assumed, so 8 s didn't stay above it.

## [0.1.2] - 2026-11-14

### Added

- `BleTransport(device_callback=...)` asks for the device again before every connection
  attempt, so a retry can go through whichever adapter or proxy hears the pump best right then.

### Changed

- Requests wait up to 8 s for a reply instead of 2 s, longer than the link supervision timeout.
  A link that stalls and recovers now answers late instead of being dropped, and a dead link
  shows up as `ConnectionLost`.
- When the pump's characteristic is missing from the cached services, the cache is cleared, so
  the next connection reads them fresh.
- A link that connects but never answers is no longer described as a sign of a lost bond:
  flaky adapters do that with a perfectly good bond.

## [0.1.1] - 2026-11-11

### Added

- `remove_bluez_bond` makes BlueZ forget a bond, so a pump that has lost its side of it can be
  paired again through a local adapter. Before this, BlueZ kept reconnecting with the old keys.

### Fixed

- Pairing through a local BlueZ adapter failed with `org.bluez.Error.AuthenticationFailed`:
  BlueZ turns down the pump's Just Works (no code to type) request when no pairing agent is
  registered. `BleTransport` now registers a `NoInputNoOutput` agent while it pairs a device
  BlueZ has no bond for, and BlueZ's `AuthenticationFailed` raises `PairingRequired`.

## [0.1.0] - 2026-11-09

### Added

- GENIbus framing: telegrams, APDUs, CRC-16/CCITT, putting notification-sized pieces back
  together, classic classes 2/3/4/5/7 (GET, SET, INFO, strings, the Grundfos unit table) and
  class-10 data objects (GET, SET, headers, float and integer fields with the "not available"
  and NaN markers).
- An advertisement parser for the 0xFE5D service data, including the Bluetooth-button flag
  that marks the pairing window.
- An ALPHA2 GO profile: process values, motor state, operation state, setpoints and factory
  limits per mode, panel setting and presets, flow limiters, AutoNight, the
  proportional-pressure curve, alarms and warnings, statistics, temperatures and energy. Each
  entry says how it was checked and where it comes from.
- `BleTransport` on bleak 3 and bleak-retry-connector 4: pairs on every connection, writes in
  pieces, one request at a time. `PairingRequired` means the pump turned pairing down (SMP
  reason 82), and `reply_seen` tells a silent link from one that answered. Only tested through
  ESPHome proxies.
- `GrundfosPump`: typed reads and capability probing, with the raw frames kept. This release
  only reads: the write methods raise `NotSupported`, and no write has ever been sent to a real
  pump.
- `grundfos_ble.testing`: a replay transport, a file format for recorded frames, and the
  recorded ALPHA2 GO frames as `FIXTURES`.

[Unreleased]: https://github.com/83noit/grundfos-ble/compare/v0.9.0b3...HEAD
[0.9.0b3]: https://github.com/83noit/grundfos-ble/compare/v0.9.0b2...v0.9.0b3
[0.9.0b2]: https://github.com/83noit/grundfos-ble/compare/v0.9.0b1...v0.9.0b2
[0.9.0b1]: https://github.com/83noit/grundfos-ble/compare/v0.8.0...v0.9.0b1
[0.8.0]: https://github.com/83noit/grundfos-ble/compare/v0.8.0b3...v0.8.0
[0.8.0b3]: https://github.com/83noit/grundfos-ble/compare/v0.8.0b2...v0.8.0b3
[0.8.0b2]: https://github.com/83noit/grundfos-ble/compare/v0.8.0b1...v0.8.0b2
[0.8.0b1]: https://github.com/83noit/grundfos-ble/compare/v0.7.0...v0.8.0b1
[0.7.0]: https://github.com/83noit/grundfos-ble/compare/v0.7.0b2...v0.7.0
[0.7.0b2]: https://github.com/83noit/grundfos-ble/compare/v0.7.0b1...v0.7.0b2
[0.7.0b1]: https://github.com/83noit/grundfos-ble/compare/v0.6.0...v0.7.0b1
[0.6.0]: https://github.com/83noit/grundfos-ble/compare/v0.5.0...v0.6.0
[0.5.0]: https://github.com/83noit/grundfos-ble/compare/v0.4.0...v0.5.0
[0.5.0b2]: https://github.com/83noit/grundfos-ble/compare/v0.5.0b1...v0.5.0b2
[0.5.0b1]: https://github.com/83noit/grundfos-ble/compare/v0.4.0...v0.5.0b1
[0.4.0]: https://github.com/83noit/grundfos-ble/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/83noit/grundfos-ble/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/83noit/grundfos-ble/compare/v0.1.3...v0.2.0
[0.1.3]: https://github.com/83noit/grundfos-ble/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/83noit/grundfos-ble/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/83noit/grundfos-ble/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/83noit/grundfos-ble/releases/tag/v0.1.0
