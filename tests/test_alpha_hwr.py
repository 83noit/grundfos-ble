"""An ALPHA HWR (ALPHA 15-58F), from a real pump's recording, against the GO app's values."""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from grundfos_ble import (
    ALPHA_HWR,
    ControlMode,
    GrundfosPump,
    Measurements,
    NotSupported,
    ObjectVersionError,
)
from grundfos_ble.genibus.apdu import Apdu
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.registry.alpha2go import MOTOR_STATE
from grundfos_ble.testing import FIXTURES, ReplayTransport, load_fixture

RECORDING = FIXTURES.parent / "alpha_hwr" / "captured-2026-11-24.hex"


@pytest.fixture
async def pump() -> GrundfosPump:
    transport = ReplayTransport(load_fixture(RECORDING))
    await transport.connect()
    return GrundfosPump(transport, ALPHA_HWR)


async def test_identity(pump: GrundfosPump) -> None:
    identity = await pump.read_identity(strings=False)
    assert (identity.family, identity.type) == (52, 7)
    assert identity.profile is ALPHA_HWR


async def test_measurements_match_the_go_app(pump: GrundfosPump) -> None:
    m = await pump.read_measurements()
    assert m.flow_m3h == pytest.approx(0.1, abs=0.05)
    assert m.head_m == pytest.approx(1.8, abs=0.05)
    assert m.power_w == pytest.approx(5, abs=1)
    assert m.speed_rpm == pytest.approx(2871, abs=20)
    assert m.grid_voltage_v == pytest.approx(116, abs=1)
    # The pump's own head factor is the ALPHA2 GO's, 9804 Pa per metre.
    assert m.differential_pressure_pa / m.head_m == pytest.approx(9804, abs=1)
    # 87/69 @32 is zero bytes on this pump: not 0 °C.
    assert m.electronics_temperature_c is None


async def test_the_rest_matches_the_go_app(pump: GrundfosPump) -> None:
    operation = await pump.read_operation()
    assert operation.control_mode == ControlMode.CP_AUTOADAPT
    faults = await pump.read_faults()
    assert not faults.alarms
    assert not faults.warnings
    with pytest.raises(NotSupported):
        await pump.read_autonight()
    await pump.read_flow_limiters()
    statistics = await pump.read_statistics()
    assert statistics.start_count == 5
    assert statistics.operating_time_s // 3600 == 88 * 24 + 19
    temperatures = await pump.read_temperatures()
    assert temperatures.media_c == pytest.approx(30, abs=1)
    assert await pump.read_energy_kwh() == pytest.approx(13.67, abs=0.01)


# Two ALPHA 15-58 165 GF 9H XT pumps on different software, recorded by @rvdbijl
# (ha-grundfos-ble#8). The older software answers the motor state (87/69) as version 2.
MOTOR_V2 = FIXTURES.parent / "alpha_hwr" / "motor-v2-2026-12-02.hex"
MOTOR_V3 = FIXTURES.parent / "alpha_hwr" / "motor-v3-2026-12-02.hex"


async def _measurements(path: Path) -> Measurements:
    transport = ReplayTransport(load_fixture(path))
    await transport.connect()
    return await GrundfosPump(transport, ALPHA_HWR).read_measurements()


async def test_motor_state_v3() -> None:
    m = await _measurements(MOTOR_V3)
    assert m.flow_m3h == pytest.approx(0.906, abs=0.001)
    assert m.head_m == pytest.approx(3.826, abs=0.001)
    assert m.grid_voltage_v == pytest.approx(116.37, abs=0.01)
    assert m.dc_link_voltage_v == pytest.approx(162.39, abs=0.01)
    assert m.current_a == pytest.approx(0.2378, abs=0.0001)
    assert m.power_w == pytest.approx(24.17, abs=0.01)
    assert m.dc_power_w == pytest.approx(23.97, abs=0.01)
    assert m.speed_rpm == pytest.approx(4162.3, abs=0.1)
    assert m.electronics_temperature_c is None
    assert m.media_temperature_c is None


