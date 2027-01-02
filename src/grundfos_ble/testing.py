"""Test helpers: the recorded-frame file format, a transport replaying it, and a simulated pump.

Fixture files are plain text, one frame per line, ``>`` for a request written to the pump
and ``<`` for the reply it produced, hex bytes separated by spaces. Lines starting with ``#``
are comments. Consecutive ``<`` lines after a ``>`` are the notification pieces of one reply
and are concatenated.
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from grundfos_ble.exceptions import (
    ConnectionLost,
    ProtocolError,
    RequestTimeout,
    UnexpectedReply,
)
from grundfos_ble.genibus.apdu import Apdu, DataClass, Operation
from grundfos_ble.genibus.objects import ObjectHeader, encode_f32, read_f32
from grundfos_ble.genibus.telegram import (
    BLE_MASTER_ADDRESS,
    BLE_PUMP_ADDRESS,
    SD_ERROR,
    SD_REPLY,
    Telegram,
)

FIXTURES = Path(__file__).parent / "testdata" / "alpha2go"
"""Frames recorded from a real ALPHA2 GO, shipped so that dependants can test against them."""


@dataclass(slots=True)
class Exchange:
    """One recorded request/reply pair."""

    request: bytes
    reply: bytes
    comment: str = ""


def parse_fixture(text: str) -> list[Exchange]:
    """Parse the fixture format described in the module docstring."""
    exchanges: list[Exchange] = []
    current: Exchange | None = None
    pending_comment = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            pending_comment = line.lstrip("# ").strip()
            continue
        marker, _, hexpart = line.partition(" ")
        data = bytes.fromhex(hexpart.replace(" ", ""))
        if marker == ">":
            current = Exchange(data, b"", pending_comment)
            pending_comment = ""
            exchanges.append(current)
        elif marker == "<":
            if current is None:
                raise ValueError("reply line before any request line")
            current.reply += data
        else:
            raise ValueError(f"unexpected fixture line: {raw_line!r}")
    return exchanges


def load_fixture(path: str | Path) -> list[Exchange]:
    """Read and parse a fixture file."""
    return parse_fixture(Path(path).read_text(encoding="utf-8"))


@dataclass(slots=True)
class ReplayTransport:
    """A :class:`~grundfos_ble.transport.Transport` that answers from recorded exchanges.

    Requests are matched by their exact bytes. An unknown request raises
    :class:`~grundfos_ble.exceptions.RequestTimeout`, which is what a silent pump looks like,
    and closes the link as :class:`~grundfos_ble.transport.BleTransport` does: until
    :meth:`connect` is called again, requests raise
    :class:`~grundfos_ble.exceptions.ConnectionLost`. Replies go through the same shape checks
    as on a real link (:meth:`~grundfos_ble.genibus.telegram.Telegram.answers` and the
    caller's ``expect``).

    The faults a real link shows can be switched on: ``lag`` delays every reply (and times out
    a request whose timeout is shorter), ``silent_on`` lists requests the pump ignores,
    ``stray`` holds frames delivered one per request ahead of its reply, ``duplicate`` delivers
    the previous reply again ahead of each reply, and ``busy_once`` lists class-10 requests
    first answered with object status BUSY.
    """

    exchanges: list[Exchange] = field(default_factory=list)
    connected: bool = False
    sent: list[bytes] = field(default_factory=list)
    last_frames: deque[tuple[str, bytes]] = field(default_factory=lambda: deque(maxlen=32))
    reply_seen: bool = False
    lag: float = 0.0
    silent_on: set[bytes] = field(default_factory=set)
    stray: deque[bytes] = field(default_factory=deque)
    duplicate: bool = False
    busy_once: set[bytes] = field(default_factory=set)
    connects: int = 0
    """How many times :meth:`connect` was called."""
    closed: bool = False
    """True after a request timed out, until the next :meth:`connect`."""
    _previous: bytes | None = None

    @classmethod
    def from_fixture(cls, path: str | Path) -> ReplayTransport:
        """Build a transport from a fixture file."""
        return cls(load_fixture(path))

    @property
    def is_connected(self) -> bool:
        """True after :meth:`connect`."""
        return self.connected

    async def connect(self) -> None:
        """Pretend to connect."""
        self.connects += 1
        self.connected = True
        self.closed = False

    async def disconnect(self) -> None:
        """Pretend to disconnect."""
        self.connected = False

    async def request(
        self,
        telegram: Telegram,
        *,
        timeout: float | None = None,
        expect: Callable[[Telegram], bool] | None = None,
    ) -> Telegram:
        """Return the recorded reply for ``telegram``, after any configured faults."""
        if self.closed:
            raise ConnectionLost("not connected (the last request timed out)")
        frame = telegram.encode()
        self.sent.append(frame)
        self.last_frames.append(("tx", frame))
        if timeout is not None and self.lag > timeout:
            await asyncio.sleep(timeout)
            return self._time_out(frame)
        if self.lag:
            await asyncio.sleep(self.lag)
        rejected: bytes | None = None
        for candidate in self._delivered(frame):
            self.last_frames.append(("rx", candidate))
            self.reply_seen = True
            try:
                reply = Telegram.decode_reply(candidate)
            except ProtocolError:
                continue
            if not reply.answers(telegram):
                continue
            if reply.sd != SD_ERROR and expect is not None and not expect(reply):
                rejected = candidate
                continue
            self._previous = candidate
            return reply
        if rejected is not None:
            self.closed = True
            self.connected = False
            raise UnexpectedReply(f"no reply matched {frame.hex(' ')}; link closed", rejected)
        return self._time_out(frame)

    def _delivered(self, frame: bytes) -> list[bytes]:
        """Return the frames the pump would send while ``frame`` is pending, in order."""
        frames: list[bytes] = []
        if self.stray:
            frames.append(self.stray.popleft())
        if self.duplicate and self._previous is not None:
            frames.append(self._previous)
        if frame in self.silent_on:
            return frames
        if frame in self.busy_once and frame[4] == DataClass.DATA_OBJECTS:
            self.busy_once.discard(frame)
            frames.append(busy_reply())
            return frames
        recorded = next((e.reply for e in self.exchanges if e.request == frame and e.reply), None)
        if recorded is not None:
            frames.append(recorded)
        return frames

    def _time_out(self, frame: bytes) -> Telegram:
        self.closed = True
        self.connected = False
        raise RequestTimeout(f"no recorded reply for {frame.hex(' ')}")

    async def send(self, telegram: Telegram) -> None:
        """Record a no-reply message."""
        self.sent.append(telegram.encode())


def busy_reply() -> bytes:
    """Return a class-10 reply whose only object reports BUSY, as a bare status byte."""
    return Telegram(
        SD_REPLY, BLE_MASTER_ADDRESS, BLE_PUMP_ADDRESS, (Apdu(DataClass.DATA_OBJECTS, 0, b"\x02"),)
    ).encode()


RUNNING, MODE_REQUEST = "86/8", "86/10"
NIGHT = 104
PROPORTIONAL = 1
SETPOINT_OF = {0: "86/16", 1: "86/18", 2: "86/14", 8: "86/40"}


def _ref(data: bytes) -> str:
    return f"{data[0]}/{int.from_bytes(data[1:3], 'big')}"


@dataclass
class SimulatedPump:
    """A :class:`~grundfos_ble.transport.Transport` to a pump that keeps state, for testing writes.

    Objects start from recorded replies. It answers GETs from its state and applies SETs to it, as
    far as the recordings and the GO app's capture show a real pump does. It can also clamp, lag,
    refuse and lose replies: those faults are what a write has to survive, not behaviour seen on a
    pump. A test that passes here says nothing about a real pump.
    """

    objects: dict[str, tuple[int, int, bytes]]
    """Type, version and data by reference."""
    connected: bool = True
    seized: bool = False
    """Take every write, but never turn once stopped."""
    night_lingers: int = 0
    """How many readings after AutoNight is switched off still show it in charge."""
    turns_after: int = 0
    """How many readings after a START still show a motor at rest."""
    type: int = 6
    """The pump type it reports: 6 is an ALPHA2 GO."""
    connects: int = 0
    sets: list[tuple[str, bytes]] = field(default_factory=list)
    """Every SET that reached the pump, in order."""
    log: list[str] = field(default_factory=list)
    last_frames: deque[tuple[str, bytes]] = field(default_factory=deque)
    reply_seen: bool = True

    # Faults, by object reference
    refuse: dict[str, int] = field(default_factory=dict)
    """Answer a SET with this object status and change nothing."""
    lose_reply: set[str] = field(default_factory=set)
    """Apply a SET, then never answer (once)."""
    lose_request: set[str] = field(default_factory=set)
    """Never receive a SET, so neither apply nor answer it (once)."""
    ignore: set[str] = field(default_factory=set)
    """Acknowledge a SET and change nothing."""
    alter: dict[str, Callable[[bytes], bytes]] = field(default_factory=dict)
    """Store something else than what was written (clamping)."""
    lag: int = 0
    """How many GETs still see the old state after a SET."""
    unreachable: bool = False
    """Refuse every new connection."""
    run_at: float | None = None
    """Run at this setpoint whatever is stored, as an active flow limiter does."""
    mode_drops_limiters: bool = False
    """Switch the flow limiters off at every control-mode request, as an ALPHA HWR may."""
    on_curve: float = 1.0
    """The share of a proportional-pressure setpoint it runs at, less than 1 at low flow."""
    busy_reads: int = 0
    """How many GETs after a SET answer BUSY."""
    drop_reads: int = 0
    """How many GETs after a SET lose the link."""
    command_source: int | None = None
    """The control source a START or STOP leaves behind; unchanged by default."""
    stray: bytes | None = None
    """One extra frame of another object ahead of the next SET's acknowledgement."""
    _stale: dict[str, tuple[int, int, bytes]] | None = None
    _stale_reads: int = 0
    _rest: int = 0
    _night_left: int | None = None
    _stopped_once: bool = False

    @classmethod
    def alpha2go(cls) -> SimulatedPump:
        """Return an ALPHA2 GO at constant curve, 3000 rpm, flow limiters off, as recorded."""
        return cls.from_exchanges(
            load_fixture(FIXTURES / "measured-2026-11-09-full.hex"),
            load_fixture(FIXTURES / "measured-2026-12-23-setpoints.hex"),
        )

    @classmethod
    def from_exchanges(cls, *recordings: list[Exchange]) -> SimulatedPump:
        """Start from the objects in ``recordings``; a later recording wins."""
        found: dict[str, tuple[int, int, bytes]] = {}
        for exchange in (e for recording in recordings for e in recording):
            request = Telegram.decode(exchange.request).apdu
            if request.data_class != DataClass.DATA_OBJECTS or len(request.data) != 3:
                continue
            reply = Telegram.decode(exchange.reply).apdu.data
            if reply[0] == 0:
                header = ObjectHeader.decode(reply)
                found[_ref(request.data)] = (header.type, header.version, reply[7:])
        return cls(found)

    def data(self, ref: str) -> bytes:
        """Return the data an object holds, such as ``86/8``."""
        return self.objects[ref][2]

    def put(self, ref: str, data: bytes) -> None:
        """Replace the data an object holds, as if changed at the pump."""
        self.objects[ref] = (*self.objects[ref][:2], data)

    @property
    def is_connected(self) -> bool:
        """True while the link is up."""
        return self.connected

    async def connect(self) -> None:
        """Connect, unless ``unreachable``."""
        self.connects += 1
        if self.unreachable:
            raise ConnectionLost("out of range")
        self.connected = True

    async def disconnect(self) -> None:
        """Close the link."""
        self.connected = False

    async def send(self, telegram: Telegram) -> None:  # noqa: ARG002 - part of the protocol
        """Fail the test: a write must wait for its acknowledgement."""
        raise AssertionError("writes must wait for their acknowledgement")

    async def request(
        self,
        telegram: Telegram,
        *,
        timeout: float | None = None,  # noqa: ARG002 - part of the protocol
        expect: Callable[[Telegram], bool] | None = None,
    ) -> Telegram:
        """Answer a GET, or apply a SET or a command, after any configured faults."""
        if not self.connected:
            raise ConnectionLost("not connected")
        apdu = telegram.apdu
        if apdu.data_class == DataClass.COMMANDS:
            return self._command(apdu.data[0])
        if apdu.data_class in (DataClass.MEASURED_DATA, DataClass.ASCII_STRINGS):
            return self._identify(apdu.data_class)
        assert apdu.data_class == DataClass.DATA_OBJECTS
        ref = _ref(apdu.data)
        if apdu.op == Operation.GET:
            self.log.append(f"GET {ref}")
            if self.sets and self.drop_reads:
                self.drop_reads -= 1
                self.connected = False
                raise ConnectionLost("dropped")
            if self.sets and self.busy_reads:
                self.busy_reads -= 1
                candidates: list[bytes | None] = [b"\x02"]
            else:
                candidates = [self._get(ref)]
        else:
            self.log.append(f"SET {ref}")
            candidates = [self._set(ref, apdu.data)]
            if self.stray is not None:
                candidates.insert(0, self.stray)
                self.stray = None
        for data in candidates:
            if data is None:
                break
            reply = Telegram(
                SD_REPLY,
                BLE_MASTER_ADDRESS,
                BLE_PUMP_ADDRESS,
                (Apdu(DataClass.DATA_OBJECTS, 0, data),),
            )
            if expect is None or expect(reply):
                return Telegram.decode(reply.encode())
        self.connected = False  # as BleTransport does when no reply comes
        raise RequestTimeout("no reply")

    def _identify(self, data_class: int) -> Telegram:
        """Family and type; every string reads the same."""
        data = bytes((52, self.type, 0)) if data_class == DataClass.MEASURED_DATA else b"SIM\x00"
        reply = Telegram(
            SD_REPLY, BLE_MASTER_ADDRESS, BLE_PUMP_ADDRESS, (Apdu(data_class, 0, data),)
        )
        return Telegram.decode(reply.encode())

    def _command(self, command: int) -> Telegram:
        """START or STOP; the faults apply to them by name."""
        name = {5: "STOP", 6: "START"}[command]
        self.log.append(name)
        if name in self.lose_request:
            self.lose_request.discard(name)
            self.connected = False
            raise RequestTimeout("no reply")
        self.sets.append((name, b""))
        ack = 2 if name in self.refuse else 0
        if not ack and name not in self.ignore:
            if self.lag:
                self._stale, self._stale_reads = dict(self.objects), self.lag
            running = self.data(RUNNING)
            source = running[0] if self.command_source is None else self.command_source
            self.put(RUNNING, bytes((source, int(name == "STOP"))) + running[2:])
            self._rest = self.turns_after if name == "START" else 0
            self._stopped_once = True
            self._run()
            if name in self.alter:
                self.put(RUNNING, self.alter[name](self.data(RUNNING)))
        if name in self.lose_reply:
            self.lose_reply.discard(name)
            self.connected = False
            raise RequestTimeout("no reply")
        apdu = Apdu(DataClass.COMMANDS, ack, b"")
        return Telegram(SD_REPLY, BLE_MASTER_ADDRESS, BLE_PUMP_ADDRESS, (apdu,))

    def _get(self, ref: str) -> bytes:
        objects = self.objects
        if self._stale is not None:
            objects = self._stale
            self._stale_reads -= 1
            if self._stale_reads <= 0:
                self._stale = None
        if ref == RUNNING and self._night_left is not None:
            self._night_left -= 1
            if self._night_left < 0:
                self._night_left = None
                self.put(RUNNING, b"\x01" + self.data(RUNNING)[1:])
        if ref not in objects:
            return b"\x04"
        kind, version, data = objects[ref]
        if ref == "87/69" and not self._turns():
            data = data[:20] + bytes(4) + data[24:]
        return ObjectHeader(0, kind, version, len(data)).encode() + data

    def _turns(self) -> bool:
        if self.data(RUNNING)[1] == 1 or (self.seized and self._stopped_once):
            return False
        self._rest -= 1
        return self._rest < 0

    def _set(self, ref: str, payload: bytes) -> bytes | None:
        if ref in self.lose_request:
            self.lose_request.discard(ref)
            return None
        kind, version, _ = self.objects[ref]
        assert payload[3:6] == kind.to_bytes(2, "big") + bytes((version,))
        data = payload[9:]
        self.sets.append((ref, data))
        if ref in self.refuse:
            return bytes((self.refuse[ref],))
        if ref not in self.ignore:
            if self.lag:
                self._stale, self._stale_reads = dict(self.objects), self.lag
            self.put(ref, self.alter.get(ref, bytes)(data))
            if ref == MODE_REQUEST and self.mode_drops_limiters:
                for limiter in ("86/600", "86/601"):
                    held = self.data(limiter)
                    self.put(limiter, held[:1] + b"\x00" + held[2:])
            if ref == "90/8" and not self.data(ref)[0] and self.data(RUNNING)[0] == NIGHT:
                self._night_left = self.night_lingers
            self._run()
        if ref in self.lose_reply:
            self.lose_reply.discard(ref)
            return None
        return b"\x00"

    def _run(self) -> None:
        """Bring the realised operation in line with the request and the stored setpoints."""
        running = self.data(RUNNING)
        mode = self.data(MODE_REQUEST)[2]
        if running[1] == 1:
            self.put(RUNNING, running[:3] + bytes(4))  # measured: a stopped pump reports 0
            return
        setpoint = running[3:7]
        if mode in SETPOINT_OF:
            setpoint = self.data(SETPOINT_OF[mode])[2:6]
            if mode == PROPORTIONAL and (stored := read_f32(setpoint, 0)) is not None:
                setpoint = encode_f32(stored * self.on_curve)
        if self.run_at is not None:
            setpoint = encode_f32(self.run_at)
        self.put(RUNNING, running[:2] + bytes((mode,)) + setpoint)
