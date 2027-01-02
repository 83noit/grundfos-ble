"""Checked writes: read the pump's state and limits, send once, read back.

Every write follows the same rules, whatever the pump:

- the pump's :class:`~grundfos_ble.registry.base.Controls` must offer it, and the
  :class:`WritePermissions` its owner gave must allow it;
- the state, limits and target object are read first, on the same link, and the write is refused
  (:class:`~grundfos_ble.exceptions.WriteRefused`) if anything needed is missing or out of range;
- only the changed bytes of the object the pump sent are replaced;
- a SET is sent once and never repeated. If its acknowledgement is lost, the link is brought up
  again and the pump is asked what it holds;
- the verdict comes from reading the pump back, not from the acknowledgement.

So :class:`~grundfos_ble.exceptions.WriteFailed` (or a cancellation) is the only sign that
something may have reached the pump without the wanted result; after any other exception nothing
was sent.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final

from grundfos_ble.exceptions import (
    GrundfosConnectionError,
    GrundfosError,
    NackError,
    NotSupported,
    ObjectError,
    ObjectVersionError,
    ProtocolError,
    RefusalReason,
    WriteFailed,
    WriteRefused,
)
from grundfos_ble.genibus import classic, objects
from grundfos_ble.genibus.apdu import Ack
from grundfos_ble.genibus.objects import ObjectStatus
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.registry.alpha2go import (
    CURVE_MODES,
    SECONDS_PER_HOUR,
    Command,
    ControlMode,
    ControlSource,
    OperationMode,
)
from grundfos_ble.registry.base import Access, ModeControl, ObjectSpec, Verified

if TYPE_CHECKING:
    from grundfos_ble.pump import GrundfosPump, OperationState

_LOGGER = logging.getLogger(__name__)

CONFIRM_TIMEOUT: Final = 6.0
"""Seconds a write is given to show in the pump's own readings.

