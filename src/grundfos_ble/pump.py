"""High-level pump model: typed reads, capability probing and checked writes."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

from grundfos_ble.exceptions import (
    GrundfosConnectionError,
    NackError,
    NotSupported,
    ObjectError,
    ProtocolError,
    RefusalReason,
    WriteRefused,
)
from grundfos_ble.genibus import classic, objects
from grundfos_ble.genibus.apdu import Ack, Apdu, DataClass
from grundfos_ble.genibus.objects import OBJECT_HEADER_SIZE, ObjectReply, ObjectStatus
from grundfos_ble.genibus.telegram import Telegram
from grundfos_ble.registry import alpha2go
from grundfos_ble.registry.alpha2go import (
    ALPHA2_GO,
    PA_PER_METRE,
    SECONDS_PER_HOUR,
    ControlMode,
    IdentityId,
    StringId,
)
from grundfos_ble.registry.base import ObjectSpec, Profile
from grundfos_ble.transport import Transport
from grundfos_ble.writes import PumpWriter, WritePermissions, WriteResult

_LOGGER = logging.getLogger(__name__)

ABSENT_OBJECT_STATUSES: Final = frozenset({int(ObjectStatus.OPERATION_FAILED)})
"""Object statuses that mean the pump has no such object.

An ALPHA HWR answers an unknown object with the APDU head ``0A 81`` (ACK 2, "unknown data
item", one data byte naming the item); that is a :class:`NackError`, handled as
:class:`NotSupported` by the ACK, not an object status."""


# --- Results ------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Identity:
    """Who the pump says it is. None = the pump reported the value as not available (255)."""

    family: int | None
    type: int | None
    version: int | None
    product_name: str | None = None
    product_number: str | None = None
    serial_number: str | None = None
    production_code: str | None = None
    unit_name: str | None = None
    model: str | None = None
    software_version: str | None = None
    ble_software_version: str | None = None

    @property
    def profile(self) -> Profile | None:
        """The profile this library has for the pump, if any."""
        if self.family is None or self.type is None:
            return None
        return alpha2go.profile_for(self.family, self.type)


@dataclass(frozen=True, slots=True)
class Measurements:
    """Process and motor values from one poll. None = not provided by the pump."""

    flow_m3h: float | None
    head_m: float | None
    differential_pressure_pa: float | None
    media_temperature_c: float | None
    differential_temperature_k: float | None
    kv: float | None
    grid_voltage_v: float | None
    dc_link_voltage_v: float | None
    current_a: float | None
    power_w: float | None
    dc_power_w: float | None
    """Motor-state offset 16; probably the power the GO app shows. Meaning unconfirmed."""
    speed_rpm: float | None
    electronics_temperature_c: float | None
    raw_process_values: bytes = field(repr=False, default=b"")
    raw_motor_state: bytes = field(repr=False, default=b"")


@dataclass(frozen=True, slots=True)
class OperationState:
    """Realised operation (object 86/8) or a request object of the same layout."""

    control_source: int
    operation_mode: int
    control_mode: int
    setpoint: float | None
    """Wire units: Pa for pressure modes, rpm for constant curve, m³/s for constant flow.

    In proportional pressure this is where the pump is on its curve now, so it moves with the flow;
    :meth:`GrundfosPump.read_user_setpoint` gives the setpoint that was chosen."""

    @property
    def setpoint_display(self) -> tuple[float, str] | None:
        """Setpoint in display units with its unit symbol (m, rpm, m³/h)."""
        if self.setpoint is None:
            return None
        return alpha2go.setpoint_display(self.control_mode, self.setpoint)


@dataclass(frozen=True, slots=True)
class FactoryLimits:
    """Factory default and range of a mode's setpoint (object type 301), wire units."""

    default: float | None
    min: float | None
    max: float | None
    resulting_min: float | None


@dataclass(frozen=True, slots=True)
class UserSetpoint:
    """A mode's user setpoint object (type 302), wire units."""

    feedback_id: int
    setpoint: float | None
    kp: float | None
    ti: float | None
    td: float | None
    raw: bytes = field(repr=False, default=b"")


@dataclass(frozen=True, slots=True)
class FlowLimiter:
    """One flow limiter (object type 895)."""

    limiter_id: int
    enabled: bool
    limit_m3h: float | None
    raw: bytes = field(repr=False, default=b"")


@dataclass(frozen=True, slots=True)
class Faults:
    """Active alarm and warning codes."""

    alarms: tuple[int, ...]
    warnings: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Statistics:
    """Operating statistics, cumulative since commissioning (object 93/1)."""

    start_count: int | None
    starts_last_hour: int | None
    starts_last_24h: int | None
    operating_time_s: int | None
    running_time_24h_s: int | None = None
    last_cycle_s: int | None = None
    power_ups: int | None = None
    power_on_time_s: int | None = None
    raw: bytes = field(repr=False, default=b"")


@dataclass(frozen=True, slots=True)
class Temperatures:
    """Media, PCB and ambient temperatures (object 93/300)."""

    media_c: float | None
    pcb_c: float | None
    ambient_c: float | None


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Which optional objects the pump answered, with the raw frames for the record.

    Every probed object lands in exactly one of ``supported``, ``denied`` (the pump said it has
    no such object: a NACK or object status 4) and ``unknown`` (no usable answer: silence, a
    lost link, a CRC error, an unexpected layout). An unknown object may well be supported, so
    callers should keep what they knew about it.
    """

    supported: frozenset[str]
    frames: dict[str, bytes]
    """Raw reply frame per object key, including the failures' frames when a reply came."""
    errors: dict[str, str]
    """Why each object that is not supported was judged so."""
    denied: frozenset[str] = frozenset()
    unknown: frozenset[str] = frozenset()


# --- Pump ---------------------------------------------------------------------------------------


class GrundfosPump:
    """Typed access to one pump over a :class:`~grundfos_ble.transport.Transport`.

    Without a ``profile`` it is read as an ALPHA2 GO until :meth:`read_identity` says what it is,
    and not written to before that.
    """

    def __init__(
        self,
        transport: Transport,
        profile: Profile | None = None,
        *,
        permissions: WritePermissions | None = None,
    ) -> None:
        self._transport = transport
        self.profile = profile or ALPHA2_GO
        self._identified = profile is not None
        self._permissions = permissions or WritePermissions()
        self._writer = PumpWriter(self, self._permissions)

    @property
    def permissions(self) -> WritePermissions:
        """What this pump was created to allow; fixed for its lifetime.

        Writes also need a pump this release writes to
        (:attr:`~grundfos_ble.registry.base.Profile.writes_enabled`, and
        :attr:`~grundfos_ble.registry.base.Profile.start_stop_enabled` to start and stop it).
        """
        return self._permissions

    @property
    def transport(self) -> Transport:
        """The transport in use."""
        return self._transport

    def spec(self, key: str) -> ObjectSpec:
        """Return this pump's object ``key`` as its profile defines it.

        Raises :class:`NotSupported` when the profile has no such object (an ALPHA3 has no
        temperatures object, for example), without asking the pump.
        """
        try:
            return self.profile.objects[key]
        except KeyError:
            raise NotSupported(f"{self.profile.name} has no {key} object") from None

    # -- low level ---------------------------------------------------------------------------

    async def _request(
        self, *apdus: Apdu, expect: Callable[[Telegram], bool] | None = None
    ) -> Telegram:
        return await self._transport.request(Telegram.request(*apdus), expect=expect)

    async def get_object(self, spec: ObjectSpec) -> ObjectReply:
        """GET one object and validate it against ``spec``.

        Raises :class:`NotSupported` when the pump says it has no such object, and
        :class:`~grundfos_ble.exceptions.ObjectVersionError` when it answers with a version
        this library has no layout for.
        """
        reply = await self._request(objects.get_request(spec.ref), expect=_answers(spec))
        raw = reply.raw
        try:
            replies = objects.parse_get_reply(reply.apdu, raw)
        except NackError as err:
            if err.ack in (Ack.ID_UNKNOWN, Ack.CLASS_UNKNOWN):
                raise NotSupported(f"{spec.key} ({spec.ref}): {err}") from err
            raise
        try:
            return _check_object(replies, spec, raw)
        except ObjectError as err:
            if err.status in ABSENT_OBJECT_STATUSES:
                raise NotSupported(f"{spec.key} ({spec.ref}): status {err.status}") from err
            raise

    async def read_string(self, string_id: int) -> str | None:
        """Read a class-7 string; None if the pump rejects the ID."""
        reply = await self._request(classic.get_request(DataClass.ASCII_STRINGS, (string_id,)))
        try:
            return classic.parse_string_reply(reply.apdu, reply.raw)
        except NackError:
            return None

    # -- reads -------------------------------------------------------------------------------

    async def read_identity(self, *, strings: bool = True) -> Identity:
        """Read family/type/version and, optionally, the identifying strings.

        A pump this library has a profile for is read with that profile from then on.
        """
        ids: Sequence[int] = (IdentityId.UNIT_FAMILY, IdentityId.UNIT_TYPE, IdentityId.UNIT_VERSION)
        reply = await self._request(classic.get_request(DataClass.MEASURED_DATA, ids))
        values = classic.parse_get_reply(reply.apdu, DataClass.MEASURED_DATA, ids, reply.raw)
        identity = Identity(
            family=_available(values[IdentityId.UNIT_FAMILY]),
            type=_available(values[IdentityId.UNIT_TYPE]),
            version=_available(values[IdentityId.UNIT_VERSION]),
        )
        if identity.profile is not None:
            self.profile = identity.profile
        self._identified = identity.profile is not None
        if not strings:
            return identity
        return Identity(
            family=identity.family,
            type=identity.type,
            version=identity.version,
            product_name=await self.read_string(StringId.PRODUCT_NAME),
            product_number=await self.read_string(StringId.PRODUCT_NUMBER),
            serial_number=await self.read_string(StringId.SERIAL_NUMBER),
            production_code=await self.read_string(StringId.PRODUCTION_CODE),
            unit_name=await self.read_string(StringId.UNIT_NAME),
            model=await self.read_string(StringId.MODEL),
            software_version=await self.read_string(StringId.SOFTWARE_VERSION),
            ble_software_version=await self.read_string(StringId.BLE_SOFTWARE_VERSION),
        )

    async def read_measurements(self) -> Measurements:
        """Read the process-values and motor-state objects."""
        process = await self.get_object(self.spec("process_values"))
        motor = await self.get_object(self.spec("motor_state"))
        return decode_measurements(process.data, motor.data, self.profile)

    async def read_operation(self) -> OperationState:
        """Read the realised operation (control source, modes, setpoint)."""
        reply = await self.get_object(self.spec("operation"))
        return decode_operation(reply.data)

    async def read_factory_limits(self, mode: ControlMode) -> FactoryLimits:
        """Read the factory limits of ``mode``'s setpoint."""
        spec = self._spec_for_mode(alpha2go.FACTORY_LIMITS, mode)
        values = spec.decode((await self.get_object(spec)).data)
        return FactoryLimits(
            default=_f(values["default"]),
            min=_f(values["min"]),
            max=_f(values["max"]),
            resulting_min=_f(values["resulting_min"]),
        )

    async def read_user_setpoint(self, mode: ControlMode) -> UserSetpoint:
        """Read ``mode``'s user setpoint object."""
        spec = self._spec_for_mode(alpha2go.USER_SETPOINTS, mode)
        reply = await self.get_object(spec)
        return decode_user_setpoint(reply.data)

    async def read_panel_setting(self) -> int:
        """Read the panel's selected setting (``PanelSetting`` value)."""
        reply = await self.get_object(self.spec("panel_setting"))
        return reply.data[0]

    async def read_flow_limiters(self) -> tuple[FlowLimiter, FlowLimiter]:
        """Read the maximum and minimum flow limiters."""
        maximum = await self.get_object(self.spec("max_flow_limiter"))
        minimum = await self.get_object(self.spec("min_flow_limiter"))
        return decode_flow_limiter(maximum.data), decode_flow_limiter(minimum.data)

    async def read_autonight(self) -> bool:
        """Read whether AutoNight is enabled."""
        spec = self.spec("autonight")
        reply = await self.get_object(spec)
        return bool(_required(spec.decode(reply.data), "enabled", reply.data))

    async def read_faults(self) -> Faults:
        """Read active alarms and warnings (answered on an ALPHA2 GO, never with a fault active)."""
        alarms = await self.get_object(self.spec("alarms"))
        warnings = await self.get_object(self.spec("warnings"))
        return Faults(decode_fault_array(alarms.data), decode_fault_array(warnings.data))

    async def read_statistics(self) -> Statistics:
        """Read operating statistics, cumulative since commissioning."""
        reply = await self.get_object(self.spec("statistics"))
        return decode_statistics(reply.data)

    async def read_temperatures(self) -> Temperatures:
        """Read media/PCB/ambient temperatures (answered on an ALPHA2 GO)."""
        spec = self.spec("temperatures")
        values = spec.decode((await self.get_object(spec)).data)
        return Temperatures(_f(values["media_c"]), _f(values["pcb_c"]), _f(values["ambient_c"]))

    async def read_energy_kwh(self) -> float | None:
        """Read lifetime energy in kWh (answered on an ALPHA2 GO)."""
        spec = self.spec("energy")
        values = spec.decode((await self.get_object(spec)).data)
        joules = _f(values["energy_j"])
        return None if joules is None else joules / 3_600_000.0

    def _spec_for_mode(self, table: dict[ControlMode, ObjectSpec], mode: ControlMode) -> ObjectSpec:
        try:
            key = table[ControlMode(mode)].key
        except (KeyError, ValueError) as err:
            raise NotSupported(f"no setpoint object known for control mode {mode}") from err
        return self.spec(key)

    def optional_objects(self) -> tuple[ObjectSpec, ...]:
        """Return the optional objects this pump's profile has, as the profile defines them.

        These are the keys of :data:`~grundfos_ble.registry.alpha2go.OPTIONAL_OBJECTS`.
        """
        objects = self.profile.objects
        return tuple(objects[s.key] for s in alpha2go.OPTIONAL_OBJECTS if s.key in objects)

    async def probe_capabilities(self, specs: Iterable[ObjectSpec] | None = None) -> ProbeResult:
        """Try each optional object once and record which ones this pump answers.

        ``specs`` defaults to :meth:`optional_objects`.

        An object that reports busy is tried once more before it is judged. An object the pump
        does not answer (or answers on a link that then fails) is recorded as unknown, the link
        is brought up again and the probe goes on; if it cannot be, the rest are unknown too.
        So one silent object never costs the caller the whole probe, or a new bond.
        """
        supported: set[str] = set()
        denied: set[str] = set()
        unknown: set[str] = set()
        frames: dict[str, bytes] = {}
        errors: dict[str, str] = {}
        remaining = list(self.optional_objects() if specs is None else specs)
        while remaining:
            spec = remaining.pop(0)
            for final_try in (False, True):
                outcome = await self._probe_one(spec, frames)
                busy = isinstance(outcome, ObjectError) and outcome.status == ObjectStatus.BUSY
                if not busy or final_try:
                    break
            if outcome is None:
                supported.add(spec.key)
                continue
            errors[spec.key] = f"{type(outcome).__name__}: {outcome}"
            if _denies(outcome):
                denied.add(spec.key)
                continue
            unknown.add(spec.key)
            if isinstance(outcome, GrundfosConnectionError) and remaining:
                try:
                    await self._transport.connect()
                except GrundfosConnectionError as err:
                    for rest in remaining:
                        unknown.add(rest.key)
                        errors[rest.key] = f"not probed: {type(err).__name__}: {err}"
                    break
        return ProbeResult(
            frozenset(supported), frames, errors, frozenset(denied), frozenset(unknown)
        )

    async def _probe_one(
        self, spec: ObjectSpec, frames: dict[str, bytes]
    ) -> ProtocolError | GrundfosConnectionError | None:
        try:
            reply = await self._request(objects.get_request(spec.ref), expect=_answers(spec))
            if reply.raw is not None:
                frames[spec.key] = reply.raw
            _check_object(objects.parse_get_reply(reply.apdu, reply.raw), spec, reply.raw)
        except (ProtocolError, GrundfosConnectionError) as err:
            return err
        return None

    # -- writes ---------------------------------------------------

    def _need_identity(self) -> None:
        if not self._identified:
            raise WriteRefused(
                RefusalReason.NOT_IDENTIFIED,
                "which pump this is isn't known; call read_identity() first",
            )

    def _refuse_writes(self) -> None:
        self._need_identity()
        if not self.profile.writes_enabled:
            raise NotSupported(f"writing to an {self.profile.name} is not enabled in this release")

    def _refuse_start_stop(self) -> None:
        self._need_identity()
        if not self.profile.start_stop_enabled:
            raise NotSupported(
                f"starting and stopping an {self.profile.name} is not enabled in this release"
            )

    async def set_control_mode(self, mode: ControlMode, *, force: bool = False) -> WriteResult:
        """Change the control mode and confirm it.

        The pump then runs ``mode`` at the setpoint it has stored for it, and the change is
        refused when that is below the minimum in :attr:`permissions`. Constant flow is refused
        when its stored setpoint is past a flow limiter that is on. ``force`` sends the
        write even when the pump already runs ``mode``.

        A flow limiter that is on is watched for two seconds afterwards. If the change switches it
        off, as an ALPHA HWR did, it is switched on again, and a cancellation waits for that. This
        needs no permission. The result's ``limiters_restored`` names it, and
        ``flow_limiter_may_be_off`` of :class:`WriteFailed` says that it may have been lost.

        Raises :class:`WriteRefused` when nothing was sent and :class:`WriteFailed` otherwise.
        """
        self._refuse_writes()
        return await self._writer.set_control_mode(mode, force=force)

    async def set_setpoint(
        self,
        mode: ControlMode,
        value: float,
        *,
        force: bool = False,
        only_if_running: bool = False,
    ) -> WriteResult:
        """Write ``mode``'s setpoint, in wire units, and confirm it.

        This also selects ``mode`` if the pump runs another one; the pump then runs at the
        mode's old setpoint for the moment between the two writes. ``value`` must be inside the
        range the pump reports, at or above the mode's minimum in :attr:`permissions`, and a
        constant-flow setpoint inside the flow limiters that are
        on. In the other modes a limiter can't be compared with the setpoint; the pump applies it
        by itself. ``force`` sends the write even when nothing would change. Flow limiters that
        are on stay on, as with :meth:`set_control_mode`.

        ``only_if_running`` refuses the write when the pump runs another mode, instead of selecting
        ``mode``. Use it when your idea of the running mode may be old: someone may have chosen
        another one on the panel. The pump is asked again just before the write.

        Raises :class:`WriteRefused` when nothing was sent and :class:`WriteFailed` otherwise,
        whose ``outcome`` tells a changed mode with an unchanged setpoint (PARTIAL). If the mode
        would be left running below its minimum, the pump goes back to the mode it ran before,
        and a cancellation waits for that: this can take some seconds.
        """
        self._refuse_writes()
        return await self._writer.set_setpoint(
            mode, value, force=force, only_if_running=only_if_running
        )

    async def set_flow_limiter(
        self, *, maximum: bool, enabled: bool, limit_m3h: float | None = None
    ) -> WriteResult:
        """Switch a flow limiter and optionally set its limit.

        The limit that will apply, new or stored, must be inside the pump's range for that
        limiter and must not cross the other limiter when that one is on.
        """
        self._refuse_writes()
        return await self._writer.set_flow_limiter(
            maximum=maximum, enabled=enabled, limit_m3h=limit_m3h
        )

    async def set_autonight(self, enabled: bool) -> WriteResult:
        """Switch AutoNight and confirm it."""
        self._refuse_writes()
        return await self._writer.set_autonight(enabled)

    async def start(self, *, force: bool = False) -> WriteResult:
        """Start a stopped pump and confirm it.

        A pump that says it runs is sent nothing unless you use ``force``: do that when its motor
        stands still all the same.

        Allowed whoever stopped it. ADJUSTED means it runs, but in another control mode than it
        reported while stopped. A stopped pump reports a setpoint of 0, so check
        ``operation.setpoint`` to see what it runs at.
        """
        self._refuse_start_stop()
        return await self._writer.set_running(True, force=force)

    async def stop(self) -> WriteResult:
        """Stop the pump and confirm it.

        The pump stays stopped until :meth:`start` or its panel starts it, even after a power
        cut (both measured on one ALPHA2 GO). Don't use this where something else powers the
        pump when circulation is needed: it would have power and not turn. Refused unless the
        pump runs normally under its own control.
        """
        self._refuse_start_stop()
        return await self._writer.set_running(False)


# --- Decoders (pure functions, unit-tested against recorded frames) ----------------


def _electronics_temperature(motor: bytes, value: float | int | bool | None) -> float | None:
    """Return 87/69 @32, or None when the pump leaves it at zero bytes (the ALPHA HWR does)."""
    if motor[32:36] == bytes(4):
        return None
    return _f(value)


def _f(value: float | int | bool | None) -> float | None:
    return None if value is None else float(value)


def _available(value: int) -> int | None:
    """Return a one-byte class-2 value, or None for 255 ("not available")."""
    return None if value == classic.VALUE_NOT_AVAILABLE else value


def _required(values: dict[str, float | int | bool | None], key: str, data: bytes) -> int:
    """Return an integer field a decoded object must have; a missing byte is an error."""
    value = values[key]
    if value is None:
        raise ProtocolError(f"object data too short for {key}: {data.hex(' ')}", data)
    return int(value)


def _denies(outcome: BaseException) -> bool:
    """Return True when the pump positively said it has no such object."""
    return isinstance(outcome, NackError) or (
        isinstance(outcome, ObjectError) and outcome.status in ABSENT_OBJECT_STATUSES
    )


def _answers(spec: ObjectSpec) -> Callable[[Telegram], bool]:
    """Return a check that a reply has the shape of ``spec``'s answer.

    Used to tell the reply from a stray frame: a class-10 reply names the object's type, not
    its id, so sibling objects of one type (alarms and warnings, the two limiters) look alike
    unless their data says otherwise (``spec.leading``). Statuses and NACKs always match; the
    version is checked afterwards so that a new version is reported, not waited out.
    """

    def check(reply: Telegram) -> bool:
        apdu = reply.apdus[0]
        if apdu.ack != Ack.OK or not apdu.data or apdu.data[0] != ObjectStatus.OK:
            return True
        if len(apdu.data) < OBJECT_HEADER_SIZE:
            return False
        if spec.type is not None and int.from_bytes(apdu.data[1:3], "big") != spec.type:
            return False
        data = apdu.data[OBJECT_HEADER_SIZE:]
        return data[: len(spec.leading)] == spec.leading

    return check


def _check_object(
    replies: Sequence[ObjectReply], spec: ObjectSpec, raw: bytes | None
) -> ObjectReply:
    """Return the object a GET for ``spec`` answered, checking status, type, version and size."""
    if spec.type is not None:
        reply = objects.expect_object(
            replies,
            spec.type,
            min_size=spec.min_size,
            version=spec.version,
            compatible=spec.compatible_versions,
            raw=raw,
        )
    else:
        reply = _first_ok(replies, spec, raw)
    if not reply.data.startswith(spec.leading):
        raise ProtocolError(
            f"{spec.key}: data starts {reply.data[:4].hex(' ')}, expected {spec.leading.hex(' ')}",
            raw,
        )
    return reply


def _first_ok(replies: Sequence[ObjectReply], spec: ObjectSpec, raw: bytes | None) -> ObjectReply:
    for reply in replies:
        if not reply.ok:
            raise ObjectError(reply.header.status, raw)
        if len(reply.data) < spec.min_size:
            raise ProtocolError(f"{spec.key}: {len(reply.data)} bytes, need {spec.min_size}", raw)
        return reply
    raise ProtocolError(f"{spec.key}: reply carried no object", raw)


def decode_measurements(process: bytes, motor: bytes, profile: Profile = ALPHA2_GO) -> Measurements:
    """Build :class:`Measurements` from the two objects' data, laid out as ``profile`` says.

    A value the profile's layout does not have (an ALPHA3 has no m³/h or metre column) is
    derived from the one it has, or left as None.
    """
    p = profile.objects["process_values"].decode(process)
    m = profile.objects["motor_state"].decode(motor)
    flow_m3h = _f(p.get("flow_m3h"))
    if flow_m3h is None and (flow_m3s := _f(p.get("flow_m3s"))) is not None:
        flow_m3h = flow_m3s * SECONDS_PER_HOUR
    head_m = _f(p.get("head_m"))
    if head_m is None and (dp := _f(p.get("differential_pressure_pa"))) is not None:
        head_m = dp / PA_PER_METRE
    return Measurements(
        flow_m3h=flow_m3h,
        head_m=head_m,
        differential_pressure_pa=_f(p.get("differential_pressure_pa")),
        media_temperature_c=_f(p.get("media_temperature_c")),
        differential_temperature_k=_f(p.get("differential_temperature_k")),
        kv=_f(p.get("kv")),
        grid_voltage_v=_f(m.get("grid_voltage_v")),
        dc_link_voltage_v=_f(m.get("dc_link_voltage_v")),
        current_a=_f(m.get("current_a")),
        power_w=_f(m.get("power_w")),
        dc_power_w=_f(m.get("dc_power_w")),
        speed_rpm=_f(m.get("speed_rpm")),
        electronics_temperature_c=_electronics_temperature(
            motor, m.get("electronics_temperature_c")
        ),
        raw_process_values=process,
        raw_motor_state=motor,
    )


def decode_operation(data: bytes) -> OperationState:
    """Decode an object of type 303."""
    v = alpha2go.OPERATION.decode(data)
    return OperationState(
        control_source=_required(v, "control_source", data),
        operation_mode=_required(v, "operation_mode", data),
        control_mode=_required(v, "control_mode", data),
        setpoint=_f(v["setpoint"]),
    )


def decode_user_setpoint(data: bytes) -> UserSetpoint:
    """Decode an object of type 302."""
    v = alpha2go.USER_SETPOINTS[ControlMode.CONSTANT_PRESSURE].decode(data)
    return UserSetpoint(
        feedback_id=_required(v, "feedback_id", data),
        setpoint=_f(v["setpoint"]),
        kp=_f(v["kp"]),
        ti=_f(v["ti"]),
        td=_f(v["td"]),
        raw=data,
    )


def decode_flow_limiter(data: bytes) -> FlowLimiter:
    """Decode an object of type 895."""
    v = alpha2go.MAX_FLOW_LIMITER.decode(data)
    limit = _f(v["limit_m3s"])
    return FlowLimiter(
        limiter_id=_required(v, "limiter_id", data),
        enabled=bool(_required(v, "enabled", data)),
        limit_m3h=None if limit is None else limit * SECONDS_PER_HOUR,
        raw=data,
    )


def decode_fault_array(data: bytes) -> tuple[int, ...]:
    """Decode a type-570 array of uint16 codes, stopping at the first zero."""
    codes: list[int] = []
    for offset in range(0, len(data) - 1, 2):
        code = int.from_bytes(data[offset : offset + 2], "big")
        if code == 0:
            break
        codes.append(code)
    return tuple(codes)


def decode_statistics(data: bytes) -> Statistics:
    """Decode the operating-statistics object (type 248)."""
    v = alpha2go.STATISTICS.decode(data)
    return Statistics(
        start_count=_i(v["start_count"]),
        starts_last_hour=_i(v["starts_last_hour"]),
        starts_last_24h=_i(v["starts_last_24h"]),
        operating_time_s=_i(v["operating_time_s"]),
        running_time_24h_s=_i(v["running_time_24h_s"]),
        last_cycle_s=_i(v["last_cycle_s"]),
        power_ups=_i(v["power_ups"]),
        power_on_time_s=_i(v["power_on_time_s"]),
        raw=data,
    )


def _i(value: float | int | bool | None) -> int | None:
    return None if value is None else int(value)
