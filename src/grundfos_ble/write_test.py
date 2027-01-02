"""A write test for a pump's owner: change each setting a little, confirm it, put it back.

It runs in one go on a powered pump, so it needs no power cut and no second visit. Everything it
may change is read first and saved to a file before the first write; whatever goes wrong after
that, an interruption included, putting it back is still tried. If even that fails (the pump lost
power, the computer moved away), :func:`restore` does it later from the file.

It writes through :class:`~grundfos_ble.writes.PumpWriter`, so every check of a normal write
applies, but not the release's guard
(:attr:`~grundfos_ble.registry.base.Profile.writes_enabled`): running the test is the owner's
decision to write.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from grundfos_ble.capture import record_capture
from grundfos_ble.exceptions import (
    GrundfosConnectionError,
    GrundfosError,
    NotSupported,
    RefusalReason,
    WriteFailed,
    WriteRefused,
)
from grundfos_ble.genibus.objects import read_f32
from grundfos_ble.pump import GrundfosPump
from grundfos_ble.registry.alpha2go import (
    CURVE_MODES,
    SECONDS_PER_HOUR,
    Command,
    ControlMode,
    ControlSource,
    OperationMode,
    setpoint_display,
)
from grundfos_ble.writes import PumpWriter, WriteOutcome, WritePermissions, WriteResult

if TYPE_CHECKING:
    from grundfos_ble.capture import Recorder
    from grundfos_ble.registry.base import ModeControl, Profile

HOLD_SECONDS: Final = 5.0
"""Seconds each change is left in place before the readings are taken."""
STEP: Final = 0.05
"""How far a value is moved, as a part of the range the pump allows."""
RESTORE_PASSES: Final = 3
RETRY_SECONDS: Final = 2.0
LATE_STOP_SECONDS: Final = 30.0
"""How long a pump is watched after a stop that could not be confirmed: it may still come."""
LATE_WRITE_SECONDS: Final = 6.0
"""The same after any other change that could not be confirmed."""
SAME_SETPOINT: Final = 1e-3
"""Relative difference below which two setpoints count as the same."""
TURNING_RPM: Final = 500.0
"""Speed above which the motor counts as turning."""
TURNING_SECONDS: Final = 30.0
"""How long the motor is given to turn: a pump reports that it runs before it does."""
TURNING_INTERVAL: Final = 1.0
STARTS = ("start", "start it again", "start it anyway")
LIMITERS: Final = {"max": True, "min": False}

WARNING: Final = """\
THIS TEST CHANGES HOW YOUR PUMP RUNS, for a few minutes, then puts every setting back.

The flow and pressure will go up and down, and with --include-stop the pump stops for a while.
If something goes wrong, it can stay stopped or on another setting until you put it right.

Only run it when nothing depends on this pump:
  - Turn off, and let cool, every heat source that needs it to carry heat away: a boiler, a heat
    pump, a solid-fuel stove, solar panels, an electric heater.
  - Don't run it when a cold spell could freeze the pipes, or when someone needs the heating,
    cooling or hot water.
  - Keep the pump powered and stay near it, with this computer in Bluetooth range, until it ends.
  - Know how to set the pump from its own panel or the Grundfos GO app, in case you have to.

It is experimental and comes without any warranty. If you aren't sure what depends on the pump,
don't run it."""
"""Shown before anything else. It can't know what the pump serves, so it names no one system."""
CONSENT: Final = "TEST"
SOURCE_ADVICE: Final = (
    "Something else than the pump itself may control it now: check that its panel or the "
    "Grundfos GO app still can."
)
REST_ADVICE: Final = (
    "This pump can rest by itself, between two temperatures or outside its schedule: check that "
    "it turns when it should."
)

