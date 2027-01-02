"""The write path against a simulated pump holding a real ALPHA2 GO's setpoints and limits."""

from __future__ import annotations

import asyncio
import copy
import math
import pickle
from dataclasses import replace

import pytest

from grundfos_ble.exceptions import (
    ConnectionLost,
    GrundfosError,
    NotSupported,
    RefusalReason,
    RequestTimeout,
    WriteFailed,
    WriteRefused,
)
from grundfos_ble.genibus import objects
from grundfos_ble.genibus.objects import ObjectRef, encode_f32, read_f32
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.pump import GrundfosPump
from grundfos_ble.registry import alpha2go
from grundfos_ble.registry.alpha2go import (
    ALPHA2_GO,
    ALPHA3,
    ALPHA_HWR,
    ControlMode,
)
from grundfos_ble.registry.base import Controls, Verified
from grundfos_ble.testing import FIXTURES, SimulatedPump, load_fixture
from grundfos_ble.writes import (
    PumpWriter,
    WriteOutcome,
    WritePermissions,
    encode_flow_limiter,
    encode_user_setpoint,
)

from .conftest import GO_SET_AUTONIGHT_ON, GO_SET_CP_SETPOINT_2_5M

CP, PP = ControlMode.CONSTANT_PRESSURE, ControlMode.PROPORTIONAL_PRESSURE
CC, CF = ControlMode.CONSTANT_CURVE, ControlMode.CONSTANT_FLOW
M3H = 1 / 3600
# As a pump nobody has tested yet.
ALPHA_HWR_OFF = replace(ALPHA_HWR, writes_enabled=False, start_stop_enabled=False)
ADAPT = (ControlMode.CP_AUTOADAPT, ControlMode.PP_AUTOADAPT, ControlMode.AUTOADAPT_COMBINED)
ALL = WritePermissions(
    modes={CP: 1.0, PP: 1.0, CC: 1.0, CF: 1e-9, **dict.fromkeys(ADAPT)},
    flow_limiters=True,
    autonight=True,
    start=True,
    stop=True,
)
"""Everything, with minimums too low to matter."""


@pytest.fixture(autouse=True)
def writes_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("grundfos_ble.writes.CONFIRM_TIMEOUT", 0.05)
    monkeypatch.setattr("grundfos_ble.writes.RUN_STATE_TIMEOUT", 0.05)
    monkeypatch.setattr("grundfos_ble.writes.CONFIRM_INTERVAL", 0.001)
    monkeypatch.setattr("grundfos_ble.writes.LIMITER_SETTLING", 0.02)


@pytest.fixture
def sim() -> SimulatedPump:
    """Constant curve at 3000.2 rpm, limiters off, as recorded."""
    return SimulatedPump.alpha2go()


@pytest.fixture
def pump(sim: SimulatedPump) -> GrundfosPump:
    return GrundfosPump(sim, ALPHA2_GO, permissions=ALL)


def _set_running(sim: SimulatedPump, *, source: int = 1, operation: int = 0) -> None:
    sim.put("86/8", bytes((source, operation)) + sim.data("86/8")[2:])


# --- Setpoints --------------------------------------------------------------------------------


async def test_a_setpoint_is_written_as_the_go_app_does(sim, pump) -> None:
    result = await pump.set_setpoint(CP, 24510.0)
    assert result.outcome is WriteOutcome.APPLIED
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/16"]
    sent = Telegram.request(objects.set_request(ObjectRef(86, 16), 302, 1, sim.sets[1][1]))
    assert sent.encode() == GO_SET_CP_SETPOINT_2_5M
    assert result.before.control_mode == CC
    assert (result.operation.control_mode, result.operation.setpoint) == (CP, 24510.0)
    assert not result.control_source_changed


async def test_state_and_limits_are_read_before_anything_is_written(sim, pump) -> None:
    await pump.set_setpoint(CF, 1.0 * M3H)
    first_set = next(i for i, line in enumerate(sim.log) if line.startswith("SET"))
    assert set(sim.log[:first_set]) == {
        *("GET 86/8", "GET 86/39", "GET 86/40", "GET 86/10"),
        *("GET 86/600", "GET 86/601"),
    }


@pytest.mark.parametrize(
    ("mode", "value"),
    [
        # Constant flow is in m³/s: a check in whole units let all of these through.
        (CF, 0.0),
        (CF, -0.0001),
        (CF, 0.24 * M3H),
        (CF, 3.51 * M3H),
        (CF, 36 * M3H),
        (CC, 1649.0),
        (CC, 5838.0),
        (CP, 0.0),
        (PP, 14000.0),
        (CC, math.nan),
        (CC, math.inf),
        (CC, -math.inf),
    ],
)
async def test_a_setpoint_outside_the_pumps_range_is_refused(sim, pump, mode, value) -> None:
    with pytest.raises(WriteRefused):
        await pump.set_setpoint(mode, value)
    assert sim.sets == []


@pytest.mark.parametrize(
    ("mode", "shown", "limit"),
    [(CF, 0.25, "86/39@4"), (CF, 3.5, "86/39@8"), (CP, 7.0, "86/15@8"), (PP, 1.5, "86/17@4")],
)
async def test_a_limit_given_in_display_units_is_sent_as_the_pumps_own(
    sim, pump, mode, shown, limit
) -> None:
    value = alpha2go.setpoint_wire(mode, shown)
    await pump.set_setpoint(mode, value)
    ref, offset = limit.split("@")
    assert sim.sets[-1][1][2:6] == sim.data(ref)[int(offset) : int(offset) + 4]


@pytest.mark.parametrize("bad", ["7fffffff", "ffc00000", "7f800000"])
@pytest.mark.parametrize("offset", [4, 8])
async def test_unusable_limits_refuse_the_write(sim, pump, bad, offset) -> None:
    data = sim.data("86/13")
    sim.put("86/13", data[:offset] + bytes.fromhex(bad) + data[offset + 4 :])
    with pytest.raises(WriteRefused, match="no usable range"):
        await pump.set_setpoint(CC, 3500.0)
    assert sim.sets == []


async def test_missing_limits_refuse_the_write(sim, pump) -> None:
    del sim.objects["86/13"]
    with pytest.raises(NotSupported):
        await pump.set_setpoint(CC, 3500.0)
    assert sim.sets == []


async def test_only_the_setpoints_bytes_change(sim, pump) -> None:
    # A NaN gain must come back as it was, not as "not available".
    odd = sim.data("86/14")[:14] + bytes.fromhex("ffc00001")
    sim.put("86/14", odd)
    await pump.set_setpoint(CC, 3500.0)
    written = sim.sets[-1][1]
    assert written == odd[:2] + encode_f32(3500.0) + odd[6:]


async def test_the_same_setpoint_is_not_written_unless_forced(sim, pump) -> None:
    before = sim.data("86/14")
    stored = read_f32(before, 2)
    assert (await pump.set_setpoint(CC, stored)).outcome is WriteOutcome.UNCHANGED
    assert sim.sets == []
    assert (await pump.set_setpoint(CC, stored, force=True)).outcome is WriteOutcome.APPLIED
    assert sim.sets == [("86/10", bytes.fromhex("0006027fffffff")), ("86/14", before)]


async def test_a_clamped_setpoint_is_reported(sim, pump) -> None:
    sim.alter["86/14"] = lambda data: data[:2] + encode_f32(4000.0) + data[6:]
    result = await pump.set_setpoint(CC, 5000.0)
    assert result.outcome is WriteOutcome.ADJUSTED
    assert read_f32(result.data, 2) == 4000.0


async def test_a_setpoint_the_pump_does_not_run_is_reported(sim, pump) -> None:
    sim.run_at = 1883.0
    result = await pump.set_setpoint(CC, 3500.0)
    assert result.outcome is WriteOutcome.ADJUSTED
    assert read_f32(result.data, 2) == 3500.0
    assert result.operation.setpoint == 1883.0


async def test_a_slow_change_is_waited_for(sim, pump) -> None:
    sim.lag = 6
    assert (await pump.set_setpoint(CC, 3500.0)).outcome is WriteOutcome.APPLIED
    assert len(sim.sets) == 2


async def test_a_refused_setpoint_in_the_running_mode_changed_nothing(sim, pump) -> None:
    sim.refuse["86/14"] = 4
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CC, 3500.0)
    assert err.value.outcome is WriteOutcome.REJECTED


async def test_a_refused_setpoint_after_a_mode_change_says_so(sim, pump) -> None:
    sim.refuse["86/16"] = 4
    with pytest.raises(WriteFailed, match="the control mode changed") as err:
        await pump.set_setpoint(CP, 24510.0)
    assert err.value.outcome is WriteOutcome.PARTIAL
    assert sim.data("86/8")[2] == CP


async def test_an_ignored_setpoint_after_a_mode_change_is_partial(sim, pump) -> None:
    sim.ignore.add("86/16")
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CP, 24510.0)
    assert err.value.outcome is WriteOutcome.PARTIAL
    assert err.value.operation.control_mode == CP


