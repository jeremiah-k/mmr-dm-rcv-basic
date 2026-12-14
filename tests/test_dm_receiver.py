"""Exercise room joining against the MMRelay plugin API."""

import asyncio
import importlib.util
import logging
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from mmrelay import matrix_utils, meshtastic_utils
from mmrelay.plugins import base_plugin
from nio import (
    JoinResponse,
    LocalProtocolError,
    RoomGetStateEventError,
    RoomGetStateEventResponse,
    RoomResolveAliasResponse,
    RoomSendError,
    RoomSendResponse,
)

ROOM = "!inbox:example.org"
SPEC = importlib.util.spec_from_file_location(
    "dm_receiver", Path(__file__).parents[1] / "dm-rcv-basic.py"
)
receiver = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = receiver
SPEC.loader.exec_module(receiver)


@pytest.fixture
def plugin(monkeypatch):
    """Use real BasePlugin initialization with isolated configuration and logging."""
    monkeypatch.setattr(
        base_plugin,
        "config",
        {"community-plugins": {"dm-rcv-basic": {"active": True, "dm_room": ROOM}}},
    )
    monkeypatch.setattr(base_plugin, "get_logger", logging.getLogger)
    return receiver.Plugin()


def client(rooms=None):
    """Provide a Matrix client whose sync event is already set."""
    synced = asyncio.Event()
    synced.set()
    absent = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"},
        next(iter(rooms), ROOM) if rooms else ROOM,
    )
    absent.http_status = 404
    return SimpleNamespace(
        rooms={} if rooms is None else rooms,
        synced=synced,
        join=AsyncMock(return_value=JoinResponse(ROOM)),
        room_resolve_alias=AsyncMock(
            return_value=RoomResolveAliasResponse("#inbox:example.org", ROOM, [])
        ),
        room_get_state_event=AsyncMock(return_value=absent),
    )


def test_join_waits_for_room_state_after_an_earlier_sync(plugin):
    """A set sync event must not exhaust the wait before room state arrives."""

    async def scenario():
        matrix = client()

        async def join(room_id):
            asyncio.get_running_loop().call_later(
                0.01, matrix.rooms.update, {ROOM: object()}
            )
            return JoinResponse(room_id)

        matrix.join.side_effect = join
        assert await plugin._ensure_joined(matrix) == ROOM
        matrix.join.assert_awaited_once_with(ROOM)
        assert matrix.synced.is_set()

    asyncio.run(scenario())


def test_recreated_client_rejoins_room(plugin, monkeypatch):
    """Cached membership from another client must not bypass joining."""

    async def scenario():
        first = client({ROOM: SimpleNamespace(encrypted=False)})
        second = client()

        async def join(room_id):
            second.rooms[room_id] = SimpleNamespace(encrypted=False)
            return JoinResponse(room_id)

        second.join.side_effect = join
        first.room_send = AsyncMock(return_value=send_response("$first", ROOM))
        second.room_send = AsyncMock(return_value=send_response("$second", ROOM))
        monkeypatch.setattr(
            receiver, "connect_matrix", AsyncMock(side_effect=[first, second])
        )
        await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "first")
        await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "second")
        second.join.assert_awaited_once_with(ROOM)
        first.room_send.assert_awaited_once()
        second.room_send.assert_awaited_once()

    asyncio.run(scenario())


def test_concurrent_forwards_share_a_join(plugin):
    """Serialize joining while allowing both forwards to observe room state."""

    async def scenario():
        matrix = client()

        async def join(room_id):
            await asyncio.sleep(0)
            matrix.rooms[room_id] = object()
            return JoinResponse(room_id)

        matrix.join.side_effect = join
        assert await asyncio.gather(
            plugin._ensure_joined(matrix), plugin._ensure_joined(matrix)
        ) == [ROOM, ROOM]
        matrix.join.assert_awaited_once_with(ROOM)

    asyncio.run(scenario())