Say = Callable[[str], None]
Ask = Callable[[str], Awaitable[str]]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """What the test may change, as the pump holds it."""

    control_mode: int
    operation_mode: int
    control_source: int
    setpoint: float | None
    """What it runs at, in wire units. None when the pump picks it itself (AUTOADAPT), or when it
    follows the flow (proportional pressure)."""
    objects: Mapping[str, bytes]
    """The raw data of the setpoints, limiters and AutoNight, by object key."""

    def held_differences(self, other: Snapshot) -> list[str]:
        """Describe the settings and state in which ``other`` differs."""
        lines = []
        for key, data in self.objects.items():
            held = other.objects.get(key)
            if held is None:
                lines.append(f"{key}: not answered")
            elif held != data:
                lines.append(f"{key}: {held.hex(' ')}, was {data.hex(' ')}")
        for name in ("control_mode", "operation_mode"):
            if getattr(self, name) != getattr(other, name):
                lines.append(
                    f"{name.replace('_', ' ')}: {getattr(other, name)}, was {getattr(self, name)}"
                )
        return lines

    def differences(self, other: Snapshot) -> list[str]:
        """Describe what ``other`` holds or runs differently.

        Not the control source, which a write can't set: see :meth:`source_change`.
        """
        lines = self.held_differences(other)
        if not lines and self.runs_at_another_setpoint(other):
            lines.append(f"running setpoint: {other.setpoint}, was {self.setpoint}")
        return lines

    def runs_at_another_setpoint(self, other: Snapshot) -> bool:
        """Tell whether ``other`` runs elsewhere, whatever it holds. AutoNight has its own."""
        return (
            self.setpoint is not None
            and self.control_mode not in CURVE_MODES  # as 0.9.0b2 saved it
            and other.control_source != ControlSource.AUTONIGHT
            and not _same(self.setpoint, other.setpoint)
        )

    def source_change(self, other: Snapshot) -> str | None:
        """Say who controls the pump now, if that changed; AutoNight starting is not a change."""
        night = other.control_source == ControlSource.AUTONIGHT and self.objects.get("autonight")
        if other.control_source == self.control_source or (night and night[0]):
            return None
        return f"control source: {other.control_source}, was {self.control_source}"

    def to_json(self) -> dict[str, Any]:
        """Return a form :meth:`from_json` reads back."""
        return {
            "control_mode": self.control_mode,
            "operation_mode": self.operation_mode,
            "control_source": self.control_source,
            "setpoint": self.setpoint,
            "objects": {key: data.hex() for key, data in self.objects.items()},
        }

    @classmethod
    def from_json(cls, saved: Mapping[str, Any]) -> Snapshot:
        """Build a snapshot from :meth:`to_json`'s output."""
        return cls(
            int(saved["control_mode"]),
            int(saved["operation_mode"]),
            int(saved["control_source"]),
            None if saved["setpoint"] is None else float(saved["setpoint"]),
            {key: bytes.fromhex(data) for key, data in saved["objects"].items()},
        )


@dataclass(frozen=True, slots=True)
class Step:
    """One write."""

    label: str
    write: Callable[[PumpWriter], Awaitable[WriteResult]]
    hold: bool = True
    """Wait and take readings afterwards."""


@dataclass(slots=True)
class Plan:
    """What the test would do on one pump."""

    steps: list[Step] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    minimums: dict[int, float | None] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class StepResult:
    """How one step went."""

    label: str
    ok: bool
    text: str
    shared: str
    """``text`` as it may go in a report: Bluetooth errors can hold the pump's name or address."""

    @property
    def report(self) -> str:
        """The line for the report."""
        return f"{'ok  ' if self.ok else 'FAIL'} {self.label}: {self.shared}"

    def __str__(self) -> str:
        return f"{'ok  ' if self.ok else 'FAIL'} {self.label}: {self.text}"


class _StopTestingError(Exception):
    """The link or the pump's state is no longer certain: go straight to putting things back."""


# --- Reading and planning -------------------------------------------------------------------------


async def take_snapshot(pump: GrundfosPump) -> tuple[Snapshot, list[str]]:
    """Read everything the test may change; also return what the pump did not give."""
    controls = pump.profile.controls
    specs = [c.setpoint for c in controls.modes.values() if c.setpoint is not None]
    if controls.flow_limiters:
        specs += [pump.spec(f"{name}_flow_limiter") for name in LIMITERS]
    if controls.autonight:
        specs.append(pump.spec("autonight"))
    found: dict[str, bytes] = {}
    missing: list[str] = []
    for spec in specs:
        try:
            found[spec.key] = (await pump.get_object(spec)).data
        except NotSupported:
            missing.append(spec.key)
    operation = await pump.read_operation()
    control = controls.modes.get(operation.control_mode)
    fixed = (
        control is not None
        and control.setpoint is not None
        and operation.control_mode not in CURVE_MODES
    )
    return (
        Snapshot(
            operation.control_mode,
            operation.operation_mode,
            operation.control_source,
            operation.setpoint if fixed else None,
            found,
        ),
        missing,
    )


def reasons_not_to_start(
    profile: Profile, before: Snapshot, alarms: tuple[int, ...], speed: float | None
) -> list[str]:
    """Return why this pump should not be tested now; empty when it can be."""
    reasons = []
    if before.operation_mode != OperationMode.AUTO:
        reasons.append(f"it is in operation mode {before.operation_mode}, not running normally")
    if before.control_source != ControlSource.LOCAL:
        reasons.append(f"it is controlled by source {before.control_source}, not by itself")
    if not _turning(speed):
        reasons.append(f"its motor isn't turning ({_rpm(speed)})")
    if alarms:
        reasons.append(f"it has an active alarm: {', '.join(map(str, alarms))}")
    control = profile.controls.modes.get(before.control_mode)
    if control is None:
        reasons.append(
            f"it runs control mode {before.control_mode}, which this library could not put back"
        )
    elif control.setpoint is not None:
        stored = _stored(before, control)
        if stored is None:
            reasons.append("the setpoint it runs at can't be read, so it could not be put back")
        elif before.control_mode not in CURVE_MODES and not _same(stored, before.setpoint):
            reasons.append(
                f"it runs at {before.setpoint} while {stored} is stored for that control mode, so "
                "it could not be put back"
            )
        if control.flow_setpoint and not _inside_limiters(stored, before):
            reasons.append(
                "it runs constant flow with a setpoint past a flow limiter that is on, or one "
                "without a usable limit; switch that off first"
            )
    return reasons


