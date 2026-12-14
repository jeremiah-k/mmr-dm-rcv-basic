"""
Basic Direct Message Receiver Plugin for MMRelay.

Captures direct messages sent to the relay node and forwards them
to a configured Matrix room for visibility and logging.

This is a simple, focused plugin that solves the core issue:
direct messages to the relay node are otherwise invisible to the relay operator.

Configuration:
    dm_room: Matrix room ID/alias where DMs should be forwarded (required)
    dm_prefix: Show [DM] prefix in messages (optional, default: true)

Example:
    community-plugins:
      dm-rcv-basic:
        active: true
        repository: https://github.com/jeremiah-k/mmr-dm-rcv-basic.git
        commit: "<full-commit-sha>"  # Replace with a reviewed commit SHA
        dm_room: "!dm-room:matrix.org"
        dm_prefix: true
"""

import asyncio
import enum
import re
from collections.abc import Callable, Mapping

from meshtastic.protobuf.portnums_pb2 import TEXT_MESSAGE_APP
from mmrelay.db_utils import get_longname
from mmrelay.matrix_utils import connect_matrix
from mmrelay.plugins.base_plugin import BasePlugin
from nio import (
    AsyncClient,
    JoinResponse,
    LocalProtocolError,
    RoomGetStateEventError,
    RoomGetStateEventResponse,
    RoomResolveAliasResponse,
    RoomSendError,
    RoomSendResponse,
)

_FORWARD_TIMEOUT_SECONDS = 50.0
_ROOM_SYNC_POLL_SECONDS = 0.1
_OPAQUE_ROOM_LOCALPART = re.compile(r"[A-Za-z0-9_-]+")


class _DeliveryOutcome(enum.Enum):
    """Delivery outcome reported internally for a consumed direct message.

    The handler consumes every claimed DM regardless of delivery; the
    delivery attempt itself reports sent, failed, or uncertain. Failed
    marks established non-delivery: a refusal before the send, a client
    error raised before any request left the process, or the server
    declining the event with a 4xx response. Uncertain covers any send
    whose outcome is not established — a timeout, a cancellation, an HTTP
    transport error, a 5xx server error, or a response that is not a
    valid confirmation — and is never retried and never downgraded to
    plaintext.
    """

    SENT = "sent"
    FAILED = "failed"
    UNCERTAIN = "uncertain"


def _is_room_reference(value: str) -> bool:
    """Check the shape of a room ID or alias without interpreting its server."""
    if not value.startswith(("!", "#")) or any(
        not character.isprintable() or character.isspace() for character in value
    ):
        return False
    try:
        if len(value.encode("utf-8")) > 255:
            return False
    except UnicodeEncodeError:
        return False

    localpart, separator, server = value[1:].partition(":")
    if separator:
        return bool(localpart and server)
    return value.startswith("!") and bool(_OPAQUE_ROOM_LOCALPART.fullmatch(localpart))


