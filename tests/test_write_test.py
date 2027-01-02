"""The owner's write test, against a simulated pump: it must always put everything back."""

from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from bleak.backends.device import BLEDevice

from grundfos_ble import cli
from grundfos_ble.capture import Recorder
from grundfos_ble.exceptions import ConnectionLost
from grundfos_ble.genibus.objects import encode_f32, read_f32
from grundfos_ble.pump import Faults, GrundfosPump
from grundfos_ble.registry import alpha2go
from grundfos_ble.registry.base import Controls
from grundfos_ble.testing import FIXTURES, SimulatedPump, load_fixture
from grundfos_ble.write_test import (
    CONSENT,
    Snapshot,
    WriteTest,
    restore,
    run_write_test,
    save,
    saved_settings,
    take_snapshot,
)

ADDRESS = "AA:BB:CC:DD:EE:FF"
WATCHED = ("86/8", "86/14", "86/16", "86/18", "86/40", "86/600", "86/601", "90/8")


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in (("CONFIRM_TIMEOUT", 0.02), ("RUN_STATE_TIMEOUT", 0.02)):
        monkeypatch.setattr(f"grundfos_ble.writes.{name}", value)
    monkeypatch.setattr("grundfos_ble.writes.CONFIRM_INTERVAL", 0.001)
    monkeypatch.setattr("grundfos_ble.writes.LIMITER_SETTLING", 0.01)
    for name in ("HOLD_SECONDS", "RETRY_SECONDS", "LATE_STOP_SECONDS", "LATE_WRITE_SECONDS"):
        monkeypatch.setattr(f"grundfos_ble.write_test.{name}", 0.0)


@pytest.fixture(autouse=True)
def quick_motor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("grundfos_ble.write_test.TURNING_SECONDS", 0.02)
    monkeypatch.setattr("grundfos_ble.write_test.TURNING_INTERVAL", 0.001)


@pytest.fixture
def sim() -> SimulatedPump:
    return SimulatedPump.alpha2go()


def alpha3() -> SimulatedPump:
    recording = load_fixture(FIXTURES.parent / "alpha3" / "captured-2026-12-19.hex")
    sim = SimulatedPump.from_exchanges(recording)
    sim.type = 1
    return sim


def state(sim: SimulatedPump) -> dict[str, bytes]:
    held = {ref: sim.data(ref) for ref in WATCHED if ref in sim.objects}
    if held["86/8"][2] in (13, 14, 15):  # AUTOADAPT picks its own setpoint
        held["86/8"] = held["86/8"][:3]
    return held


class Run:
    def __init__(self, sim: SimulatedPump, tmp_path: Path) -> None:
        self.sim, self.report = sim, tmp_path / "report.txt"
        self.said: list[str] = []
        self.answer = CONSENT

    async def ask(self, prompt: str) -> str:
        self.said.append(prompt)
        return self.answer

    async def test(self, *, include_stop: bool = True) -> bool:
        return await run_write_test(
            Recorder(self.sim),
            ADDRESS,
            self.report,
            include_stop=include_stop,
            say=self.said.append,
            ask=self.ask,
        )

    async def restore(self) -> bool:
        self.answer = "RESTORE"
        return await restore(
            Recorder(self.sim), ADDRESS, self.report, say=self.said.append, ask=self.ask
        )

    @property
    def text(self) -> str:
        return "\n".join(self.said)


@pytest.fixture
def run(sim, tmp_path) -> Run:
    return Run(sim, tmp_path)


async def test_everything_is_tried_and_put_back(sim, run) -> None:
    before = state(sim)
    assert await run.test()
    assert state(sim) == before
    written = {ref for ref, _ in sim.sets}
    assert written == {*WATCHED[1:], "86/10", "STOP", "START"}
    modes = {data[2] for ref, data in sim.sets if ref == "86/10"}
    assert modes == {0, 1, 2, 8, 13, 14}
    assert "PASSED" in run.text
    assert not saved_settings(run.report).exists()
    # The report is a recording too, and names no address.
    assert load_fixture(run.report)
    report = run.report.read_text()
    assert "# PASSED" in report
    assert ADDRESS not in report


async def test_setpoints_move_up_unless_at_the_top(sim, run) -> None:
    await run.test()
    tried = read_f32(next(data for ref, data in sim.sets if ref == "86/14"), 2)
    assert tried > read_f32(sim.data("86/14"), 2)


async def test_stop_is_left_out_unless_asked_for(sim, run) -> None:
    assert await run.test(include_stop=False)
    assert "STOP" not in sim.log
    assert "--include-stop" in run.text


