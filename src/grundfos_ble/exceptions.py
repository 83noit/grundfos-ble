"""Exceptions raised by grundfos-ble."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from grundfos_ble.pump import OperationState
    from grundfos_ble.writes import WriteOutcome


class GrundfosError(Exception):
    """Base class for every error raised by this library."""


class ProtocolError(GrundfosError):
    """A frame or APDU did not look like GENIbus, or not like what was asked for.

    ``raw`` holds the offending bytes when they are available, so callers can log or
    store them for later analysis.
    """

    def __init__(self, message: str, raw: bytes | None = None) -> None:
        super().__init__(message)
        self.raw = raw


class CrcError(ProtocolError):
    """The frame's CRC did not match its contents."""


class NackError(ProtocolError):
    """The pump answered an APDU with a non-OK acknowledgement."""

    def __init__(self, ack: int, data_class: int, data: bytes, raw: bytes | None = None) -> None:
        super().__init__(f"class {data_class} answered ACK {ack} (data {data.hex(' ')})", raw)
        self.ack = ack
        self.data_class = data_class
        self.data = data


class ObjectError(ProtocolError):
    """A class-10 object reply carried a non-zero status (busy, failed, unknown)."""

    def __init__(self, status: int, raw: bytes | None = None) -> None:
        super().__init__(f"object reply status {status}", raw)
        self.status = status


class ObjectVersionError(ProtocolError):
    """A class-10 object came back with a version this library has no layout for.

    Raised per object: other objects on the same link are unaffected. ``raw`` holds the frame
    so the new layout can be worked out from it.
    """

    def __init__(
        self,
        object_type: int,
        expected: int,
        received: int,
        raw: bytes | None = None,
        *,
        compatible: tuple[int, ...] = (),
    ) -> None:
        wanted = " or ".join(str(v) for v in (expected, *compatible))
        super().__init__(
            f"object type {object_type} came back as version {received}, expected {wanted}",
            raw,
        )
        self.object_type = object_type
        self.expected = expected
        """The version the library's layout was written for."""
        self.compatible = compatible
        """Other versions the library also accepts with that layout."""
        self.received = received

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickle with the constructor's arguments (``args`` holds only the message)."""
        return (
            _rebuild_object_version_error,
            (self.object_type, self.expected, self.received, self.raw, self.compatible),
        )


def _rebuild_object_version_error(
    object_type: int,
    expected: int,
    received: int,
    raw: bytes | None,
    compatible: tuple[int, ...],
) -> ObjectVersionError:
    return ObjectVersionError(object_type, expected, received, raw, compatible=compatible)


class NotSupported(GrundfosError):
    """The pump does not expose this data item or command, or this release does not support it."""


class WriteRefused(GrundfosError):
    """This library refused a write before sending anything.

    The value is outside the pump's range, a limit or object could not be read as expected, or
    the pump is in a state where the write could do something else (stopped, or under another
    control source).
    """


class WriteFailed(GrundfosError):
    """A write was sent and did not end as asked, or could not be confirmed.

    ``outcome`` says which: REJECTED (nothing changed), PARTIAL (the control mode changed, the
    setpoint did not), ADJUSTED (the pump took a setpoint below the owner's minimum) or UNKNOWN
    (read the pump before trying again). ``operation`` is the last
    state read from the pump, when there is one.
    """

    def __init__(
        self, outcome: WriteOutcome, message: str, operation: OperationState | None = None
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.operation = operation


class GrundfosConnectionError(GrundfosError):
    """Connecting to or talking to the pump failed at the Bluetooth level.

    ``error_code`` holds the adapter's numeric reason when it reported one.
    """

    def __init__(self, message: str, error_code: int | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code


class PairingUnsupported(GrundfosConnectionError):
    """The Bluetooth path cannot pair at all, so it can never reach the pump.

    Raised when an ESPHome proxy's firmware has no pairing support (bleak-esphome's "Pairing
    is not available in this version ESPHome"). The pump answers only an encrypted link, so
    the proxy's ESPHome has to be updated; pressing the pump's button cannot help.
    """


class PairingRequired(GrundfosConnectionError):
    """The pump refused pairing.

    The adapter or proxy holds no bond the pump accepts and the pump's Bluetooth button was
    not pressed within the pairing window. Raised for ESP-IDF SMP failure reason 82
    ("pairing not supported"), as reported through ESPHome proxies, and for BlueZ's
    ``AuthenticationFailed`` on a local Linux adapter; other backends' pairing failures
    surface as :class:`GrundfosConnectionError`. The caller has to run the pairing
    procedure again: press the button, connect within ~3 s, pair.
    """


class ConnectionLost(GrundfosConnectionError):
    """The pump dropped the connection while a request was in flight."""


class RequestTimeout(GrundfosConnectionError):
    """No reply arrived within the request timeout."""


class UnexpectedReply(RequestTimeout):
    """A reply came that has the shape of an answer but not the one asked for.

    For a class-10 GET: another object type, or a sibling's leading bytes. The pump may keep the
    object under another type than this library expects, or the frame may be a stray; replies
    carry no request id, so the transport cannot tell. It waits a moment for a matching reply,
    then gives up and closes the link, so that a late answer cannot be taken for the next
    request's.

    It ends the request as a timeout would, only sooner, so it is a :class:`RequestTimeout`:
    callers that bring the link up again after one do so after this too. It is deliberately not
    a :class:`ProtocolError`, which callers take as a problem with one object on a link that
    still works. ``raw`` holds the last such frame.
    """

    def __init__(self, message: str, raw: bytes | None = None) -> None:
        super().__init__(message)
        self.raw = raw
