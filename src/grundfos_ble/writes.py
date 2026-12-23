"""Checked writes: read the pump's state and limits, send once, read back.

Every write follows the same rules, whatever the pump:

- the pump's :class:`~grundfos_ble.registry.base.Controls` must offer it;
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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Final

from grundfos_ble.exceptions import (
    GrundfosConnectionError,
    GrundfosError,
    NackError,
    NotSupported,
    ProtocolError,
    WriteFailed,
    WriteRefused,
)
from grundfos_ble.genibus import classic, objects
from grundfos_ble.genibus.apdu import Ack
from grundfos_ble.genibus.objects import ObjectStatus
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.registry.alpha2go import (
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
CONFIRM_INTERVAL: Final = 0.5
"""Seconds between two readings while waiting for a write to show."""
_LIMIT_TOLERANCE: Final = 1e-5
"""Relative slack for unit conversion: a value this close outside a limit becomes the limit."""
_SAME_SETPOINT: Final = 1e-4
"""Relative difference below which the running setpoint counts as the requested one."""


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
    """Runs one write at a time on a pump. :class:`GrundfosPump` owns the on/off guards."""

    def __init__(self, pump: GrundfosPump) -> None:
        self._pump = pump
        self._lock = asyncio.Lock()

    async def set_control_mode(
        self, mode: ControlMode, *, minimum: float | None, force: bool
    ) -> WriteResult:
        """Change the control mode; see :meth:`GrundfosPump.set_control_mode`."""
        control = self._mode_control(mode)
        async with self._lock:
            before = await self._pump.read_operation()
            if minimum is not None:
                await self._check_stored_setpoint(control, mode, minimum)
            if control.flow_setpoint and control.setpoint is not None:
                stored = (await self._pump.get_object(control.setpoint)).data
                await self._check_flow_limiters(objects.read_f32(stored, 2))
            if before.control_mode == mode and not force:
                return WriteResult(WriteOutcome.UNCHANGED, before, before)
            _require_ready(before)
            spec, data = await self._mode_request(mode)
            await self._send(spec, data)
            operation = await self._confirm_mode(mode, before)
            return WriteResult(WriteOutcome.APPLIED, before, operation, data)

    async def set_setpoint(self, mode: ControlMode, value: float, *, force: bool) -> WriteResult:
        """Write a mode's setpoint; see :meth:`GrundfosPump.set_setpoint`."""
        control = self._mode_control(mode)
        if control.setpoint is None or control.limits is None:
            raise NotSupported(f"control mode {mode} has no setpoint this library can write")
        async with self._lock:
            before = await self._pump.read_operation()
            limits = control.limits.decode((await self._pump.get_object(control.limits)).data)
            target = _within(value, limits["min"], limits["max"], "setpoint")
            if control.flow_setpoint:
                await self._check_flow_limiters(target)
            current = await self._editable(control.setpoint)
            data = encode_user_setpoint(current, target)
            was_running = before.control_mode == mode
            if data == current and was_running and not force:
                return WriteResult(WriteOutcome.UNCHANGED, before, before, current)
            _require_ready(before)

            if self._pump.profile.controls.mode_with_setpoint or not was_running:
                request, request_data = await self._mode_request(mode)
                if not await self._send(request, request_data):
                    # Not repeated: go on only once the pump itself says it runs this mode.
                    await self._confirm_mode(mode, before)
            try:
                await self._send(control.setpoint, data)
            except WriteFailed as err:
                if was_running:
                    raise
                raise WriteFailed(
                    WriteOutcome.PARTIAL,
                    f"the control mode changed to {mode} but the pump refused the setpoint",
                ) from err
            return await self._confirm_setpoint(mode, control.setpoint, current, data, before)

    async def set_flow_limiter(
        self, *, maximum: bool, enabled: bool, limit_m3h: float | None
    ) -> WriteResult:
        """Write a flow limiter; see :meth:`GrundfosPump.set_flow_limiter`."""
        if not self._pump.profile.controls.flow_limiters:
            raise NotSupported(f"{self._pump.profile.name}: flow limiters cannot be written")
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
                    raise WriteRefused(f"the pump sent another limiter's range for {spec.key}")
                limit = _within(limit, allowed["lower_m3s"], allowed["upper_m3s"], "flow limit")
            data = encode_flow_limiter(current, enabled, None if wanted is None else limit)
            if data == current:
                return WriteResult(WriteOutcome.UNCHANGED, data=current)
            if enabled and limit is not None:
                other_spec = self._pump.spec(f"{other_name}_flow_limiter")
                other = other_spec.decode((await self._pump.get_object(other_spec)).data)
                _check_limiter_order(limit, other, maximum=maximum)
            await self._send(spec, data)
            return await self._confirm_object(spec, current, data, flag=1)

    async def set_autonight(self, enabled: bool) -> WriteResult:
        """Switch AutoNight; see :meth:`GrundfosPump.set_autonight`."""
        if not self._pump.profile.controls.autonight:
            raise NotSupported(f"{self._pump.profile.name}: AutoNight cannot be written")
        spec = self._pump.spec("autonight")
        async with self._lock:
            current = await self._editable(spec)
            data = bytes((int(enabled),))
            if data == current:
                return WriteResult(WriteOutcome.UNCHANGED, data=current)
            await self._send(spec, data)
            return await self._confirm_object(spec, current, data, flag=0)

    async def set_running(self, running: bool) -> WriteResult:
        """Start or stop the pump; see :meth:`GrundfosPump.start` and :meth:`GrundfosPump.stop`."""
        command = Command.START if running else Command.STOP
        if command not in self._pump.profile.controls.commands:
            raise NotSupported(f"{self._pump.profile.name}: {command.name} cannot be sent")
        wanted = OperationMode.AUTO if running else OperationMode.STOP
        async with self._lock:
            before = await self._pump.read_operation()
            if before.operation_mode == wanted:
                return WriteResult(WriteOutcome.UNCHANGED, before, before)
            if not running:
                _require_ready(before)
            elif before.operation_mode != OperationMode.STOP:
                raise WriteRefused(
                    f"the pump is in operation mode {before.operation_mode}, not stopped"
                )
            await self._send_command(command)
            operation = await self._read_until(
                self._pump.read_operation,
                lambda op: op.operation_mode == wanted,
                timeout=RUN_STATE_TIMEOUT,
            )
        if operation.operation_mode != wanted:
            raise WriteFailed(
                WriteOutcome.UNKNOWN,
                f"sent {command.name}; the pump reports operation mode {operation.operation_mode}",
                operation,
            )
        # Not the setpoint: a stopped ALPHA2 GO reports 0 (measured), so any start would differ.
        same_mode = operation.control_mode == before.control_mode
        outcome = WriteOutcome.APPLIED if same_mode else WriteOutcome.ADJUSTED
        return WriteResult(outcome, before, operation)

    # -- before the write --------------------------------------------------------------------

    def _mode_control(self, mode: ControlMode) -> ModeControl:
        control = self._pump.profile.controls.modes.get(int(mode))
        if control is None:
            raise NotSupported(f"{self._pump.profile.name}: control mode {mode} cannot be written")
        return control

    async def _editable(self, spec: ObjectSpec) -> bytes:
        """Read an object about to be patched; refuse a layout that is not exactly the known one."""
        if spec.access is not Access.READ_WRITE or spec.verified is Verified.UNKNOWN:
            raise NotSupported(f"{spec.key} ({spec.ref}) is not known to be writable")
        reply = await self._pump.get_object(spec)
        if reply.header.version != spec.version or len(reply.data) != spec.min_size:
            raise WriteRefused(
                f"{spec.key}: version {reply.header.version}, {len(reply.data)} bytes; can only "
                f"write version {spec.version}, {spec.min_size} bytes"
            )
        return reply.data

    async def _mode_request(self, mode: ControlMode) -> tuple[ObjectSpec, bytes]:
        spec = self._pump.spec("control_mode_request")
        current = await self._editable(spec)
        data = encode_control_mode_request(mode)
        if current[:2] + current[3:] != data[:2] + data[3:]:
            raise WriteRefused(f"unexpected control-mode request {current.hex(' ')} on the pump")
        return spec, data

    async def _check_stored_setpoint(
        self, control: ModeControl, mode: ControlMode, minimum: float
    ) -> None:
        if not math.isfinite(minimum):
            raise WriteRefused(f"{minimum} is not a usable minimum")
        if control.setpoint is None:
            raise WriteRefused(f"control mode {mode} has no setpoint to hold to a minimum")
        data = (await self._pump.get_object(control.setpoint)).data
        stored = objects.read_f32(data, 2)
        if stored is None or stored < minimum * (1 - _LIMIT_TOLERANCE):
            raise WriteRefused(
                f"control mode {mode} would run at its stored setpoint {stored}, below {minimum}"
            )

    async def _check_flow_limiters(self, flow: float | None) -> None:
        """Refuse a flow setpoint past a limiter that is on; the pump would not reach it."""
        if not self._pump.profile.controls.flow_limiters:
            return
        if flow is None:
            raise WriteRefused("the pump has no stored flow setpoint to hold to its limiters")
        for name in ("max", "min"):
            spec = self._pump.spec(f"{name}_flow_limiter")
            limiter = spec.decode((await self._pump.get_object(spec)).data)
            if not limiter["enabled"]:
                continue
            limit = limiter["limit_m3s"]
            if limit is None or not math.isfinite(limit):
                raise WriteRefused(f"the {name} flow limiter is on without a usable limit")
            slack = _LIMIT_TOLERANCE * limit
            if flow > limit + slack if name == "max" else flow < limit - slack:
                raise WriteRefused(
                    f"flow setpoint {flow * SECONDS_PER_HOUR:.4g} m³/h is past the {name} flow "
                    f"limiter, on at {limit * SECONDS_PER_HOUR:.4g} m³/h"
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
            return (
                op.setpoint is not None
                and target is not None
                and math.isclose(op.setpoint, target, rel_tol=_SAME_SETPOINT)
            )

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


def _is_acknowledgement(reply: Telegram) -> bool:
    """Tell a SET's one-byte answer from a stray object reply of the same class."""
    apdu = reply.apdus[0]
    return apdu.ack != Ack.OK or len(apdu.data) == 1


def _require_ready(operation: OperationState) -> None:
    """Refuse unless the pump runs normally under its own control.

    A write to a stopped pump might start it, and one made while something else is in charge
    (AutoNight, air venting, an external signal) cannot be confirmed from what the pump runs.
    """
    if operation.operation_mode != OperationMode.AUTO:
        raise WriteRefused(f"the pump is in operation mode {operation.operation_mode}, not Auto")
    if operation.control_source != ControlSource.LOCAL:
        raise WriteRefused(f"the pump is controlled by source {operation.control_source}")


def _within(
    value: float | None, low: float | bool | None, high: float | bool | None, what: str
) -> float:
    """Return ``value`` if the pump allows it, or the limit it misses by a rounding error."""
    if low is None or high is None or low > high:
        raise WriteRefused(f"the pump gave no usable range for this {what} ({low} to {high})")
    if value is None or not math.isfinite(value):
        raise WriteRefused(f"{value} is not a usable {what}")
    slack = _LIMIT_TOLERANCE * max(abs(low), abs(high))
    if not low - slack <= value <= high + slack:
        raise WriteRefused(f"{what} {value} is outside the pump's range {low} to {high}")
    return min(max(value, float(low)), float(high))


def _check_limiter_order(
    limit: float, other: dict[str, float | int | bool | None], *, maximum: bool
) -> None:
    if not other["enabled"]:
        return
    other_limit = other["limit_m3s"]
    if other_limit is None or (limit < other_limit if maximum else limit > other_limit):
        raise WriteRefused(
            f"flow limit {limit} m³/s conflicts with the other limiter, on at {other_limit} m³/s"
        )