@pytest.mark.parametrize("answer", ["", "yes", "test"])
async def test_nothing_is_written_without_the_exact_confirmation(sim, run, answer) -> None:
    run.answer = answer
    assert not await run.test()
    assert sim.sets == []
    assert not saved_settings(run.report).exists()


@pytest.mark.parametrize(
    ("running", "reason"),
    [
        (b"\x01\x01\x02", "operation mode 1"),
        (b"\x02\x00\x02", "source 2"),
        (b"\x01\x00\x1b", "control mode 27"),
    ],
)
async def test_a_pump_it_could_not_put_back_is_not_tested(sim, run, running, reason) -> None:
    sim.put("86/8", running + sim.data("86/8")[3:])
    assert not await run.test()
    assert reason in run.text
    assert "Not testing this pump now" in run.text
    assert sim.sets == []


async def test_a_change_while_waiting_stops_it(sim, run) -> None:
    async def ask(_prompt: str) -> str:
        sim.put("90/8", b"\x01")
        return CONSENT

    run.ask = ask
    assert not await run.test()
    assert sim.sets == []


@pytest.mark.parametrize("drops", [False, True])
@pytest.mark.parametrize(("ref", "other"), [("86/600", "86/601"), ("86/601", "86/600")])
async def test_a_limiter_in_use_is_made_stricter_and_stays_on(sim, run, ref, other, drops) -> None:
    raw = sim.data(ref)
    sim.put(ref, raw[:1] + b"\x01" + raw[2:])
    _set(sim, "86/40", 1.5 / 3600)  # constant flow fits between the limits of both
    sim.mode_drops_limiters = drops
    before = state(sim)
    assert await run.test(), run.text
    assert state(sim) == before
    written = [data for to, data in sim.sets if to == ref]
    assert all(data[1] for data in written)
    limit, limits = read_f32(raw, 2), {read_f32(data, 2) for data in written}
    assert len(limits) == 2
    assert all(tried <= limit if ref == "86/600" else tried >= limit for tried in limits)
    flows = [read_f32(data, 2) for to, data in sim.sets if to == "86/40"]
    assert len(flows) == 2
    assert all(flow <= limit if ref == "86/600" else flow >= limit for flow in flows)
    assert {data[1] for to, data in sim.sets if to == other} == {0, 1}


async def test_a_low_maximum_limit_is_tested_as_on_an_alpha_hwr(sim, run) -> None:
    alpha_hwr(sim)  # the values of a 15-29: 0.2725 and 0.2271 m³/h
    raw = sim.data("86/600")
    sim.put("86/600", raw[:1] + b"\x01" + bytes.fromhex("389ec58d") + raw[6:])
    _set(sim, "86/40", 0.2271 / 3600)
    for ref in ("86/620", "86/621"):
        sim.put(ref, sim.data(ref)[:1] + bytes.fromhex("38044f4b3a35ed8d"))
    low = sim.data("86/39")
    sim.put("86/39", low[:4] + encode_f32(0.1136 / 3600) + low[8:])
    before = state(sim)
    assert await run.test(), run.text
    assert state(sim) == before
    assert {"86/40", "86/600", "86/601"} <= {ref for ref, _ in sim.sets}
    assert "left out" not in run.text.split("changes, one after")[1].split("Checking")[0]


async def test_constant_flow_past_a_limiter_is_left_out(sim, run) -> None:
    raw = sim.data("86/600")
    sim.put("86/600", raw[:1] + b"\x01" + raw[2:])
    _set(sim, "86/40", 2.6 / 3600)
    assert await run.test(), run.text
    assert "its setpoint is past a flow limiter that is on" in run.text
    assert "86/40" not in {ref for ref, _ in sim.sets}


