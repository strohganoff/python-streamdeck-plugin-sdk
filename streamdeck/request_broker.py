"""Forward outbound Stream Deck commands to the active transport."""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol


if TYPE_CHECKING:
    from pydantic import JsonValue


class AsyncEventSender(Protocol):
    """Narrow transport capability used by the request broker."""

    async def send_event(self, data: dict[str, JsonValue]) -> None:
        """Send a command event through the active transport.

        Args:
            data: JSON-compatible command event payload to send.

        Returns:
            None: This operation completes after the transport accepts the
                payload for sending.
        """
        ...


class RequestBroker:
    """Send Stream Deck commands through the active transport."""

    # TODO: Support waiting for matching response events (see PR #36).

    def __init__(self, sender: AsyncEventSender) -> None:
        """Initialize the broker with the capability used to send commands.

        Args:
            sender: Async sender that forwards command payloads to the active
                WebSocket transport.
        """
        self._sender = sender

    async def send_event(self, data: dict[str, JsonValue]) -> None:
        """Send a one-way command through the active WebSocket transport."""
        await self._sender.send_event(data)
