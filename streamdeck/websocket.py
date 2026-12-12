"""Connect to Stream Deck's WebSocket server and send or receive events.

`WebSocketTransport` owns the connection and provides the raw async send and
receive operations. `WebSocketEventListener` is the connection's sole reader;
its async `listen()` iterator yields inbound messages to the
`EventListenerManager`, which merges them with messages from custom listeners.

Outbound commands use the same active connection through the transport's
`send_event()`. The `StreamDeckCommandSender` builds command payloads and
delegates sending to the transport. Connection setup and cleanup remain owned
by the runtime via the transport's async context manager.
"""

from __future__ import annotations

import json
import sys
from logging import getLogger
from typing import TYPE_CHECKING

from websockets.asyncio.client import connect
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedError,
    ConnectionClosedOK,
    WebSocketException,
)

from streamdeck.event_listener import EventListener, FatalStreamError, StopStreaming
from streamdeck.models.events import DEFAULT_EVENT_MODELS


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncIterator
    from types import TracebackType
    from typing import ClassVar

    from pydantic import JsonValue
    from typing_extensions import Self
    from websockets.asyncio.client import ClientConnection

    from streamdeck.models.events import EventBase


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
        """Close the connection, preserving failures from the managed scope.

        Raises:
            ExceptionGroup: If the managed scope and connection cleanup both fail.
        """
        try:
            await self.stop()
        except Exception as cleanup_error:
            if exc_val is None:
                raise
            if isinstance(exc_val, Exception):
                raise ExceptionGroup(
                    "WebSocket execution and cleanup both failed",
                    [exc_val, cleanup_error],
                ) from None
            logger.exception(
                "WebSocket cleanup failed while preserving %s",
                type(exc_val).__name__,
            )


class WebSocketEventListener(EventListener):
    """Yield Stream Deck messages received by a WebSocket transport."""

    event_models: ClassVar[list[type[EventBase]]] = DEFAULT_EVENT_MODELS

    def __init__(self, transport: WebSocketTransport) -> None:
        """Initialize the listener with the transport it reads from.

        Args:
            transport: Active Stream Deck WebSocket transport used to receive
                inbound frames.
        """
        self._transport = transport

    async def listen(self) -> AsyncIterator[str | bytes]:
        """Yield frames from the transport's single receive loop."""
        try:
            while True:
                yield await self._transport.receive()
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

    async def stop(self) -> None:
        """The runtime owns the transport; listener tasks are stopped by cancellation."""