async def make_plan(pump: GrundfosPump, before: Snapshot, *, include_stop: bool) -> Plan:
    """Decide the steps from what the pump holds and allows. Reads only."""
    plan = Plan()
    controls = pump.profile.controls
    # The mode the pump runs goes first, so that what it is used in is tested the longest way.
    for mode in sorted(controls.modes, key=lambda m: m != before.control_mode):
        await _plan_mode(pump, before, plan, ControlMode(mode))
    running = ControlMode(before.control_mode)
    plan.steps.append(
        Step(f"back to {running.name}", lambda w: w.set_control_mode(running, force=False))
    )
    if controls.flow_limiters:
        for name in LIMITERS:
            await _plan_limiter(pump, before, plan, name)
    if controls.autonight:
        _plan_autonight(before, plan)
    if {Command.START, Command.STOP} <= controls.commands:
        if include_stop:
            plan.steps += [
                Step("stop", lambda w: w.set_running(False)),
                Step("start", lambda w: w.set_running(True)),
            ]
        else:
            plan.skipped.append("stop and start: add --include-stop to test them")
    return plan


async def _plan_mode(pump: GrundfosPump, before: Snapshot, plan: Plan, mode: ControlMode) -> None:
    control = pump.profile.controls.modes[mode]
    if control.setpoint is None:
        plan.minimums[mode] = None
        if mode != before.control_mode:
            plan.steps.append(Step(f"{mode.name}", lambda w: w.set_control_mode(mode, force=False)))
        return
    stored = _stored(before, control)
    if stored is None:
        plan.skipped.append(f"{mode.name}: the pump holds no setpoint for it")
        return
    plan.minimums[mode] = stored
    if control.flow_setpoint and not _inside_limiters(stored, before):
        # The library would refuse to put such a setpoint back.
        plan.skipped.append(
            f"{mode.name}: its setpoint is past a flow limiter that is on, or "
            "that has no usable limit"
        )
        return
    if control.limits is None:
        if mode != before.control_mode:
            plan.steps.append(
                Step(
                    f"{mode.name} at its stored {_show(mode, stored)}",
                    lambda w: w.set_control_mode(mode, force=False),
                )
            )
        return
    try:
        limits = control.limits.decode((await pump.get_object(control.limits)).data)
    except NotSupported:
        plan.skipped.append(f"{mode.name}: the pump did not give its setpoint's range")
        return
    low, high = limits["min"], limits["max"]
    if control.flow_setpoint and low is not None and high is not None:
        low, high = _within_limiters(low, high, before)
    target = _moved(stored, low, high)
    if target is None:
        plan.skipped.append(f"{mode.name}: its setpoint is outside the pump's own range")
        return
    plan.minimums[mode] = min(stored, target)
    plan.steps += [
        Step(
            f"{mode.name} at {_show(mode, target)}",
            lambda w: w.set_setpoint(mode, target, force=False),
        ),
        Step(
            f"{mode.name} back to {_show(mode, stored)}",
            lambda w: w.set_setpoint(mode, stored, force=False),
            hold=False,
        ),
    ]


async def _plan_limiter(pump: GrundfosPump, before: Snapshot, plan: Plan, name: str) -> None:
    raw = before.objects.get(f"{name}_flow_limiter")
    if raw is None:
        plan.skipped.append(f"{name} flow limiter: the pump did not give it")
        return
    spec = pump.spec(f"{name}_flow_limiter_range")
    try:
        allowed = spec.decode((await pump.get_object(spec)).data)
    except NotSupported:
        plan.skipped.append(f"{name} flow limiter: the pump did not give its range")
        return
    stored = read_f32(raw, 2)
    low, high = allowed["lower_m3s"], allowed["upper_m3s"]
    if stored is None or low is None or high is None or not low <= stored <= high:
        plan.skipped.append(f"{name} flow limiter: its limit is outside the pump's own range")
        return
    maximum, was_on = LIMITERS[name], bool(raw[1])
    # The library refuses limits that cross, so stay on the right side of the other one.
    if not _limits_known(before, but=name):
        plan.skipped.append(f"{name} flow limiter: the other one is on without a usable limit")
        return
    low, high = _within_limiters(low, high, before, but=name)
    # A pump that runs constant flow keeps its setpoint inside the limit.
    running = pump.profile.controls.modes[before.control_mode]
    if running.flow_setpoint and (flow := _stored(before, running)) is not None:
        low, high = (max(low, flow), high) if maximum else (low, min(high, flow))
    if was_on:
        target = _tightened(stored, low, high, maximum=maximum)
    elif low <= stored <= high:
        target = _moved(stored, low, high)
    else:
        target = (low + high) / 2 if low < high else None
    if target is None:
        plan.skipped.append(f"{name} flow limiter: no other limit is possible")
        return
    limit = target * SECONDS_PER_HOUR
    if was_on:
        # It stays on: switched off, even for a moment, it would not protect what it is there for.
        plan.steps += [
            Step(
                f"{name} flow limiter, on already, at {limit:.3g} m³/h",
                lambda w: w.set_flow_limiter(maximum=maximum, enabled=True, limit_m3h=limit),
            ),
            Step(
                f"{name} flow limiter back to {stored * SECONDS_PER_HOUR:.3g} m³/h",
                lambda w: w.set_flow_limiter(
                    maximum=maximum, enabled=True, limit_m3h=stored * SECONDS_PER_HOUR
                ),
                hold=False,
            ),
        ]
        return
    plan.steps += [
        Step(
            f"{name} flow limiter on at {limit:.3g} m³/h",
            lambda w: w.set_flow_limiter(maximum=maximum, enabled=True, limit_m3h=limit),
        ),
        Step(
            f"{name} flow limiter off",
            lambda w: w.set_flow_limiter(
                maximum=maximum, enabled=False, limit_m3h=stored * SECONDS_PER_HOUR
            ),
            hold=False,
        ),
    ]