def test_room_sync_timeout_is_bounded_and_retryable(plugin, monkeypatch, caplog):
    """Missing room state refuses delivery without caching a successful join."""

    async def scenario():
        matrix = client()
        matrix.room_send = AsyncMock(return_value=send_response("$event", ROOM))
        monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.01)
        monkeypatch.setattr(receiver, "connect_matrix", AsyncMock(return_value=matrix))
        await asyncio.wait_for(
            plugin._forward_to_matrix("Sender", "!a4bf9d0c", "first"), timeout=1
        )
        assert "Timed out forwarding DM" in caplog.text
        matrix.room_send.assert_not_awaited()

        matrix.rooms[ROOM] = SimpleNamespace(encrypted=False)
        monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 1)
        await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "second")
        matrix.join.assert_awaited_once_with(ROOM)
        matrix.room_send.assert_awaited_once()

    asyncio.run(scenario())


def test_alias_resolution_registers_the_internal_room_id(plugin):
    """Room ownership follows alias resolution without requiring matrix_rooms."""
    plugin.dm_room = "#inbox:example.org"
    matrix = client({ROOM: object()})
    assert asyncio.run(plugin._ensure_joined(matrix)) == ROOM
    assert plugin.handles_unmapped_rooms is True
    assert plugin.get_unmapped_room_ids() == [ROOM]
    matrix.join.assert_not_awaited()


def test_inbox_ownership_does_not_expose_matrix_commands(plugin):
    """Declare the configured inbox before a first DM without adding commands."""
    assert plugin.handles_unmapped_rooms is True
    assert plugin.get_unmapped_room_ids() == [ROOM]
    assert plugin.get_matrix_commands() == []


@pytest.mark.parametrize(
    "room",
    [None, True, 123, "", "room", "!:server", "!room:", "#inbox", "!a b", "!a/b"],
)
def test_invalid_inbox_configuration_is_rejected(plugin, room):
    """Reject room values that cannot identify a Matrix room or alias."""
    plugin.config["dm_room"] = room
    with pytest.raises(ValueError, match="dm_room"):
        receiver.Plugin()


def test_modern_room_id_is_accepted(plugin):
    """Recognize Matrix v12 room IDs without a server suffix."""
    plugin.config["dm_room"] = "!opaque-room_id"
    inbox = receiver.Plugin()
    assert inbox.get_unmapped_room_ids() == ["!opaque-room_id"]


def test_join_cannot_redirect_an_inbox(plugin, monkeypatch):
    """A different joined room cannot replace the configured destination."""
    other_room = "!other:example.org"
    matrix = client({other_room: SimpleNamespace(encrypted=False)})
    matrix.join.return_value = JoinResponse(other_room)
    matrix.room_send = AsyncMock()
    monkeypatch.setattr(receiver, "connect_matrix", AsyncMock(return_value=matrix))

    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))

    assert plugin.get_unmapped_room_ids() == [ROOM]
    matrix.room_send.assert_not_awaited()


def test_alias_resolution_requires_a_room_id(plugin, monkeypatch):
    """Refuse malformed alias results before attempting to join."""
    alias = "#inbox:example.org"
    plugin.dm_room = alias
    matrix = client()
    matrix.room_resolve_alias.return_value = RoomResolveAliasResponse(alias, alias, [])
    matrix.room_send = AsyncMock()
    monkeypatch.setattr(receiver, "connect_matrix", AsyncMock(return_value=matrix))

    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))

    assert plugin.get_unmapped_room_ids() == [alias]
    matrix.join.assert_not_awaited()
    matrix.room_send.assert_not_awaited()


