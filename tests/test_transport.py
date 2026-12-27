"""BleTransport: GENIbus on top of ble-bond, against ble-bond's fake client.

The link itself (pairing, retries, recording the path, closing on an unfinished request, the
BlueZ agent) is tested in ble-bond. These tests cover what this library adds: the pump's link
policy, GENIbus reply matching, and turning ble-bond's exceptions into this library's.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import replace
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from ble_bond import link as link_module
from ble_bond.testing import FakeClient, patched_establish
from bleak import BleakError
from bleak.backends.device import BLEDevice

from grundfos_ble import transport as transport_module
from grundfos_ble.bluez import remove_bluez_bond
from grundfos_ble.exceptions import (
    ConnectionLost,
    GrundfosConnectionError,
    PairingRequired,
    PairingUnsupported,
    ProtocolError,
    RequestTimeout,
    UnexpectedReply,
)
from grundfos_ble.genibus.apdu import Apdu
from grundfos_ble.genibus.objects import ObjectRef, get_request
from grundfos_ble.genibus.telegram import SD_ERROR, FrameAssembler, Telegram
from grundfos_ble.testing import Exchange
from grundfos_ble.transport import POLICY, BleTransport

from .conftest import GO_SET_CP_SETPOINT_2_5M, REQ_PROCESS_VALUES

PROCESS_VALUES = Telegram.request(get_request(ObjectRef(93, 290)))


def _device(details: dict[str, Any] | None = None) -> BLEDevice:
    return BLEDevice("AA:BB:CC:DD:EE:FF", "Test pump", details or {"source": "00:11:22:33:44:55"})


@pytest.fixture(autouse=True)
def no_pauses() -> Any:
    quick = transport_module.POLICY.__class__(
        settle_after_subscribe=0, subscribe_retry_delay=0, write_chunk=20
    )
    with patch.object(transport_module, "POLICY", quick):
        yield


@pytest.fixture
def client(measured_2026_11_09: list[Exchange]) -> Any:
    client = FakeClient({e.request: e.reply for e in measured_2026_11_09})
    with patched_establish(client) as calls:
        client.calls = calls
        yield client


async def _pending(transport: BleTransport, telegram: Telegram, **kwargs: Any) -> asyncio.Task[Any]:
    task = asyncio.create_task(transport.request(telegram, **kwargs))
    for _ in range(3):
        await asyncio.sleep(0)
    return task


def test_the_pumps_link_policy() -> None:
    """Each value of the ALPHA2 GO's policy, with where it comes from in transport.py."""
    assert POLICY.settle_after_pair == 0.0
    assert POLICY.settle_after_subscribe == 0.5  # esphome#22651
    assert POLICY.write_chunk == 20
    assert not POLICY.retry_unpaired  # the pump never answers an unencrypted link
    assert not POLICY.insufficient_authentication_is_evidence
    assert POLICY.request_timeout > 8.0  # above the link supervision timeout (#3)


async def test_request_roundtrip(client: FakeClient, measured_2026_11_09: list[Exchange]) -> None:
    async with BleTransport(_device(), name="test") as transport:
        assert transport.is_connected
        reply = await transport.request(PROCESS_VALUES)
        assert reply.raw == measured_2026_11_09[0].reply
        assert transport.reply_seen
        assert transport.last_frames[0] == ("tx", REQ_PROCESS_VALUES)
        assert transport.last_source == "00:11:22:33:44:55"
        assert transport.device.address == "AA:BB:CC:DD:EE:FF"
    assert not transport.is_connected
    assert client.calls[0]["pair"] is True


async def test_long_frames_go_in_20_byte_pieces(client: FakeClient) -> None:
    client.auto_reply = False
    transport = BleTransport(_device())
    await transport.connect()
    await transport.send(Telegram.decode(GO_SET_CP_SETPOINT_2_5M))
    assert client.writes == [GO_SET_CP_SETPOINT_2_5M[:20], GO_SET_CP_SETPOINT_2_5M[20:]]


async def test_a_reply_of_another_class_is_not_taken(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=1)
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES)
    client.notify(Telegram(0x24, 0xF8, 0xE7, (Apdu(7, 0, b"ALPHA\x00"),)).encode())
    assert not task.done()
    client.notify(measured_2026_11_09[0].reply)
    assert (await task).raw == measured_2026_11_09[0].reply