def _plan_autonight(before: Snapshot, plan: Plan) -> None:
    raw = before.objects.get("autonight")
    if raw is None:
        plan.skipped.append("AutoNight: the pump did not give it")
        return
    was_on = bool(raw[0])
    for enabled in (not was_on, was_on):
        plan.steps.append(
            Step(
                f"AutoNight {'on' if enabled else 'off'}",
                lambda w, enabled=enabled: w.set_autonight(enabled),  # type: ignore[misc]
                hold=enabled is not was_on,
            )
        )


def _turning(speed: float | None) -> bool:
    return speed is not None and speed >= TURNING_RPM


def _rpm(speed: float | None) -> str:
    return "speed unknown" if speed is None else f"{speed:.0f} rpm"


def _stored(before: Snapshot, control: ModeControl) -> float | None:
    """Return the setpoint stored for a mode, or None without a usable one."""
    if control.setpoint is None or (raw := before.objects.get(control.setpoint.key)) is None:
        return None
    value = read_f32(raw, 2)
    return value if value is not None and value > 0 else None


def _limiters_on(before: Snapshot) -> list[str]:
    return [
        name
        for name in LIMITERS
        if (raw := before.objects.get(f"{name}_flow_limiter")) is not None and raw[1]
    ]


def _within_limiters(
    low: float, high: float, before: Snapshot, *, but: str | None = None
) -> tuple[float, float]:
    """Narrow a range of flows (m³/s) to what the limiters that are on allow, leaving out one."""
    for name in _limiters_on(before):
        if name == but or (limit := read_f32(before.objects[f"{name}_flow_limiter"], 2)) is None:
            continue
        low, high = (low, min(high, limit)) if LIMITERS[name] else (max(low, limit), high)
    return low, high


def _limits_known(before: Snapshot, *, but: str | None = None) -> bool:
    """Whether every limiter that is on has a usable limit, leaving out one."""
    return all(
        read_f32(before.objects[f"{name}_flow_limiter"], 2) is not None
        for name in _limiters_on(before)
        if name != but
    )


def _inside_limiters(flow: float | None, before: Snapshot) -> bool:
    low, high = _within_limiters(0.0, math.inf, before)
    return flow is not None and _limits_known(before) and low <= flow <= high


def _tightened(stored: float, low: float, high: float, *, maximum: bool) -> float | None:
    """Return a limit a step stricter than one in use, so that it still protects, or None."""
    step = STEP * (high - low)
    target = stored - step if maximum else stored + step
    if not low <= target <= high:
        target = (stored + (low if maximum else high)) / 2
    return target if low <= target <= high and not _same(target, stored) else None


def _same(one: float | None, other: float | None) -> bool:
    if one is None or other is None:
        return one is other
    return math.isclose(one, other, rel_tol=SAME_SETPOINT)


def _moved(value: float | None, low: Any, high: Any) -> float | None:  # noqa: ANN401 - decoded
    """Return ``value`` a small step up, or down at the top of the range; None if outside it."""
    if value is None or low is None or high is None or not low <= value <= high:
        return None
    step = STEP * (high - low)
    target = float(value + step if value + step <= high else value - step)
    return None if step <= 0 or _same(target, value) else target


def _show(mode: int, value: float) -> str:
    shown = setpoint_display(mode, value)
    return f"{value:.6g}" if shown is None else f"{shown[0]:.4g} {shown[1]}"


# --- The saved settings ---------------------------------------------------------------------------


