"""Recording a session with grundfos_ble.capture: what lands in a capture, and what stays out."""

from __future__ import annotations

import pytest

from grundfos_ble.capture import (
    COLLECTION_OBJECTS,
    Recorder,
    read_identity,
    read_objects,
    record_capture,
)
from grundfos_ble.exceptions import ConnectionLost, NotSupported
from grundfos_ble.genibus.apdu import Apdu
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.pump import GrundfosPump
from grundfos_ble.testing import FIXTURES, Exchange, ReplayTransport, load_fixture, parse_fixture


def _string(string_id: int, text: str) -> Exchange:
    request = Telegram.request(Apdu(7, 0, bytes((string_id,)))).encode()
    reply = Telegram(0x24, 0xF8, 0xE7, (Apdu(7, 0, text.encode() + b"\x00"),)).encode()
    return Exchange(request, reply)


IDENTITY = Exchange(
    Telegram.request(Apdu(2, 0, bytes((148, 149, 150)))).encode(),
    Telegram(0x24, 0xF8, 0xE7, (Apdu(2, 0, b"\x34\x07\x02"),)).encode(),
)
STRINGS = [
    _string(1, "ALPHA"),
    _string(8, "99999999"),
    _string(9, "SERIAL-SECRET"),
    _string(10, "PRODUCTION-SECRET"),
    _string(17, "my pump"),
    _string(19, "ALPHA 15-58F"),
    _string(50, "SW"),
    _string(58, "BLE-SW"),
]


async def _recorder() -> Recorder:
    recorder = Recorder(
        ReplayTransport(
            [*load_fixture(FIXTURES / "measured-2026-11-09-full.hex"), IDENTITY, *STRINGS]
        )
    )
    await recorder.connect()
    return recorder


def _replies(lines: list[str]) -> str:
    hexes = "".join(line[2:] for line in lines if line.startswith("<")).replace(" ", "")
    return bytes.fromhex(hexes).decode("latin-1")


async def test_capture_reads_everything_and_leaves_out_private_strings() -> None:
    recorder = await _recorder()
    capture = await record_capture(GrundfosPump(recorder), recorder)
    assert (capture.identity.family, capture.identity.type) == (52, 7)
    assert capture.identity.model == "ALPHA 15-58F"
    assert capture.identity.serial_number is None
    assert "measurements" in capture.readings
    assert capture.probe is not None
    lines = capture.fixture_lines("Recorded in a test.", "display: 1.0 m3/h")
    assert lines[0] == "# Recorded in a test."
    assert "# display: 1.0 m3/h" in lines
    assert "SECRET" not in _replies(lines)
    replayed = parse_fixture("\n".join(lines))
    assert len(replayed) == len(capture.exchanges) > 20


async def test_private_is_on_by_default_and_covers_the_pumps_name() -> None:
    recorder = await _recorder()
    capture = await record_capture(GrundfosPump(recorder), recorder, probe=False)
    assert capture.identity.unit_name is None
    assert capture.probe is None
    assert "my pump" not in _replies(capture.fixture_lines("x"))


async def test_private_off_records_everything() -> None:
    recorder = await _recorder()
    capture = await record_capture(GrundfosPump(recorder), recorder, private=False, probe=False)
    assert capture.identity.serial_number == "SERIAL-SECRET"
    assert capture.identity.unit_name == "my pump"


async def test_requests_made_while_not_recording_are_not_kept() -> None:
    recorder = await _recorder()
    pump = GrundfosPump(recorder)
    recorder.recording = False
    identity = await pump.read_identity()
    assert identity.serial_number == "SERIAL-SECRET"
    assert recorder.exchanges == []
    assert recorder.timings  # still timed
    capture = await record_capture(pump, recorder, probe=False)
    assert "SECRET" not in _replies(capture.fixture_lines("x"))


async def test_the_recorder_never_writes() -> None:
    with pytest.raises(NotSupported):
        await (await _recorder()).send(Telegram.request(Apdu(3, 2, b"\x05")))


def _object(ref: tuple[int, int], status: int, type_: int, data: bytes = b"") -> Exchange:
    """A class-10 GET of ``ref`` and a reply carrying one object (status, type, version 1)."""
    request = Telegram.request(Apdu(10, 0, bytes((ref[0],)) + ref[1].to_bytes(2, "big")))
    head = bytes((status,)) + type_.to_bytes(2, "big") + b"\x01" + len(data).to_bytes(3, "big")
    reply = Telegram(0x24, 0xF8, 0xE7, (Apdu(10, 0, head + data),))
    return Exchange(request.encode(), reply.encode())