async def test_expect_rejects_a_frame_of_the_right_class(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=0.05)
    await transport.connect()
    task = await _pending(
        transport, PROCESS_VALUES, expect=lambda reply: reply.apdu.data[1:3] == b"\x02\x35"
    )
    client.notify(measured_2026_11_09[1].reply)  # motor state
    with pytest.raises(UnexpectedReply, match=r"1 frame\(s\) did not answer the request$"):
        await task
    assert not transport.is_connected


def _expect_process_values(reply: Telegram) -> bool:
    return reply.apdu.data[1:3] == b"\x02\x35"


async def test_a_frame_that_fails_expect_ends_the_wait_after_a_grace_period(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    motor = measured_2026_11_09[1].reply
    with patch.object(
        transport_module, "POLICY", replace(transport_module.POLICY, mismatch_grace=0.01)
    ):
        transport = BleTransport(_device(), request_timeout=30)
        await transport.connect()
        task = await _pending(transport, PROCESS_VALUES, expect=_expect_process_values)
        client.notify(motor)
        async with asyncio.timeout(1):  # not the 30 s request timeout
            with pytest.raises(UnexpectedReply, match="did not answer the request") as caught:
                await task
    assert caught.value.raw == motor
    assert not transport.is_connected
    with pytest.raises(ConnectionLost):
        await transport.request(PROCESS_VALUES)


async def test_a_matching_reply_within_the_grace_period_is_taken(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=30)
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES, expect=_expect_process_values)
    client.notify(measured_2026_11_09[1].reply)  # a stray motor state first
    await asyncio.sleep(0)
    assert not task.done()
    client.notify(measured_2026_11_09[0].reply)
    assert (await task).raw == measured_2026_11_09[0].reply
    assert transport.is_connected


async def test_a_long_false_start_does_not_swallow_the_reply(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=1)
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES)
    client.notify(bytes.fromhex("24 40 f8 e7 0a"))
    client.notify(measured_2026_11_09[0].reply)
    assert (await task).raw == measured_2026_11_09[0].reply


async def test_a_reply_in_slow_pieces_is_taken(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    """Some proxies leave more than half a second between the pieces of one reply."""
    client.auto_reply = False
    now = [0.0]
    assembler = partial(FrameAssembler, clock=lambda: now[0])
    with patch.object(transport_module, "FrameAssembler", assembler):
        transport = BleTransport(_device(), request_timeout=1)
    await transport.connect()
    reply = measured_2026_11_09[0].reply
    task = await _pending(transport, PROCESS_VALUES)
    for start in range(0, len(reply), 20):
        client.notify(reply[start : start + 20])
        now[0] += 0.65
    assert (await task).raw == reply


async def test_a_reply_that_never_completes_ends_at_the_deadline(
    client: FakeClient, measured_2026_11_09: list[Exchange]
) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=0.02)
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES)
    client.notify(measured_2026_11_09[0].reply[:20])
    with pytest.raises(RequestTimeout, match=r"1 piece\(s\) received"):
        await task
    assert not transport.is_connected


@pytest.mark.parametrize("arrives", ["before", "after"])
@pytest.mark.parametrize("part", [slice(0, 20), slice(20, 40), slice(20, None)])
async def test_leftovers_of_an_old_reply_never_join_the_next_one(
    client: FakeClient, measured_2026_11_09: list[Exchange], arrives: str, part: slice
) -> None:
    """Part of an old motor state, from before or just after the next request was sent."""
    client.auto_reply = False
    process, motor = measured_2026_11_09[0].reply, measured_2026_11_09[1].reply
    # The same object with other values: only the CRC tells its pieces from the new ones.
    old = Telegram.decode(motor)
    data = bytearray(old.apdu.data)
    data[-1] ^= 0x55
    data[10] ^= 0x55
    leftover = Telegram(old.sd, old.da, old.sa, (Apdu(10, 0, bytes(data)),)).encode()[part]
    transport = BleTransport(_device(), request_timeout=1)
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES)
    client.notify(process)
    await task
    if arrives == "before":
        client.notify(leftover)
    task = await _pending(transport, PROCESS_VALUES)
    if arrives == "after":
        client.notify(leftover)
    client.notify(motor)
    assert (await task).raw == motor


async def test_a_link_lost_while_subscribing_is_connection_lost(client: FakeClient) -> None:
    """The link was up, so a fresh one may do better: callers retry on ConnectionLost."""
    told: list[bool] = []

    async def start_notify(*_args: Any) -> None:
        client.drop()
        raise BleakError("Not connected")

    with patch.object(client, "start_notify", start_notify):
        transport = BleTransport(_device(), disconnected_callback=lambda: told.append(True))
        with pytest.raises(ConnectionLost, match="Not connected") as caught:
            await transport.connect()
    assert caught.value.__cause__ is not None
    assert not transport.is_connected
    assert told == [True]
    client.is_connected = True
    await transport.connect()  # the same transport can connect again