def save(path: Path, address: str, before: Snapshot, *, stopped: bool = False) -> None:
    """Save ``before`` so that a later :func:`restore` can put it back. Survives a power loss.

    ``stopped`` says that the test sent a stop and has not seen the pump start since.
    """
    partial = path.with_name(path.name + ".tmp")
    try:
        with partial.open("w", encoding="utf-8") as file:
            json.dump({"address": address, "before": before.to_json(), "stopped": stopped}, file)
            file.flush()
            os.fsync(file.fileno())
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def load(path: Path, address: str) -> tuple[Snapshot, bool]:
    """Read what :func:`save` wrote, with ``stopped``; refuse another pump's settings."""
    saved = json.loads(path.read_text(encoding="utf-8"))
    if saved["address"].upper() != address.upper():
        raise WriteRefused(RefusalReason.UNEXPECTED_DATA, f"{path} holds another pump's settings")
    return Snapshot.from_json(saved["before"]), bool(saved.get("stopped", False))


# --- Running --------------------------------------------------------------------------------------


class WriteTest:
    """Runs a plan and puts everything back. ``pump`` must talk through ``recorder``."""

    def __init__(
        self,
        pump: GrundfosPump,
        recorder: Recorder,
        before: Snapshot,
        minimums: Mapping[int, float | None],
        say: Say,
        *,
        stopped: bool = False,
        on_stopped: Callable[[bool], None] = lambda _: None,
    ) -> None:
        self.pump = pump
        self.recorder = recorder
        self.before = before
        self.say = say
        self.results: list[StepResult] = []
        self.at_rest: str | None = None
        """Set when everything is back but the motor of a pump that may rest stands still."""
        self._stopped = stopped
        """Whether a stop may have gone out with no start confirmed since."""
        self._on_stopped = on_stopped
        self._seen_off: set[str] = set()
        """Limiters already reported as off."""
        self._may_still_come = 0.0
        """Seconds to wait before trusting that a write that was not confirmed did nothing."""
        self._writer = PumpWriter(
            pump,
            WritePermissions(
                modes=minimums, flow_limiters=True, autonight=True, start=True, stop=True
            ),
        )

    async def run(self, plan: Plan) -> None:
        """Do every step in turn; stop early when the pump's state is no longer certain."""
        try:
            for step in plan.steps:
                await self._do(step)
                if step.hold:
                    await asyncio.sleep(HOLD_SECONDS)
                    await self._readings()
                await self._check_limiters(step)
        except Exception as err:
            self._note(
                StepResult(
                    "rest of the test", False, f"left out: {err}", f"left out: {_shared(err)}"
                )
            )

    async def put_back(self) -> list[str]:
        """Write back whatever differs from the start; return what still does. Never raises."""
        wrong = ["not checked"]
        for attempt in range(RESTORE_PASSES):
            if attempt:
                await asyncio.sleep(RETRY_SECONDS)
            try:
                await self._restore_pass()
                wrong = await self._still_different()
                if not wrong and self._may_still_come:
                    seconds, self._may_still_come = self._may_still_come, 0.0
                    self.say(f"  watching it for {seconds:.0f} s: a change may still come")
                    await asyncio.sleep(seconds)
                    wrong = await self._still_different()
                if not wrong:
                    wrong = await self._not_turning()
                    if wrong and self._may_start_anyway():
                        # A model may not say that it is stopped: go by the motor.
                        await self._back(
                            Step("start it anyway", lambda w: w.set_running(True, force=True))
                        )
                        wrong = await self._not_turning()
                    self.at_rest = None
                    if wrong and self.pump.profile.may_rest:
                        self.at_rest, wrong = wrong[0], []
            except Exception as err:
                self.say(f"  {type(err).__name__}: {err}")
                wrong = [_shared(err)]
            if not wrong:
                return []
            for line in wrong:
                self.say(f"  not back yet: {line}")
        return wrong

    def _may_start_anyway(self) -> bool:
        """Whether a motor at rest means the pump is stopped, and it can be started."""
        profile = self.pump.profile
        return (
            self._stopped or not profile.may_rest
        ) and Command.START in profile.controls.commands

    async def _still_different(self) -> list[str]:
        await self._link_up()
        return self.before.differences((await take_snapshot(self.pump))[0])

    async def _not_turning(self) -> list[str]:
        """Wait for the motor: what the pump says it does is no proof that water moves."""
        now = asyncio.get_running_loop().time
        deadline = now() + TURNING_SECONDS
        while not _turning(speed := (await self.pump.read_measurements()).speed_rpm):
            if now() >= deadline:
                return [f"the motor isn't turning ({_rpm(speed)})"]
            await asyncio.sleep(TURNING_INTERVAL)
        self.say(f"  the motor turns at {_rpm(speed)}")
        return []

    def watch_for_late_changes(self) -> None:
        """Make :meth:`put_back` wait as after a stop that was not confirmed."""
        self._may_still_come = LATE_STOP_SECONDS

    def _note_stopped(self, stopped: bool) -> None:
        if stopped != self._stopped:
            self._stopped = stopped
            self._on_stopped(stopped)

    async def source_change(self) -> str | None:
        """Say who controls the pump now, if that changed since the start."""
        try:
            await self._link_up()
            return self.before.source_change((await take_snapshot(self.pump))[0])
        except Exception as err:
            return f"control source: could not be read ({_shared(err)})"

    async def _restore_pass(self) -> None:
        await self._link_up()
        now, missing = await take_snapshot(self.pump)
        before = self.before

        def differs(key: str) -> bool:
            return (
                key in before.objects
                and key not in missing
                and now.objects[key] != before.objects[key]
            )

        if now.operation_mode == OperationMode.STOP:
            await self._back(Step("start it again", lambda w: w.set_running(True)))
        # AutoNight goes last: while it is in charge the pump takes no other change.
        in_charge = now.control_source == ControlSource.AUTONIGHT
        if in_charge and now.objects.get("autonight") == b"\x01" and before.differences(now):
            await self._back(Step("AutoNight off for now", lambda w: w.set_autonight(False)))
        # Limiters first: an active one would refuse a constant-flow setpoint.
        for name, maximum in LIMITERS.items():
            if differs(f"{name}_flow_limiter"):
                raw = before.objects[f"{name}_flow_limiter"]
                if raw[1] and not now.objects[f"{name}_flow_limiter"][1]:
                    self._found_off(name, "at the end")
                await self._back(
                    Step(
                        f"{name} flow limiter back",
                        lambda w, m=maximum, r=raw: w.set_flow_limiter(  # type: ignore[misc]
                            maximum=m,
                            enabled=bool(r[1]),
                            limit_m3h=_f32(r) * SECONDS_PER_HOUR,
                        ),
                    )
                )
        for number, control in self.pump.profile.controls.modes.items():
            if control.setpoint is not None and differs(control.setpoint.key):
                mode, value = ControlMode(number), _f32(before.objects[control.setpoint.key])
                await self._back(
                    Step(
                        f"{mode.name} setpoint back",
                        lambda w, m=mode, v=value: w.set_setpoint(  # type: ignore[misc]
                            m, v, force=False, accept_low=True
                        ),
                    )
                )
        running = ControlMode(before.control_mode)
        if (await self.pump.read_operation()).control_mode != running:
            await self._back(
                Step(f"back to {running.name}", lambda w: w.set_control_mode(running, force=False))
            )
        elif not before.held_differences(now) and before.runs_at_another_setpoint(now):
            # Repaired or not, a pump that ran at something else did not do as it was told.
            text = f"it ran at {now.setpoint}, not {before.setpoint}"
            self._note(StepResult("running setpoint", False, text, text))
            await self._back(self._run_again(running))
        if "autonight" in before.objects and "autonight" not in missing:
            enabled = bool(before.objects["autonight"][0])
            if await self.pump.read_autonight() != enabled:
                await self._back(Step("AutoNight back", lambda w: w.set_autonight(enabled)))

    def _run_again(self, running: ControlMode) -> Step:
        """Ask again for what the pump holds already but does not run."""
        control = self.pump.profile.controls.modes[running]
        value = _stored(self.before, control)
        if control.limits is None or value is None:
            return Step(f"{running.name} again", lambda w: w.set_control_mode(running, force=True))
        return Step(
            f"{running.name} setpoint again",
            lambda w: w.set_setpoint(running, value, force=True),
        )

    async def _back(self, step: Step) -> None:
        # One write that fails must not keep the others from going back; the next pass reads again.
        try:
            await self._do(step)
        except _StopTestingError:
            await self._link_up()

    async def _do(self, step: Step) -> None:
        self.recorder.label = step.label
        was_stopped = self._stopped
        if step.label == "stop":
            self._note_stopped(True)
        first = len(self.recorder.timings)
        uncertain: GrundfosError | None = None
        # Until it is confirmed: a write cut short, by a cancellation too, may still show later.
        waited = self._may_still_come
        self._may_still_come = max(
            waited, LATE_STOP_SECONDS if step.label == "stop" else LATE_WRITE_SECONDS
        )
        try:
            result = await step.write(self._writer)
            ok = result.outcome in (WriteOutcome.APPLIED, WriteOutcome.UNCHANGED)
            if step.label in STARTS and result.outcome is not WriteOutcome.UNCHANGED:
                self._note_stopped(False)
            text = str(result.outcome)
            if result.outcome is WriteOutcome.ADJUSTED and result.operation is not None:
                op = result.operation
                text += f": it runs control mode {op.control_mode} at {op.setpoint}"
            for name in result.limiters_restored:
                text += f" (it switched the {name} flow limiter off; on again)"
            shared = text
        except (WriteRefused, NotSupported) as err:
            self._note_stopped(was_stopped)
            ok, text = False, f"not sent: {err}"
            shared = f"not sent: {_shared(err)}"
        except WriteFailed as err:
            ok, text = False, f"{err.outcome}: {err}"
            shared = f"{err.outcome}: {_shared(err)}"
            if err.outcome is WriteOutcome.UNKNOWN:
                uncertain = err
            elif err.outcome is WriteOutcome.REJECTED:
                self._note_stopped(was_stopped)
        except GrundfosError as err:
            ok, text, shared, uncertain = False, f"{type(err).__name__}: {err}", _shared(err), err
        if uncertain is None:
            self._may_still_come = waited
        if any(not t.answered for t in self.recorder.timings[first:]):
            ok = False
            text += " (an answer was lost)"
            shared += " (an answer was lost)"
        self._note(StepResult(step.label, ok, text, shared))
        if uncertain is not None:
            raise _StopTestingError(shared) from uncertain

    async def _readings(self) -> None:
        self.recorder.label = "readings"
        now = await self.pump.read_measurements()
        shown = (
            f"{value:.4g} {unit}"
            for value, unit in (
                (now.flow_m3h, "m³/h"),
                (now.head_m, "m"),
                (now.speed_rpm, "rpm"),
                (now.power_w, "W"),
            )
            if value is not None
        )
        self.say(f"         {', '.join(shown)}")

    async def _check_limiters(self, step: Step) -> None:
        """Fail a step that left a flow limiter off that was on before the test."""
        self.recorder.label = "flow limiters"
        for name in _limiters_on(self.before):
            if not (await self.pump.get_object(self.pump.spec(f"{name}_flow_limiter"))).data[1]:
                self._found_off(name, f"after {step.label}")

    def _found_off(self, name: str, when: str) -> None:
        """Fail the test once for a limiter that the pump switched off."""
        if name not in self._seen_off:
            self._seen_off.add(name)
            text = f"{name} flow limiter is off, it was on"
            self._note(StepResult(when, False, text, text))

    async def _link_up(self) -> None:
        if not self.pump.transport.is_connected:
            await self.pump.transport.connect()

    def _note(self, result: StepResult) -> None:
        self.results.append(result)
        self.say(f"  {result}")


