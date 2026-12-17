"""Verify WebSocket client lifecycle and listener shutdown on receive errors."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.exceptions import (
    ConnectionClosed,
    ConnectionClosedError,
    ConnectionClosedOK,
    WebSocketException,
)

from streamdeck.event_listener import FatalStreamError, StopStreaming
from streamdeck.models.events.adapter import EventAdapter
from streamdeck.websocket import WebSocketEventListener, WebSocketTransport
from tests.test_utils.fake_event_factories import KeyDownEventFactory


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

if TYPE_CHECKING:
    from streamdeck.models.events import EventBase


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


def test_listen_decodes_frames_and_stops_on_connection_close(port_number: int) -> None:
    """Yield decoded text and binary events before normal connection closure."""

    async def scenario() -> None:
        client = WebSocketTransport(port_number)
        connection = Mock()
        first, second = KeyDownEventFactory.batch(2)
        connection.recv = AsyncMock(
            side_effect=[
                first.model_dump_json(),
                second.model_dump_json().encode(),
                ConnectionClosedOK(None, None),
            ]
        )
        client._connection = connection
        received: list[EventBase] = []
        with pytest.raises(StopStreaming):  # noqa: PT012
            async for event in WebSocketEventListener(client, EventAdapter()).listen():
                received.append(event)  # noqa: PERF401
        assert received == [first, second]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (ConnectionClosedError(None, None), "Connection was terminated with an error."),
        (ConnectionClosed(None, None), "Connection was already closed."),
        (
            WebSocketException("broken"),
            "Connection closed due to an unexpected WebSocket error.",
        ),
        (
            RuntimeError("unexpected receive failure"),
            "Unexpected error while receiving from Stream Deck; stopping the runtime.",
        ),
    ],
)
def test_listen_translates_receive_errors_to_fatal_stream_error(
    port_number: int,
    error: Exception,
    message: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Log specific receive failures and retain their original cause."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=error)
        transport._connection = connection

        with pytest.raises(FatalStreamError) as caught:
            await anext(WebSocketEventListener(transport, EventAdapter()).listen())

        assert caught.value.__cause__ is error

    asyncio.run(scenario())

    record = next(record for record in caplog.records if record.name == "streamdeck.websocket")
    assert record.levelno == logging.ERROR
    assert record.message == message
    assert record.exc_info is not None
    assert record.exc_info[1] is error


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
            await anext(WebSocketEventListener(transport, EventAdapter()).listen())

    caplog.set_level(logging.DEBUG, logger="streamdeck.websocket")
    asyncio.run(scenario())
    record = next(record for record in caplog.records if record.name == "streamdeck.websocket")
    assert record.levelno == logging.DEBUG
    assert record.message == "Connection was closed normally, stopping the listener."


def test_listen_preserves_cancellation(port_number: int) -> None:
    """Do not translate cancellation into a fatal stream failure."""

    async def scenario() -> None:
        transport = WebSocketTransport(port_number)
        connection = Mock()
        connection.recv = AsyncMock(side_effect=asyncio.CancelledError)
        transport._connection = connection

        with pytest.raises(asyncio.CancelledError):
            await anext(WebSocketEventListener(transport, EventAdapter()).listen())

    asyncio.run(scenario())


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
        listener = WebSocketEventListener(transport, EventAdapter())
        async with listener.open():
            pass
        connection.close.assert_not_awaited()
        assert transport._connection is connection
        await transport.stop()
        connection.close.assert_awaited_once()

    asyncio.run(scenario())