def test_alias_repointing_cannot_redirect_delivery(plugin, monkeypatch):
    """A resolved inbox stays pinned when its alias is later re-pointed."""

    async def scenario():
        matrix = client({"!room-a:example.org": SimpleNamespace(encrypted=False)})
        matrix.room_resolve_alias.return_value = RoomResolveAliasResponse(
            "#inbox:example.org", "!room-a:example.org", []
        )
        matrix.room_send = AsyncMock(
            return_value=send_response("$event", "!room-a:example.org")
        )
        monkeypatch.setattr(receiver, "connect_matrix", AsyncMock(return_value=matrix))
        plugin.dm_room = "#inbox:example.org"
        assert (
            await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "first")
            is receiver._DeliveryOutcome.SENT
        )

        matrix.room_resolve_alias.return_value = RoomResolveAliasResponse(
            "#inbox:example.org", "!room-b:example.org", []
        )
        assert (
            await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "second")
            is receiver._DeliveryOutcome.SENT
        )
        matrix.room_resolve_alias.assert_awaited_once()
        assert plugin.get_unmapped_room_ids() == ["!room-a:example.org"]
        assert [
            call.kwargs["room_id"] for call in matrix.room_send.await_args_list
        ] == ["!room-a:example.org", "!room-a:example.org"]

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["no_client", "join_error", "alias_error"])
def test_join_failures_refuse_delivery(plugin, monkeypatch, failure):
    """Connection, join and alias failures leave the room unavailable."""
    matrix = client()
    if failure == "no_client":
        matrix = None
    elif failure == "join_error":
        matrix.join.return_value = SimpleNamespace(message="Forbidden")
    else:
        plugin.dm_room = "#inbox:example.org"
        matrix.room_resolve_alias.return_value = SimpleNamespace(message="Not found")
    monkeypatch.setattr(receiver, "connect_matrix", AsyncMock(return_value=matrix))
    if matrix is not None:
        matrix.room_send = AsyncMock()
    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))
    if matrix is not None:
        matrix.room_send.assert_not_awaited()


def test_join_cancellation_propagates_and_releases_lock(plugin):
    """Relay shutdown must cancel a pending join and permit a later retry."""

    async def scenario():
        matrix = client()
        matrix.join.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await plugin._ensure_joined(matrix)
        assert not plugin._join_lock.locked()
        matrix.rooms[ROOM] = object()
        assert await plugin._ensure_joined(matrix) == ROOM

    asyncio.run(scenario())


@pytest.fixture
def delivery(plugin, monkeypatch):
    """Keep the real DM detector while replacing network I/O."""
    monkeypatch.setattr(
        meshtastic_utils,
        "connect_meshtastic",
        lambda: SimpleNamespace(myInfo=SimpleNamespace(my_node_num=0x12345678)),
    )
    matrix = client({ROOM: SimpleNamespace(encrypted=False)})
    matrix.room_send = AsyncMock(return_value=send_response("$event", ROOM))
    connect = AsyncMock(return_value=matrix)
    monkeypatch.setattr(receiver, "connect_matrix", connect)
    monkeypatch.setattr(
        matrix_utils,
        "connect_matrix",
        AsyncMock(side_effect=AssertionError("Must send with the checked client")),
    )
    return matrix


def packet(**overrides):
    """Build a direct text packet with the fields supplied by Meshtastic."""
    value = {
        "to": 0x12345678,
        "from": 0xA4BF9D0C,
        "fromId": "!a4bf9d0c",
        "decoded": {"portnum": "TEXT_MESSAGE_APP", "text": "hello"},
    }
    value.update(overrides)
    return value


def send_response(event_id: str, room_id: str, status: int = 200) -> RoomSendResponse:
    """Attach the HTTP response status as the SDK does for real sends."""
    response = RoomSendResponse(event_id, room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def send_error(
    errcode: str, message: str, http_status: int | None = None
) -> RoomSendError:
    """Build a RoomSendError as nio parses one, with the transport status."""
    error = RoomSendError.from_dict({"errcode": errcode, "error": message}, ROOM)
    error.http_status = http_status
    return error


@pytest.mark.parametrize("prefix", [True, False])
def test_dm_body_is_literal_and_blocking_helpers_run_off_loop(
    plugin, delivery, monkeypatch, caplog, prefix
):
    """Preserve untrusted text and keep node/database lookups off the event loop."""
    loop_thread = threading.get_ident()
    text = "  **private** <b>message</b>\nsecond line  "
    name = "Sender **name**"

    def get_node_id():
        assert threading.get_ident() != loop_thread
        return 0x12345678

    def get_name(sender_id):
        assert threading.get_ident() != loop_thread
        assert sender_id == "!a4bf9d0c"
        return name

    monkeypatch.setattr(plugin, "get_my_node_id", get_node_id)
    monkeypatch.setattr(receiver, "get_longname", get_name)
    plugin.dm_prefix = prefix
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(
                plugin.handle_meshtastic_message(
                    packet(decoded={"portnum": 1, "text": text}),
                    "unused",
                    None,
                    "unused",
                )
            )
            is True
        )
    delivery.room_send.assert_awaited_once_with(
        room_id=ROOM,
        message_type="m.room.message",
        content={
            "msgtype": "m.text",
            "body": f"{'[DM] ' if prefix else ''}{name} (!a4bf9d0c): {text}",
        },
        ignore_unverified_devices=True,
    )
    assert "private" not in caplog.text
    assert "Forwarded DM" in caplog.text


