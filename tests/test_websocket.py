"""Verify WebSocket client lifecycle and listener shutdown on receive errors."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedError,
    ConnectionClosedOK,
    WebSocketException,
)

from streamdeck.event_listener import FatalStreamError, StopStreaming
from streamdeck.websocket import WebSocketEventListener, WebSocketTransport


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


def test_start_send_and_stop(monkeypatch: pytest.MonkeyPatch, port_number: int) -> None:
    """Verify the client connects, serializes and sends events, and closes."""

    async def scenario() -> None:
        connection = Mock()
        connection.send = AsyncMock()
        connection.close = AsyncMock()
        connect_mock = AsyncMock(return_value=connection)
        monkeypatch.setattr("streamdeck.websocket.connect", connect_mock)
        client = WebSocketTransport(port_number)
        await client.start()
        connect_mock.assert_awaited_once_with(uri=f"ws://localhost:{port_number}")
        payload = {"event": "test", "payload": {"k": "v"}}
        await client.send_event(payload)
        connection.send.assert_awaited_once_with(json.dumps(payload))
        await client.stop()
        connection.close.assert_awaited_once()
        assert client._connection is None

    asyncio.run(scenario())


def test_async_context_manager_starts_and_closes_connection(
    monkeypatch: pytest.MonkeyPatch,
    port_number: int,
) -> None:
    """Verify the async context manager connects on entry and closes on exit."""

    async def scenario() -> None:
        connection = Mock()
        connection.close = AsyncMock()
        connect_mock = AsyncMock(return_value=connection)
        monkeypatch.setattr("streamdeck.websocket.connect", connect_mock)
        client = WebSocketTransport(port_number)
        async with client as active_client:
            assert active_client is client
            assert client._connection is connection
        connect_mock.assert_awaited_once_with(uri=f"ws://localhost:{port_number}")
        connection.close.assert_awaited_once()
        assert client._connection is None

    asyncio.run(scenario())


def test_listen_yields_frames_and_stops_on_connection_close(port_number: int) -> None:
    """Verify text and binary frames are yielded before connection closure stops streaming."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=["text", b"binary", ConnectionClosedOK(None, None)])
        client._connection = connection
        received: list[str | bytes] = []
        # Preserve messages received before the listener signals shutdown.
        with pytest.raises(StopStreaming):  # noqa: PT012
            async for message in WebSocketEventListener(client).listen():
                received.append(message)  # noqa: PERF401
        assert received == ["text", b"binary"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "error",
    [
        ConnectionClosedError(None, None),
        ConnectionClosed(None, None),
        WebSocketException("broken"),
        RuntimeError("unexpected receive failure"),
    ],
)
def test_listen_translates_receive_errors_to_fatal_stream_error(
    port_number: int,
    error: Exception,
) -> None:
    """Propagate abnormal receive failures and retain their original cause."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=error)
        transport._connection = connection

        with pytest.raises(FatalStreamError) as caught:
            await anext(WebSocketEventListener(transport).listen())

        assert caught.value.__cause__ is error

    asyncio.run(scenario())


def test_listen_logs_normal_closure(
    port_number: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log normal closure and request graceful shutdown."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=ConnectionClosedOK(None, None))
        transport._connection = connection

        with pytest.raises(StopStreaming):
            await anext(WebSocketEventListener(transport).listen())

    caplog.set_level(logging.DEBUG, logger="streamdeck.websocket")
    asyncio.run(scenario())
    assert "Connection was closed normally, stopping the listener." in caplog.text


def test_listen_preserves_cancellation(port_number: int) -> None:
    """Do not translate cancellation into a fatal stream failure."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=asyncio.CancelledError)
        transport._connection = connection

        with pytest.raises(asyncio.CancelledError):
            await anext(WebSocketEventListener(transport).listen())

    asyncio.run(scenario())


def test_websocket_context_groups_body_and_close_failures(port_number: int) -> None:
    """Propagate both ordinary errors if closing a failed scope also fails."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        primary = ValueError("body failed")
        cleanup = RuntimeError("close failed")
        client.stop = AsyncMock(side_effect=cleanup)

        with pytest.raises(
            ExceptionGroup, match="WebSocket execution and cleanup both failed"
        ) as caught:
            await client.__aexit__(type(primary), primary, None)

        assert caught.value.exceptions == (primary, cleanup)
        client.stop.assert_awaited_once()

    asyncio.run(scenario())


def test_websocket_context_propagates_new_cleanup_cancellation(port_number: int) -> None:
    """Do not suppress cancellation raised by cleanup during a failing scope."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        primary = ValueError("body failed")
        client.stop = AsyncMock(side_effect=asyncio.CancelledError("close cancelled"))

        with pytest.raises(asyncio.CancelledError, match="close cancelled"):
            await client.__aexit__(type(primary), primary, None)

    asyncio.run(scenario())


def test_listener_stop_does_not_close_transport(port_number: int) -> None:
    """The listener's stop hook leaves connection cleanup to the transport."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.close = AsyncMock()
        transport._connection = connection
        listener = WebSocketEventListener(transport)
        await listener.stop()
        connection.close.assert_not_awaited()
        assert transport._connection is connection
        await transport.stop()
        connection.close.assert_awaited_once()

    asyncio.run(scenario())
