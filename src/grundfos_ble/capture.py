"""Record a read-only session with a pump, for support requests and test fixtures.

A :class:`Recorder` wraps a transport and keeps every request with its reply. On top of it,
:func:`record_capture` reads the identity, every known object and the capability probe once,
and returns a :class:`Capture` that renders in the fixture format of :mod:`grundfos_ble.testing`.
For a pump with no profile it asks :data:`COLLECTION_OBJECTS` instead, keeping whatever each one
answers: such a pump may keep a known object under another type, which a typed read refuses
(:class:`~grundfos_ble.exceptions.UnexpectedReply`), losing the link.
The command line's ``capture`` and Home Assistant's diagnostics both use it, so a pump this
library does not support yet can still be described by the people who own one.

Nothing here writes to the pump: :meth:`Recorder.send` refuses.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from typing import TYPE_CHECKING, Any, Final

from grundfos_ble.exceptions import GrundfosConnectionError, GrundfosError, NotSupported
from grundfos_ble.genibus.objects import ObjectRef
from grundfos_ble.pump import GrundfosPump, Identity, ProbeResult
from grundfos_ble.registry import alpha2go
from grundfos_ble.registry.alpha2go import StringId
from grundfos_ble.registry.base import ObjectSpec, Verified

if TYPE_CHECKING:
    from collections import deque

    from grundfos_ble.genibus.telegram import Telegram
    from grundfos_ble.transport import Transport

IDENTITY_STRINGS = (
    StringId.PRODUCT_NAME,
    StringId.PRODUCT_NUMBER,
    StringId.SERIAL_NUMBER,
    StringId.PRODUCTION_CODE,
    StringId.UNIT_NAME,
    StringId.MODEL,
    StringId.SOFTWARE_VERSION,
    StringId.BLE_SOFTWARE_VERSION,
)
"""The identity strings a capture reads, in order."""

PRIVATE_STRINGS = frozenset({StringId.SERIAL_NUMBER, StringId.PRODUCTION_CODE, StringId.UNIT_NAME})
"""Strings left out while ``private`` is True: the serial, the production code and the name the
owner gave the pump. That is the default, so a capture can be shared as it is."""


def _any_type(spec: ObjectSpec) -> ObjectSpec:
    """Return ``spec`` accepting a reply of any type, version, size and leading bytes."""
    return replace(spec, type=None, version=None, min_size=0, leading=b"", fields=())


_ALPHA3_PROCESS_VALUES = ObjectSpec(
    key="alpha3_process_values",
    ref=ObjectRef(93, 289),
    type=None,
    description="Flow and differential pressure on an ALPHA3 (type 304 v1, 24 bytes)",
    verified=Verified.UNKNOWN,
    source="ha-grundfos-ble#9, one ALPHA3 25-60 180 (family 52, type 1)",
)
"""An ALPHA3 keeps flow and pressure here and answers 93/290 with status 4 (not available)."""

_FIRST = (
    alpha2go.PROCESS_VALUES,
    _ALPHA3_PROCESS_VALUES,
    alpha2go.MOTOR_STATE,
    alpha2go.OPERATION,
    alpha2go.LOCAL_REQUEST,
    alpha2go.CONTROL_MODE_REQUEST,
    alpha2go.ALARMS,
    alpha2go.WARNINGS,
    alpha2go.STATISTICS,
    alpha2go.ENERGY,
    alpha2go.TEMPERATURES,
    alpha2go.AUTONIGHT,
)

COLLECTION_OBJECTS: tuple[ObjectSpec, ...] = tuple(
    _any_type(spec)
    for spec in (
        *_FIRST,
        *(s for s in alpha2go.ALPHA2_GO.objects.values() if s.ref not in {f.ref for f in _FIRST}),
    )
)
"""Every object a capture asks a pump with no profile, readings first: the ALPHA2 GO's objects
and the ALPHA3's own process values, each accepting any type.

A pump answers one GET in about a tenth of a second, so the list takes a few seconds. A silent
object costs far more: the request timeout (10 s) and a new link (up to two 10 s attempts), so
two of them early in the list can push the rest past Home Assistant's one-minute capture.
:data:`MAX_SILENT_IN_A_ROW` bounds a pump that has stopped answering altogether.