@pytest.mark.parametrize("destination", [None, 0xFFFFFFFF, 0x87654321])
def test_packets_not_addressed_to_relay_are_ignored(plugin, delivery, destination):
    """Other recipients and broadcasts must never enter the private inbox."""
    assert (
        asyncio.run(
            plugin.handle_meshtastic_message(packet(to=destination), "", "Sender", "")
        )
        is False
    )
    delivery.room_send.assert_not_awaited()


@pytest.mark.parametrize(
    "incoming",
    [
        None,
        {},
        packet(decoded=None),
        packet(decoded={}),
        packet(decoded={"text": None}),
        packet(decoded={"text": 123}),
        packet(decoded={"text": b"binary"}),
        packet(decoded={"text": " \n "}),
    ],
)
def test_malformed_or_empty_text_is_ignored(plugin, delivery, incoming):
    """Malformed decoder output must not raise or send content to Matrix."""
    assert (
        asyncio.run(plugin.handle_meshtastic_message(incoming, "", "Sender", ""))
        is False
    )
    delivery.room_send.assert_not_awaited()


@pytest.mark.parametrize(
    "decoded",
    [
        {"portnum": "DETECTION_SENSOR_APP", "text": "sensor event"},
        {"portnum": True, "text": "invalid port"},
        {"portnum": "TEXT_MESSAGE_APP", "text": "🙂", "emoji": 1, "replyId": 9},
    ],
)
def test_text_on_other_ports_and_reactions_are_not_forwarded(plugin, delivery, decoded):
    """Only received text messages enter the inbox."""
    assert not asyncio.run(
        plugin.handle_meshtastic_message(packet(decoded=decoded), "", "Sender", "")
    )
    delivery.room_send.assert_not_awaited()


def test_plaintext_room_is_confirmed_with_the_server(plugin, delivery):
    """A default encrypted flag is confirmed with the server before plaintext."""
    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "hello"))

    delivery.room_get_state_event.assert_awaited_once_with(ROOM, "m.room.encryption")
    delivery.room_send.assert_awaited_once()


def test_late_encryption_event_waits_for_sync_before_sending(plugin, delivery):
    """An encryption event the server holds is never bypassed as plaintext."""
    delivery.room_get_state_event.return_value = RoomGetStateEventResponse(
        content={"algorithm": "m.megolm.v1.aes-sha2"},
        event_type="m.room.encryption",
        state_key="",
        room_id=ROOM,
    )
    delivery.e2ee_enabled = True
    delivery.olm = object()
    room = delivery.rooms[ROOM]

    async def scenario():
        asyncio.get_running_loop().call_later(0.05, setattr, room, "encrypted", True)
        await plugin._forward_to_matrix("Sender", "!a4bf9d0c", "hello")

    asyncio.run(scenario())
    delivery.room_send.assert_awaited_once()


def test_unapplied_encryption_event_refuses_plaintext(
    plugin, delivery, monkeypatch, caplog
):
    """No plaintext leaves while the encryption state is unapplied."""
    delivery.room_get_state_event.return_value = RoomGetStateEventResponse(
        content={"algorithm": "m.megolm.v1.aes-sha2"},
        event_type="m.room.encryption",
        state_key="",
        room_id=ROOM,
    )
    monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.05)

    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))

    delivery.room_send.assert_not_awaited()
    assert "Timed out forwarding DM" in caplog.text