async def test_motor_state_v2() -> None:
    m = await _measurements(MOTOR_V2)
    assert m.flow_m3h == pytest.approx(0.990, abs=0.001)
    assert m.head_m == pytest.approx(2.615, abs=0.001)
    assert m.grid_voltage_v == pytest.approx(117.14, abs=0.01)
    assert m.dc_link_voltage_v == pytest.approx(164.57, abs=0.01)
    assert m.current_a == pytest.approx(0.1921, abs=0.0001)
    assert m.power_w == pytest.approx(16.51, abs=0.01)
    assert m.dc_power_w == pytest.approx(17.20, abs=0.01)
    assert m.speed_rpm == pytest.approx(3521.8, abs=0.1)
    assert m.electronics_temperature_c is None
    assert m.media_temperature_c is None


async def test_motor_state_v1_is_still_refused() -> None:
    """Only versions whose layout has been seen are accepted."""
    exchanges = load_fixture(MOTOR_V2)
    motor = next(e for e in exchanges if "Motor state" in e.comment)
    reply = bytearray(Telegram.decode(motor.reply).apdu.data)
    reply[3] = 1  # version byte of the object header
    motor.reply = Telegram.request(Apdu(10, 0, bytes(reply)), da=0xF8, sa=0xE7, sd=0x24).encode()
    transport = ReplayTransport(exchanges)
    await transport.connect()
    with pytest.raises(ObjectVersionError, match="version 1, expected 3 or 2") as caught:
        await GrundfosPump(transport, ALPHA_HWR).read_measurements()
    assert (caught.value.expected, caught.value.compatible, caught.value.received) == (3, (2,), 1)


@pytest.mark.parametrize("path", [MOTOR_V2, MOTOR_V3], ids=["v2", "v3"])
def test_motor_state_versions_share_one_layout(path: Path) -> None:
    """Both versions are 41 bytes with the same plausible values at the v3 offsets."""
    exchange = next(e for e in load_fixture(path) if "Motor state" in e.comment)
    data = Telegram.decode(exchange.reply).apdu.data
    assert int.from_bytes(data[4:7], "big") == len(data) - 7 == 41
    values = MOTOR_STATE.decode(data[7:])
    grid, dc_link = values["grid_voltage_v"], values["dc_link_voltage_v"]
    assert isinstance(grid, float)
    assert isinstance(dc_link, float)
    assert dc_link == pytest.approx(grid * math.sqrt(2), rel=0.02)  # rectified mains
    power, current = values["power_w"], values["current_a"]
    assert isinstance(power, float)
    assert isinstance(current, float)
    assert 0.6 < power / (grid * current) <= 1  # a power factor


async def test_a_15_29_held_back_by_its_flow_limiter() -> None:
    transport = ReplayTransport(load_fixture(RECORDING.with_name("captured-2027-01-02.hex")))
    await transport.connect()
    pump = GrundfosPump(transport, ALPHA_HWR)
    m = await pump.read_measurements()
    assert m.flow_m3h == pytest.approx(0.269, abs=0.001)
    assert m.head_m == pytest.approx(1.684, abs=0.001)
    assert m.power_w == pytest.approx(5.81, abs=0.01)
    operation = await pump.read_operation()
    assert (operation.control_mode, operation.setpoint) == (ControlMode.CONSTANT_CURVE, 3671.0)
    # The limiter slows the motor; the setpoint it reports stays the one that was asked.
    assert m.speed_rpm == pytest.approx(2752, abs=1)
    maximum, minimum = await pump.read_flow_limiters()
    assert maximum.enabled
    assert maximum.limit_m3h == pytest.approx(0.2725, abs=0.0001)
    assert not minimum.enabled
    assert (await pump.read_temperatures()).media_c == pytest.approx(48.0, abs=0.1)
    assert (await pump.read_statistics()).start_count == 286
    assert await pump.read_energy_kwh() == pytest.approx(0.907, abs=0.001)
