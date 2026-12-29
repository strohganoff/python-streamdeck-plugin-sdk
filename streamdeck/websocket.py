"""Connect to Stream Deck's WebSocket server and send or receive events.

`WebSocketTransport` owns the connection and provides the raw async send and
receive operations. `WebSocketEventListener` is the connection's sole reader;
its async `listen()` iterator decodes inbound frames and yields event models to
the `EventListenerManager`, which merges them with events from custom listeners.

Outbound commands use the same active connection through the transport's
`send_event()`. The `StreamDeckCommandSender` builds command payloads and
delegates sending to the transport. Connection setup and cleanup remain owned
by the runtime via the transport's async context manager.
"""

from __future__ import annotations

import asyncio
import json
import sys
from logging import getLogger
from typing import TYPE_CHECKING, cast

from pydantic import ValidationError
from websockets.asyncio.client import connect
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedError,
    ConnectionClosedOK,
    WebSocketException,
)

from streamdeck.event_listener import EventListener, FatalStreamError, StopStreaming


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from types import TracebackType

    from pydantic import JsonValue
    from typing_extensions import Self
    from websockets.asyncio.client import ClientConnection

    from streamdeck.models.events import EventBase
    from streamdeck.models.events.adapter import EventAdapter


logger = getLogger("streamdeck.websocket")


class WebSocketTransport:
    """Own the connection and provide raw asynchronous send and receive calls."""

    def __init__(self, port: int) -> None:
        """Initialize the transport for the local Stream Deck WebSocket server.

        The connection is established later by :meth:`start`, so constructing
        a transport does not perform network I/O.

        Args:
            port: The local port number provided by Stream Deck for the
                WebSocket connection.
        """
        self._port = port
        self._connection: ClientConnection | None = None

    async def send_event(self, data: dict[str, JsonValue]) -> None:
        """Serialize and send a command through the active connection."""
        if self._connection is None:
            raise ValueError("WebSocket connection not established yet.")

        await self._connection.send(json.dumps(data))

    async def receive(self) -> str | bytes:
        """Receive one frame from the connection.

        The WebSocket event listener is the sole caller of this method.
        """
        if self._connection is None:
            raise ValueError("WebSocket connection not established yet.")

        return await self._connection.recv()

    async def start(self) -> None:
        """Establish the Stream Deck connection."""
        try:
            self._connection = await connect(uri=f"ws://localhost:{self._port}")
        except ConnectionRefusedError:
            logger.exception(
                "Failed to connect to the WebSocket server. Make sure Stream Deck is running."
            )
            raise

    async def stop(self) -> None:
        """Close the connection if it was established."""
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    async def __aenter__(self) -> Self:
        """Open the connection and return this transport for an `async with` block.

        Returns:
            Self: The WebSocketTransport instance after connecting to the
                Stream Deck WebSocket server.
        """
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Finish closing the connection before propagating caller cancellation.

        Raises:
            ExceptionGroup: If the managed scope and connection cleanup both fail.
        """
        connection = cast("ClientConnection", self._connection)
        close_task = asyncio.create_task(connection.close(), name="streamdeck-websocket-close")
        primary = exc_val

        while not close_task.done():
            try:
                # Cancelling the wait leaves the close task running.
                await asyncio.wait({close_task})
            except asyncio.CancelledError as cancellation:  # noqa: PERF203
                if not isinstance(primary, asyncio.CancelledError):
                    primary = cancellation

        try:
            close_task.result()
        except Exception as cleanup_error:
            if primary is None:
                raise
            if isinstance(primary, Exception):
                raise ExceptionGroup(
                    "WebSocket execution and cleanup both failed",
                    [primary, cleanup_error],
                ) from None
            logger.exception(
                "WebSocket cleanup failed while preserving %s",
                type(primary).__name__,
            )
        else:
            self._connection = None

        if isinstance(primary, asyncio.CancelledError) and primary is not exc_val:
            raise primary from exc_val


class WebSocketEventListener(EventListener):
    """Decode and yield events received by a WebSocket transport."""

    def __init__(self, transport: WebSocketTransport, event_adapter: EventAdapter) -> None:
        """Initialize the listener with its transport and decoder.

        Args:
            transport: Active Stream Deck WebSocket transport used to receive
                inbound frames.
            event_adapter: Decoder configured with built-in and registered WebSocket models.
        """
        self._transport = transport
        self._event_adapter = event_adapter

    async def listen(self) -> AsyncGenerator[EventBase, None]:
        """Decode frames in the transport's single receive loop."""
        try:
            while True:
                frame = await self._transport.receive()
                try:
                    event = self._event_adapter.validate_json(frame)
                except ValidationError:
                    logger.exception("Error modeling event data.")
                    continue
                yield event
        except WebSocketException as exc:
            if isinstance(exc, ConnectionClosedOK):
                logger.debug("Connection was closed normally, stopping the listener.")
                raise StopStreaming from None
            if isinstance(exc, ConnectionClosedError):
                logger.exception("Connection was terminated with an error.")
            elif isinstance(exc, ConnectionClosed):
                logger.exception("Connection was already closed.")
            else:
                logger.exception("Connection closed due to an unexpected WebSocket error.")

            raise FatalStreamError("Failed to receive events from Stream Deck.") from exc
        except Exception as exc:
            logger.exception(
                "Unexpected error while receiving from Stream Deck; stopping the runtime."
            )
            raise FatalStreamError("Failed to receive events from Stream Deck.") from exc