def test_unknown_room_encryption_state_refuses_send(plugin, delivery, caplog):
    """A failed encryption-state query is never treated as plaintext."""
    delivery.room_get_state_event.return_value = RoomGetStateEventError.from_dict(
        {"errcode": "M_FORBIDDEN", "error": "Not allowed"}, ROOM
    )

    asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))

    delivery.room_send.assert_not_awaited()
    assert "Cannot confirm encryption state" in caplog.text


@pytest.mark.parametrize(
    ("configured", "crypto_loaded", "should_send"),
    [(False, False, False), (True, False, False), (True, True, True)],
)
def test_encrypted_room_requires_working_e2ee(
    plugin, delivery, configured, crypto_loaded, should_send
):
    """Keep private messages out of an encrypted room when crypto is unavailable."""
    delivery.rooms[ROOM].encrypted = True
    delivery.e2ee_enabled = configured
    delivery.olm = object() if crypto_loaded else None

    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))

    assert delivery.room_send.await_count == int(should_send)


@pytest.mark.parametrize("flag", [None, 0, 1, "false"])
def test_encryption_flag_must_be_boolean(plugin, delivery, caplog, flag):
    """A room without a real boolean encryption flag never receives a DM."""
    delivery.rooms[ROOM].encrypted = flag
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    delivery.room_send.assert_not_awaited()
    assert "delivery outcome: failed" in caplog.text


def test_send_timeout_cancels_the_pending_send(plugin, delivery, monkeypatch, caplog):
    """Time out the entire forward, including a send after an immediate join."""
    cancelled = False

    async def pending_send(**kwargs):
        nonlocal cancelled
        try:
            await asyncio.Future()
        finally:
            cancelled = True

    delivery.room_send.side_effect = pending_send
    monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.01)

    with caplog.at_level(logging.INFO):
        asyncio.run(plugin._forward_to_matrix("Sender", "!a4bf9d0c", "private"))

    assert cancelled
    assert "is uncertain" in caplog.text
    assert "Timed out forwarding DM" not in caplog.text
    delivery.room_send.assert_awaited_once()


def test_numeric_sender_is_normalized_for_lookup_and_display(
    plugin, delivery, monkeypatch
):
    """Packets without fromId retain an identifiable sender from the node number."""
    get_name = Mock(return_value=None)
    monkeypatch.setattr(receiver, "get_longname", get_name)
    assert (
        asyncio.run(plugin.handle_meshtastic_message(packet(fromId=None), "", None, ""))
        is True
    )
    get_name.assert_called_once_with("!a4bf9d0c")
    assert delivery.room_send.call_args.kwargs["content"]["body"] == (
        "[DM] !a4bf9d0c (!a4bf9d0c): hello"
    )


@pytest.mark.parametrize(
    "response",
    [
        None,
        send_error("M_UNKNOWN", "Forbidden"),
        send_error("M_LIMIT_EXCEEDED", "Overloaded", 502),
        RoomSendError("Forbidden", status_code=403),
        send_response("", ROOM),
        send_response("$event", "!other:example.org"),
        send_response("$event", ROOM, 500),
        send_response("not-an-event-id", ROOM),
        RoomSendResponse("$event", ROOM),
        send_error("M_FORBIDDEN", "Forbidden", 403),
    ],
)
def test_unconfirmed_sends_are_reported_uncertain(plugin, delivery, caplog, response):
    """Anything but a valid confirmation leaves the delivery outcome unknown."""
    delivery.room_send.return_value = response
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert "delivery outcome: uncertain" in caplog.text
    assert "Forwarded DM" not in caplog.text


def test_client_declined_sends_report_failed(plugin, delivery, caplog):
    """A 4xx rejection is an established non-delivery, not an unknown."""
    delivery.config = SimpleNamespace(max_timeouts=0)
    delivery.room_send.return_value = send_error("M_FORBIDDEN", "Forbidden", 403)
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert delivery.room_send.await_count == 1
    assert "delivery outcome: failed" in caplog.text
    assert "Forwarded DM" not in caplog.text
    assert "Forbidden" not in caplog.text