The GO app's capture shows changes within about 2.3 s on an ALPHA2 GO, and ha-grundfos-ble#9
allows an ALPHA3 three readings two seconds apart. Not measured by this project."""
RUN_STATE_TIMEOUT: Final = 20.0
"""Seconds a start or stop is given to show. One ALPHA2 GO reported each within 0.2 s and turned at
full speed about 1 s after a START; another user saw about 13 s (esphome-alpha2go#3)."""
LIMITER_SETTLING: Final = 2.0
"""Seconds a flow limiter that is on is watched after a change, as the pump may switch it off."""
LIMITER_TRIES: Final = 2
"""Times a flow limiter is switched on again before it counts as lost."""
LIMITER_TIMEOUT: Final = 30.0
"""Most seconds spent on watching the limiters and putting them back, a reconnection included."""
CONFIRM_INTERVAL: Final = 0.5
"""Seconds between two readings while waiting for a write to show."""
_LIMIT_TOLERANCE: Final = 1e-5
"""Relative slack for unit conversion: a value this close outside a limit becomes the limit."""
_SAME_SETPOINT: Final = 1e-4
"""Relative difference below which the running setpoint counts as the requested one."""


@dataclass(frozen=True, slots=True)
class WritePermissions:
    """What the pump's owner lets this library change. Nothing by default.

    This comes on top of what the pump can take (its profile's
    :class:`~grundfos_ble.registry.base.Controls`) and of the pump's own limits: a permission
    never widens either.
    """

    modes: Mapping[int, float | None] = field(default_factory=dict)
    """The control modes that may be selected, each with the lowest setpoint it may run at, in
    wire units. Write None for a mode without a setpoint (AUTOADAPT); any other mode is refused
    without a minimum."""
    flow_limiters: bool = False
    """Switch and set the flow limiters. An active maximum limiter can hold the flow below what
    a mode's minimum setpoint would give."""
    autonight: bool = False
    start: bool = False
    stop: bool = False
    """Needs ``start``. A stopped pump stays stopped, even after a power cut."""

    def __post_init__(self) -> None:
        for mode, minimum in self.modes.items():
            if minimum is not None and not (math.isfinite(minimum) and minimum > 0):
                raise ValueError(f"control mode {mode}: {minimum} is not a usable minimum")
        if self.stop and not self.start:
            raise ValueError("stop needs start too, or the pump could not be started again")
        # A copy, so that nobody can widen it afterwards.
        object.__setattr__(self, "modes", MappingProxyType(dict(self.modes)))


class WriteOutcome(StrEnum):
    """How a write ended."""

    UNCHANGED = "unchanged"
    """The pump already held the value; nothing was sent."""
    APPLIED = "applied"
    """The pump holds, and where that can be read runs, what was asked."""
    ADJUSTED = "adjusted"
    """The pump took the write but holds or runs another value (clamped, or limited)."""
    REJECTED = "rejected"
    """The pump refused it, and nothing changed."""
    PARTIAL = "partial"
    """The control mode changed but the setpoint was not applied."""
    LIMITER_LOST = "limiter_lost"
    """It was applied, but a flow limiter that was on may be off now."""
    UNKNOWN = "unknown"
    """It could not be confirmed: it may or may not have been applied, or may still be."""


@dataclass(frozen=True, slots=True)
class WriteResult:
    """A write that ended well: UNCHANGED, APPLIED or ADJUSTED."""

    outcome: WriteOutcome
    before: OperationState | None = None
    """What the pump was running before the write (not for flow limiters and AutoNight)."""
    operation: OperationState | None = None
    """What the pump runs now (not for flow limiters and AutoNight)."""
    data: bytes = b""
    """The written object as the pump holds it now."""
    limiters_restored: tuple[str, ...] = ()
    """The flow limiters ("max", "min") the change switched off, on again now."""

    @property
    def control_source_changed(self) -> bool:
        """True when the write changed who controls the pump, so the panel may have lost it."""
        return (
            self.before is not None
            and self.operation is not None
            and self.before.control_source != self.operation.control_source
        )


# --- Encoders (pure): each patches the object the pump sent ---------------------------------------


def encode_control_mode_request(mode: ControlMode) -> bytes:
    """Build the data of a type-303 SET that changes only the control mode (GO-app style)."""
    return bytes((0, OperationMode.NO_COMMAND, int(mode))) + objects.NOT_AVAILABLE


def encode_user_setpoint(current: bytes, setpoint: float) -> bytes:
    """Return type-302 data with only the setpoint's bytes replaced (wire units)."""
    _need_size(current, 18)
    _need_finite(setpoint)
    return current[:2] + objects.encode_f32(setpoint) + current[6:]


def encode_flow_limiter(current: bytes, enabled: bool, limit_m3s: float | None) -> bytes:
    """Return type-895 data with only the flag and, when given, the limit replaced."""
    _need_size(current, 18)
    limit = current[2:6]
    if limit_m3s is not None:
        _need_finite(limit_m3s)
        limit = objects.encode_f32(limit_m3s)
    return current[:1] + bytes((int(enabled),)) + limit + current[6:]


def _need_size(data: bytes, size: int) -> None:
    if len(data) != size:
        raise ValueError(f"expected the pump's {size} bytes to patch, got {len(data)}")


def _need_finite(value: float) -> None:
    if not math.isfinite(value):
        raise ValueError(f"cannot write {value} to a pump")


# --- The write sequences --------------------------------------------------------------------------


class PumpWriter:
    """Runs one write at a time on a pump. :class:`GrundfosPump` owns the release's guard."""

    def __init__(self, pump: GrundfosPump, permissions: WritePermissions) -> None:
        self._pump = pump
        self._permissions = permissions
        self._lock = asyncio.Lock()

    async def set_control_mode(self, mode: ControlMode, *, force: bool) -> WriteResult:
        """Change the control mode; see :meth:`GrundfosPump.set_control_mode`."""
        control, minimum = self._mode_control(mode)
        async with self._lock:
            before = await self._pump.read_operation()
            if control.setpoint is not None and minimum is not None:
                stored = objects.read_f32((await self._pump.get_object(control.setpoint)).data, 2)
                runs_at = _at_least(
                    stored, minimum, f"the setpoint stored for control mode {mode}", stored=True
                )
                if control.flow_setpoint:
                    await self._check_flow_limiters(runs_at)
            if before.control_mode == mode and not force:
                return WriteResult(WriteOutcome.UNCHANGED, before, before)
            _require_ready(before)
            spec, data = await self._mode_request(mode)

            async def change() -> WriteResult:
                try:
                    await self._send(spec, data)
                    operation = await self._confirm_mode(mode, before)
                except WriteFailed as err:
                    raise self._judged(err, before, mode) from err.__cause__
                return WriteResult(WriteOutcome.APPLIED, before, operation, data)

            return await self._keep_limiters(await self._limiters_on(), change)

    async def set_setpoint(
        self,
        mode: ControlMode,
        value: float,
        *,
        force: bool,
        only_if_running: bool = False,
        accept_low: bool = False,
    ) -> WriteResult:
        """Write a mode's setpoint; see :meth:`GrundfosPump.set_setpoint`.

        ``accept_low`` raises a mode's low setpoint even from a control mode this library could
        not go back to. It is for putting back what the owner had.
        """
        control, minimum = self._mode_control(mode)
        if control.setpoint is None or control.limits is None or minimum is None:
            raise NotSupported(f"control mode {mode} has no setpoint this library can write")
        async with self._lock:
            before = await self._pump.read_operation()
            if only_if_running:
                _require_mode(before, mode)
            limits = control.limits.decode((await self._pump.get_object(control.limits)).data)
            target = _within(value, limits["min"], limits["max"], "setpoint")
            _at_least(target, minimum, f"setpoint {value} for control mode {mode}")
            if control.flow_setpoint:
                await self._check_flow_limiters(target)
            current = await self._editable(control.setpoint)
            data = encode_user_setpoint(current, target)
            was_running = before.control_mode == mode
            if data == current and was_running and not force:
                return WriteResult(WriteOutcome.UNCHANGED, before, before, current)
            _require_ready(before)

            stored = objects.read_f32(current, 2)
            # Selecting the mode runs it at its stored setpoint until the new one is in place.
            stored_low = _is_low(stored, minimum)
            too_low = stored_low and not was_running
            can_return = before.control_mode in self._pump.profile.controls.modes
            if too_low and not can_return and not accept_low:
                raise WriteRefused(
                    RefusalReason.UNEXPECTED_DATA
                    if stored is None
                    else RefusalReason.STORED_BELOW_MINIMUM,
                    f"control mode {mode} holds {stored}, below the minimum {minimum}, and this "
                    f"library could not go back to control mode {before.control_mode}",
                    value=stored,
                    low=minimum,
                )
            request = None
            if self._pump.profile.controls.mode_with_setpoint or not was_running:
                request = await self._mode_request(mode)
            limiters = await self._limiters_on()
            if only_if_running:
                # Last of all reads: the request above would undo a mode chosen since the first.
                before = await self._pump.read_operation()
                _require_mode(before, mode)
                _require_ready(before)
            spec, ran_before = control.setpoint, before

            async def change() -> WriteResult:
                write = self._write_above_minimum(
                    mode,
                    request,
                    spec,
                    current,
                    data,
                    ran_before,
                    minimum,
                    stored_low=stored_low,
                )
                try:
                    return await (_finish(write) if too_low else write)
                except WriteFailed as err:
                    low_in = mode if stored_low else None
                    raise self._judged(err, ran_before, mode, low_in=low_in) from err.__cause__

            return await self._keep_limiters(limiters, change)

    def _judged(
        self,
        failed: WriteFailed,
        before: OperationState,
        mode: ControlMode,
        *,
        low_in: ControlMode | None = None,
    ) -> WriteFailed:
        """Say whether the pump may now run below the owner's minimum, by what it was last seen at.

        A control mode the owner gave no minimum is someone else's choice, not a fault.
        ``low_in`` is ``mode``, the one written, if the setpoint it had before was too low.
        """
        now = failed.operation
        if now is None and failed.outcome is WriteOutcome.REJECTED:
            now = before  # nothing changed
        if now is None:
            # PARTIAL: the mode runs at its stored setpoint, which was checked before.
            low = failed.outcome is WriteOutcome.UNKNOWN
        else:
            minimum = self._permissions.modes.get(now.control_mode)
            if (
                now.control_mode in CURVE_MODES
                and now.control_mode in (mode, before.control_mode)
                and now.setpoint is not None
            ):
                # What it runs at says nothing. In the mode from before, it runs as it was left.
                low = minimum is not None and now.control_mode == low_in
            else:
                low = minimum is not None and _is_low(now.setpoint, minimum)
        failed.may_be_below_minimum = failed.may_be_below_minimum or low
        return failed

    async def _limiters_on(self, *, must_send: bool = False) -> dict[str, bytes]:
        """Return the data of each flow limiter that is on, by name ("max", "min").

        One in a layout this library doesn't know can't be put back, so it is left out: that must
        not keep the owner from changing anything else. With ``must_send`` the same goes for one
        that can't be read: a stop must not fail for it.
        """
        found: dict[str, bytes] = {}
        if not self._pump.profile.controls.flow_limiters:
            return found
        for name in ("max", "min"):
            spec = self._pump.spec(f"{name}_flow_limiter")
            try:
                data = await self._editable_when_free(spec)
            except NotSupported:
                continue  # the pump has no such object, so it can't be on
            except (ObjectVersionError, WriteRefused) as err:
                _LOGGER.warning("Can't watch over %s during a change: %s", spec.key, err)
                continue
            except ProtocolError as err:
                if not must_send:
                    raise
                _LOGGER.warning("Can't watch over %s during a change: %s", spec.key, err)
                continue
            except GrundfosConnectionError as err:
                if not must_send:
                    raise
                _LOGGER.warning("Can't watch over the flow limiters: %s", type(err).__name__)
                await self._pump.transport.connect()
                break  # no more time lost on them
            if data[1]:
                found[name] = data
        return found

    async def _editable_when_free(self, spec: ObjectSpec) -> bytes:
        """Read an object about to be patched, once more if the pump was busy."""
        try:
            return await self._editable(spec)
        except ObjectError:
            await asyncio.sleep(CONFIRM_INTERVAL)
            return await self._editable(spec)

    async def _keep_limiters(
        self,
        limiters: Mapping[str, bytes],
        change: Callable[[], Coroutine[Any, Any, WriteResult]],
        *,
        stopping: bool = False,
    ) -> WriteResult:
        """Make a change, then put back a flow limiter that went off.

        An ALPHA HWR lost its maximum flow limiter during such changes (write test of 2027-01-02),
        so every change is followed by a look at them. No permission is needed: the owner's limiter
        only stays as it was. After a stop nothing is written, as that might start the pump.
        """
        if not limiters:
            return await change()
        # Cut short between the two, it would leave the pump without its owner's limiter.
        return await _finish(self._change_and_restore(limiters, change, write=not stopping))

    async def _change_and_restore(
        self,
        limiters: Mapping[str, bytes],
        change: Callable[[], Coroutine[Any, Any, WriteResult]],
        *,
        write: bool,
    ) -> WriteResult:
        try:
            result = await change()
        except WriteFailed as err:
            lost = (await self._restore_limiters(limiters, write=write))[1]
            # An unconfirmed change may still come, and take the limiter with it.
            err.flow_limiter_may_be_off = lost or err.outcome is WriteOutcome.UNKNOWN
            raise
        restored, lost = await self._restore_limiters(limiters, write=write)
        if lost:
            raise WriteFailed(
                WriteOutcome.LIMITER_LOST,
                "the change was made, but a flow limiter that was on may be off now",
                result.operation,
                flow_limiter_may_be_off=True,
            )
        return replace(result, limiters_restored=restored)

    async def _restore_limiters(
        self, limiters: Mapping[str, bytes], *, write: bool
    ) -> tuple[tuple[str, ...], bool]:
        """Switch on again what went off; return which, and whether one may still be off.

        Each one switched on again is watched again. A limiter that is on stays as it is, even at
        another limit: somebody may have set that.
        """
        tries = dict.fromkeys(limiters, 0)
        lost: set[str] = set()
        try:
            async with asyncio.timeout(LIMITER_TIMEOUT):
                while watched := [name for name in limiters if name not in lost]:
                    held = await self._watch_limiters(watched)
                    off = [name for name in watched if not held[name][1]]
                    if not off:
                        break
                    for name in off:
                        if not write or tries[name] == LIMITER_TRIES:
                            lost.add(name)
                            continue
                        tries[name] += 1
                        try:
                            await self._switch_on_again(name, held[name], limiters[name])
                        except GrundfosError as err:
                            _LOGGER.debug("Could not put the %s flow limiter back: %s", name, err)
                            lost.add(name)
        except (GrundfosError, TimeoutError) as err:
            _LOGGER.debug("Could not check the flow limiters: %s", err)
            lost.update(limiters)
        return tuple(name for name in limiters if tries[name] and name not in lost), bool(lost)

    async def _watch_limiters(self, names: list[str]) -> dict[str, bytes]:
        """Read limiters until one is off or :data:`LIMITER_SETTLING` is over; return the last data.

        The last reading has to be a good one, so a busy pump gets as long again to give it.
        """
        now = asyncio.get_running_loop().time
        if not self._pump.transport.is_connected:
            await self._pump.transport.connect()
        specs = {name: self._pump.spec(f"{name}_flow_limiter") for name in names}
        enough = now() + LIMITER_SETTLING
        reconnected = False
        while True:
            try:
                held = {
                    name: (await self._pump.get_object(spec)).data for name, spec in specs.items()
                }
            except GrundfosConnectionError:
                if reconnected:
                    raise
                reconnected = True
                await self._pump.transport.connect()
                enough = now() + LIMITER_SETTLING
                continue
            except ProtocolError:
                if now() >= enough + LIMITER_SETTLING:
                    raise
            else:
                if now() >= enough or not all(data[1] for data in held.values()):
                    return held
            await asyncio.sleep(CONFIRM_INTERVAL)

    async def _switch_on_again(self, name: str, now: bytes, data: bytes) -> None:
        spec = self._pump.spec(f"{name}_flow_limiter")
        if now != data[:1] + b"\x00" + data[2:]:
            raise WriteRefused(
                RefusalReason.UNEXPECTED_DATA,
                f"{spec.key} holds {now.hex(' ')}, not {data.hex(' ')}",
            )
        _require_ready(await self._read_until(self._pump.read_operation, lambda _: True))
        await self._send(spec, data)
        result = await self._confirm_object(spec, now, data, flag=1)
        if result.outcome is not WriteOutcome.APPLIED:
            raise WriteFailed(WriteOutcome.ADJUSTED, f"{spec.key} holds {result.data.hex(' ')} now")

    async def _write_above_minimum(
        self,
        mode: ControlMode,
        request: tuple[ObjectSpec, bytes] | None,
        spec: ObjectSpec,
        current: bytes,
        data: bytes,
        before: OperationState,
        minimum: float,
        *,
        stored_low: bool,
    ) -> WriteResult:
        """Write a setpoint; go back to the mode that ran if this one would run below its minimum.

        ``stored_low`` says that the setpoint stored so far is below it.
        """
        try:
            result = await self._write_setpoint(mode, request, spec, current, data, before)
        except WriteFailed as err:
            changed_mode = before.control_mode != mode
            if not (changed_mode and stored_low) or err.outcome is WriteOutcome.REJECTED:
                raise
            raise await self._switch_back(err, mode, before) from err
        taken = [objects.read_f32(result.data, 2)]
        if mode not in CURVE_MODES:
            taken.append(None if result.operation is None else result.operation.setpoint)
        try:
            for setpoint in taken:
                _at_least(setpoint, minimum, f"the setpoint the pump took for control mode {mode}")
        except WriteRefused as err:
            low = WriteFailed(WriteOutcome.ADJUSTED, str(err), result.operation)
        else:
            return result
        if before.control_mode == mode:
            low.may_be_below_minimum = True
            raise low
        raise await self._switch_back(low, mode, before)

    async def _write_setpoint(
        self,
        mode: ControlMode,
        request: tuple[ObjectSpec, bytes] | None,
        spec: ObjectSpec,
        current: bytes,
        data: bytes,
        before: OperationState,
    ) -> WriteResult:
        was_running = before.control_mode == mode
        if request is not None and not await self._send(*request):
            # Not repeated: go on only once the pump itself says it runs this mode.
            await self._confirm_mode(mode, before)
        try:
            await self._send(spec, data)
        except WriteFailed as err:
            if was_running:
                raise
            raise WriteFailed(
                WriteOutcome.PARTIAL,
                f"the control mode changed to {mode} but the pump refused the setpoint",
            ) from err
        return await self._confirm_setpoint(mode, spec, current, data, before)

    async def _switch_back(
        self, failed: WriteFailed, new: ControlMode, before: OperationState
    ) -> WriteFailed:
        """Return to the mode that ran before, as the new one may run below its minimum.

        Only while the pump still runs normally in one of the two: it may have been stopped or
        set to something else meanwhile, and that is someone's choice.
        """
        warning = f"{failed}; IT MAY RUN BELOW THE MINIMUM"
        old = before.control_mode
        if old not in self._pump.profile.controls.modes:
            return WriteFailed(
                failed.outcome,
                f"{warning}: this library can't go back to control mode {old}",
                failed.operation,
                may_be_below_minimum=True,
            )
        try:
            if not self._pump.transport.is_connected:
                await self._pump.transport.connect()
            now = await self._read_until(self._pump.read_operation, lambda _: True)
            _require_ready(now)
            _require_mode(now, new, old)
            await self._send(*await self._mode_request(ControlMode(old)))
            operation = await self._confirm_mode(ControlMode(old), before)
        except WriteRefused as err:
            return WriteFailed(
                failed.outcome,
                f"{warning}: left in its present state, as {err}",
                err.operation or failed.operation,
                # In a mode someone chose meanwhile, what counts is what that one runs at.
                may_be_below_minimum=err.reason is not RefusalReason.OTHER_CONTROL_MODE,
            )
        except GrundfosError as err:
            # Not its text: a Bluetooth error can hold the pump's name or address.
            _LOGGER.debug("Going back to control mode %s failed: %s", old, err)
            return WriteFailed(
                failed.outcome,
                f"{warning}: going back to control mode {old} failed too ({type(err).__name__})",
                failed.operation,
                may_be_below_minimum=True,
            )
        partial = failed.outcome is WriteOutcome.PARTIAL
        return WriteFailed(
            WriteOutcome.REJECTED if partial else failed.outcome,
            f"{failed}; back to control mode {old}",
            operation,
        )

    async def set_flow_limiter(
        self, *, maximum: bool, enabled: bool, limit_m3h: float | None
    ) -> WriteResult:
        """Write a flow limiter; see :meth:`GrundfosPump.set_flow_limiter`."""
        if not self._pump.profile.controls.flow_limiters:
            raise NotSupported(f"{self._pump.profile.name}: flow limiters cannot be written")
        self._need_permission("flow_limiters", "flow limiters")
        name, other_name = ("max", "min") if maximum else ("min", "max")
        spec = self._pump.spec(f"{name}_flow_limiter")
        range_spec = self._pump.spec(f"{name}_flow_limiter_range")
        async with self._lock:
            current = await self._editable(spec)
            wanted = None if limit_m3h is None else limit_m3h / SECONDS_PER_HOUR
            limit = objects.read_f32(current, 2) if wanted is None else wanted
            if enabled or wanted is not None:
                # Checked when only switching on too: the stored limit is what will apply.
                allowed = range_spec.decode((await self._pump.get_object(range_spec)).data)
                if allowed["limiter_id"] != current[0]:
                    raise WriteRefused(
                        RefusalReason.UNEXPECTED_DATA,
                        f"the pump sent another limiter's range for {spec.key}",
                    )
                limit = _within(limit, allowed["lower_m3s"], allowed["upper_m3s"], "flow limit")
            data = encode_flow_limiter(current, enabled, None if wanted is None else limit)
            if data == current:
                return WriteResult(WriteOutcome.UNCHANGED, data=current)
            if enabled and limit is not None:
                other = await self._read_flow_limiter(other_name)
                if other is not None:
                    _check_limiter_order(limit, other, maximum=maximum)
            _require_ready(await self._pump.read_operation())
            await self._send(spec, data)
            return await self._confirm_object(spec, current, data, flag=1)

    async def set_autonight(self, enabled: bool) -> WriteResult:
        """Switch AutoNight; see :meth:`GrundfosPump.set_autonight`."""
        if not self._pump.profile.controls.autonight:
            raise NotSupported(f"{self._pump.profile.name}: AutoNight cannot be written")
        self._need_permission("autonight", "AutoNight")
        spec = self._pump.spec("autonight")
        async with self._lock:
            current = await self._editable(spec)
            data = bytes((int(enabled),))
            if data == current:
                return WriteResult(WriteOutcome.UNCHANGED, data=current)
            # AutoNight itself may be in charge: that is when switching it off matters.
            before = await self._pump.read_operation()
            _require_ready(before, or_autonight=True)
            await self._send(spec, data)
            result = await self._confirm_object(spec, current, data, flag=0)
            if not enabled and before.control_source == ControlSource.AUTONIGHT:
                await self._wait_for_the_end_of_autonight()
            return result

    async def _wait_for_the_end_of_autonight(self) -> None:
        """Give the pump time to take over again: until then it takes no other write."""
        try:
            await self._read_until(
                self._pump.read_operation,
                lambda op: op.control_source != ControlSource.AUTONIGHT,
            )
        except WriteFailed as err:
            # AutoNight itself was confirmed off; the next write reads the source again.
            _LOGGER.debug("Could not see AutoNight end: %s", err)

    async def set_running(self, running: bool, *, force: bool = False) -> WriteResult:
        """Start or stop the pump; see :meth:`GrundfosPump.start` and :meth:`GrundfosPump.stop`.

        ``force`` sends it even if the pump says it is in that state already.
        """
        command = Command.START if running else Command.STOP
        if command not in self._pump.profile.controls.commands:
            raise NotSupported(f"{self._pump.profile.name}: {command.name} cannot be sent")
        self._need_permission("start" if running else "stop", command.name)
        wanted = OperationMode.AUTO if running else OperationMode.STOP
        async with self._lock:
            before = await self._pump.read_operation()
            if before.operation_mode == wanted and not force:
                return WriteResult(WriteOutcome.UNCHANGED, before, before)
            if not running:
                _require_ready(before)
            elif before.operation_mode not in (OperationMode.STOP, wanted):
                raise WriteRefused(
                    RefusalReason.OPERATION_MODE,
                    f"the pump is in operation mode {before.operation_mode}, not stopped",
                    operation=before,
                )

            async def change() -> WriteResult:
                await self._send_command(command)
                operation = await self._read_until(
                    self._pump.read_operation,
                    lambda op: op.operation_mode == wanted,
                    timeout=RUN_STATE_TIMEOUT,
                )
                if operation.operation_mode != wanted:
                    raise WriteFailed(
                        WriteOutcome.UNKNOWN,
                        f"sent {command.name}; the pump reports operation mode "
                        f"{operation.operation_mode}",
                        operation,
                    )
                # Not the setpoint: a stopped ALPHA2 GO reports 0 (measured), so any start would
                # differ.
                same_mode = operation.control_mode == before.control_mode
                outcome = WriteOutcome.APPLIED if same_mode else WriteOutcome.ADJUSTED
                return WriteResult(outcome, before, operation)

            limiters = await self._limiters_on(must_send=True)
            return await self._keep_limiters(limiters, change, stopping=not running)

    # -- before the write --------------------------------------------------------------------

    def _need_permission(self, name: str, what: str) -> None:
        if not getattr(self._permissions, name):
            raise WriteRefused(
                RefusalReason.NOT_PERMITTED, f"{what}: not allowed by this pump's write permissions"
            )

    def _mode_control(self, mode: ControlMode) -> tuple[ModeControl, float | None]:
        """Return how ``mode`` is written and its minimum; None only when it has no setpoint."""
        control = self._pump.profile.controls.modes.get(int(mode))
        if control is None:
            raise NotSupported(f"{self._pump.profile.name}: control mode {mode} cannot be written")
        if int(mode) not in self._permissions.modes:
            raise WriteRefused(
                RefusalReason.NOT_PERMITTED,
                f"control mode {mode}: not allowed by this pump's write permissions",
            )
        minimum = self._permissions.modes[int(mode)]
        if (control.setpoint is None) != (minimum is None):
            has = "no setpoint to hold to a minimum" if minimum is not None else "no minimum given"
            raise WriteRefused(RefusalReason.NOT_PERMITTED, f"control mode {mode} has {has}")
        return control, minimum

    async def _editable(self, spec: ObjectSpec) -> bytes:
        """Read an object about to be patched; refuse a layout that is not exactly the known one."""
        if spec.access is not Access.READ_WRITE or spec.verified is Verified.UNKNOWN:
            raise NotSupported(f"{spec.key} ({spec.ref}) is not known to be writable")
        reply = await self._pump.get_object(spec)
        if reply.header.version != spec.version or len(reply.data) != spec.min_size:
            raise WriteRefused(
                RefusalReason.UNEXPECTED_DATA,
                f"{spec.key}: version {reply.header.version}, {len(reply.data)} bytes; can only "
                f"write version {spec.version}, {spec.min_size} bytes",
            )
        return reply.data

    async def _mode_request(self, mode: ControlMode) -> tuple[ObjectSpec, bytes]:
        spec = self._pump.spec("control_mode_request")
        current = await self._editable(spec)
        data = encode_control_mode_request(mode)
        if current[:2] + current[3:] != data[:2] + data[3:]:
            raise WriteRefused(
                RefusalReason.UNEXPECTED_DATA,
                f"unexpected control-mode request {current.hex(' ')} on the pump",
            )
        return spec, data

    async def _read_flow_limiter(self, name: str) -> dict[str, float | int | bool | None] | None:
        """Read a limiter; None when the pump has no such object, so it can't be on."""
        spec = self._pump.spec(f"{name}_flow_limiter")
        try:
            return spec.decode((await self._pump.get_object(spec)).data)
        except NotSupported:
            return None

    async def _check_flow_limiters(self, flow: float) -> None:
        """Refuse a flow setpoint past a limiter that is on; the pump would not reach it."""
        if not self._pump.profile.controls.flow_limiters:
            return
        for name in ("max", "min"):
            limiter = await self._read_flow_limiter(name)
            if limiter is None or not limiter["enabled"]:
                continue
            limit = limiter["limit_m3s"]
            if limit is None or not math.isfinite(limit):
                raise WriteRefused(
                    RefusalReason.UNEXPECTED_DATA,
                    f"the {name} flow limiter is on without a usable limit",
                )
            slack = _LIMIT_TOLERANCE * limit
            if flow > limit + slack if name == "max" else flow < limit - slack:
                raise WriteRefused(
                    RefusalReason.PAST_FLOW_LIMITER,
                    f"flow setpoint {flow * SECONDS_PER_HOUR:.4g} m³/h is past the {name} flow "
                    f"limiter, on at {limit * SECONDS_PER_HOUR:.4g} m³/h",
                    value=flow,
                    low=limit if name == "min" else None,
                    high=limit if name == "max" else None,
                )

    # -- the write ---------------------------------------------------------------------------

    async def _send(self, spec: ObjectSpec, data: bytes) -> bool:
        """SET one object, once. True when acknowledged, False when the answer was lost."""
        if spec.type is None or spec.version is None:
            raise NotSupported(f"{spec.key} has no known type and version to write")
        apdu = objects.set_request(spec.ref, spec.type, spec.version, data)
        try:
            reply = await self._pump.transport.request(
                Telegram.request(apdu), expect=_is_acknowledgement
            )
            status = objects.parse_set_reply(reply.apdu, reply.raw)
        except NackError as err:
            raise WriteFailed(
                WriteOutcome.REJECTED, f"the pump refused the write to {spec.key}: {err}"
            ) from err
        except GrundfosError as err:
            _LOGGER.debug("No acknowledgement for %s (%s); reading it back", spec.key, err)
            return False
        if status != ObjectStatus.OK:
            raise WriteFailed(
                WriteOutcome.REJECTED, f"the pump refused the write to {spec.key}: status {status}"
            )
        return True

    async def _send_command(self, command: Command) -> bool:
        """Send a class-3 command, once. True when acknowledged, False when the answer was lost."""
        try:
            reply = await self._pump.transport.request(Telegram.request(classic.command(command)))
            classic.parse_command_reply(reply.apdu, reply.raw)
        except NackError as err:
            raise WriteFailed(
                WriteOutcome.REJECTED, f"the pump refused {command.name}: {err}"
            ) from err
        except GrundfosError as err:
            _LOGGER.debug("No acknowledgement for %s (%s); reading it back", command.name, err)
            return False
        return True

    # -- after the write ---------------------------------------------------------------------

    async def _read_until[T](
        self,
        read: Callable[[], Awaitable[T]],
        done: Callable[[T], bool],
        *,
        timeout: float | None = None,
    ) -> T:
        """Read until ``done`` or the deadline and return the last value; reconnect once."""
        now = asyncio.get_running_loop().time
        allowed = CONFIRM_TIMEOUT if timeout is None else timeout
        deadline = now() + allowed
        reconnected = False
        try:
            while True:
                try:
                    value = await read()
                except GrundfosConnectionError:
                    if reconnected:
                        raise
                    reconnected = True
                    await self._pump.transport.connect()
                    deadline = now() + allowed
                    continue
                except ProtocolError:
                    if now() >= deadline:
                        raise
                else:
                    if done(value) or now() >= deadline:
                        return value
                await asyncio.sleep(CONFIRM_INTERVAL)
        except GrundfosError as err:
            raise WriteFailed(
                WriteOutcome.UNKNOWN, f"the write was sent but could not be read back: {err}"
            ) from err

    async def _confirm_mode(self, mode: ControlMode, before: OperationState) -> OperationState:
        def done(op: OperationState) -> bool:
            return op.control_mode == mode and op.operation_mode == before.operation_mode

        operation = await self._read_until(self._pump.read_operation, done)
        if not done(operation):
            raise WriteFailed(
                WriteOutcome.UNKNOWN,
                f"asked for control mode {mode}; the pump reports control mode "
                f"{operation.control_mode}, operation mode {operation.operation_mode}",
                operation,
            )
        return operation

    async def _confirm_setpoint(
        self,
        mode: ControlMode,
        spec: ObjectSpec,
        previous: bytes,
        wanted: bytes,
        before: OperationState,
    ) -> WriteResult:
        target = objects.read_f32(wanted, 2)

        async def read() -> tuple[bytes, OperationState]:
            stored = (await self._pump.get_object(spec)).data
            return stored, await self._pump.read_operation()

        def runs_target(op: OperationState) -> bool:
            if op.setpoint is None or target is None:
                return False
            if mode in CURVE_MODES:
                return 0 < op.setpoint <= target * (1 + _SAME_SETPOINT)
            return math.isclose(op.setpoint, target, rel_tol=_SAME_SETPOINT)

        def right_mode(op: OperationState) -> bool:
            return op.control_mode == mode and op.operation_mode == before.operation_mode

        stored, operation = await self._read_until(
            read, lambda r: r[0] == wanted and right_mode(r[1]) and runs_target(r[1])
        )
        if right_mode(operation) and (stored == wanted or stored != previous):
            applied = stored == wanted and runs_target(operation)
            outcome = WriteOutcome.APPLIED if applied else WriteOutcome.ADJUSTED
            return WriteResult(outcome, before, operation, stored)
        mode_only = before.control_mode != mode and right_mode(operation)
        raise WriteFailed(
            WriteOutcome.PARTIAL if mode_only else WriteOutcome.UNKNOWN,
            f"asked for {target} in control mode {mode}; the pump holds "
            f"{objects.read_f32(stored, 2)} and reports control mode {operation.control_mode}, "
            f"operation mode {operation.operation_mode}",
            operation,
        )

    async def _confirm_object(
        self, spec: ObjectSpec, previous: bytes, wanted: bytes, *, flag: int
    ) -> WriteResult:
        """Confirm an object by itself; ``flag`` is the offset of its on/off byte."""

        async def read() -> bytes:
            return (await self._pump.get_object(spec)).data

        stored = await self._read_until(read, lambda data: data == wanted)
        if stored == wanted:
            return WriteResult(WriteOutcome.APPLIED, data=stored)
        if stored != previous and stored[flag] == wanted[flag]:
            return WriteResult(WriteOutcome.ADJUSTED, data=stored)
        raise WriteFailed(
            WriteOutcome.UNKNOWN,
            f"wrote {wanted.hex(' ')} to {spec.key}; it holds {stored.hex(' ')}",
        )


async def _finish(write: Coroutine[Any, Any, WriteResult]) -> WriteResult:
    """Run ``write`` to its end even when cancelled, then pass the cancellation on.

    Cut short between its two halves, it would leave the pump below its owner's minimum.
    """
    work = asyncio.ensure_future(write)
    cancelled: asyncio.CancelledError | None = None
    while not work.done():
        try:
            await asyncio.wait({work})
        except asyncio.CancelledError as err:
            cancelled = err
    if cancelled is None or work.cancelled():
        return work.result()
    if (failure := work.exception()) is not None:
        _LOGGER.warning("A cancelled write ended with %s: %s", type(failure).__name__, failure)
    # The caller sees only the cancellation, or the timeout it becomes: the failure is its cause.
    raise cancelled from failure


def _is_acknowledgement(reply: Telegram) -> bool:
    """Tell a SET's one-byte answer from a stray object reply of the same class."""
    apdu = reply.apdus[0]
    return apdu.ack != Ack.OK or len(apdu.data) == 1


def _require_ready(operation: OperationState, *, or_autonight: bool = False) -> None:
    """Refuse unless the pump runs normally under its own control.

    A write to a stopped pump might start it, and one made while something else is in charge
    (AutoNight, air venting, an external signal) cannot be confirmed from what the pump runs.
    """
    if operation.operation_mode != OperationMode.AUTO:
        raise WriteRefused(
            RefusalReason.OPERATION_MODE,
            f"the pump is in operation mode {operation.operation_mode}, not Auto",
            operation=operation,
        )
    allowed = {ControlSource.LOCAL, *([ControlSource.AUTONIGHT] if or_autonight else [])}
    if operation.control_source not in allowed:
        raise WriteRefused(
            RefusalReason.CONTROL_SOURCE,
            f"the pump is controlled by source {operation.control_source}",
            operation=operation,
        )


def _require_mode(operation: OperationState, *modes: int) -> None:
    if operation.control_mode not in modes:
        raise WriteRefused(
            RefusalReason.OTHER_CONTROL_MODE,
            f"the pump runs control mode {operation.control_mode} now",
            operation=operation,
        )


def _is_low(setpoint: float | None, minimum: float) -> bool:
    """Tell whether a setpoint is missing or below the minimum, by more than its own rounding."""
    return setpoint is None or not setpoint >= minimum * (1 - _LIMIT_TOLERANCE)


def _at_least(setpoint: float | None, minimum: float, what: str, *, stored: bool = False) -> float:
    """Return ``setpoint`` unless it is missing or below the owner's minimum."""
    if setpoint is None:
        raise WriteRefused(RefusalReason.UNEXPECTED_DATA, f"{what} can't be read", low=minimum)
    if _is_low(setpoint, minimum):
        raise WriteRefused(
            RefusalReason.STORED_BELOW_MINIMUM if stored else RefusalReason.BELOW_MINIMUM,
            f"{what} ({setpoint}) is below the minimum allowed, {minimum}",
            value=setpoint,
            low=minimum,
        )
    return setpoint


def _within(
    value: float | None, low: float | bool | None, high: float | bool | None, what: str
) -> float:
    """Return ``value`` if the pump allows it, or the limit it misses by a rounding error."""
    if low is None or high is None or low > high:
        raise WriteRefused(
            RefusalReason.NO_RANGE,
            f"the pump gave no usable range for this {what} ({low} to {high})",
            value=value,
        )
    if value is None:
        raise WriteRefused(RefusalReason.UNEXPECTED_DATA, f"the pump holds no usable {what}")
    if not math.isfinite(value):
        raise WriteRefused(
            RefusalReason.OUT_OF_RANGE,
            f"{value} is not a usable {what}",
            value=value,
            low=low,
            high=high,
        )
    slack = _LIMIT_TOLERANCE * max(abs(low), abs(high))
    if not low - slack <= value <= high + slack:
        raise WriteRefused(
            RefusalReason.OUT_OF_RANGE,
            f"{what} {value} is outside the pump's range {low} to {high}",
            value=value,
            low=low,
            high=high,
        )
    return min(max(value, float(low)), float(high))


def _check_limiter_order(
    limit: float, other: dict[str, float | int | bool | None], *, maximum: bool
) -> None:
    if not other["enabled"]:
        return
    other_limit = other["limit_m3s"]
    if other_limit is None:
        raise WriteRefused(
            RefusalReason.UNEXPECTED_DATA, "the other flow limiter is on without a usable limit"
        )
    if limit < other_limit if maximum else limit > other_limit:
        raise WriteRefused(
            RefusalReason.LIMITERS_CROSS,
            f"flow limit {limit} m³/s conflicts with the other limiter, on at {other_limit} m³/s",
            value=limit,
            low=other_limit if maximum else None,
            high=None if maximum else other_limit,
        )