@pytest.mark.parametrize(
    "text",
    [
        "Not connected",
        "Bluetooth GATT Error address=AA:BB:CC:DD:EE:FF handle=21 error=133 description=Error",
    ],
)
async def test_a_lost_link_reported_by_the_error_alone_is_connection_lost(
    client: FakeClient, text: str
) -> None:
    """A proxy's error can arrive before its report that the link is down."""

    async def start_notify(*_args: Any) -> None:
        raise BleakError(text)

    with (
        patch.object(client, "start_notify", start_notify),
        pytest.raises(ConnectionLost, match=text[:13]),
    ):
        await BleTransport(_device()).connect()


async def test_a_refused_subscription_on_a_standing_link_is_not_connection_lost(
    client: FakeClient,
) -> None:
    async def start_notify(*_args: Any) -> None:
        raise BleakError("refused")

    transport = BleTransport(_device())
    await transport.connect()
    client.drop()  # an earlier link's end says nothing about this one
    client.is_connected = True
    with (
        patch.object(client, "start_notify", start_notify),
        pytest.raises(GrundfosConnectionError) as caught,
    ):
        await transport.connect()
    assert type(caught.value) is GrundfosConnectionError


async def test_an_error_reply_is_a_protocol_error(client: FakeClient) -> None:
    error = Telegram(SD_ERROR, 0xF8, 0xE7, (Apdu(10, 0, b"\x00"),)).encode()
    client.replies = {PROCESS_VALUES.encode(): error}
    transport = BleTransport(_device())
    await transport.connect()
    with pytest.raises(ProtocolError, match="error reply"):
        await transport.request(PROCESS_VALUES)


async def test_a_timeout_is_this_librarys_and_closes_the_link(client: FakeClient) -> None:
    client.auto_reply = False
    transport = BleTransport(_device(), request_timeout=0.01)
    await transport.connect()
    with pytest.raises(RequestTimeout, match="nothing received") as caught:
        await transport.request(PROCESS_VALUES)
    assert isinstance(caught.value, GrundfosConnectionError)
    assert not transport.is_connected
    with pytest.raises(ConnectionLost):
        await transport.request(PROCESS_VALUES)


async def test_a_lost_link_is_connection_lost(client: FakeClient) -> None:
    client.auto_reply = False
    transport = BleTransport(_device())
    await transport.connect()
    task = await _pending(transport, PROCESS_VALUES)
    client.drop()
    with pytest.raises(ConnectionLost):
        await task


@pytest.mark.parametrize(
    ("error", "expected", "code"),
    [
        (BleakError("Pairing failed due to error: 82"), PairingRequired, 82),
        (
            BleakError("[org.bluez.Error.AuthenticationFailed] Authentication Failed"),
            PairingRequired,
            None,
        ),
        (
            NotImplementedError("Pairing is not available in this version ESPHome"),
            PairingUnsupported,
            None,
        ),
        (BleakError("Pairing failed due to error: 99"), GrundfosConnectionError, 99),
    ],
    ids=["reason-82", "bluez", "no-pairing", "transient"],
)
async def test_connection_failures_become_this_librarys(
    error: Exception, expected: type[Exception], code: int | None
) -> None:
    async def establish(*_args: Any, **_kwargs: Any) -> Any:
        raise error

    with (
        patch.object(link_module, "establish_connection", establish),
        pytest.raises(GrundfosConnectionError) as caught,
    ):
        await BleTransport(_device(), max_attempts=1).connect()
    assert type(caught.value) is expected
    assert caught.value.error_code == code
    assert caught.value.__cause__ is not None


async def test_pairing_registers_the_bluez_agent_and_polling_does_not() -> None:
    seen: list[bool] = []

    @contextlib.asynccontextmanager
    async def agent(_device: BLEDevice, *, enabled: bool = True) -> AsyncIterator[None]:
        seen.append(enabled)
        yield

    with (
        patched_establish(FakeClient()),
        patch.object(link_module, "bluez_pairing_agent", agent),
    ):
        await BleTransport(_device(), pairing=True).connect()
        await BleTransport(_device()).connect()
    assert seen == [True, False]


def test_the_bluez_helpers_are_still_importable_from_here() -> None:
    assert remove_bluez_bond.__module__ == "ble_bond.bluez"
    assert transport_module.GENI_CHARACTERISTIC_UUID.startswith("859cffd1")