class Plugin(BasePlugin):
    """Basic Direct Message Receiver Plugin for Meshtastic-Matrix-relay.

    Captures direct messages sent to the relay node and forwards them
    to a configured Matrix room for visibility and logging.

    This solves the issue where direct messages to the relay node
    are otherwise invisible to the relay operator.

    Configuration:
        dm_room: Matrix room ID/alias where DMs should be forwarded (required)
        dm_prefix: Show [DM] prefix in messages (optional, default: true)

    Features:
        - Automatic DM detection using BasePlugin.is_direct_message()
        - Forwarding to configured Matrix room
        - Sender information included in forwarded messages
        - Comprehensive logging for debugging
        - Minimal dependencies and configuration
    """

    plugin_name = "dm-rcv-basic"
    handles_unmapped_rooms = True

    @property
    def description(self):
        """Get plugin description for help system."""
        return "Forward direct messages to Matrix room for visibility"

    def __init__(self):
        """
        Configure and validate plugin settings required to forward direct messages to a Matrix room.

        Reads and stores the required `dm_room` configuration and the optional `dm_prefix` flag (defaults to True). Raises ValueError if `dm_room` is not provided. Logs initialization status.
        Raises:
            ValueError: If the required `dm_room` configuration is missing.
        """
        super().__init__()

        # Validate required configuration
        dm_room = self.config.get("dm_room")
        if not isinstance(dm_room, str):
            raise ValueError("'dm_room' must be a Matrix room ID or alias")
        self.dm_room = dm_room.strip()
        if not _is_room_reference(self.dm_room):
            raise ValueError("'dm_room' must be a Matrix room ID or alias")

        # Optional configuration
        self.dm_prefix = self.config.get("dm_prefix", True)

        self.logger.info(
            f"Direct message plugin initialized - forwarding DMs to room: {self.dm_room}"
        )

        self._join_lock = asyncio.Lock()

    async def handle_meshtastic_message(
        self, packet, formatted_message, longname, meshnet_name
    ):
        """
        Process an incoming Meshtastic message and forward direct messages to the configured Matrix room.

        Parameters:
            packet (dict): Meshtastic message packet; expected to contain 'decoded' with 'text' for text messages and may include 'fromId'.
            formatted_message (str | None): Preformatted message text (not used by this handler).
            longname (str | None): Optional sender display name to use instead of resolving from the packet.
            meshnet_name (str | None): Mesh network name (not used by this handler).

        Returns:
            bool: True when a text DM is claimed, on every delivery outcome, so
                a failure cannot fall through to a general relay; False for
                packets this plugin does not handle.
        """

        if not isinstance(packet, Mapping):
            return False
        decoded = packet.get("decoded")
        if not isinstance(decoded, Mapping):
            self.logger.debug("Received non-text DM packet, ignoring")
            return False
        portnum = decoded.get("portnum")
        if portnum != "TEXT_MESSAGE_APP" and (
            type(portnum) is not int or portnum != TEXT_MESSAGE_APP
        ):
            return False
        if decoded.get("emoji") == 1 and decoded.get("replyId") is not None:
            return False
        message_text = decoded.get("text")
        if not isinstance(message_text, str) or not message_text.strip():
            self.logger.debug("Received empty or non-text packet, ignoring")
            return False
        if not await asyncio.to_thread(self.is_direct_message, packet):
            return False

        sender_id = packet.get("fromId")
        if not isinstance(sender_id, str) or not sender_id:
            sender_num = packet.get("from")
            sender_id = (
                f"!{sender_num:08x}"
                if type(sender_num) is int and 0 < sender_num < 0xFFFFFFFF
                else "unknown"
            )
        sender_longname = longname
        if not sender_longname:
            try:
                sender_longname = await asyncio.to_thread(get_longname, sender_id)
            except Exception as exc:
                self.logger.warning(
                    "Cannot resolve DM sender %s (%s)", sender_id, type(exc).__name__
                )
        if not isinstance(sender_longname, str) or not sender_longname:
            sender_longname = sender_id

        self.logger.info(
            "Received text DM from %s (%d characters)", sender_id, len(message_text)
        )

        # Forward to Matrix room. Consumption is retained on every delivery
        # outcome so a failure cannot fall through to a general relay.
        outcome = await self._forward_to_matrix(
            sender_longname, sender_id, message_text
        )
        self.logger.info(
            "DM from %s consumed; delivery outcome: %s", sender_id, outcome.value
        )

        return True  # Indicate we handled this message

    async def handle_room_message(self, room, event, full_message):
        """Handle Matrix commands - none needed for basic version."""

        # This basic version doesn't handle Matrix commands
        # It only forwards incoming DMs to the room
        return False

    def get_matrix_commands(self):
        """
        List Matrix commands the plugin supports.

        Returns:
            commands (list): List of command descriptors accepted by the plugin; empty if the plugin exposes no Matrix commands.
        """
        return []  # No commands in basic version

    def get_unmapped_room_ids(self) -> list[str]:
        """Declare the inbox for plugin-owned room invitation handling."""
        return [self.dm_room]

    async def _ensure_joined(self, matrix_client: AsyncClient) -> str | None:
        """Return the inbox ID once it appears in this client's joined rooms."""
        async with self._join_lock:
            target_room = self.dm_room
            if target_room.startswith("#"):
                response = await matrix_client.room_resolve_alias(target_room)
                if not isinstance(response, RoomResolveAliasResponse):
                    self.logger.error("Failed to resolve DM room alias %s", target_room)
                    return None
                resolved_id = response.room_id
                if (
                    not isinstance(resolved_id, str)
                    or not resolved_id.startswith("!")
                    or not _is_room_reference(resolved_id)
                ):
                    self.logger.error(
                        "Matrix returned an invalid room ID for DM alias %s",
                        target_room,
                    )
                    return None
                target_room = resolved_id
                self.dm_room = target_room

            if target_room in matrix_client.rooms:
                return target_room

            self.logger.info("Joining DM room %s", target_room)
            join_response = await matrix_client.join(target_room)
            if not isinstance(join_response, JoinResponse):
                self.logger.error("Failed to join DM room %s", target_room)
                return None
            if join_response.room_id != target_room:
                self.logger.error(
                    "Matrix returned a different room ID when joining DM room %s",
                    target_room,
                )
                return None

            # A client's synced event may still be set from an earlier sync.
            # The caller's deadline bounds this wait without clearing the event.
            while target_room not in matrix_client.rooms:
                await asyncio.sleep(_ROOM_SYNC_POLL_SECONDS)

            self.logger.info("Joined DM room %s", target_room)
            return target_room

    async def _inbox_encryption_state(
        self, matrix_client: AsyncClient, room_id: str
    ) -> bool | None:
        """Resolve encryption without trusting a default or stale room flag."""
        room = matrix_client.rooms.get(room_id)
        encrypted = getattr(room, "encrypted", None)
        if not isinstance(encrypted, bool):
            self.logger.error("DM room %s has no known encryption state", room_id)
            return None
        if encrypted:
            return True

        # A room can enter the client's room map before its encryption event
        # is applied. Only a matching server-side absence confirms plaintext.
        state = await matrix_client.room_get_state_event(room_id, "m.room.encryption")
        if isinstance(state, RoomGetStateEventResponse):
            if (
                state.room_id != room_id
                or state.event_type != "m.room.encryption"
                or state.state_key != ""
            ):
                self.logger.error(
                    "Cannot confirm encryption state of DM room %s", room_id
                )
                return None
            while True:
                current = matrix_client.rooms.get(room_id)
                flag = getattr(current, "encrypted", None)
                if flag is True:
                    return True
                if flag is not False:
                    self.logger.error(
                        "DM room %s has no known encryption state", room_id
                    )
                    return None
                await asyncio.sleep(_ROOM_SYNC_POLL_SECONDS)

        if not (
            isinstance(state, RoomGetStateEventError)
            and state.room_id == room_id
            and state.status_code == "M_NOT_FOUND"
            and getattr(state, "http_status", None) == 404
        ):
            self.logger.error("Cannot confirm encryption state of DM room %s", room_id)
            return None

        # Sync may have changed membership or encryption during the request.
        encrypted = getattr(matrix_client.rooms.get(room_id), "encrypted", None)
        if not isinstance(encrypted, bool):
            self.logger.error("DM room %s has no known encryption state", room_id)
            return None
        return encrypted

    async def _send_to_inbox(
        self, body: str, report_uncertain: Callable[[], None]
    ) -> _DeliveryOutcome:
        """Check membership and send using the same Matrix client.

        Returns the delivery outcome. Established non-deliveries report
        failed: a refusal before the send, a client error raised before any
        request left the process, or a 4xx server rejection. Everything
        else at or beyond the send that is not a confirmation reports an
        uncertain outcome. A cancellation propagates.
        """
        matrix_client = await connect_matrix()
        if matrix_client is None:
            self.logger.error("Failed to connect to Matrix to forward DM")
            return _DeliveryOutcome.FAILED
        room_id = await self._ensure_joined(matrix_client)
        if room_id is None:
            return _DeliveryOutcome.FAILED
        encrypted = await self._inbox_encryption_state(matrix_client, room_id)
        if encrypted is None:
            return _DeliveryOutcome.FAILED
        if encrypted and (
            getattr(matrix_client, "e2ee_enabled", False) is not True
            or getattr(matrix_client, "olm", None) is None
        ):
            self.logger.error(
                "Cannot forward DM to encrypted room %s without E2EE", room_id
            )
            return _DeliveryOutcome.FAILED

        try:
            response = await matrix_client.room_send(
                room_id=room_id,
                message_type="m.room.message",
                content={"msgtype": "m.text", "body": body},
                # Deliberate: MMRelay's E2EE policy is trust on first use and
                # delivers to unverified devices (docs/E2EE.md); refusing them
                # would drop every encrypted DM until the inbox devices are
                # verified.
                ignore_unverified_devices=True,
            )
        except asyncio.CancelledError:
            report_uncertain()
            self.logger.error(
                "DM delivery to Matrix room %s is uncertain; the send may have "
                "reached the server",
                room_id,
            )
            raise
        except UnicodeDecodeError as exc:
            # A response that cannot be decoded still arrives after the request
            # left the process, so the delivery outcome is unknown.
            self.logger.error(
                "DM delivery to Matrix room %s is uncertain (%s)",
                room_id,
                type(exc).__name__,
            )
            return _DeliveryOutcome.UNCERTAIN
        except (LocalProtocolError, ValueError, TypeError) as exc:
            # The client refused before any request left the process, so the
            # message was never dispatched. Exception details may include the
            # private message body.
            self.logger.error(
                "Failed to forward DM to Matrix room %s (%s)",
                room_id,
                type(exc).__name__,
            )
            return _DeliveryOutcome.FAILED
        except Exception as exc:
            # Transport errors leave the server outcome unknown, and their
            # details may include the private message body.
            self.logger.error(
                "DM delivery to Matrix room %s is uncertain (%s)",
                room_id,
                type(exc).__name__,
            )
            return _DeliveryOutcome.UNCERTAIN
        if (
            not isinstance(response, RoomSendResponse)
            or response.room_id != room_id
            or not response.event_id
        ):
            if (
                isinstance(response, RoomSendError)
                and isinstance(response.http_status, int)
                and 400 <= response.http_status < 500
            ):
                # The server declined the event; the DM was not delivered.
                self.logger.error(
                    "Matrix declined the DM to room %s (%s)",
                    room_id,
                    type(response).__name__,
                )
                return _DeliveryOutcome.FAILED
            self.logger.error(
                "DM delivery to Matrix room %s is uncertain; the send response "
                "is not a confirmation",
                room_id,
            )
            return _DeliveryOutcome.UNCERTAIN
        self.logger.info("Forwarded DM to Matrix room %s", room_id)
        return _DeliveryOutcome.SENT

    async def _forward_to_matrix(
        self, sender_longname: str, sender_id: str, message_text: str
    ) -> _DeliveryOutcome:
        """Forward literal text within one deadline for connection, join, and send."""
        prefix = "[DM] " if self.dm_prefix else ""
        body = f"{prefix}{sender_longname} ({sender_id}): {message_text}"
        outcome = _DeliveryOutcome.FAILED

        def report_uncertain() -> None:
            nonlocal outcome
            outcome = _DeliveryOutcome.UNCERTAIN

        try:
            outcome = await asyncio.wait_for(
                self._send_to_inbox(body, report_uncertain),
                timeout=_FORWARD_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            # An uncertain outcome was reported at the send itself; a timeout
            # elsewhere means the message was never dispatched.
            if outcome is not _DeliveryOutcome.UNCERTAIN:
                self.logger.error(
                    "Timed out forwarding DM to Matrix room %s", self.dm_room
                )
        except Exception as exc:
            # Server error details may include the private message body.
            self.logger.error("Failed to forward DM to Matrix (%s)", type(exc).__name__)
        return outcome