async def test_an_ignored_setpoint_in_the_running_mode_is_unknown(sim, pump) -> None:
    sim.ignore.add("86/14")
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CC, 3500.0)
    assert err.value.outcome is WriteOutcome.UNKNOWN


async def test_a_refused_mode_stops_before_the_setpoint(sim, pump) -> None:
    sim.refuse["86/10"] = 2
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CP, 24510.0)
    assert err.value.outcome is WriteOutcome.REJECTED
    assert [ref for ref, _ in sim.sets] == ["86/10"]


# --- Lost replies: never sent twice -------------------------------------------------------------


async def test_a_lost_acknowledgement_is_settled_by_reading(sim, pump) -> None:
    sim.lose_reply.add("86/14")
    assert (await pump.set_setpoint(CC, 3500.0)).outcome is WriteOutcome.APPLIED
    assert sim.connects == 1
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/14"]


async def test_a_lost_mode_acknowledgement_still_gets_its_setpoint(sim, pump) -> None:
    # Stopping here would leave the pump running the new mode at its old setpoint.
    sim.lose_reply.add("86/10")
    assert (await pump.set_setpoint(CP, 24510.0)).outcome is WriteOutcome.APPLIED
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/16"]


async def test_a_mode_request_that_never_arrived_stops_the_write(sim, pump) -> None:
    sim.lose_request.add("86/10")
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CP, 24510.0)
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert sim.log.count("SET 86/10") == 1
    assert "SET 86/16" not in sim.log


async def test_a_setpoint_that_never_arrived_is_not_repeated(sim, pump) -> None:
    sim.lose_request.add("86/14")
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CC, 3500.0)
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert sim.log.count("SET 86/14") == 1


async def test_a_pump_gone_after_the_write_is_unknown(sim, pump) -> None:
    sim.lose_reply.add("86/14")
    sim.unreachable = True
    with pytest.raises(WriteFailed, match="could not be read back") as err:
        await pump.set_setpoint(CC, 3500.0)
    assert err.value.outcome is WriteOutcome.UNKNOWN


async def test_one_lost_link_while_confirming_is_recovered(sim, pump) -> None:
    sim.drop_reads = 1
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED
    assert (sim.connects, len(sim.sets)) == (1, 1)


async def test_a_link_that_keeps_dropping_is_unknown(sim, pump) -> None:
    sim.drop_reads = 2
    with pytest.raises(WriteFailed) as err:
        await pump.set_control_mode(CP)
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert (sim.connects, len(sim.sets)) == (1, 1)


async def test_a_pump_busy_after_the_write_is_asked_again(sim, pump) -> None:
    sim.busy_reads = 3
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED


async def test_a_pump_busy_past_the_deadline_is_unknown(sim, pump) -> None:
    sim.busy_reads = 10_000
    with pytest.raises(WriteFailed, match="could not be read back"):
        await pump.set_control_mode(CP)
    assert len(sim.sets) == 1


async def test_a_stray_reply_is_not_taken_for_the_acknowledgement(sim, pump) -> None:
    sim.refuse["86/10"] = 4
    sim.stray = sim._get("88/0")
    with pytest.raises(WriteFailed) as err:
        await pump.set_control_mode(CP)
    assert err.value.outcome is WriteOutcome.REJECTED


async def test_a_failed_read_before_the_write_is_not_a_failed_write(sim, pump) -> None:
    sim.connected = False
    with pytest.raises(GrundfosError) as err:
        await pump.set_setpoint(CC, 3500.0)
    assert not isinstance(err.value, WriteFailed)
    assert sim.sets == []


# --- State the pump must be in ------------------------------------------------------------------


@pytest.mark.parametrize("state", [{"operation": 1}, {"operation": 2}, {"source": 104}])
async def test_a_stopped_or_overridden_pump_is_left_alone(sim, pump, state) -> None:
    _set_running(sim, **state)
    with pytest.raises(WriteRefused):
        await pump.set_setpoint(CC, 3500.0)
    with pytest.raises(WriteRefused):
        await pump.set_control_mode(CP)
    assert sim.sets == []


async def test_a_change_of_control_source_shows_in_the_result(sim, pump) -> None:
    sim.alter["86/14"] = lambda data: (_set_running(sim, source=2), data)[1]
    assert (await pump.set_setpoint(CC, 3500.0)).control_source_changed


async def test_a_pump_stopped_meanwhile_is_not_reported_as_applied(sim, pump) -> None:
    sim.alter["86/14"] = lambda data: (_set_running(sim, operation=1), data)[1]
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CC, 3500.0)
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert err.value.operation.operation_mode == 1


# --- Control modes --------------------------------------------------------------------------------


async def test_a_mode_change_is_one_write(sim, pump) -> None:
    result = await pump.set_control_mode(ControlMode.CP_AUTOADAPT)
    assert result.outcome is WriteOutcome.APPLIED
    assert sim.sets == [("86/10", bytes.fromhex("00060e7fffffff"))]


async def test_the_running_mode_is_not_written_again(sim, pump) -> None:
    assert (await pump.set_control_mode(CC)).outcome is WriteOutcome.UNCHANGED
    assert sim.sets == []


async def test_a_mode_that_would_run_below_the_minimum_is_refused(sim, pump) -> None:
    # The pump holds 2.6 m³/h for constant flow.
    with pytest.raises(WriteRefused, match="setpoint stored"):
        await _allowing(sim, modes={CF: 2.7 * M3H}).set_control_mode(CF)
    assert sim.sets == []
    result = await _allowing(sim, modes={CF: 2.6 * M3H}).set_control_mode(CF)
    assert result.outcome is WriteOutcome.APPLIED


async def test_a_setpoint_below_the_minimum_is_refused(sim) -> None:
    pump = _allowing(sim, modes={CC: 2500.0})
    with pytest.raises(WriteRefused, match="below the minimum allowed"):
        await pump.set_setpoint(CC, 2499.0)
    assert sim.sets == []
    assert (await pump.set_setpoint(CC, 2500.0)).outcome is WriteOutcome.APPLIED


# --- Permissions ----------------------------------------------------------------------------------


def _allowing(sim: SimulatedPump, profile=ALPHA2_GO, **allowed) -> GrundfosPump:
    return GrundfosPump(sim, profile, permissions=WritePermissions(**allowed))


NEEDS = {
    "modes": lambda p: p.set_control_mode(CP),
    "setpoint": lambda p: p.set_setpoint(CP, 24510.0),
    "flow_limiters": lambda p: p.set_flow_limiter(maximum=True, enabled=True),
    "autonight": lambda p: p.set_autonight(True),
    "start": lambda p: p.start(),
    "stop": lambda p: p.stop(),
}


@pytest.mark.parametrize("name", NEEDS)
async def test_each_write_needs_its_own_permission(sim, name) -> None:
    everything = {"modes": {CP: 1.0}, "flow_limiters": True, "autonight": True, "start": True}
    if name != "start":
        everything["stop"] = True
    others = {
        k: v for k, v in everything.items() if k not in (name, name.replace("setpoint", "modes"))
    }
    for allowed in ({}, others):
        with pytest.raises(WriteRefused, match="not allowed"):
            await NEEDS[name](_allowing(sim, **allowed))
    assert sim.log == []


async def test_a_mode_with_a_setpoint_needs_a_minimum_and_only_such_a_mode(sim) -> None:
    pump = _allowing(sim, modes={CP: None, ControlMode.CP_AUTOADAPT: 1.0})
    with pytest.raises(WriteRefused, match="no minimum given"):
        await pump.set_control_mode(CP)
    with pytest.raises(WriteRefused, match="no minimum given"):
        await pump.set_setpoint(CP, 24510.0)
    with pytest.raises(WriteRefused, match="no setpoint to hold"):
        await pump.set_control_mode(ControlMode.CP_AUTOADAPT)
    assert sim.log == []


async def test_a_permission_does_not_widen_what_the_pump_offers(sim) -> None:
    pump = _allowing(sim, modes={ControlMode.AIR_VENTING: None})
    with pytest.raises(NotSupported):
        await pump.set_control_mode(ControlMode.AIR_VENTING)


@pytest.mark.parametrize("minimum", [math.nan, math.inf, 0.0, -1.0])
def test_a_minimum_must_be_a_usable_number(minimum) -> None:
    with pytest.raises(ValueError, match="usable minimum"):
        WritePermissions(modes={CP: minimum})


def test_permissions_cannot_be_widened_afterwards() -> None:
    modes = {CP: 1.0}
    permissions = WritePermissions(modes=modes)
    modes[CC] = 1.0
    assert dict(permissions.modes) == {CP: 1.0}
    with pytest.raises(TypeError):
        permissions.modes[CC] = 1.0  # type: ignore[index]


def test_stop_is_not_allowed_without_start() -> None:
    with pytest.raises(ValueError, match="started again"):
        WritePermissions(stop=True)