def _shared(err: BaseException) -> str:
    """Describe an error without Bluetooth texts, which can hold the pump's name or address."""
    if isinstance(err, _StopTestingError):
        return str(err)
    cause: BaseException | None = err
    while cause is not None:
        if isinstance(cause, GrundfosConnectionError) or not isinstance(cause, GrundfosError):
            return type(cause).__name__
        cause = cause.__cause__
    return f"{type(err).__name__}: {err}"


async def _put_back_whatever_happens(test: WriteTest, say: Say, how: str) -> tuple[list[str], bool]:
    """Run :meth:`WriteTest.put_back` to its end; also return whether something asked to stop.

    A closed terminal sends more than one signal, so a cancellation doesn't end it. A second
    Ctrl-C still does: it stops the event loop, which cancels the work itself.
    """
    work = asyncio.ensure_future(test.put_back())
    interrupted = False
    while not work.done():
        try:
            await asyncio.shield(work)
        except asyncio.CancelledError:
            interrupted = True
            if (task := asyncio.current_task()) is not None:
                task.uncancel()
            if not work.done():
                say("\nStill putting the settings back; please wait.")
    if work.cancelled():
        say(f"\nTHE PUMP MAY NOT BE AS IT WAS. {how}")
        raise asyncio.CancelledError
    return work.result(), interrupted