FAULTS = {
    "refused": lambda s, ref: s.refuse.update({ref: 1}),
    "answer lost": lambda s, ref: s.lose_reply.add(ref),
    "request lost": lambda s, ref: s.lose_request.add(ref),
    "ignored": lambda s, ref: s.ignore.add(ref),
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("ref", [*WATCHED[1:], "86/10", "STOP"])
async def test_after_any_fault_the_pump_is_as_it_was(sim, run, fault, ref) -> None:
    before = state(sim)
    FAULTS[fault](sim, ref)
    assert not await run.test()
    assert state(sim) == before
    assert not saved_settings(run.report).exists()
    assert "NOT ALL AS EXPECTED" in run.report.read_text()


@pytest.mark.parametrize("fault", ["answer lost", "request lost"])
async def test_a_lost_start_is_followed_up(sim, run, fault) -> None:
    before = state(sim)
    FAULTS[fault](sim, "START")
    await run.test()
    assert state(sim) == before


async def test_a_pump_that_will_not_start_is_reported_and_restored_later(sim, run) -> None:
    before = state(sim)
    sim.ignore.add("START")
    assert not await run.test()
    assert "THE PUMP IS NOT AS IT WAS" in run.text
    assert f"write-test {ADDRESS} {run.report} --restore" in run.text
    assert saved_settings(run.report).exists()
    sim.ignore.clear()
    assert await run.restore()
    assert state(sim) == before
    assert not saved_settings(run.report).exists()


async def test_a_clamped_value_is_reported_and_put_back(sim, run) -> None:
    before = state(sim)
    original = sim.data("86/16")
    sim.alter["86/16"] = lambda data: (
        data if data == original else data[:2] + encode_f32(20000.0) + data[6:]
    )
    assert not await run.test()
    assert "adjusted" in run.text
    assert state(sim) == before


async def test_interrupted_anywhere_it_still_puts_everything_back(sim, tmp_path) -> None:
    before = state(sim)
    whole = Run(sim, tmp_path)
    await whole.test()
    count = len(sim.sets)
    for stop_at in range(1, count + 1):
        sim.sets.clear()
        case = Run(sim, tmp_path)
        task = asyncio.create_task(case.test())

        while len(sim.sets) < stop_at and not task.done():  # noqa: ASYNC110 - counting writes
            await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state(sim) == before, stop_at
        assert "interrupted" in case.report.read_text()


async def _interrupted_while_putting_back(sim, run) -> asyncio.Task:
    sim.lag = 4  # or putting things back never waits, so nothing can interrupt it
    task = asyncio.create_task(run.test())
    while not sim.sets:  # noqa: ASYNC110 - waiting for the first write
        await asyncio.sleep(0)
    task.cancel()
    while "Interrupted" not in run.text:  # noqa: ASYNC110
        await asyncio.sleep(0)
    return task


async def test_a_closed_terminal_sends_several_signals_and_it_still_goes_back(sim, run) -> None:
    before = state(sim)
    task = await _interrupted_while_putting_back(sim, run)
    for _ in range(5):
        task.cancel()
        await asyncio.sleep(0)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state(sim) == before
    assert not saved_settings(run.report).exists()


async def test_stopped_for_good_it_says_how_to_put_things_back(sim, run) -> None:
    before = state(sim)
    task = await _interrupted_while_putting_back(sim, run)
    await asyncio.sleep(0)
    for other in asyncio.all_tasks() - {asyncio.current_task()}:
        other.cancel()  # what asyncio does after a second Ctrl-C
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "MAY NOT BE AS IT WAS" in run.text
    assert "--restore" in run.text
    assert await run.restore()
    assert state(sim) == before


async def test_an_unexpected_error_still_puts_everything_back(sim, run) -> None:
    before = state(sim)
    failed = []

    def fail_once(data: bytes) -> bytes:
        if not failed:
            failed.append(True)
            raise RuntimeError("a bug")
        return data

    sim.alter["86/18"] = fail_once
    assert not await run.test()
    assert "a bug" in run.text
    assert state(sim) == before


async def test_putting_back_is_tried_again(sim, run) -> None:
    before = state(sim)
    written = []

    def slips(data: bytes) -> bytes:
        written.append(data)
        # The change goes through; putting it back does not, twice.
        return written[0] if len(written) in (2, 3) else data

    sim.alter["86/16"] = slips
    assert not await run.test()
    assert "not back yet" in run.text
    assert state(sim) == before


async def test_a_stop_that_comes_late_is_noticed(sim, run, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.write_test.LATE_STOP_SECONDS", 0.1)
    before = state(sim)
    sim.ignore.add("STOP")

    def say(text: str) -> None:
        run.said.append(text)
        if "may still come" in text:
            sim.put("86/8", b"\x01\x01" + sim.data("86/8")[2:3] + bytes(4))

    assert not await run_write_test(
        Recorder(sim), ADDRESS, run.report, include_stop=True, say=say, ask=run.ask
    )
    assert "start it again: applied" in run.text
    assert state(sim) == before


async def test_a_pump_with_an_alarm_is_not_tested(sim, run, monkeypatch) -> None:
    monkeypatch.setattr(GrundfosPump, "read_faults", AsyncMock(return_value=Faults((57,), ())))
    assert not await run.test()
    assert "active alarm: 57" in run.text
    assert sim.sets == []


async def test_out_of_range_for_good_keeps_the_settings_for_later(sim, run) -> None:
    before = state(sim)

    def gone(data: bytes) -> bytes:
        sim.connected, sim.unreachable = False, True
        return data

    sim.alter["86/16"] = gone
    assert not await run.test()
    assert state(sim) != before
    assert saved_settings(run.report).exists()
    sim.alter.clear()
    sim.unreachable = False
    await sim.connect()
    assert await run.restore()
    assert state(sim) == before


async def test_another_pumps_settings_are_not_restored(sim, run) -> None:
    sim.ignore.add("START")
    await run.test()
    sim.sets.clear()
    with pytest.raises(Exception, match="another pump"):
        await restore(
            Recorder(sim), "11:22:33:44:55:66", run.report, say=run.said.append, ask=run.ask
        )
    assert sim.sets == []


@pytest.mark.parametrize("in_constant_curve", [False, True])
async def test_an_alpha3_is_tested_with_what_it_offers(tmp_path, in_constant_curve) -> None:
    sim = alpha3()
    stored = sim.data("86/14")
    if in_constant_curve:  # as the ALPHA3 25-60 180 in ha-grundfos-ble#13 runs
        sim.put("86/8", bytes((1, 0, 2)) + stored[2:6])
        sim.put("86/10", bytes((0, 6, 2)) + sim.data("86/10")[3:])
    before = state(sim)
    run = Run(sim, tmp_path)
    assert await run.test(), run.text
    assert state(sim) == before
    assert {ref for ref, _ in sim.sets} == {
        "86/10",
        "86/14",
        "86/16",
        "86/18",
        "90/8",
        "STOP",
        "START",
    }
    speeds = [read_f32(data, 2) for ref, data in sim.sets if ref == "86/14"]
    assert speeds[0] != read_f32(stored, 2)
    assert speeds[-1] == read_f32(stored, 2)


async def test_a_pump_that_does_not_say_it_is_stopped_is_started_again(tmp_path) -> None:
    """The motor decides, not what the pump says."""
    sim = alpha3()
    before = state(sim)
    running = sim.data("86/8")

    def started(_: bytes) -> bytes:
        sim.seized = False
        return running

    sim.seized = True  # at rest from the STOP until a START
    sim.alter["STOP"] = lambda _: running
    sim.alter["START"] = started
    run = Run(sim, tmp_path)
    assert not await run.test()
    assert [ref for ref, _ in sim.sets if ref in ("STOP", "START")] == ["STOP", "START"]
    assert "THE PUMP IS NOT AS IT WAS" not in run.text
    assert state(sim) == before
    assert "NOT ALL AS EXPECTED" in run.report.read_text()


def alpha_hwr(sim: SimulatedPump) -> SimulatedPump:
    """An ALPHA HWR has no AutoNight; its own setpoints were never recorded."""
    del sim.objects["90/8"]
    sim.type = 7
    return sim


@pytest.mark.parametrize("mode", [0, 2, 8, 14, 27])
async def test_an_alpha_hwr_is_tested_from_any_usual_mode(sim, run, mode) -> None:
    alpha_hwr(sim)
    sim.put("86/10", sim.data("86/10")[:2] + bytes((mode,)) + sim.data("86/10")[3:])
    sim._run()
    before = state(sim)
    assert await run.test(), run.text
    after = state(sim)
    if mode == 27:  # its setpoint lives elsewhere; the simulation leaves the last one
        before["86/8"], after["86/8"] = before["86/8"][:3], after["86/8"][:3]
    assert after == before
    assert {ref for ref, _ in sim.sets} == {*WATCHED[1:-1], "86/10", "STOP", "START"}


async def test_an_alpha_hwr_that_gives_no_setpoints_is_tested_without_them(sim, run) -> None:
    alpha_hwr(sim)
    for ref in ("86/14", "86/16", "86/18", "86/40"):
        del sim.objects[ref]
    sim.put("86/10", sim.data("86/10")[:2] + b"\x0e" + sim.data("86/10")[3:])
    sim.put("86/8", sim.data("86/8")[:2] + b"\x0e" + sim.data("86/8")[3:])
    assert await run.test(), run.text
    assert "the pump holds no setpoint for it" in run.text


async def test_a_pump_without_controls_is_only_recorded(sim, run, monkeypatch) -> None:
    bare = replace(alpha2go.ALPHA2_GO, controls=Controls())
    monkeypatch.setattr(alpha2go, "PROFILES", (bare,))
    assert not await run.test()
    assert "nothing to test" in run.text
    assert sim.sets == []
    assert run.report.exists()


# --- Found by review: each of these once left a pump changed, or said it was not ------------------


def _set(sim: SimulatedPump, ref: str, value: float) -> None:
    raw = sim.data(ref)
    sim.put(ref, raw[:2] + encode_f32(value) + raw[6:])
    sim._run()


async def test_running_constant_flow_past_a_limiter_is_not_tested(sim, run) -> None:
    raw = sim.data("86/600")
    sim.put("86/600", raw[:1] + b"\x01" + raw[2:])
    sim.put("86/10", sim.data("86/10")[:2] + b"\x08" + sim.data("86/10")[3:])
    sim._run()
    assert not await run.test()
    assert "switch that off first" in run.text
    assert sim.sets == []


async def test_a_change_that_shows_after_an_interruption_is_undone(sim, run, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.write_test.LATE_WRITE_SECONDS", 0.1)
    before = state(sim)
    sim.lag = 60
    task = asyncio.create_task(run.test())
    while not sim.sets:  # noqa: ASYNC110
        await asyncio.sleep(0)
    sim.lag = 0
    late = dict(sim.objects)
    task.cancel()
    while "may still come" not in run.text and not task.done():  # noqa: ASYNC110
        await asyncio.sleep(0)
    sim._stale = None
    sim.objects.update(late)
    with pytest.raises(asyncio.CancelledError):
        await task
    assert "may still come" in run.text
    assert state(sim) == before


async def test_a_mode_without_a_usable_setpoint_does_not_block_a_restore(sim, run) -> None:
    _set(sim, "86/40", 0.0)
    before = state(sim)
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    assert await run.restore()
    assert state(sim) == before


async def test_a_running_mode_without_a_usable_setpoint_is_not_tested(sim, run) -> None:
    _set(sim, "86/14", 0.0)
    assert not await run.test()
    assert sim.sets == []


async def test_a_pump_running_at_another_setpoint_than_it_stored_is_not_tested(sim, run) -> None:
    sim.put("86/8", sim.data("86/8")[:3] + encode_f32(1883.0))
    assert not await run.test()
    assert "1883" in run.text
    assert sim.sets == []


async def test_ending_at_another_running_setpoint_is_not_as_it_was(sim, run) -> None:
    sim.alter["START"] = lambda data: data[:3] + encode_f32(1883.0)
    assert not await run.test()  # put right, but not as it should have gone
    assert "running setpoint: it ran at 1883" in run.text


async def test_no_name_or_address_reaches_the_report(sim, run) -> None:
    real, sim.fail_after = sim.request, 40

    async def request(*args, **kwargs):
        if sim.sets:
            sim.fail_after -= 1
            if sim.fail_after == 0:
                sim.connected = False
                raise ConnectionLost("Smith boiler room (AA:BB:CC:DD:EE:FF): disconnected")
        return await real(*args, **kwargs)

    for after in range(1, 60, 3):
        sim.fail_after, sim.request = after, request
        sim.sets.clear()
        await run.test()
        assert "Smith" not in run.report.read_text(), after
        assert "AA:BB" not in run.report.read_text(), after
    assert "Smith" in run.text


@pytest.mark.parametrize("ref", ["86/10", "86/14", "86/600", "90/8"])
async def test_nor_when_the_pump_is_gone_for_good(sim, run, ref) -> None:
    async def connect() -> None:
        if gone:
            raise ConnectionLost("Smith boiler room (AA:BB:CC:DD:EE:FF): out of range")
        sim.connected = True

    gone: list[bool] = []

    def leave(data: bytes) -> bytes:
        gone.append(True)
        sim.connected = False
        return data

    sim.connect = connect
    sim.alter[ref] = leave
    assert not await run.test()
    assert "Smith" in run.text  # the owner sees it
    report = run.report.read_text()
    assert "NOT BACK: ConnectionLost" in report
    assert "Smith" not in report
    assert "AA:BB" not in report


async def test_settings_go_back_while_autonight_is_in_charge(sim, run) -> None:
    sim.put("90/8", b"\x01")
    before = state(sim)
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    # Left in another mode, and night has fallen.
    sim.put("86/10", sim.data("86/10")[:2] + b"\x00" + sim.data("86/10")[3:])
    sim.put("86/8", b"\x01\x00" + sim.data("86/8")[2:])
    sim._run()
    sim.put("86/8", b"\x68" + sim.data("86/8")[1:])
    sim.alter["90/8"] = lambda data: (
        sim.put("86/8", (b"\x68" if data[0] else b"\x01") + sim.data("86/8")[1:]),
        data,
    )[1]
    assert await run.restore(), run.text
    sim.put("86/8", b"\x01" + sim.data("86/8")[1:])
    assert state(sim) == before


async def test_a_changed_control_source_is_a_failure(sim, run) -> None:
    sim.command_source = 1

    def by_bus(data: bytes) -> bytes:
        return b"\x02" + data[1:]

    sim.alter["START"] = by_bus
    assert not await run.test()
    assert "control source: 2, was 1" in run.report.read_text()
    assert "panel" in run.text


async def test_an_object_that_went_missing_does_not_stop_a_restore(sim, run) -> None:
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    del sim.objects["86/601"]
    assert not await run.restore()
    assert "min_flow_limiter: not answered" in run.text
    assert sim.data("86/8")[1] == 0  # it runs again


@pytest.mark.parametrize("ref", ["86/39", "86/620", "86/621"])
async def test_a_missing_range_only_leaves_that_out(sim, run, ref) -> None:
    del sim.objects[ref]
    assert await run.test()
    assert "did not give its" in run.text


async def test_a_motor_that_stays_at_rest_is_never_a_pass(sim, run) -> None:
    sim.seized = True
    assert not await run.test()
    assert "THE PUMP IS NOT AS IT WAS" in run.text
    assert "NOT BACK: the motor isn't turning (0 rpm)" in run.report.read_text()
    assert saved_settings(run.report).exists()
    assert not await run.restore()
    assert saved_settings(run.report).exists()
    sim.seized = False
    assert await run.restore()


async def test_a_motor_that_needs_a_moment_is_waited_for(sim, run) -> None:
    sim.turns_after = 6
    assert await run.test(), run.text


async def test_a_pump_whose_motor_is_at_rest_is_not_tested(sim, run) -> None:
    sim.seized = sim._stopped_once = True
    assert not await run.test()
    assert "motor isn't turning" in run.text
    assert sim.sets == []


async def test_a_restore_waits_for_a_stop_that_was_just_sent(sim, run, monkeypatch) -> None:
    monkeypatch.setattr("grundfos_ble.write_test.LATE_STOP_SECONDS", 0.01)
    before = state(sim)
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    # The settings look right already, then the stop shows.
    run.said.clear()
    sim.put("86/8", b"\x01\x00" + sim.data("86/8")[2:])
    sim._run()

    def say(text: str) -> None:
        run.said.append(text)
        if "may still come" in text:
            sim.put("86/8", b"\x01\x01" + sim.data("86/8")[2:3] + bytes(4))

    assert await restore(Recorder(sim), ADDRESS, run.report, say=say, ask=run.ask)
    assert "start it again: applied" in run.text
    assert state(sim) == before


async def test_a_failure_after_everything_is_back_still_gives_a_report(sim, run) -> None:
    with patch("grundfos_ble.write_test.Snapshot.source_change", side_effect=OSError("adapter")):
        assert not await run.test()
    assert "could not be read (OSError)" in run.report.read_text()


async def test_a_restore_waits_for_autonight_to_let_go(sim, run) -> None:
    sim.put("90/8", b"\x01")
    before = state(sim)
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    sim.put("86/10", sim.data("86/10")[:2] + b"\x00" + sim.data("86/10")[3:])
    sim.put("86/8", b"\x01\x00" + sim.data("86/8")[2:])
    sim._run()
    sim.put("86/8", b"\x68" + sim.data("86/8")[1:])
    sim.night_lingers = 5
    run.said.clear()
    assert await run.restore(), run.text
    assert "not back yet" not in run.text
    assert state(sim) == before


async def test_a_pump_that_holds_but_does_not_run_its_setpoint_is_asked_again(sim, run) -> None:
    before = state(sim)
    sim.alter["START"] = lambda data: data[:3] + encode_f32(1883.0)
    await run.test()
    assert "CONSTANT_CURVE setpoint again: applied" in run.text
    assert state(sim) == before


async def test_a_pump_without_one_limiter_is_still_tested(sim, run) -> None:
    del sim.objects["86/601"]
    assert await run.test(), run.text
    assert "CONSTANT_FLOW at" in run.text
    assert "left out: " not in "\n".join(run.said[-3:])


async def test_a_restore_works_from_a_mode_it_could_not_go_back_to(sim, run) -> None:
    sim.put("86/10", sim.data("86/10")[:2] + b"\x01" + sim.data("86/10")[3:])
    sim._run()
    before = state(sim)
    sim.ignore.add("START")
    await run.test()
    sim.ignore.clear()
    # The panel overwrote the setpoint, then chose a mode this library does not offer.
    sim.put("86/18", sim.data("86/18")[:2] + encode_f32(15000.0) + sim.data("86/18")[6:])
    sim.put("86/10", sim.data("86/10")[:2] + b"\x1b" + sim.data("86/10")[3:])
    sim.put("86/8", b"\x01\x00" + sim.data("86/8")[2:])
    sim._run()
    assert await run.restore(), run.text
    assert state(sim) == before


async def test_a_pump_that_may_rest_is_back_but_not_passed(sim, run) -> None:
    alpha_hwr(sim).seized = True
    before = state(sim)
    assert not await run.test()
    assert state(sim) == before
    assert "THE PUMP IS NOT AS IT WAS" not in run.text
    assert "can rest by itself" in run.text
    assert "FAIL the motor isn't turning (0 rpm)" in run.report.read_text()
    assert not saved_settings(run.report).exists()


def test_settings_that_could_not_be_saved_leave_no_copy(sim, tmp_path) -> None:
    path = tmp_path / "report.txt.settings.json"
    with (
        patch("grundfos_ble.write_test.os.fsync", side_effect=OSError("disk full")),
        pytest.raises(OSError, match="disk full"),
    ):
        save(path, ADDRESS, Snapshot(2, 0, 1, 3000.0, {}))
    assert list(tmp_path.iterdir()) == []


# --- The command ----------------------------------------------------------------------------------


@pytest.fixture
def command(sim, tmp_path, monkeypatch: pytest.MonkeyPatch):
    device = BLEDevice(ADDRESS, "sim", {})
    monkeypatch.setattr(cli, "BleTransport", lambda *_a, **_k: sim)
    report = tmp_path / "report.txt"
    with patch.object(
        cli.BleakScanner, "find_device_by_address", AsyncMock(return_value=device)
    ) as find:
        yield lambda *extra: cli.main(["write-test", ADDRESS, str(report), *extra]), report, find


def test_the_warning_comes_first_and_assumes_no_system(sim, command, capsys, monkeypatch) -> None:
    call, _report, _find = command
    monkeypatch.setattr("builtins.input", lambda _prompt: "no")
    assert call() == 1
    out = capsys.readouterr().out
    assert out.startswith("THIS TEST CHANGES HOW YOUR PUMP RUNS")
    assert "boiler" in out
    assert sim.sets == []


def test_the_command_runs_and_never_overwrites_a_report(sim, command, capsys, monkeypatch) -> None:
    call, report, find = command
    before = state(sim)
    monkeypatch.setattr("builtins.input", lambda _prompt: CONSENT)
    assert call("--include-stop") == 0
    assert state(sim) == before
    find.reset_mock()
    assert call() == 1
    assert "exists already" in capsys.readouterr().err
    assert call("--restore") == 1
    report.unlink()
    saved_settings(report).write_text("{}")
    assert call() == 1
    assert "--restore" in capsys.readouterr().err
    find.assert_not_called()


def test_without_a_terminal_nothing_is_written(sim, command, monkeypatch) -> None:
    def closed(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", closed)
    assert command[0]() == 1
    assert sim.sets == []


@pytest.mark.skipif(sys.platform == "win32", reason="needs a pseudo-terminal")
def test_ctrl_c_at_the_prompt_ends_the_command() -> None:
    import pty

    master, slave = pty.openpty()
    code = (
        "import asyncio; from grundfos_ble import cli\n"
        "try: asyncio.run(cli._ask('ready? '))\n"
        "except KeyboardInterrupt: print('stopped')\n"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code], stdin=slave, stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        assert process.stdout.read(7) == "ready? "
        process.send_signal(signal.SIGINT)
        assert process.communicate(timeout=5)[0] == "stopped\n"
    os.close(master)
    os.close(slave)


@pytest.mark.parametrize("mode", [1, 2])
async def test_proportional_pressure_passes_while_it_runs_on_its_curve(sim, run, mode) -> None:
    sim.on_curve = 0.47
    sim.put("86/10", sim.data("86/10")[:2] + bytes((mode,)) + sim.data("86/10")[3:])
    sim._run()
    before = state(sim)
    assert await run.test(), run.text
    assert state(sim) == before


def _limited(sim: SimulatedPump) -> None:
    raw = sim.data("86/600")
    sim.put("86/600", raw[:1] + b"\x01" + raw[2:])


async def test_a_limiter_lost_at_every_mode_change_comes_back_and_is_reported(sim, run) -> None:
    alpha_hwr(sim)
    _limited(sim)
    sim.mode_drops_limiters = True
    before = state(sim)
    assert await run.test(), run.text
    assert state(sim) == before
    assert "it switched the max flow limiter off; on again" in run.text


async def test_a_limiter_lost_later_fails_the_step(sim, run, monkeypatch) -> None:
    _limited(sim)
    held = sim.data("86/600")
    readings = WriteTest._readings

    async def lose(self: WriteTest) -> None:
        sim.put("86/600", held[:1] + b"\x00" + held[2:])
        await readings(self)

    monkeypatch.setattr(WriteTest, "_readings", lose)
    assert not await run.test()
    assert "max flow limiter is off, it was on" in run.text
    assert sim.data("86/600") == held  # put back at the end


async def test_settings_saved_in_proportional_pressure_by_0_9_0b2_can_go_back(sim, run) -> None:
    sim.on_curve = 0.5
    sim.put("86/10", sim.data("86/10")[:2] + b"\x01" + sim.data("86/10")[3:])
    sim._run()
    held, _ = await take_snapshot(GrundfosPump(sim, alpha2go.ALPHA2_GO))
    save(saved_settings(run.report), ADDRESS, replace(held, setpoint=39216.0))
    _set(sim, "86/18", 42000.0)
    assert await run.restore(), run.text


async def test_a_resting_model_the_test_stopped_is_started_by_its_motor(sim, run) -> None:
    alpha_hwr(sim)
    sim.ignore.add("STOP")  # it stops, but never says so
    turns = sim._turns

    def at_rest_once_stopped() -> bool:
        sent = [ref for ref, _ in sim.sets if ref in ("STOP", "START")]
        return sent[-1:] != ["STOP"] and turns()

    sim._turns = at_rest_once_stopped
    assert not await run.test()
    assert [ref for ref, _ in sim.sets][-1] == "START"
    assert "Every setting is as it was" in run.text


def _constant_flow(sim: SimulatedPump, flow: float, limit: bytes) -> None:
    raw = sim.data("86/600")
    sim.put("86/600", raw[:1] + b"\x01" + limit + raw[6:])
    _set(sim, "86/40", flow / 3600)
    sim.put("86/10", sim.data("86/10")[:2] + b"\x08" + sim.data("86/10")[3:])
    sim._run()


async def test_constant_flow_with_a_limiter_without_a_limit_is_not_tested(sim, run) -> None:
    _constant_flow(sim, 1.5, bytes.fromhex("7fffffff"))
    assert not await run.test()
    assert "switch that off first" in run.text
    assert sim.sets == []


@pytest.mark.parametrize("flow", [1.5, 1.98])
async def test_a_limit_stays_past_the_constant_flow_that_runs(sim, run, flow) -> None:
    _constant_flow(sim, flow, encode_f32(2.0 / 3600))
    before = state(sim)
    assert await run.test(), run.text
    assert state(sim) == before
    limits = [read_f32(data, 2) * 3600 for ref, data in sim.sets if ref == "86/600"]
    assert len(limits) == 2
    assert all(limit >= flow for limit in limits)


async def test_a_limiter_lost_at_the_last_step_is_no_pass(sim, run) -> None:
    _limited(sim)
    sim.mode_drops_limiters = False

    def drop(data: bytes) -> bytes:
        if not data[1]:
            raw = sim.data("86/600")
            sim.put("86/600", raw[:1] + b"\x00" + raw[2:])
        return data

    sim.alter["86/601"] = drop
    assert not await run.test(include_stop=False)
    assert "max flow limiter is off, it was on" in run.text
    assert sim.data("86/600")[1] == 1


async def _cut_short(sim: SimulatedPump, run: Run, *, stopped: bool) -> None:
    alpha_hwr(sim)
    held, _ = await take_snapshot(GrundfosPump(sim, alpha2go.ALPHA_HWR))
    save(saved_settings(run.report), ADDRESS, held, stopped=stopped)
    started = lambda: "START" in [ref for ref, _ in sim.sets]  # noqa: E731
    sim._turns = started


async def test_a_resting_pump_the_test_did_not_stop_is_not_started(sim, run) -> None:
    await _cut_short(sim, run, stopped=False)
    assert await run.restore()
    assert sim.sets == []


@pytest.mark.parametrize("answer", ["RESTORE", "no"])
async def test_a_pump_the_test_stopped_is_started_after_asking(sim, run, answer) -> None:
    await _cut_short(sim, run, stopped=True)
    asked = []

    async def ask(prompt: str) -> str:
        asked.append(prompt)
        return answer

    run.ask = ask
    assert await run.restore() is (answer == "RESTORE")
    assert len(asked) == 1
    assert [ref for ref, _ in sim.sets] == (["START"] if answer == "RESTORE" else [])


async def test_the_settings_file_says_whether_the_pump_was_stopped(sim, run, monkeypatch) -> None:
    saved = []

    def spy(path: Path, address: str, before: Snapshot, *, stopped: bool = False) -> None:
        saved.append(stopped)
        save(path, address, before, stopped=stopped)

    monkeypatch.setattr("grundfos_ble.write_test.save", spy)
    assert await run.test()
    assert saved == [False, True, False]