async def test_a_mode_is_held_to_its_minimum_though_its_setpoint_is_only_read(sim) -> None:
    only_read = replace(alpha2go.ALPHA2_GO_CONTROLS.modes[CC], limits=None)
    controls = replace(
        alpha2go.ALPHA2_GO_CONTROLS, modes={**alpha2go.ALPHA2_GO_CONTROLS.modes, CC: only_read}
    )
    profile = replace(ALPHA2_GO, controls=controls)
    stored = read_f32(sim.data("86/14"), 2)
    with pytest.raises(WriteRefused, match="setpoint stored"):
        await _allowing(sim, profile, modes={CC: stored * 1.1}).set_control_mode(CC)
    with pytest.raises(NotSupported):
        await _allowing(sim, profile, modes={CC: 1.0}).set_setpoint(CC, stored)
    assert sim.sets == []


async def test_a_mode_change_that_does_not_show_is_unknown(sim, pump) -> None:
    sim.ignore.add("86/10")
    with pytest.raises(WriteFailed) as err:
        await pump.set_control_mode(CP)
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert err.value.operation.control_mode == CC


async def test_an_unexpected_mode_request_object_is_not_overwritten(sim, pump) -> None:
    sim.put("86/10", bytes.fromhex("00000245000000"))
    with pytest.raises(WriteRefused, match="unexpected control-mode request"):
        await pump.set_control_mode(CP)
    assert sim.sets == []


# --- Flow limiters and AutoNight ---------------------------------------------------------------


async def test_a_limiter_is_switched_on_at_its_stored_limit(sim, pump) -> None:
    before = sim.data("86/600")
    result = await pump.set_flow_limiter(maximum=True, enabled=True)
    assert result.outcome is WriteOutcome.APPLIED
    assert sim.sets == [("86/600", before[:1] + b"\x01" + before[2:])]


@pytest.mark.parametrize("limit", [0.0, -1.0, 1.4, 3.6, 1000.0, math.nan, math.inf])
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_limit_outside_the_pumps_range_is_refused(sim, pump, limit, enabled) -> None:
    with pytest.raises(WriteRefused):
        await pump.set_flow_limiter(maximum=True, enabled=enabled, limit_m3h=limit)
    assert sim.sets == []


async def test_a_stored_limit_out_of_range_cannot_be_switched_on(sim, pump) -> None:
    sim.put("86/600", encode_flow_limiter(sim.data("86/600"), False, 0.1 * M3H))
    with pytest.raises(WriteRefused):
        await pump.set_flow_limiter(maximum=True, enabled=True)
    assert sim.sets == []


async def test_a_limiter_can_always_be_switched_off(sim, pump) -> None:
    sim.put("86/600", encode_flow_limiter(sim.data("86/600"), True, 0.1 * M3H))
    del sim.objects["86/620"]
    result = await pump.set_flow_limiter(maximum=True, enabled=False)
    assert result.outcome is WriteOutcome.APPLIED


async def test_limiters_cannot_cross(sim, pump) -> None:
    sim.put("86/600", encode_flow_limiter(sim.data("86/600"), True, 1.5 * M3H))
    sim.put("86/621", sim.data("86/621")[:5] + encode_f32(3.0 * M3H))
    with pytest.raises(WriteRefused, match="conflicts"):
        await pump.set_flow_limiter(maximum=False, enabled=True, limit_m3h=2.0)
    sim.put("86/601", encode_flow_limiter(sim.data("86/601"), True, 2.0 * M3H))
    with pytest.raises(WriteRefused, match="conflicts"):
        await pump.set_flow_limiter(maximum=True, enabled=True, limit_m3h=1.8)
    assert sim.sets == []


def _limit(sim: SimulatedPump, ref: str, limit_m3h: float, *, enabled: bool = True) -> None:
    sim.put(ref, encode_flow_limiter(sim.data(ref), enabled, limit_m3h * M3H))


async def test_a_flow_setpoint_past_an_active_limiter_is_refused(sim, pump) -> None:
    _limit(sim, "86/600", 2.0)
    _limit(sim, "86/601", 1.0)
    for flow, name in ((2.1, "max"), (0.9, "min")):
        with pytest.raises(WriteRefused, match=f"past the {name} flow limiter"):
            await pump.set_setpoint(CF, flow * M3H)
    assert sim.sets == []
    for flow in (1.0, 1.5, 2.0):  # the limits themselves are allowed
        assert (await pump.set_setpoint(CF, flow * M3H)).outcome is WriteOutcome.APPLIED


async def test_a_limiter_that_is_off_does_not_bound_the_setpoint(sim, pump) -> None:
    _limit(sim, "86/600", 2.0, enabled=False)
    _limit(sim, "86/601", 1.4, enabled=False)
    for flow in (3.0, 0.5):
        assert (await pump.set_setpoint(CF, flow * M3H)).outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize(("ref", "limit"), [("86/600", 2.0), ("86/601", 3.0)])
async def test_constant_flow_is_refused_when_its_stored_setpoint_is_past_a_limiter(
    sim, pump, ref, limit
) -> None:
    _limit(sim, ref, limit)  # the pump holds 2.6 m³/h
    with pytest.raises(WriteRefused, match="flow limiter"):
        await pump.set_control_mode(CF)
    assert sim.sets == []


async def test_an_unusable_limiter_or_stored_setpoint_refuses_constant_flow(sim, pump) -> None:
    data = sim.data("86/600")
    sim.put("86/600", data[:1] + b"\x01" + bytes.fromhex("7fffffff") + data[6:])
    with pytest.raises(WriteRefused, match="without a usable limit"):
        await pump.set_setpoint(CF, 1.5 * M3H)
    sim.put("86/600", data)
    data = sim.data("86/40")
    sim.put("86/40", data[:2] + bytes.fromhex("7fffffff") + data[6:])
    with pytest.raises(WriteRefused, match="setpoint stored"):
        await pump.set_control_mode(CF)
    assert sim.sets == []


async def test_a_limiter_leaves_pressure_and_speed_setpoints_alone(sim, pump) -> None:
    _limit(sim, "86/600", 1.5)
    assert (await pump.set_setpoint(CC, 3500.0)).outcome is WriteOutcome.APPLIED
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED


async def test_the_other_limiters_range_is_refused(sim, pump) -> None:
    sim.put("86/620", sim.data("86/621"))
    with pytest.raises(WriteRefused, match="another limiter"):
        await pump.set_flow_limiter(maximum=True, enabled=True)


async def test_limiter_outcomes(sim, pump) -> None:
    unchanged = await pump.set_flow_limiter(maximum=True, enabled=False)
    assert unchanged.outcome is WriteOutcome.UNCHANGED
    sim.alter["86/600"] = lambda data: encode_flow_limiter(data, True, 2.5 * M3H)
    adjusted = await pump.set_flow_limiter(maximum=True, enabled=True, limit_m3h=3.0)
    assert adjusted.outcome is WriteOutcome.ADJUSTED
    sim.ignore.add("86/601")
    with pytest.raises(WriteFailed) as err:
        await pump.set_flow_limiter(maximum=False, enabled=True)
    assert err.value.outcome is WriteOutcome.UNKNOWN


async def test_autonight(sim, pump) -> None:
    assert (await pump.set_autonight(False)).outcome is WriteOutcome.UNCHANGED
    assert (await pump.set_autonight(True)).outcome is WriteOutcome.APPLIED
    ((_, data),) = sim.sets
    request = Telegram.request(objects.set_request(ObjectRef(90, 8), 333, 1, data))
    assert request.encode() == GO_SET_AUTONIGHT_ON


# --- Start and stop -----------------------------------------------------------------------------


def _operation_mode(sim: SimulatedPump) -> int:
    return sim.data("86/8")[1]


async def test_stop_and_start_are_one_command_each(sim, pump) -> None:
    stopped = await pump.stop()
    assert stopped.outcome is WriteOutcome.APPLIED
    assert (stopped.before.operation_mode, stopped.operation.operation_mode) == (0, 1)
    started = await pump.start()
    assert started.outcome is WriteOutcome.APPLIED
    assert (started.before.operation_mode, started.operation.operation_mode) == (1, 0)
    assert started.before.setpoint == 0.0
    assert started.operation.setpoint == stopped.before.setpoint
    assert [name for name, _ in sim.sets] == ["STOP", "START"]


async def test_a_pump_already_there_gets_no_command(sim, pump) -> None:
    assert (await pump.start()).outcome is WriteOutcome.UNCHANGED
    _set_running(sim, operation=1)
    assert (await pump.stop()).outcome is WriteOutcome.UNCHANGED
    assert sim.sets == []