def _f32(raw: bytes) -> float:
    value = read_f32(raw, 2)
    if value is None:
        raise WriteRefused(RefusalReason.UNEXPECTED_DATA, "a saved value is missing")
    return value


async def run_write_test(
    recorder: Recorder,
    address: str,
    report: Path,
    *,
    include_stop: bool,
    say: Say,
    ask: Ask,
) -> bool:
    """Record the pump, show the plan, ask, run it, put everything back and write ``report``.

    ``recorder`` must be connected. Returns True when every step went as expected and the pump
    is back as it was. The report leaves out the serial number, production code, name and address.
    """
    saved = saved_settings(report)
    pump = GrundfosPump(recorder)
    say("\nReading the pump first; this takes a few seconds and changes nothing.")
    capture = await record_capture(pump, recorder)
    name = capture.identity.model or pump.profile.name
    lines = [f"Write test of {name}, software {capture.identity.software_version or 'unknown'}"]

    async def finish(passed: bool, *more: str) -> bool:
        await asyncio.to_thread(_write_report, report, recorder, [*lines, *more])
        say(f"\nReport: {report}")
        return passed

    if capture.identity.profile is None or not pump.profile.controls.modes:
        say(f"This library can't write to {name} yet, so there is nothing to test.")
        return await finish(False, "Not tested: this library offers no writes for it.")
    recorder.label = "before"
    before, _ = await take_snapshot(pump)
    alarms = (await pump.read_faults()).alarms
    speed = (await pump.read_measurements()).speed_rpm
    if reasons := reasons_not_to_start(pump.profile, before, alarms, speed):
        say("Not testing this pump now:")
        for reason in reasons:
            say(f"  - {reason}")
        return await finish(False, "Not tested:", *reasons)
    plan = await make_plan(pump, before, include_stop=include_stop)
    say(f"\n{name}: {len(plan.steps)} changes, one after the other:")
    for step in plan.steps:
        say(f"  - {step.label}")
    for skipped in plan.skipped:
        say(f"  (left out) {skipped}")
    lines += [f"left out: {skipped}" for skipped in plan.skipped]

    # The answer may take a while: free the pump meanwhile, then check nothing moved.
    await recorder.disconnect()
    answer = await ask(f"\nType {CONSENT} to start, anything else to leave it alone: ")
    if answer.strip() != CONSENT:
        say("Nothing was changed.")
        return await finish(False, "Not tested: not confirmed.")
    await recorder.connect()
    if changed := before.differences((await take_snapshot(pump))[0]):
        say("Nothing was changed: the pump's settings moved while waiting. Run it again.")
        return await finish(False, "Not tested: the settings moved while waiting.", *changed)

    save(saved, address, before)
    test = WriteTest(
        pump,
        recorder,
        before,
        plan.minimums,
        say,
        on_stopped=lambda stopped: save(saved, address, before, stopped=stopped),
    )
    interrupted = False
    try:
        await test.run(plan)
    except asyncio.CancelledError:
        interrupted = True
        if (task := asyncio.current_task()) is not None:
            task.uncancel()
        say("\nInterrupted. Putting the settings back first; please wait.")
    say("\nChecking that everything is as it was")
    wrong, again = await _put_back_whatever_happens(test, say, _how_to_restore(address, report))
    interrupted = interrupted or again
    lines += [result.report for result in test.results]
    source = None
    if wrong:
        say(f"\nTHE PUMP IS NOT AS IT WAS. {_how_to_restore(address, report)}")
    else:
        saved.unlink()
        say("  Every setting is as it was.")
        if test.at_rest:
            say(f"  But {test.at_rest}. {REST_ADVICE}")
            lines.append(f"FAIL {test.at_rest}")
        if source := await test.source_change():
            say(f"  But {source}. {SOURCE_ADVICE}")
            lines.append(f"FAIL {source}")
    passed = not (wrong or source or test.at_rest or interrupted) and all(
        r.ok for r in test.results
    )
    say("\nPASSED" if passed else "\nNOT ALL AS EXPECTED: the report has the details.")
    await finish(
        passed,
        *(["interrupted"] if interrupted else []),
        *(f"NOT BACK: {line}" for line in wrong),
        "PASSED" if passed else "NOT ALL AS EXPECTED",
    )
    if interrupted:
        raise asyncio.CancelledError
    return passed


