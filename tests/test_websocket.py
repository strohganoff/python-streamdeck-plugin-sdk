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

from streamdeck.event_listener import StopStreaming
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
        connection.recv = AsyncMock(side_effect=["text", b"binary", ConnectionClosed(None, None)])
        client._connection = connection
        received: list[str | bytes] = []
        # Preserve messages received before the listener signals shutdown.
        with pytest.raises(StopStreaming):  # noqa: PT012
            async for message in WebSocketEventListener(client).listen():
                received.append(message)  # noqa: PERF401
        assert received == ["text", b"binary"]

    asyncio.run(scenario())


def test_listen_translates_websocket_errors_to_stop_streaming(port_number: int) -> None:
    """Verify WebSocket receive errors request stream-wide shutdown."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=WebSocketException("broken"))
        client._connection = connection
        with pytest.raises(StopStreaming):
            async for _ in WebSocketEventListener(client).listen():
                pass

    asyncio.run(scenario())


def test_listen_translates_unexpected_receive_errors_to_stop_streaming(
    port_number: int,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify unexpected receive failures are logged and request stream-wide shutdown."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=RuntimeError("unexpected receive failure"))
        client._connection = connection
        with pytest.raises(StopStreaming):
            async for _ in WebSocketEventListener(client).listen():
                pass

    asyncio.run(scenario())

    assert "Unexpected error while receiving from Stream Deck; stopping the runtime." in caplog.text


@pytest.mark.parametrize(
    ("error", "level", "message"),
    [
        (
            ConnectionClosedOK(None, None),
            logging.DEBUG,
            "Connection was closed normally, stopping the listener.",
        ),
        (
            ConnectionClosedError(None, None),
            logging.ERROR,
            "Connection was terminated with an error.",
        ),
        (ConnectionClosed(None, None), logging.ERROR, "Connection was already closed."),
        (
            WebSocketException("broken"),
            logging.ERROR,
            "Connection closed due to an unexpected WebSocket error.",
        ),
    ],
)
def test_listen_logs_websocket_exception_type(
    port_number: int,
    caplog: pytest.LogCaptureFixture,
    error: WebSocketException,
    level: int,
    message: str,
) -> None:
    """Verify WebSocket exception types produce the expected log messages and levels."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=error)
        client._connection = connection
        with pytest.raises(StopStreaming):
            async for _ in WebSocketEventListener(client).listen():
                pass

    caplog.set_level(logging.DEBUG, logger="streamdeck.websocket")
    asyncio.run(scenario())

    record = next(record for record in caplog.records if record.name == "streamdeck.websocket")
    assert record.levelno == level
    assert record.message == message


def test_websocket_context_groups_body_and_close_failures(
    monkeypatch: pytest.MonkeyPatch, port_number: int
) -> None:
    """Propagate both ordinary errors if closing a failed scope also fails."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        primary = ValueError("body failed")
        cleanup = RuntimeError("close failed")
        connection = Mock(close=AsyncMock(side_effect=cleanup))
        monkeypatch.setattr("streamdeck.websocket.connect", AsyncMock(return_value=connection))

        with pytest.raises(
            ExceptionGroup, match="WebSocket execution and cleanup both failed"
        ) as caught:
            async with client:
                raise primary

        assert caught.value.exceptions == (primary, cleanup)
        connection.close.assert_awaited_once()

    asyncio.run(scenario())


def test_websocket_context_propagates_new_cleanup_cancellation(
    monkeypatch: pytest.MonkeyPatch, port_number: int
) -> None:
    """Do not suppress cancellation raised by cleanup during a failing scope."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        primary = ValueError("body failed")
        close_error = asyncio.CancelledError("close cancelled")
        connection = Mock(close=AsyncMock(side_effect=close_error))
        monkeypatch.setattr("streamdeck.websocket.connect", AsyncMock(return_value=connection))

        with pytest.raises(asyncio.CancelledError):
            async with client:
                raise primary

    asyncio.run(scenario())


def test_websocket_context_joins_close_after_repeated_cancellation(
    monkeypatch: pytest.MonkeyPatch, port_number: int
) -> None:
    """Finish the single connection close before propagating caller cancellation."""

    async def scenario() -> None:
        close_started = asyncio.Event()
        finish_close = asyncio.Event()

        async def close() -> None:
            close_started.set()
            await finish_close.wait()

        connection = Mock(close=AsyncMock(side_effect=close))
        monkeypatch.setattr("streamdeck.websocket.connect", AsyncMock(return_value=connection))
        client = WebSocketTransport(port_number)

        async def run_transport() -> None:
            with pytest.raises(asyncio.CancelledError, match="first cancellation"):
                async with client:
                    pass

        task = asyncio.create_task(run_transport())
        try:
            await asyncio.wait_for(close_started.wait(), timeout=1)
            for message in ("first cancellation", "second cancellation"):
                task.cancel(message)
                await asyncio.sleep(0)
                assert not task.done()
        finally:
            finish_close.set()

        await asyncio.wait_for(task, timeout=1)
        connection.close.assert_awaited_once()
        assert client._connection is None

    asyncio.run(scenario())


def test_listener_context_does_not_close_transport(port_number: int) -> None:
    """The listener's resource context leaves connection cleanup to the transport."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.close = AsyncMock()
        transport._connection = connection
        listener = WebSocketEventListener(transport)
        async with listener.open():
            pass
        connection.close.assert_not_awaited()
        assert transport._connection is connection
        await transport.stop()
        connection.close.assert_awaited_once()

    asyncio.run(scenario())