@pytest.mark.parametrize("command", ["stop", "start"])
async def test_a_command_with_a_lost_answer_is_read_back_not_repeated(sim, pump, command) -> None:
    _set_running(sim, operation=int(command == "start"))
    sim.lose_reply.add(command.upper())
    assert (await getattr(pump, command)()).outcome is WriteOutcome.APPLIED
    assert sim.log.count(command.upper()) == 1
    _set_running(sim, operation=int(command == "start"))
    sim.lose_request.add(command.upper())
    with pytest.raises(WriteFailed) as err:
        await getattr(pump, command)()
    assert err.value.outcome is WriteOutcome.UNKNOWN
    assert sim.log.count(command.upper()) == 2


@pytest.mark.parametrize("command", ["stop", "start"])
async def test_a_refused_or_ignored_command_is_a_failure(sim, pump, command) -> None:
    _set_running(sim, operation=int(command == "start"))
    before = _operation_mode(sim)
    sim.ignore.add(command.upper())
    with pytest.raises(WriteFailed) as err:
        await getattr(pump, command)()
    assert (err.value.outcome, err.value.operation.operation_mode) == (WriteOutcome.UNKNOWN, before)
    sim.refuse[command.upper()] = 1
    with pytest.raises(WriteFailed) as err:
        await getattr(pump, command)()
    assert err.value.outcome is WriteOutcome.REJECTED