async def restore(recorder: Recorder, address: str, report: Path, *, say: Say, ask: Ask) -> bool:
    """Put back what a write test that was cut short left changed. True when it is all back."""
    saved = saved_settings(report)
    before, stopped = load(saved, address)
    pump = GrundfosPump(recorder)
    await pump.read_identity(strings=False)
    now, _ = await take_snapshot(pump)
    changed = before.differences(now)
    if stopped and not _turning(speed := (await pump.read_measurements()).speed_rpm):
        changed.append(f"the motor isn't turning ({_rpm(speed)}), and the test had stopped it")
    else:
        stopped = False  # it was started since; one that rests now does so by itself
    if changed:
        say("Different from before the test:")
        for line in changed:
            say(f"  - {line}")
        await recorder.disconnect()
        if (await ask("\nType RESTORE to put them back: ")).strip() != "RESTORE":
            say("Nothing was changed.")
            return False
        await recorder.connect()
    minimums = {
        mode: _stored(before, control)
        for mode, control in pump.profile.controls.modes.items()
        if control.setpoint is None or _stored(before, control) is not None
    }
    test = WriteTest(pump, recorder, before, minimums, say, stopped=stopped)
    # Nobody knows how long ago the test was cut short, or what it had just sent.
    test.watch_for_late_changes()
    wrong, _ = await _put_back_whatever_happens(test, say, _how_to_restore(address, report))
    if wrong:
        say(f"\nTHE PUMP IS NOT AS IT WAS. {_how_to_restore(address, report)}")
        return False
    saved.unlink()
    say("Every setting is as it was before the test.")
    if test.at_rest:
        say(f"But {test.at_rest}. {REST_ADVICE}")
    if source := await test.source_change():
        say(f"But {source}. {SOURCE_ADVICE}")
        return False
    return True


def saved_settings(report: Path) -> Path:
    """Return where the settings are kept while the test that writes ``report`` runs."""
    return report.with_name(report.name + ".settings.json")


def _how_to_restore(address: str, report: Path) -> str:
    return (
        "Make sure it has power and is in range, then run:\n"
        f"  grundfos-ble write-test {address} {report} --restore\n"
        "or set it from its own panel or the Grundfos GO app."
    )


def _write_report(path: Path, recorder: Recorder, lines: list[str]) -> None:
    text = [f"# {line}" for line in lines] + ["# One whole frame per '<' line."]
    for label, request, reply in recorder.exchanges:
        text += ["", f"# {label}", f"> {request.hex(' ')}", f"< {reply.hex(' ')}"]
    lost = [t for t in recorder.timings if not t.answered]
    text += [f"# no answer: {t.label}: {t.request.hex(' ')}" for t in lost]
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