Any type means any reply: a stray class-10 frame arriving during a GET would be recorded under
that object's label, and a repeated reply would shift every later label by one (the genuine
reply then answers the next GET, and nothing times out to resynchronise). Neither has been seen
on these pumps, a late reply cannot happen (a timeout closes the link), and every recorded reply
keeps its type header, so a mix-up shows when the frames are decoded. Replies name no object,
and two objects may answer with the same bytes (an ALPHA3's alarms and warnings), so there is
nothing better to check."""

MAX_SILENT_IN_A_ROW: Final = 3
"""Silent objects in a row after which :func:`read_objects` stops asking: the pump has most
likely stopped answering, and each one costs up to half a minute."""


@dataclass(slots=True)
class Timing:
    """One request: when it was sent, how long its answer took, and whether one came."""

    label: str
    request: bytes
    seconds: float
    answered: bool


@dataclass(slots=True)
class Recorder:
    """A :class:`~grundfos_ble.transport.Transport` that times requests and keeps exchanges.

    Wraps the real transport. ``label`` names what is being read, for timing reports and the
    fixture's comments. While ``recording`` is False requests are timed but not kept, so a
    caller can read private values on the same link without them landing in a capture. It
    never writes: :meth:`send` refuses.
    """

    inner: Transport
    label: str = ""
    recording: bool = True
    timings: list[Timing] = field(default_factory=list)
    exchanges: list[tuple[str, bytes, bytes]] = field(default_factory=list)
    last_frames: deque[tuple[str, bytes]] = field(init=False)
    """The wrapped transport's recent traffic (the same deque)."""

    def __post_init__(self) -> None:
        self.last_frames = self.inner.last_frames

    @property
    def is_connected(self) -> bool:
        """True while the wrapped transport's link is up."""
        return self.inner.is_connected

    @property
    def reply_seen(self) -> bool:
        """True once the pump has answered on the wrapped transport."""
        return self.inner.reply_seen

    async def connect(self) -> None:
        """Connect the wrapped transport."""
        await self.inner.connect()

    async def disconnect(self) -> None:
        """Disconnect the wrapped transport."""
        await self.inner.disconnect()

    async def request(
        self,
        telegram: Telegram,
        *,
        timeout: float | None = None,
        expect: Callable[[Telegram], bool] | None = None,
    ) -> Telegram:
        """Send a request through the wrapped transport, timing it and keeping the exchange."""
        frame = telegram.encode()
        started = time.perf_counter()
        answered = False
        try:
            reply = await self.inner.request(telegram, timeout=timeout, expect=expect)
            answered = True
        finally:
            self.timings.append(Timing(self.label, frame, time.perf_counter() - started, answered))
        if self.recording and reply.raw is not None:
            self.exchanges.append((self.label, frame, reply.raw))
        return reply

    async def send(self, telegram: Telegram) -> None:
        """Refuse: a recorder never writes to the pump."""
        del telegram
        raise NotSupported("a recorder never writes to the pump")


def plain(value: Any) -> Any:  # noqa: ANN401 - any decoded value
    """Turn decoded values (dataclasses, bytes, sets) into JSON-friendly ones."""
    if is_dataclass(value) and not isinstance(value, type):
        return {k: plain(v) for k, v in asdict(value).items()}
    if isinstance(value, bytes):
        return value.hex(" ")
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, list | tuple | frozenset | set):
        return [plain(v) for v in value]
    return value


async def read_identity(
    pump: GrundfosPump, recorder: Recorder, *, private: bool = True
) -> Identity:
    """Read the identity and its strings one by one; ``private`` leaves out PRIVATE_STRINGS."""
    recorder.label = "identity 2/148-150"
    identity = await pump.read_identity(strings=False)
    strings: dict[str, str | None] = {}
    for string_id in IDENTITY_STRINGS:
        if private and string_id in PRIVATE_STRINGS:
            continue
        recorder.label = f"string {int(string_id)} ({string_id.name.lower()})"
        strings[string_id.name.lower()] = await pump.read_string(string_id)
    return Identity(
        family=identity.family,
        type=identity.type,
        version=identity.version,
        product_name=strings.get("product_name"),
        product_number=strings.get("product_number"),
        serial_number=strings.get("serial_number"),
        production_code=strings.get("production_code"),
        unit_name=strings.get("unit_name"),
        model=strings.get("model"),
        software_version=strings.get("software_version"),
        ble_software_version=strings.get("ble_software_version"),
    )