async def test_a_slow_start_is_waited_for(sim, pump, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.writes.CONFIRM_TIMEOUT", 0)
    monkeypatch.setattr("grundfos_ble.writes.RUN_STATE_TIMEOUT", 5)
    _set_running(sim, operation=1)
    sim.lag = 10
    assert (await pump.start()).outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize("source", [2, 5, 104])
async def test_start_works_whoever_stopped_the_pump_but_stop_does_not_overrule(
    sim, pump, source
) -> None:
    _set_running(sim, source=source)
    with pytest.raises(WriteRefused):
        await pump.stop()
    assert sim.sets == []
    _set_running(sim, source=source, operation=1)
    assert (await pump.start()).outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize("operation", [2, 3, 7])
async def test_a_pump_in_another_state_is_neither_started_nor_stopped(sim, pump, operation) -> None:
    _set_running(sim, operation=operation)
    for write in (pump.start, pump.stop):
        with pytest.raises(WriteRefused):
            await write()
    assert sim.sets == []


async def test_a_start_into_another_mode_or_source_is_reported(sim, pump) -> None:
    sim.command_source = 2
    assert (await pump.stop()).control_source_changed
    sim.alter["START"] = lambda data: data[:2] + bytes((PP,)) + data[3:]
    started = await pump.start()
    assert started.outcome is WriteOutcome.ADJUSTED
    assert started.operation.control_mode == PP


async def test_an_alpha3_is_stopped_and_started() -> None:
    recording = load_fixture(FIXTURES.parent / "alpha3" / "captured-2026-12-19.hex")
    sim = SimulatedPump.from_exchanges(recording)
    pump = GrundfosPump(sim, ALPHA3, permissions=ALL)
    assert (await pump.stop()).outcome is WriteOutcome.APPLIED
    assert _operation_mode(sim) == 1
    assert (await pump.start()).outcome is WriteOutcome.APPLIED
    assert _operation_mode(sim) == 0
    assert [ref for ref, _ in sim.sets] == ["STOP", "START"]


async def test_a_pump_that_says_it_runs_is_only_started_with_force(sim, pump) -> None:
    assert (await pump.start()).outcome is WriteOutcome.UNCHANGED
    assert sim.sets == []
    assert (await pump.start(force=True)).outcome is WriteOutcome.APPLIED
    assert [ref for ref, _ in sim.sets] == ["START"]


async def test_force_does_not_start_a_pump_in_another_state(sim, pump) -> None:
    sim.put("86/8", sim.data("86/8")[:1] + b"\x02" + sim.data("86/8")[2:])
    with pytest.raises(WriteRefused):
        await pump.start(force=True)
    assert sim.sets == []


# --- What each pump offers ------------------------------------------------------------------------


async def test_a_pump_without_controls_is_never_written_to(sim) -> None:
    profile = replace(ALPHA2_GO, controls=Controls())
    pump = GrundfosPump(sim, profile, permissions=ALL)
    for write in (
        pump.set_setpoint(CC, 3500.0),
        pump.set_control_mode(CP),
        pump.set_flow_limiter(maximum=True, enabled=True),
        pump.set_autonight(True),
    ):
        with pytest.raises(NotSupported):
            await write
    assert sim.log == []


async def test_modes_and_setpoints_a_profile_does_not_offer_are_refused(sim, pump) -> None:
    for mode in (ControlMode.AUTOADAPT_COMBINED, ControlMode.AIR_VENTING, 200):
        with pytest.raises(NotSupported):
            await pump.set_control_mode(mode)
    with pytest.raises(NotSupported):
        await pump.set_setpoint(ControlMode.CP_AUTOADAPT, 30000.0)
    assert sim.log == []


@pytest.mark.parametrize(("mode", "ref"), [(CP, "86/16"), (PP, "86/18"), (CC, "86/14")])
async def test_an_alpha3_setpoint_is_one_write_in_its_own_mode(mode, ref) -> None:
    recording = load_fixture(FIXTURES.parent / "alpha3" / "captured-2026-12-19.hex")
    sim = SimulatedPump.from_exchanges(recording)
    pump = GrundfosPump(sim, ALPHA3, permissions=ALL)
    await pump.set_control_mode(mode)
    sim.sets.clear()
    before = sim.data(ref)
    limits = await pump.read_factory_limits(mode)
    for outside in (limits.min * 0.99, limits.max * 1.01):
        with pytest.raises(WriteRefused):
            await pump.set_setpoint(mode, outside)
    assert sim.sets == []
    assert (await pump.set_setpoint(mode, limits.min)).outcome is WriteOutcome.APPLIED
    assert [written for written, _ in sim.sets] == [ref]
    after = sim.data(ref)
    assert read_f32(after, 2) == pytest.approx(limits.min)
    assert (after[:2], after[6:]) == (before[:2], before[6:])  # the feedback id and gains stay


async def test_an_alpha3_takes_no_setpoint_until_writing_is_switched_on() -> None:
    recording = load_fixture(FIXTURES.parent / "alpha3" / "captured-2026-12-19.hex")
    sim = SimulatedPump.from_exchanges(recording)
    pump = GrundfosPump(sim, replace(ALPHA3, writes_enabled=False), permissions=ALL)
    for mode in (CP, PP, CC):
        with pytest.raises(NotSupported):
            await pump.set_setpoint(mode, 3000.0)
    assert sim.sets == []


@pytest.mark.parametrize("profile", [ALPHA2_GO, ALPHA3, ALPHA_HWR], ids=lambda p: p.name)
def test_everything_a_profile_offers_exists_in_it(profile) -> None:
    for control in profile.controls.modes.values():
        assert control.limits is None or control.setpoint is not None
        for spec in (control.setpoint, control.limits):
            assert spec is None or profile.objects[spec.key] is spec
    keys = {"control_mode_request"}
    if profile.controls.autonight:
        keys.add("autonight")
    if profile.controls.flow_limiters:
        keys |= {f"{n}_flow_limiter{r}" for n in ("max", "min") for r in ("", "_range")}
    assert keys <= profile.objects.keys()


async def test_an_object_of_unknown_meaning_is_never_written(sim) -> None:
    spec = replace(alpha2go.AUTONIGHT, verified=Verified.UNKNOWN)
    profile = replace(ALPHA2_GO, objects={**ALPHA2_GO.objects, "autonight": spec})
    with pytest.raises(NotSupported, match="not known to be writable"):
        await GrundfosPump(sim, profile, permissions=ALL).set_autonight(True)
    assert sim.sets == []


async def test_a_longer_object_than_known_is_not_patched(sim, pump) -> None:
    sim.put("86/14", sim.data("86/14") + b"\x00")
    with pytest.raises(WriteRefused, match="can only write"):
        await pump.set_setpoint(CC, 3500.0)
    assert sim.sets == []


async def test_an_alpha_hwr_setpoint_goes_to_its_own_object_only(sim) -> None:
    """Never 86/6, which carries the run state, nor 84/1, which holds the schedule."""
    pump = GrundfosPump(sim, ALPHA_HWR, permissions=ALL)
    assert (await pump.set_setpoint(CC, 3100.0)).outcome is WriteOutcome.APPLIED
    assert [ref for ref, _ in sim.sets] == ["86/14"]
    sim.sets.clear()
    assert (await pump.set_setpoint(CF, 2.5 * M3H)).outcome is WriteOutcome.APPLIED
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/40"]
    sim.sets.clear()
    _set_running(sim, operation=1)
    with pytest.raises(WriteRefused):
        await pump.set_setpoint(CF, 2.6 * M3H)
    with pytest.raises(NotSupported):
        await pump.set_autonight(True)
    assert sim.sets == []


def test_which_pumps_are_written_to() -> None:
    names = {"ALPHA2 GO", "ALPHA3", "ALPHA HWR"}
    assert {p.name for p in alpha2go.PROFILES if p.writes_enabled} == names
    assert {p.name for p in alpha2go.PROFILES if p.start_stop_enabled} == names


async def test_settings_can_be_switched_on_without_start_and_stop(sim) -> None:
    """After a write test that passed without --include-stop."""
    pump = GrundfosPump(sim, replace(ALPHA_HWR_OFF, writes_enabled=True), permissions=ALL)
    assert (await pump.set_setpoint(CC, 3100.0)).outcome is WriteOutcome.APPLIED
    sim.sets.clear()
    for command in (pump.stop, pump.start):
        with pytest.raises(NotSupported, match="starting and stopping an ALPHA HWR"):
            await command()
    assert sim.sets == []


async def test_start_and_stop_do_not_switch_the_settings_on(sim) -> None:
    pump = GrundfosPump(sim, replace(ALPHA_HWR_OFF, start_stop_enabled=True), permissions=ALL)
    with pytest.raises(NotSupported, match="writing to an ALPHA HWR"):
        await pump.set_setpoint(CC, 3100.0)
    assert sim.sets == []


# --- What a program can tell from a refusal or a failure ------------------------------------------


async def _refused(write) -> WriteRefused:
    with pytest.raises(WriteRefused) as err:
        await write
    return err.value


async def test_a_refusal_gives_its_reason_and_values(sim, pump) -> None:
    allowed = _allowing(sim, modes={CC: 2500.0, CF: 1.0 * M3H, CP: 70000.0}, flow_limiters=True)
    err = await _refused(allowed.stop())
    assert err.reason is RefusalReason.NOT_PERMITTED
    err = await _refused(allowed.set_setpoint(CC, 2000.0))
    assert (err.reason, err.value, err.low) == (RefusalReason.BELOW_MINIMUM, 2000.0, 2500.0)
    err = await _refused(allowed.set_control_mode(CP))  # 6 m stored
    assert (err.reason, err.low) == (RefusalReason.STORED_BELOW_MINIMUM, 70000.0)
    assert err.value == pytest.approx(58840, rel=0.01)
    err = await _refused(pump.set_setpoint(CC, 99999.0))
    assert (err.reason, err.value) == (RefusalReason.OUT_OF_RANGE, 99999.0)
    assert err.low < 3000 < err.high < 99999
    _limit(sim, "86/600", 2.0)
    err = await _refused(allowed.set_setpoint(CF, 2.2 * M3H))
    assert (err.reason, err.low) == (RefusalReason.PAST_FLOW_LIMITER, None)
    assert (err.value, err.high) == (pytest.approx(2.2 * M3H), pytest.approx(2.0 * M3H))
    _limit(sim, "86/600", 1.0)
    err = await _refused(allowed.set_flow_limiter(maximum=False, enabled=True, limit_m3h=1.2))
    assert (err.reason, err.low) == (RefusalReason.LIMITERS_CROSS, None)
    assert (err.value, err.high) == (pytest.approx(1.2 * M3H), pytest.approx(1.0 * M3H))
    data = sim.data("86/14")
    sim.put("86/14", data + b"\x00")
    assert (await _refused(pump.set_setpoint(CC, 3100.0))).reason is RefusalReason.UNEXPECTED_DATA
    sim.put("86/14", data)
    sim.put("86/13", bytes.fromhex("7fffffff") * (len(sim.data("86/13")) // 4))
    assert (await _refused(pump.set_setpoint(CC, 3100.0))).reason is RefusalReason.NO_RANGE
    assert sim.sets == []


async def test_a_refusal_says_what_the_pump_was_doing(sim, pump) -> None:
    _set_running(sim, source=104)
    err = await _refused(pump.set_setpoint(CC, 3100.0))
    assert err.reason is RefusalReason.CONTROL_SOURCE
    assert err.operation.control_source == 104
    _set_running(sim, operation=1)
    err = await _refused(pump.set_setpoint(CC, 3100.0))
    assert err.reason is RefusalReason.OPERATION_MODE
    assert err.operation.operation_mode == 1
    err = await _refused(GrundfosPump(sim, permissions=ALL).stop())
    assert err.reason is RefusalReason.NOT_IDENTIFIED


async def test_a_setpoint_can_be_kept_from_changing_the_mode(sim, pump) -> None:
    result = await pump.set_setpoint(CC, 3100.0, only_if_running=True)
    assert result.outcome is WriteOutcome.APPLIED
    sim.sets.clear()
    # Before the owner's minimum: what matters first is that this is no longer the mode.
    err = await _refused(
        _allowing(sim, modes={CP: 90000.0}).set_setpoint(CP, 60000.0, only_if_running=True)
    )
    assert err.reason is RefusalReason.OTHER_CONTROL_MODE
    assert err.operation.control_mode == CC
    assert sim.sets == []


async def test_a_mode_chosen_during_the_checks_is_kept_too(sim, pump, monkeypatch) -> None:
    real = sim._get

    def get(ref: str) -> bytes:
        reply = real(ref)
        if ref == "86/10":  # the last thing read before the final check
            sim.put("86/10", sim.data("86/10")[:2] + bytes((CP,)) + sim.data("86/10")[3:])
            sim._run()
        return reply

    monkeypatch.setattr(sim, "_get", get)
    err = await _refused(pump.set_setpoint(CC, 3100.0, only_if_running=True))
    assert err.reason is RefusalReason.OTHER_CONTROL_MODE
    assert sim.sets == []


async def _below(sim) -> bool:
    with pytest.raises(WriteFailed) as err:
        await _allowing(sim, modes={CC: 2500.0}).set_setpoint(CC, 3100.0)
    return err.value.may_be_below_minimum


async def test_a_failure_says_when_the_pump_may_run_too_low(low) -> None:
    low.refuse["86/14"] = 1
    assert not await _below(low)  # it went back
    low.refuse.clear()

    def stopped(data: bytes) -> bytes:
        low.put("86/8", b"\x01\x01" + low.data("86/8")[2:])
        return data

    low.alter["86/14"] = stopped
    assert await _below(low)  # stopped meanwhile, so left alone


async def test_so_does_one_in_the_mode_that_was_running(sim) -> None:
    sim.alter["86/14"] = lambda data: data[:2] + encode_f32(2000.0) + data[6:]
    assert await _below(sim)  # clamped
    sim.alter.clear()
    sim.refuse["86/14"] = 1
    assert await _below(sim)  # still at the 2000 rpm it took before
    _store(sim, "86/14", 3000.0)
    sim._run()
    assert not await _below(sim)


async def test_a_setpoint_at_the_minimum_is_not_below_it(sim) -> None:
    minimum = 1.8 * 9804  # the pump's float rounds it down
    pump = _allowing(sim, modes={CP: minimum})
    await pump.set_setpoint(CP, minimum)
    sim.refuse["86/16"] = 1
    with pytest.raises(WriteFailed) as err:
        await pump.set_setpoint(CP, 20000.0)
    assert not err.value.may_be_below_minimum


async def test_a_clamp_that_could_not_be_read_back_may_be_too_low(sim) -> None:
    def gone(data: bytes) -> bytes:
        sim.connected, sim.unreachable = False, True
        return data[:2] + encode_f32(2000.0) + data[6:]

    sim.alter["86/14"] = gone
    assert await _below(sim)


async def test_so_may_one_on_a_pump_stopped_meanwhile(sim) -> None:
    def stopped(data: bytes) -> bytes:
        sim.put("86/8", b"\x01\x01" + sim.data("86/8")[2:])
        return data[:2] + encode_f32(2000.0) + data[6:]

    sim.alter["86/14"] = stopped
    assert await _below(sim)


@pytest.mark.parametrize("how", ["setpoint", "mode"])
@pytest.mark.parametrize("speed", [2000.0, 3000.0])
async def test_a_refused_change_leaves_the_old_mode_as_low_as_it_was(sim, how, speed) -> None:
    sim.run_at = speed
    sim._run()
    sim.refuse["86/10"] = 1
    pump = _allowing(sim, modes={CC: 2500.0, CP: 1.0})
    with pytest.raises(WriteFailed) as err:
        await (pump.set_setpoint(CP, 24510.0) if how == "setpoint" else pump.set_control_mode(CP))
    assert err.value.may_be_below_minimum is (speed < 2500)


@pytest.mark.parametrize(("chosen", "minimum", "low_now"), [(13, None, False), (1, 1e6, True)])
async def test_a_mode_chosen_meanwhile_is_judged_by_itself(low, chosen, minimum, low_now) -> None:
    def panel(data: bytes) -> bytes:
        low.put("86/10", low.data("86/10")[:2] + bytes((chosen,)) + low.data("86/10")[3:])
        low._run()
        return low.data("86/14")

    low.alter["86/14"] = panel
    pump = _allowing(low, modes={CC: 2500.0, ControlMode(chosen): minimum})
    with pytest.raises(WriteFailed, match="left in its present state") as err:
        await pump.set_setpoint(CC, 3000.0)
    assert err.value.may_be_below_minimum is low_now


async def test_so_is_one_chosen_after_the_setpoint_was_refused(low, monkeypatch) -> None:
    real = low._set

    def refuse(ref: str, payload: bytes) -> bytes | None:
        if ref != "86/14":
            return real(ref, payload)
        low.put("86/10", low.data("86/10")[:2] + b"\x01" + low.data("86/10")[3:])
        low._run()
        return b"\x01"

    monkeypatch.setattr(low, "_set", refuse)
    with pytest.raises(WriteFailed, match="left in its present state") as err:
        await _allowing(low, modes={CC: 2500.0, PP: 1e6}).set_setpoint(CC, 3000.0)
    assert err.value.operation.control_mode == PP
    assert err.value.may_be_below_minimum


async def test_a_low_value_held_but_not_run_yet_counts(sim) -> None:
    sim.run_at = 3100.0
    sim.alter["86/14"] = lambda data: data[:2] + encode_f32(2000.0) + data[6:]
    assert await _below(sim)


async def test_a_value_the_pump_does_not_hold_is_not_called_too_low(sim, pump) -> None:
    missing = bytes.fromhex("7fffffff")
    limiter, setpoint = sim.data("86/600"), sim.data("86/16")
    sim.put("86/600", limiter[:1] + b"\x01" + missing + limiter[6:])
    err = await _refused(pump.set_flow_limiter(maximum=False, enabled=True, limit_m3h=1.0))
    assert err.reason is RefusalReason.UNEXPECTED_DATA
    sim.put("86/600", limiter[:2] + missing + limiter[6:])
    err = await _refused(pump.set_flow_limiter(maximum=True, enabled=True))
    assert err.reason is RefusalReason.UNEXPECTED_DATA
    sim.put("86/16", setpoint[:2] + missing + setpoint[6:])
    err = await _refused(pump.set_control_mode(CP))
    assert err.reason is RefusalReason.UNEXPECTED_DATA


@pytest.mark.parametrize(
    "again", [copy.copy, copy.deepcopy, lambda e: pickle.loads(pickle.dumps(e))]
)
def test_write_errors_can_be_copied_and_pickled(again) -> None:
    refused = again(WriteRefused(RefusalReason.BELOW_MINIMUM, "too low", value=1.0, low=2.0))
    assert (refused.reason, str(refused)) == (RefusalReason.BELOW_MINIMUM, "too low")
    assert (refused.value, refused.low, refused.high) == (1.0, 2.0, None)
    failed = again(WriteFailed(WriteOutcome.UNKNOWN, "lost", may_be_below_minimum=True))
    assert (failed.outcome, str(failed)) == (WriteOutcome.UNKNOWN, "lost")
    assert failed.may_be_below_minimum


# --- One at a time -------------------------------------------------------------------------------


async def test_writes_do_not_interleave(sim, pump) -> None:
    sim.lag = 4
    await asyncio.gather(pump.set_setpoint(CP, 24510.0), pump.set_setpoint(PP, 29412.0))
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/16", "86/10", "86/18"]
    assert sim.data("86/8")[2] == PP


async def test_a_cancelled_write_is_not_resumed(sim, pump, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.writes.CONFIRM_TIMEOUT", 30)
    sim.ignore.add("86/14")
    task = asyncio.create_task(pump.set_setpoint(CC, 3500.0))
    await asyncio.sleep(0.02)  # both SETs are out; it now waits for the pump to show them
    assert [ref for ref, _ in sim.sets] == ["86/10", "86/14"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    sent = len(sim.sets)
    sim.ignore.clear()
    assert (await pump.set_setpoint(CC, 3600.0)).outcome is WriteOutcome.APPLIED
    assert len(sim.sets) == sent + 2


def _limiter(current: bytes, limit: float) -> bytes:
    return encode_flow_limiter(current, True, limit)


@pytest.mark.parametrize("encode", [encode_user_setpoint, _limiter])
def test_encoders_refuse_what_they_cannot_patch(encode) -> None:
    with pytest.raises(ValueError, match="bytes to patch"):
        encode(bytes(17), 1.0)
    with pytest.raises(ValueError, match="cannot write"):
        encode(bytes(18), math.nan)


# --- Never left below the minimum, never sent to the wrong pump -----------------------------------


@pytest.fixture
def low(sim) -> SimulatedPump:
    """Constant pressure running, with 1700 rpm stored for constant curve."""
    _store(sim, "86/14", 1700.0)
    sim.put("86/10", sim.data("86/10")[:2] + bytes((CP,)) + sim.data("86/10")[3:])
    sim._run()
    return sim


def _store(sim: SimulatedPump, ref: str, value: float) -> None:
    raw = sim.data(ref)
    sim.put(ref, raw[:2] + encode_f32(value) + raw[6:])


async def test_a_low_stored_setpoint_can_be_raised_from_another_mode(low) -> None:
    result = await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert result.outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize("fault", ["refuse", "ignore"])
async def test_a_mode_left_below_its_minimum_is_undone(low, fault) -> None:
    low.refuse.update({"86/14": 1}) if fault == "refuse" else low.ignore.add("86/14")
    with pytest.raises(WriteFailed, match="back to control mode") as err:
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert err.value.outcome is WriteOutcome.REJECTED
    assert low.data("86/8")[2] == CP


async def test_failing_to_undo_it_is_said_loudly(low) -> None:
    def gone(data: bytes) -> bytes:
        low.connected, low.unreachable = False, True
        return low.data("86/14")

    low.alter["86/14"] = gone
    with pytest.raises(WriteFailed, match="MAY RUN BELOW THE MINIMUM") as err:
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert err.value.may_be_below_minimum


@pytest.mark.parametrize("fault", ["clamped", "not run"])
async def test_a_setpoint_taken_below_the_minimum_is_undone(low, fault) -> None:
    if fault == "clamped":
        low.alter["86/14"] = lambda data: data[:2] + encode_f32(2000.0) + data[6:]
    else:
        low.run_at = 1700.0
    with pytest.raises(WriteFailed, match=r"below the minimum.*back to control mode") as err:
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert err.value.outcome is WriteOutcome.ADJUSTED
    assert low.data("86/8")[2] == CP


async def test_a_running_mode_clamped_below_its_minimum_is_a_failure(sim) -> None:
    sim.alter["86/14"] = lambda data: data[:2] + encode_f32(2000.0) + data[6:]
    with pytest.raises(WriteFailed, match="below the minimum") as err:
        await _allowing(sim, modes={CC: 2500.0}).set_setpoint(CC, 3100.0)
    assert err.value.outcome is WriteOutcome.ADJUSTED


@pytest.mark.parametrize("running", [b"\x01\x01\x02", b"\x01\x00\x0d", b"\x02\x00\x02"])
async def test_what_someone_else_chose_meanwhile_is_left_alone(low, running) -> None:
    """Stopped, set to another mode on the panel, or taken over by a bus."""

    def meanwhile(data: bytes) -> bytes:
        low.put("86/10", low.data("86/10")[:2] + running[2:] + low.data("86/10")[3:])
        low.put("86/8", running + low.data("86/8")[3:])
        return low.data("86/14")

    low.alter["86/14"] = meanwhile
    with pytest.raises(WriteFailed, match="left in its present state"):
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert [ref for ref, _ in low.sets] == ["86/10", "86/14"]


@pytest.mark.parametrize("works", [True, False])
async def test_a_cancelled_write_does_not_leave_it_below_the_minimum(low, works) -> None:
    pump = _allowing(low, modes={CC: 2500.0})
    if not works:
        low.refuse["86/14"] = 1
    tasks = []

    def cancel(data: bytes) -> bytes:
        tasks[0].cancel()
        return data

    low.alter["86/10"] = cancel
    tasks.append(asyncio.create_task(pump.set_setpoint(CC, 3000.0)))
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]
    ran = low.data("86/8")
    assert (ran[2], read_f32(ran, 3)) == (CC, 3000.0) if works else ran[2] == CP


async def test_a_failed_return_does_not_repeat_the_bluetooth_error(low, monkeypatch) -> None:
    async def connect() -> None:
        raise ConnectionLost("Smith boiler room (AA:BB:CC:DD:EE:FF): gone")

    monkeypatch.setattr(low, "connect", connect)
    low.refuse["86/14"] = 1
    real = low.request

    async def request(telegram, **kwargs):
        if "86/14" in [ref for ref, _ in low.sets]:
            low.connected = False
            raise ConnectionLost("Smith boiler room (AA:BB:CC:DD:EE:FF): gone")
        return await real(telegram, **kwargs)

    monkeypatch.setattr(low, "request", request)
    with pytest.raises(WriteFailed, match="failed too") as err:
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert "Smith" not in str(err.value)
    assert err.value.may_be_below_minimum


async def test_a_limiter_the_pump_lacks_is_not_on(sim, pump) -> None:
    del sim.objects["86/601"]
    assert (await pump.set_setpoint(CF, 2.0 * M3H)).outcome is WriteOutcome.APPLIED
    result = await pump.set_flow_limiter(maximum=True, enabled=True, limit_m3h=2.2)
    assert result.outcome is WriteOutcome.APPLIED


async def test_autonight_off_waits_until_the_pump_takes_over(sim, pump) -> None:
    sim.put("90/8", b"\x01")
    _set_running(sim, source=104)
    sim.night_lingers = 5
    assert (await pump.set_autonight(False)).outcome is WriteOutcome.APPLIED
    assert (await pump.set_setpoint(CC, 3100.0)).outcome is WriteOutcome.APPLIED


async def test_no_low_mode_is_entered_from_one_it_could_not_return_to(low) -> None:
    low.put("86/8", b"\x01\x00\x1b" + low.data("86/8")[3:])
    with pytest.raises(WriteRefused, match="could not go back"):
        await _allowing(low, modes={CC: 2500.0}).set_setpoint(CC, 3000.0)
    assert low.sets == []


async def test_putting_back_from_such_a_mode_says_when_it_may_run_low(low) -> None:
    low.put("86/8", b"\x01\x00\x1b" + low.data("86/8")[3:])
    low.refuse["86/14"] = 1
    writer = PumpWriter(_allowing(low), WritePermissions(modes={CC: 2500.0}))
    with pytest.raises(WriteFailed, match="can't go back") as err:
        await writer.set_setpoint(CC, 3000.0, force=False, accept_low=True)
    assert err.value.may_be_below_minimum


async def test_a_pump_is_not_written_to_before_it_is_identified(sim, monkeypatch) -> None:
    monkeypatch.setattr(alpha2go, "PROFILES", (ALPHA2_GO, ALPHA_HWR_OFF))
    pump = GrundfosPump(sim, permissions=ALL)
    with pytest.raises(WriteRefused, match="read_identity"):
        await pump.stop()
    sim.type = 7  # a pump that is not written to
    await pump.read_identity(strings=False)
    with pytest.raises(NotSupported):
        await pump.stop()
    sim.type = 200
    await pump.read_identity(strings=False)
    with pytest.raises(WriteRefused, match="read_identity"):
        await pump.stop()
    assert sim.sets == []
    sim.type = 6
    await pump.read_identity(strings=False)
    assert (await pump.stop()).outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize("state", [{"operation": 1}, {"source": 2}])
async def test_limiters_and_autonight_need_a_ready_pump_too(sim, pump, state) -> None:
    _set_running(sim, **state)
    with pytest.raises(WriteRefused):
        await pump.set_autonight(True)
    with pytest.raises(WriteRefused):
        await pump.set_flow_limiter(maximum=True, enabled=True)
    assert sim.sets == []


async def test_autonight_can_be_switched_off_while_it_is_in_charge(sim, pump) -> None:
    sim.put("90/8", b"\x01")
    _set_running(sim, source=104)
    assert (await pump.set_autonight(False)).outcome is WriteOutcome.APPLIED


# --- Proportional pressure runs at a point on its curve -------------------------------------------


@pytest.mark.parametrize("profile", [ALPHA2_GO, ALPHA3, ALPHA_HWR], ids=lambda p: p.name)
async def test_a_proportional_setpoint_is_judged_by_what_is_stored(sim, profile) -> None:
    # An ALPHA HWR stored 29250 Pa and ran at 13677 (write test of 2027-01-02).
    sim.on_curve = 0.4676
    permissions = replace(ALL, modes={**ALL.modes, PP: 28000.0})
    pump = GrundfosPump(sim, profile, permissions=permissions)
    result = await pump.set_setpoint(PP, 29250.0)
    assert result.outcome is WriteOutcome.APPLIED
    assert read_f32(sim.data("86/18"), 2) == 29250.0
    assert result.operation.control_mode == PP
    assert result.operation.setpoint < 28000.0
    assert sim.data("86/10")[2] == PP  # it did not go back to the mode before


async def test_a_clamped_proportional_setpoint_below_the_minimum_is_still_caught(sim) -> None:
    sim.on_curve = 0.5
    sim.alter["86/18"] = lambda data: data[:2] + encode_f32(20000.0) + data[6:]
    permissions = replace(ALL, modes={**ALL.modes, PP: 28000.0})
    pump = GrundfosPump(sim, ALPHA2_GO, permissions=permissions)
    with pytest.raises(WriteFailed, match="below the minimum") as failed:
        await pump.set_setpoint(PP, 29250.0)
    assert failed.value.outcome is WriteOutcome.ADJUSTED
    assert sim.data("86/10")[2] == CC


@pytest.mark.parametrize(("stored", "low"), [(20000.0, True), (30000.0, False)])
async def test_a_refused_proportional_setpoint_is_low_only_if_the_stored_one_is(
    sim, stored, low
) -> None:
    sim.on_curve = 0.5
    sim.put("86/10", sim.data("86/10")[:2] + bytes((PP,)) + sim.data("86/10")[3:])
    sim.put("86/18", sim.data("86/18")[:2] + encode_f32(stored) + sim.data("86/18")[6:])
    sim._run()
    sim.refuse["86/18"] = 3
    permissions = replace(ALL, modes={**ALL.modes, PP: 28000.0})
    pump = GrundfosPump(sim, ALPHA2_GO, permissions=permissions)
    with pytest.raises(WriteFailed) as failed:
        await pump.set_setpoint(PP, 31000.0)
    assert failed.value.may_be_below_minimum is low


# --- A change of control mode can switch the flow limiters off ------------------------------------


@pytest.fixture
def limited(sim: SimulatedPump) -> bytes:
    """Its maximum flow limiter is on, and every mode request switches it off."""
    raw = sim.data("86/600")
    on = raw[:1] + b"\x01" + raw[2:]
    sim.put("86/600", on)
    sim.mode_drops_limiters = True
    return on


@pytest.mark.parametrize(
    "change",
    [lambda p: p.set_control_mode(CP), lambda p: p.set_setpoint(CP, 24510.0)],
    ids=["mode", "setpoint"],
)
async def test_a_limiter_the_mode_change_switched_off_is_put_back(sim, limited, change) -> None:
    # No permission for the limiters: it only stays as its owner set it.
    pump = GrundfosPump(sim, ALPHA_HWR, permissions=replace(ALL, flow_limiters=False))
    result = await change(pump)
    assert result.outcome is WriteOutcome.APPLIED
    assert result.limiters_restored == ("max",)
    assert sim.data("86/600") == limited
    assert sim.sets[-1] == ("86/600", limited)
    assert "86/601" not in [ref for ref, _ in sim.sets]  # that one was off


async def test_a_limiter_that_stays_on_is_not_written(sim, pump, limited) -> None:
    sim.mode_drops_limiters = False
    result = await pump.set_control_mode(CP)
    assert result.limiters_restored == ()
    assert [ref for ref, _ in sim.sets] == ["86/10"]


async def test_a_limiter_that_cannot_be_put_back_is_reported(sim, pump, limited) -> None:
    sim.refuse["86/600"] = 3
    with pytest.raises(WriteFailed, match="flow limiter") as failed:
        await pump.set_control_mode(CP)
    assert failed.value.outcome is WriteOutcome.LIMITER_LOST
    assert failed.value.flow_limiter_may_be_off
    assert failed.value.operation.control_mode == CP
    assert pickle.loads(pickle.dumps(failed.value)).flow_limiter_may_be_off


async def test_a_limiter_that_does_not_come_back_as_it_was_is_reported(sim, pump, limited) -> None:
    sim.alter["86/600"] = lambda data: data[:2] + encode_f32(0.5 * M3H) + data[6:]
    with pytest.raises(WriteFailed) as failed:
        await pump.set_control_mode(CP)
    assert failed.value.flow_limiter_may_be_off


async def test_a_limiter_somebody_changed_meanwhile_is_left_alone(sim, pump, limited) -> None:
    other = limited[:1] + b"\x00" + encode_f32(1.5 * M3H) + limited[6:]

    def panel(data: bytes) -> bytes:
        sim.put("86/600", other)
        return data

    sim.mode_drops_limiters = False
    sim.alter["86/10"] = panel
    with pytest.raises(WriteFailed) as failed:
        await pump.set_control_mode(CP)
    assert failed.value.flow_limiter_may_be_off
    assert sim.data("86/600") == other


async def test_a_failed_setpoint_still_puts_the_limiter_back(sim, pump, limited) -> None:
    sim.refuse["86/16"] = 3
    with pytest.raises(WriteFailed) as failed:
        await pump.set_setpoint(CP, 24510.0)
    assert failed.value.outcome is WriteOutcome.PARTIAL
    assert not failed.value.flow_limiter_may_be_off
    assert sim.data("86/600") == limited


async def test_a_lost_link_leaves_the_limiter_in_doubt(sim, pump, limited) -> None:
    sim.lose_reply.add("86/10")
    sim.unreachable = True
    with pytest.raises(WriteFailed) as failed:
        await pump.set_control_mode(CP)
    assert failed.value.outcome is WriteOutcome.UNKNOWN
    assert failed.value.flow_limiter_may_be_off


async def test_a_cancelled_mode_change_still_puts_the_limiter_back(sim, pump, limited) -> None:
    started = asyncio.Event()

    def note(data: bytes) -> bytes:
        started.set()
        return data

    sim.alter["86/10"] = note
    sim.lag = 3  # so that the change is still being confirmed when it is cancelled
    task = asyncio.create_task(pump.set_control_mode(CP))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sim.data("86/600") == limited


async def test_a_limiter_that_goes_off_a_moment_later_is_put_back(sim, pump, limited) -> None:
    sim.mode_drops_limiters = False
    get, reads = sim._get, 0

    def later(ref: str) -> bytes:
        nonlocal reads
        if ref == "86/600" and sim.sets:
            reads += 1
            if reads == 3:
                sim.put(ref, limited[:1] + b"\x00" + limited[2:])
        return get(ref)

    sim._get = later
    assert (await pump.set_control_mode(CP)).limiters_restored == ("max",)
    assert sim.data("86/600") == limited


async def test_a_setpoint_alone_that_switches_a_limiter_off_is_noticed(sim, limited) -> None:
    def drop(data: bytes) -> bytes:
        sim.put("86/600", limited[:1] + b"\x00" + limited[2:])
        return data

    sim.alter["86/14"] = drop
    pump = GrundfosPump(sim, ALPHA_HWR, permissions=ALL)
    assert (await pump.set_setpoint(CC, 3100.0)).limiters_restored == ("max",)
    assert sim.data("86/600") == limited


async def test_one_limiter_that_is_refused_does_not_cost_the_other(sim, pump, limited) -> None:
    raw = sim.data("86/601")
    sim.put("86/601", raw[:1] + b"\x01" + raw[2:])
    sim.refuse["86/600"] = 3
    with pytest.raises(WriteFailed) as failed:
        await pump.set_control_mode(CP)
    assert failed.value.flow_limiter_may_be_off
    assert sim.data("86/601")[1] == 1


@pytest.mark.parametrize("fault", ["busy_reads", "drop_reads"])
async def test_one_bad_reading_does_not_fail_the_change(sim, pump, limited, fault) -> None:
    get = sim._get

    def bad(ref: str) -> bytes:
        if ref == "86/600" and sim.sets and sim._get is bad:
            sim._get = get
            if fault == "busy_reads":
                return b"\x02"
            sim.connected = False
            raise ConnectionLost("dropped")
        return get(ref)

    sim._get = bad
    assert (await pump.set_control_mode(CP)).limiters_restored == ("max",)


async def test_a_limiter_still_on_at_another_limit_is_left_alone(sim, pump, limited) -> None:
    other = limited[:2] + encode_f32(1.5 * M3H) + limited[6:]

    def panel(data: bytes) -> bytes:
        sim.put("86/600", other)
        return data

    sim.mode_drops_limiters = False
    sim.alter["86/10"] = panel
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED
    assert sim.data("86/600") == other


async def test_a_limiter_in_an_unknown_version_does_not_block_the_mode(sim, pump, limited) -> None:
    kind, version, data = sim.objects["86/600"]
    sim.objects["86/600"] = (kind, version + 1, data)
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED


async def test_a_change_that_times_out_still_tells_what_became_of_it(sim, pump, limited) -> None:
    sim.refuse["86/600"] = 3
    sim.lag = 5
    with pytest.raises(TimeoutError) as caught:
        async with asyncio.timeout(0.002):
            await pump.set_control_mode(CP)
    cause = caught.value.__cause__.__cause__
    assert isinstance(cause, WriteFailed)
    assert cause.flow_limiter_may_be_off


async def test_going_back_to_proportional_pressure_is_not_low(sim) -> None:
    """The setpoint that was too low is the other mode's."""
    sim.on_curve = 0.5
    sim.put("86/10", sim.data("86/10")[:2] + bytes((PP,)) + sim.data("86/10")[3:])
    for ref, value in (("86/18", 30000.0), ("86/16", 10000.0)):
        sim.put(ref, sim.data(ref)[:2] + encode_f32(value) + sim.data(ref)[6:])
    sim._run()
    sim.refuse["86/16"] = 3
    permissions = replace(ALL, modes={**ALL.modes, PP: 28000.0, CP: 20000.0})
    with pytest.raises(WriteFailed, match="back to control mode") as failed:
        await GrundfosPump(sim, ALPHA2_GO, permissions=permissions).set_setpoint(CP, 24510.0)
    assert not failed.value.may_be_below_minimum


@pytest.mark.parametrize("drops", [False, True])
async def test_a_start_that_switches_a_limiter_off_switches_it_on_again(
    sim, pump, limited, drops
) -> None:
    _set_running(sim, operation=1)
    get = sim._get

    def dropped(ref: str) -> bytes:
        if ref == "86/600" and drops and sim.sets[-1:] == [("START", b"")]:
            sim.put(ref, limited[:1] + b"\x00" + limited[2:])
        return get(ref)

    sim._get = dropped
    started = await pump.start()
    assert started.limiters_restored == (("max",) if drops else ())
    assert sim.data("86/600") == limited


async def test_a_limiter_lost_by_a_stop_is_told(sim, pump, limited) -> None:
    """Nothing is written to a stopped pump, as that might start it."""
    get = sim._get

    def dropped(ref: str) -> bytes:
        if ref == "86/600" and sim.sets:
            sim.put(ref, limited[:1] + b"\x00" + limited[2:])
        return get(ref)

    sim._get = dropped
    with pytest.raises(WriteFailed) as failed:
        await pump.stop()
    assert failed.value.outcome is WriteOutcome.LIMITER_LOST
    assert failed.value.operation.operation_mode == 1
    assert [name for name, _ in sim.sets] == ["STOP"]


@pytest.mark.parametrize("running", [True, False])
@pytest.mark.parametrize("fault", ["busy", "silent"])
async def test_a_limiter_that_cannot_be_read_does_not_keep_the_pump_running(
    sim, pump, limited, fault, running
) -> None:
    _set_running(sim, operation=int(running))
    get = sim._get

    def bad(ref: str) -> bytes:
        if ref != "86/600":
            return get(ref)
        if fault == "busy":
            return b"\x02"
        raise RequestTimeout("silent")

    sim._get = bad
    await (pump.start() if running else pump.stop())
    assert [name for name, _ in sim.sets] == ["START" if running else "STOP"]


async def test_nothing_is_written_after_a_stop_that_was_not_confirmed(sim, pump, limited) -> None:
    sim.ignore.add("STOP")
    get = sim._get

    def dropped(ref: str) -> bytes:
        if ref == "86/600" and sim.sets:
            sim.put(ref, limited[:1] + b"\x00" + limited[2:])
        return get(ref)

    sim._get = dropped
    with pytest.raises(WriteFailed) as failed:
        await pump.stop()
    assert failed.value.outcome is WriteOutcome.UNKNOWN
    assert failed.value.flow_limiter_may_be_off
    assert [name for name, _ in sim.sets] == ["STOP"]


async def test_a_busy_last_look_at_the_limiter_is_repeated(sim, pump, limited, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.writes.LIMITER_SETTLING", 0.05)
    sim.mode_drops_limiters = False
    get, since = sim._get, []

    def busy(ref: str) -> bytes:
        if ref == "86/600" and sim.sets:
            since.append(asyncio.get_running_loop().time())
            if 0.03 < since[-1] - since[0] < 0.07:  # around the end of the watch
                return b"\x02"
        return get(ref)

    sim._get = busy
    assert (await pump.set_control_mode(CP)).outcome is WriteOutcome.APPLIED


@pytest.mark.parametrize(("times", "kept"), [(2, True), (3, False)])
async def test_a_limiter_that_goes_off_again_is_seen(sim, pump, limited, times, kept) -> None:
    sim.mode_drops_limiters = False
    get, dropped = sim._get, 0

    def drop(ref: str) -> bytes:
        nonlocal dropped
        written = [to for to, _ in sim.sets].count("86/600")
        due = ref == "86/600" and sim.sets and dropped == written and dropped < times
        if due and sim.data(ref)[1] and (written == 0 or reads_since_write() > 2):
            dropped += 1
            sim.put(ref, limited[:1] + b"\x00" + limited[2:])
        return get(ref)

    seen = {"writes": 0, "reads": 0}

    def reads_since_write() -> int:
        writes = len(sim.sets)
        if writes != seen["writes"]:
            seen.update(writes=writes, reads=0)
        seen["reads"] += 1
        return seen["reads"]

    sim._get = drop
    if kept:
        assert (await pump.set_control_mode(CP)).limiters_restored == ("max",)
        assert sim.data("86/600") == limited
    else:
        with pytest.raises(WriteFailed) as failed:
            await pump.set_control_mode(CP)
        assert failed.value.outcome is WriteOutcome.LIMITER_LOST
