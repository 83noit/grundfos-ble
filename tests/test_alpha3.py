"""An ALPHA3 (25-40 180), from a real pump's recording, against the GO app's values."""

from __future__ import annotations

import pytest

from grundfos_ble import ALPHA2_GO, ALPHA3, ControlMode, GrundfosPump
from grundfos_ble.capture import Recorder, record_capture
from grundfos_ble.registry.alpha2go import PA_PER_METRE
from grundfos_ble.testing import FIXTURES, ReplayTransport, load_fixture

RECORDING = FIXTURES.parent / "alpha3" / "captured-2026-12-19.hex"


@pytest.fixture
async def pump() -> GrundfosPump:
    transport = ReplayTransport(load_fixture(RECORDING))
    await transport.connect()
    return GrundfosPump(transport, ALPHA3)


async def test_identity_picks_the_alpha3_profile() -> None:
    transport = ReplayTransport(load_fixture(RECORDING))
    await transport.connect()
    pump = GrundfosPump(transport)
    assert pump.profile is ALPHA2_GO
    identity = await pump.read_identity(strings=False)
    assert (identity.family, identity.type) == (52, 1)
    assert identity.profile is ALPHA3
    assert pump.profile is ALPHA3


async def test_measurements_match_the_go_app(pump: GrundfosPump) -> None:
    """Recorded about twenty minutes before the GO app showed 0.1 m³/h, 1.2 m, 2384 rpm, 4 W."""
    m = await pump.read_measurements()
    assert m.flow_m3h == pytest.approx(0.058, abs=0.001)
    assert m.head_m == pytest.approx(1.2, abs=0.05)
    assert m.differential_pressure_pa / m.head_m == pytest.approx(PA_PER_METRE)
    assert m.power_w == pytest.approx(4, abs=0.5)
    assert m.speed_rpm == pytest.approx(2419, abs=1)
    assert m.grid_voltage_v == pytest.approx(219.3, abs=0.1)
    assert m.dc_link_voltage_v == pytest.approx(310.2, abs=0.1)
    assert m.current_a == pytest.approx(0.0224, abs=0.0001)
    # Not established on this pump, so not read.
    assert m.media_temperature_c is None
    assert m.electronics_temperature_c is None


async def test_the_rest_matches_the_go_app(pump: GrundfosPump) -> None:
    operation = await pump.read_operation()
    assert operation.control_mode == ControlMode.CP_AUTOADAPT
    assert operation.setpoint_display == pytest.approx((1.21, "m"), abs=0.01)
    faults = await pump.read_faults()
    assert not faults.alarms
    assert not faults.warnings
    assert await pump.read_autonight() is False
    statistics = await pump.read_statistics()
    assert statistics.operating_time_s // 3600 == 27385  # the app showed 27386 h later on
    assert await pump.read_energy_kwh() == pytest.approx(194.24, abs=0.01)


async def test_factory_limits_are_whole_metres(pump: GrundfosPump) -> None:
    """The 4 m pump's constant-pressure range is 1.0-3.0 m, default 2.1 m, at 9804 Pa/m."""
    limits = await pump.read_factory_limits(ControlMode.CONSTANT_PRESSURE)
    assert (limits.min, limits.default, limits.max) == pytest.approx(
        (1.0 * PA_PER_METRE, 2.1 * PA_PER_METRE, 3.0 * PA_PER_METRE), rel=1e-6
    )


async def test_the_probe_asks_only_its_own_objects(pump: GrundfosPump) -> None:
    probe = await pump.probe_capabilities()
    assert probe.supported == {
        "operation",
        "alarms",
        "warnings",
        "statistics",
        "energy",
        "autonight",
    }
    assert not probe.denied
    assert not probe.unknown


async def test_a_capture_reads_everything_with_the_profile() -> None:
    recorder = Recorder(ReplayTransport(load_fixture(RECORDING)))
    await recorder.connect()
    capture = await record_capture(GrundfosPump(recorder), recorder)
    assert capture.identity.profile is ALPHA3
    assert capture.readings["measurements"]["head_m"] == pytest.approx(1.21, abs=0.01)
    assert set(capture.readings["errors"]) == {"flow_limiters", "temperatures", "panel_setting"}
    assert capture.probe is not None
    assert not capture.probe.unknown


# --- An ALPHA3 25-60 180 --------------------------------------------------------------------------


@pytest.fixture
async def pump_25_60() -> GrundfosPump:
    transport = ReplayTransport(
        load_fixture(FIXTURES.parent / "alpha3" / "captured-2026-12-29.hex")
    )
    await transport.connect()
    return GrundfosPump(transport)


async def test_a_25_60_reads_like_the_go_app(pump_25_60: GrundfosPump) -> None:
    """Twelve days before, at the same setpoint, the app showed 1.1 m³/h, 3.3 m, 3950 rpm, 23 W."""
    identity = await pump_25_60.read_identity(strings=False)
    assert identity.profile is ALPHA3
    m = await pump_25_60.read_measurements()
    assert m.flow_m3h == pytest.approx(1.1, abs=0.05)
    assert m.head_m == pytest.approx(3.3, abs=0.05)
    assert m.power_w == pytest.approx(23, abs=0.5)
    assert m.speed_rpm == pytest.approx(3965, abs=1)
    operation = await pump_25_60.read_operation()
    assert operation.control_mode == ControlMode.CONSTANT_CURVE
    # The app's 75 %, of the 5300 rpm another 25-60 180 gives as its maximum.
    assert operation.setpoint_display == pytest.approx((0.75 * 5300, "rpm"))
    stored = await pump_25_60.read_user_setpoint(ControlMode.CONSTANT_CURVE)
    assert stored.setpoint == operation.setpoint
    assert await pump_25_60.read_autonight() is True
    faults = await pump_25_60.read_faults()
    assert not faults.alarms
    assert not faults.warnings
    statistics = await pump_25_60.read_statistics()
    assert statistics.operating_time_s // 3600 == 29817  # 29532 h twelve days before
    assert await pump_25_60.read_energy_kwh() == pytest.approx(740.66, abs=0.01)