async def read_all(pump: GrundfosPump, recorder: Recorder) -> dict[str, Any]:
    """Read the measurements and every optional object; record why any could not be read.

    A read that costs the link (no answer, or a reply of another type) is noted and the link is
    brought up again for the rest, as :func:`read_objects` does; after
    :data:`MAX_SILENT_IN_A_ROW` lost links in a row, or when the link cannot be brought up
    again, the rest are noted as not read.
    """
    result: dict[str, Any] = {}
    errors: dict[str, str] = {}
    steps: tuple[tuple[str, Callable[[], Awaitable[Any]]], ...] = (
        ("measurements", pump.read_measurements),
        ("operation", pump.read_operation),
        ("faults", pump.read_faults),
        ("autonight", pump.read_autonight),
        ("flow_limiters", pump.read_flow_limiters),
        ("statistics", pump.read_statistics),
        ("temperatures", pump.read_temperatures),
        ("energy_kwh", pump.read_energy_kwh),
        ("panel_setting", pump.read_panel_setting),
    )
    lost = 0
    for index, (key, read) in enumerate(steps):
        recorder.label = key
        try:
            result[key] = plain(await read())
            lost = 0
            continue
        except GrundfosError as err:
            errors[key] = f"{type(err).__name__}: {err}"
        if pump.transport.is_connected:
            lost = 0
            continue
        lost += 1
        rest = [later for later, _ in steps[index + 1 :]]
        if lost >= MAX_SILENT_IN_A_ROW:
            for later in rest:
                errors[later] = f"not read: {lost} reads in a row lost the link"
            break
        try:
            await pump.transport.connect()
        except GrundfosConnectionError as gone:
            for later in rest:
                errors[later] = f"not read: {type(gone).__name__}: {gone}"
            break
    if errors:
        result["errors"] = errors
    return result


async def read_objects(
    pump: GrundfosPump, recorder: Recorder, specs: Iterable[ObjectSpec] = COLLECTION_OBJECTS
) -> dict[str, Any]:
    """GET each object once, whatever it answers, and record why any gave no usable answer.

    Nothing is decoded: the frames are the record. An object that gets no answer costs the link
    (a timed-out request closes it), so the link is brought up again and the rest are still
    asked. The rest are noted as not asked when the link cannot be brought up again, or after
    :data:`MAX_SILENT_IN_A_ROW` silent objects in a row. Returns ``{"answered": [...]}`` with
    the keys of the objects that answered with data, plus ``"errors"`` when any did not.
    """
    answered: list[str] = []
    errors: dict[str, str] = {}
    remaining = list(specs)
    silent = 0
    while remaining:
        spec = remaining.pop(0)
        recorder.label = f"{spec.key} {spec.ref}"
        try:
            await pump.get_object(spec)
            answered.append(spec.key)
            silent = 0
        except GrundfosConnectionError as err:
            errors[spec.key] = f"{type(err).__name__}: {err}"
            silent += 1
            if not remaining:
                break
            if silent >= MAX_SILENT_IN_A_ROW:
                for rest in remaining:
                    errors[rest.key] = f"not asked: {silent} objects in a row went unanswered"
                break
            try:
                await pump.transport.connect()
            except GrundfosConnectionError as lost:
                for rest in remaining:
                    errors[rest.key] = f"not asked: {type(lost).__name__}: {lost}"
                break
        except GrundfosError as err:
            errors[spec.key] = f"{type(err).__name__}: {err}"
            silent = 0
    result: dict[str, Any] = {"answered": answered}
    if errors:
        result["errors"] = errors
    return result


@dataclass(frozen=True, slots=True)
class Capture:
    """One recorded session: what was decoded, and every frame that produced it."""

    identity: Identity
    readings: dict[str, Any]
    probe: ProbeResult | None
    exchanges: tuple[tuple[str, bytes, bytes], ...]

    def fixture_lines(self, header: str, note: str | None = None) -> list[str]:
        """Render the exchanges in the fixture format, ``header`` and ``note`` as comments."""
        lines = [f"# {header}", "# One whole frame per '<' line."]
        if note:
            lines.append(f"# {note}")
        for label, request, reply in self.exchanges:
            lines += ["", f"# {label}", f"> {request.hex(' ')}", f"< {reply.hex(' ')}"]
        return lines


async def record_capture(
    pump: GrundfosPump,
    recorder: Recorder,
    *,
    private: bool = True,
    probe: bool = True,
) -> Capture:
    """Read the identity, every known object and (by default) the probe, keeping every frame.

    A pump this library has no profile for is asked :data:`COLLECTION_OBJECTS` instead (see
    :func:`read_objects`), and is not probed.

    ``pump`` must talk through ``recorder``. Exchanges already in the recorder are kept, so a
    caller can start recording earlier. An object that fails is noted in ``readings["errors"]``
    and the rest is still read; a lost link raises from the identity or probe step.
    """
    recorder.recording = True
    identity = await read_identity(pump, recorder, private=private)
    if identity.profile is None:
        return Capture(
            identity, await read_objects(pump, recorder), None, tuple(recorder.exchanges)
        )
    readings = await read_all(pump, recorder)
    result = None
    if probe and pump.transport.is_connected:
        recorder.label = "probe"
        result = await pump.probe_capabilities()
    return Capture(identity, readings, result, tuple(recorder.exchanges))