@pytest.mark.parametrize(
    "exception",
    [
        LocalProtocolError("unknown room"),
        ValueError("malformed content"),
        TypeError("malformed content"),
    ],
)
def test_sdk_send_errors_without_phase_evidence_are_uncertain(
    plugin, delivery, caplog, exception
):
    """An exception from the public send method cannot establish its phase."""
    delivery.room_send.side_effect = exception
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert delivery.room_send.await_count == 1
    assert "delivery outcome: uncertain" in caplog.text
    assert "unknown room" not in caplog.text
    assert "malformed content" not in caplog.text


def test_response_decode_error_is_reported_uncertain(plugin, delivery, caplog):
    """A response that cannot be decoded arrives after the request left."""
    delivery.room_send.side_effect = UnicodeDecodeError(
        "utf-8", b"\xff", 0, 1, "invalid start byte"
    )
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert delivery.room_send.await_count == 1
    assert "delivery outcome: uncertain" in caplog.text
    assert "Forwarded DM" not in caplog.text


@pytest.mark.parametrize(
    "exception",
    [ConnectionError("private payload in an exception"), RuntimeError("boom")],
)
def test_send_exception_after_dispatch_is_uncertain(
    plugin, delivery, caplog, exception
):
    """An exception at the send is uncertain and never forwarded a second time."""
    delivery.room_send.side_effect = exception
    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert delivery.room_send.await_count == 1
    assert "delivery outcome: uncertain" in caplog.text
    assert "Failed to forward DM" not in caplog.text
    assert "private payload" not in caplog.text


def test_delivery_cancellation_propagates(plugin, delivery):
    """Do not suppress relay shutdown while sending a DM."""
    delivery.room_send.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))


@pytest.mark.parametrize("change", ["encrypted", "left", "invalid"])
def test_inbox_state_is_rechecked_after_plaintext_query(plugin, delivery, change):
    """A stale negative encryption query cannot authorize a plaintext send."""
    absent = delivery.room_get_state_event.return_value

    async def query(*args):
        if change == "left":
            delivery.rooms.clear()
        else:
            delivery.rooms[ROOM].encrypted = True if change == "encrypted" else None
        return absent

    delivery.room_get_state_event.side_effect = query
    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    delivery.room_send.assert_not_awaited()


@pytest.mark.parametrize("status", [None, 403, 500])
def test_plaintext_requires_an_http_not_found_response(plugin, delivery, status):
    """The errcode alone does not establish that the encryption event is absent."""
    delivery.room_get_state_event.return_value.http_status = status
    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    delivery.room_send.assert_not_awaited()


def test_plaintext_query_must_refer_to_the_inbox(plugin, delivery):
    """Do not use another room's state to authorize the private inbox."""
    delivery.room_get_state_event.return_value.room_id = "!other:example.org"
    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    delivery.room_send.assert_not_awaited()


def test_encryption_applied_during_query_uses_e2ee(plugin, delivery):
    """A newly applied encryption flag may proceed with a working crypto store."""
    absent = delivery.room_get_state_event.return_value
    delivery.e2ee_enabled = True
    delivery.olm = object()

    async def query(*args):
        delivery.rooms[ROOM].encrypted = True
        return absent

    delivery.room_get_state_event.side_effect = query
    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    delivery.room_send.assert_awaited_once()


def test_sender_lookup_failure_does_not_discard_a_claimed_dm(
    plugin, delivery, monkeypatch, caplog
):
    """Sender metadata is optional once the packet has been claimed."""
    monkeypatch.setattr(receiver, "get_longname", Mock(side_effect=OSError("private")))
    assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", None, ""))
    assert delivery.room_send.call_args.kwargs["content"]["body"] == (
        "[DM] !a4bf9d0c (!a4bf9d0c): hello"
    )
    assert "private" not in caplog.text


