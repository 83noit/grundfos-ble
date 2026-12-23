"""The fixture format and replay transport."""

import pytest

from grundfos_ble import ControlMode, GrundfosPump, WriteOutcome, WritePermissions
from grundfos_ble.exceptions import RequestTimeout
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.registry.alpha2go import StringId
from grundfos_ble.testing import ReplayTransport, SimulatedPump, parse_fixture

from .conftest import FIXTURES, REQ_PROCESS_VALUES


def test_parse_fixture_joins_pieces_and_keeps_comments() -> None:
    text = """
    # first request
    > 27 07 e7 f8 0a 03 5d 01 22 62 7c
    < 24 05 f8 e7
    < 0a 01 00 ae a2

    > 2705e7f8038106e587
    """
    exchanges = parse_fixture(text)
    assert len(exchanges) == 2
    assert exchanges[0].request == REQ_PROCESS_VALUES
    assert exchanges[0].reply == bytes.fromhex("2405f8e70a0100aea2")
    assert exchanges[0].comment == "first request"
    assert exchanges[1].reply == b""


def test_parse_fixture_errors() -> None:
    with pytest.raises(ValueError, match="before any request"):
        parse_fixture("< 24 05")
    with pytest.raises(ValueError, match="unexpected"):
        parse_fixture("! 24 05")


async def test_replay_transport() -> None:
    transport = ReplayTransport.from_fixture(FIXTURES / "measured-2026-11-09.hex")
    await transport.connect()
    assert transport.is_connected
    reply = await transport.request(Telegram.decode(REQ_PROCESS_VALUES))
    assert reply.is_reply
    await transport.send(Telegram.decode(REQ_PROCESS_VALUES))
    assert transport.sent == [REQ_PROCESS_VALUES, REQ_PROCESS_VALUES]
    with pytest.raises(RequestTimeout):
        await transport.request(Telegram.decode(bytes.fromhex("2705e7f8038106e587")))
    await transport.disconnect()
    assert not transport.is_connected


async def test_a_simulated_pump_can_be_polled_and_written_to_by_other_projects() -> None:
    """Everything the Home Assistant integration reads in one poll, then a write."""
    sim = SimulatedPump.alpha2go()
    pump = GrundfosPump(sim, permissions=WritePermissions(modes={ControlMode.CONSTANT_CURVE: 2500}))
    identity = await pump.read_identity()
    assert identity.profile is not None
    assert identity.profile.name == "ALPHA2 GO"
    assert await pump.read_string(StringId.SOFTWARE_VERSION)
    assert (await pump.read_measurements()).speed_rpm
    operation = await pump.read_operation()
    assert operation.control_mode == ControlMode.CONSTANT_CURVE
    await pump.read_user_setpoint(ControlMode.CONSTANT_CURVE)
    await pump.read_faults()
    assert await pump.read_autonight() is False
    assert not any(limiter.enabled for limiter in await pump.read_flow_limiters())
    await pump.read_statistics()
    await pump.read_temperatures()
    await pump.read_energy_kwh()
    result = await pump.set_setpoint(ControlMode.CONSTANT_CURVE, 3100.0)
    assert result.outcome is WriteOutcome.APPLIED
    assert (await pump.read_operation()).setpoint == pytest.approx(3100)
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/14"]
