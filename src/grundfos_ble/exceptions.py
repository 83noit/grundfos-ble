"""Exceptions raised by grundfos-ble."""

from __future__ import annotations

from enum import StrEnum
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


def _rebuild(
    kind: type[GrundfosError], args: tuple[Any, ...], fields: dict[str, Any]
) -> GrundfosError:
    error = kind(*args)
    error.__dict__.update(fields)
    return error


class RefusalReason(StrEnum):
    """Why this library refused a write, for programs that show it in their own words."""

    NOT_IDENTIFIED = "not_identified"
    """Which pump this is isn't known yet: call ``read_identity()`` first."""
    NOT_PERMITTED = "not_permitted"
    """The owner's :class:`~grundfos_ble.writes.WritePermissions` don't allow it."""
    BELOW_MINIMUM = "below_minimum"
    """The setpoint asked for is below the owner's minimum, ``low``."""
    STORED_BELOW_MINIMUM = "stored_below_minimum"
    """The pump would run the control mode at its stored setpoint, which is below ``low``."""
    OUT_OF_RANGE = "out_of_range"
    """The value is outside what the pump allows, ``low`` to ``high``."""
    NO_RANGE = "no_range"
    """The pump gave no usable range to check the value against."""
    PAST_FLOW_LIMITER = "past_flow_limiter"
    """The flow is above the maximum limiter (``high``) or below the minimum one (``low``)."""
    LIMITERS_CROSS = "limiters_cross"
    """The maximum flow limit would be below the minimum one; the other limit is in ``low`` or
    ``high``."""
    OPERATION_MODE = "operation_mode"
    """The pump is stopped, or in another operation mode this write can't be made in."""
    CONTROL_SOURCE = "control_source"
    """Something else controls the pump, such as AutoNight; see ``operation.control_source``."""
    OTHER_CONTROL_MODE = "other_control_mode"
    """The pump runs another control mode; see ``operation.control_mode``."""
    UNEXPECTED_DATA = "unexpected_data"
    """The pump, or a settings file, holds something this library doesn't know how to change."""


class WriteRefused(GrundfosError):
    """This library refused a write before sending anything.

    ``reason`` says why. The message is English and meant for logs. ``value`` is what was refused,
    and ``low`` and ``high`` the limits it had to keep, each None when it doesn't apply. They are in
    the pump's own units: Pa, rpm or m³/s, flow limits included. ``operation`` is what the pump was
    doing, when that is the reason.
    """

    def __init__(
        self,
        reason: RefusalReason,
        message: str,
        *,
        value: float | None = None,
        low: float | None = None,
        high: float | None = None,
        operation: OperationState | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = reason
        self.value = value
        self.low = low
        self.high = high
        self.operation = operation

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickle and copy with every field, not only the message."""
        return _rebuild, (type(self), (self.reason, str(self)), dict(self.__dict__))


class WriteFailed(GrundfosError):
    """A write was sent and did not end as asked, or could not be confirmed.

    ``outcome`` says which: REJECTED (nothing changed), PARTIAL (the control mode changed, but the
    setpoint did not or a flow limiter was lost), ADJUSTED (the pump took a setpoint below the
    owner's minimum) or UNKNOWN (read the pump before trying again). ``operation`` is the last state
    read from the pump, when there is one. ``may_be_below_minimum`` is True when a setpoint or
    control mode write may have left the pump running below the owner's minimum: warn the owner, and
    read the pump to see when that is over. ``flow_limiter_may_be_off`` is True when the change of
    control mode may have switched off a flow limiter that was on, and it could not be confirmed on
    again.
    """

    def __init__(
        self,
        outcome: WriteOutcome,
        message: str,
        operation: OperationState | None = None,
        *,
        may_be_below_minimum: bool = False,
        flow_limiter_may_be_off: bool = False,
    ) -> None:
        super().__init__(message)
        self.outcome = outcome
        self.operation = operation
        self.may_be_below_minimum = may_be_below_minimum
        self.flow_limiter_may_be_off = flow_limiter_may_be_off

    def __reduce__(self) -> tuple[Any, ...]:
        """Pickle and copy with every field, not only the message."""
        return _rebuild, (type(self), (self.outcome, str(self)), dict(self.__dict__))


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
    """The link dropped while subscribing or while a request was in flight, or was not up."""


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