@pytest.mark.parametrize(
    ("control", "outcome", "sends"),
    [
        ("missing_state", "failed", 0),
        ("alias_mismatch", "failed", 0),
        ("failed_join", "failed", 0),
        ("delayed_sync", "sent", 1),
        ("timeout_after_dispatch", "uncertain", 1),
        ("unexpected_response", "uncertain", 1),
    ],
)
def test_dm_is_consumed_on_every_delivery_outcome(
    plugin, delivery, monkeypatch, caplog, control, outcome, sends
):
    """Every delivery outcome keeps the DM consumed by this handler."""
    if control == "missing_state":
        delivery.rooms.clear()
        monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.01)
    elif control == "alias_mismatch":
        delivery.rooms.clear()
        delivery.join.return_value = JoinResponse("!other:example.org")
    elif control == "failed_join":
        delivery.rooms.clear()
        delivery.join.return_value = SimpleNamespace(message="Forbidden")
    elif control == "delayed_sync":
        delivery.rooms.clear()

        def join(room_id):
            asyncio.get_running_loop().call_later(
                0.01, delivery.rooms.update, {ROOM: SimpleNamespace(encrypted=False)}
            )
            return JoinResponse(room_id)

        delivery.join.side_effect = join
    elif control == "timeout_after_dispatch":
        monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.01)

        async def pending_send(**kwargs):
            await asyncio.Future()

        delivery.room_send.side_effect = pending_send
    else:
        delivery.room_send.return_value = send_response("", ROOM)

    with caplog.at_level(logging.INFO):
        assert (
            asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
            is True
        )
    assert delivery.room_send.await_count == sends
    assert f"delivery outcome: {outcome}" in caplog.text
    if control == "alias_mismatch":
        assert plugin.get_unmapped_room_ids() == [ROOM]


def test_ambiguous_timeout_is_never_resent(plugin, delivery, monkeypatch, caplog):
    """An uncertain send is neither retried nor downgraded to plaintext."""

    async def pending_send(**kwargs):
        await asyncio.Future()

    delivery.room_send.side_effect = pending_send
    monkeypatch.setattr(receiver, "_FORWARD_TIMEOUT_SECONDS", 0.01)

    async def scenario():
        assert (
            await plugin.handle_meshtastic_message(packet(), "", "Sender", "") is True
        )
        assert delivery.room_send.await_count == 1
        assert "uncertain" in caplog.text
        assert delivery.rooms[ROOM].encrypted is False

        delivery.room_send.side_effect = None
        delivery.room_send.return_value = send_response("$later", ROOM)
        assert (
            await plugin.handle_meshtastic_message(
                packet(decoded={"portnum": "TEXT_MESSAGE_APP", "text": "later note"}),
                "",
                "Sender",
                "",
            )
            is True
        )
        assert delivery.room_send.await_count == 2
        first, second = (
            call.kwargs["content"]["body"]
            for call in delivery.room_send.await_args_list
        )
        assert first.endswith(": hello")
        assert second.endswith(": later note")

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())


def test_http_rejection_after_possible_sdk_retry_is_uncertain(plugin, delivery, caplog):
    """A later rejection does not disprove an earlier accepted transaction."""
    delivery.config = SimpleNamespace(max_timeouts=1)
    delivery.room_send.return_value = send_error("M_FORBIDDEN", "Forbidden", 403)
    with caplog.at_level(logging.INFO):
        assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    assert "delivery outcome: uncertain" in caplog.text
    delivery.room_send.assert_awaited_once()


def test_rejection_for_another_room_is_not_a_delivery_result(plugin, delivery, caplog):
    delivery.config = SimpleNamespace(max_timeouts=0)
    response = send_error("M_FORBIDDEN", "Forbidden", 403)
    response.room_id = "!other:example.org"
    delivery.room_send.return_value = response
    with caplog.at_level(logging.INFO):
        assert asyncio.run(plugin.handle_meshtastic_message(packet(), "", "Sender", ""))
    assert "delivery outcome: uncertain" in caplog.text
