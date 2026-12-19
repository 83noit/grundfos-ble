"""The ALPHA3 profile, without a recording: identity, layout and the objects it leaves out."""

from __future__ import annotations

import struct

import pytest

from grundfos_ble import ALPHA2_GO, ALPHA3, ControlMode, GrundfosPump, NotSupported
from grundfos_ble.pump import decode_measurements
from grundfos_ble.registry.alpha2go import PA_PER_METRE, profile_for
from grundfos_ble.testing import ReplayTransport


def test_family_52_type_1_is_the_alpha3() -> None:
    assert profile_for(52, 1) is ALPHA3
    assert ALPHA3.objects["process_values"].ref.sub == 289


def test_measurements_derive_cubic_metres_per_hour_and_metres() -> None:
    process = struct.pack(">6f", 1.6e-5, 1.21 * PA_PER_METRE, *([float("nan")] * 4))
    motor = struct.pack(">6f", 219.3, 310.2, 0.0224, 4.0, 3.5, 2419.0) + bytes(13)
    m = decode_measurements(process, motor, ALPHA3)
    assert m.flow_m3h == pytest.approx(0.0576)
    assert m.head_m == pytest.approx(1.21)
    assert m.power_w == pytest.approx(4.0)
    assert m.speed_rpm == pytest.approx(2419.0)
    assert m.media_temperature_c is None
    assert m.electronics_temperature_c is None


async def test_objects_it_does_not_have_are_not_asked() -> None:
    transport = ReplayTransport([])
    await transport.connect()
    pump = GrundfosPump(transport, ALPHA3)
    for read in (pump.read_temperatures, pump.read_flow_limiters, pump.read_panel_setting):
        with pytest.raises(NotSupported):
            await read()
    with pytest.raises(NotSupported):
        await pump.read_user_setpoint(ControlMode.CONSTANT_FLOW)
    assert transport.sent == []
    assert "temperatures" not in {spec.key for spec in pump.optional_objects()}


def test_decode_measurements_defaults_to_the_alpha2_go_layout() -> None:
    """Callers that pass no profile keep the ALPHA2 GO decoding they had."""
    assert decode_measurements(b"", b"").flow_m3h is None
    assert decode_measurements(b"", b"", ALPHA3).head_m is None
    assert ALPHA2_GO.objects["process_values"].ref.sub == 290