UNPROFILED_IDENTITY = Exchange(
    Telegram.request(Apdu(2, 0, bytes((148, 149, 150)))).encode(),
    Telegram(0x24, 0xF8, 0xE7, (Apdu(2, 0, b"\x34\x63\x00"),)).encode(),
)
"""Family 52, type 99: no profile. The objects below are the answers an ALPHA3 gave before it
had one."""
ALPHA3_OBJECTS = [
    _object((93, 290), 4, 0),  # not available on an ALPHA3
    _object((93, 289), 0, 304, bytes(24)),
    _object((87, 69), 0, 256, bytes(37)),
    _object((86, 8), 0, 303, bytes.fromhex("01 00 02 45 78 70 00")),
    _object((88, 0), 0, 233, b"\x00\x00"),  # the ALPHA2 GO answers type 570 here
]


async def test_a_pump_with_no_profile_is_asked_every_object_whatever_type_it_answers() -> None:
    transport = ReplayTransport([UNPROFILED_IDENTITY, *STRINGS, *ALPHA3_OBJECTS])
    recorder = Recorder(transport)
    await recorder.connect()
    capture = await record_capture(GrundfosPump(recorder), recorder)

    assert capture.identity.profile is None
    assert capture.probe is None
    answered = capture.readings["answered"]
    assert answered == ["alpha3_process_values", "motor_state", "operation", "alarms"]
    errors = capture.readings["errors"]
    assert errors["process_values"].startswith("NotSupported")
    # Each silent object closed the link and the capture went on, on a new one; an answer (the
    # alarms) restarts the count, and three silent objects in a row end the capture.
    for key in ("local_request", "control_mode_request", "warnings", "statistics", "energy"):
        assert errors[key].startswith("RequestTimeout")
    assert errors["temperatures"] == "not asked: 3 objects in a row went unanswered"
    assert set(answered) | set(errors) == {spec.key for spec in COLLECTION_OBJECTS}
    assert transport.connects == 1 + 4  # no new link after the third silent one in a row
    labels = [label for label, _, _ in capture.exchanges]
    assert "alarms 88/0" in labels
    assert "alpha3_process_values 93/289" in labels


async def test_a_lost_link_that_cannot_be_restored_notes_the_rest_as_not_asked() -> None:
    class ConnectsOnce(ReplayTransport):
        async def connect(self) -> None:
            if self.connects:
                raise ConnectionLost("gone")
            await ReplayTransport.connect(self)

    recorder = Recorder(ConnectsOnce([UNPROFILED_IDENTITY, *STRINGS, *ALPHA3_OBJECTS]))
    await recorder.connect()
    pump = GrundfosPump(recorder)
    await read_identity(pump, recorder)
    readings = await read_objects(pump, recorder, COLLECTION_OBJECTS[:6])
    assert readings["answered"] == ["alpha3_process_values", "motor_state", "operation"]
    assert readings["errors"]["local_request"].startswith("RequestTimeout")
    assert readings["errors"]["control_mode_request"].startswith("not asked: ConnectionLost")


def _get(ref: tuple[int, int]) -> bytes:
    return Telegram.request(Apdu(10, 0, bytes((ref[0],)) + ref[1].to_bytes(2, "big"))).encode()


async def test_a_supported_pump_capture_goes_on_after_a_lost_link() -> None:
    transport = ReplayTransport(
        [*load_fixture(FIXTURES / "measured-2026-11-09-full.hex"), IDENTITY, *STRINGS]
    )
    transport.silent_on.add(_get((88, 0)))  # the alarms: faults lose the link
    recorder = Recorder(transport)
    await recorder.connect()
    capture = await record_capture(GrundfosPump(recorder), recorder)
    assert capture.readings["errors"]["faults"].startswith("RequestTimeout")
    assert {"measurements", "operation", "statistics", "energy_kwh"} <= capture.readings.keys()
    assert capture.probe is not None  # the link was brought back for the probe too
    assert transport.connects >= 2


async def test_a_supported_pump_capture_stops_after_three_lost_links_in_a_row() -> None:
    transport = ReplayTransport(
        [*load_fixture(FIXTURES / "measured-2026-11-09-full.hex"), IDENTITY, *STRINGS]
    )
    for ref in ((88, 0), (90, 8), (86, 600)):  # faults, autonight, flow limiters
        transport.silent_on.add(_get(ref))
    recorder = Recorder(transport)
    await recorder.connect()
    capture = await record_capture(GrundfosPump(recorder), recorder, probe=False)
    errors = capture.readings["errors"]
    assert errors["statistics"] == "not read: 3 reads in a row lost the link"
    assert "statistics" not in capture.readings
