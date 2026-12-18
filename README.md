# MMR DM Receiver Basic Plugin

A simple plugin for Meshtastic-Matrix-Relay that captures direct messages sent to the relay node and forwards them to a configured Matrix room.

## What It Does

- Receives direct text messages sent to your relay node
- Forwards them to a Matrix room for visibility
- Includes sender information in forwarded messages
- Requires minimal configuration

## Quick Setup

Add this to your MMR `config.yaml`. Replace `<full-commit-sha>` with the full
40-character SHA of the plugin commit you have reviewed:

```yaml
community-plugins:
  dm-rcv-basic:
    active: true
    repository: https://github.com/jeremiah-k/mmr-dm-rcv-basic.git
    commit: "<full-commit-sha>"
    dm_room: "!your-room-id:matrix.org" # Required: Matrix room for DMs
    dm_prefix: true # Optional: Show [DM] prefix (default: true)
```

Restart MMR after saving the configuration.

Invite the relay's Matrix account to the inbox room and give it permission to
send messages. Copy the room ID exactly as your Matrix client shows it
(`!room:server` or `!opaque`). Relays that support plugin-owned rooms can
accept inbox invitations using the configured room ID without a
`matrix_rooms` entry. If you configure a room alias instead, the plugin
resolves it when the first DM arrives and uses that room ID until restart.

Each forward allows up to 50 seconds for connecting, joining, waiting for room
state, and sending. Set `meshtastic.plugin_timeout: 60` in the relay
configuration to allow the plugin to report its own delivery outcome before
the relay stops waiting (the relay defaults to 5 seconds).

The plugin checks membership on the client it sends with, including after
reconnects.

If the inbox is encrypted, configure E2EE for the relay account so the plugin
can deliver messages there. For plaintext inboxes, the SDK must expose the
HTTP status of the encryption-state response; a matching 404 `M_NOT_FOUND` is
required before forwarding.

- Use a private inbox with an audience appropriate for direct messages.
- Everyone in that Matrix room can read the forwarded messages.
- Keep the inbox out of `matrix_rooms` unless ordinary conversation there
  should also reach the mesh.
- The plugin does not send Matrix replies back to the DM sender.
- Radio reactions are excluded from the inbox.

## Message Format

Messages appear as: `[DM] Longname (DeviceID): Message`

Names and message text preserve whitespace and literal Markdown or HTML
characters.

Plugin logs include sender IDs and message lengths, without DM text. The
relay itself can log packet content if full-packet debug logging is enabled.

Delivery is reported as sent, failed, or uncertain. The SDK may retry an HTTP
transaction with the same transaction ID; the plugin never starts a second
delivery attempt for an uncertain outcome. Messages are not stored for retry.

## Requirements

- MMRelay version 1.5.1 or later (mindroom-nio 1.4.12)
- A Matrix room ID where DMs should be forwarded
