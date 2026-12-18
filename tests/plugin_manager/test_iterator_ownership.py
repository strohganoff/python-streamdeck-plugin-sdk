"""Verify deterministic closure of the nested runtime event iterators."""

from __future__ import annotations

import asyncio
import sys
from contextlib import aclosing
from typing import TYPE_CHECKING

import pytest

from tests.test_utils.fake_event_factories import KeyDownEventFactory


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from unittest.mock import Mock

    from streamdeck.manager import PluginManager
    from streamdeck.models.events import EventBase


def test_closing_validated_stream_closes_raw_iterator(
    patch_event_listener_manager: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Close the nested generator immediately, even if another reference exists."""

    async def scenario() -> None:
        event = KeyDownEventFactory.build()
        closed = asyncio.Event()

        async def messages() -> AsyncGenerator[str, None]:
            try:
                yield event.model_dump_json()
                await asyncio.Event().wait()
            finally:
                closed.set()

        raw_stream = messages()
        patch_event_listener_manager.event_stream.return_value = raw_stream

        async with aclosing(plugin_manager._stream_event_data()) as events:
            assert await anext(events) == event
            assert not closed.is_set()

        assert closed.is_set()
        patch_event_listener_manager.stop.assert_not_awaited()

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", ["exhaustion", "dispatch_failure", "cancellation"])
def test_runtime_closes_raw_iterator_before_listener_shutdown(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Close every started iterator before leaving the listener lifetime."""

    async def scenario() -> None:
        event = KeyDownEventFactory.build()
        closed = asyncio.Event()
        dispatch_started = asyncio.Event()
        dispatch_error = RuntimeError("dispatch failed")

        async def messages() -> AsyncGenerator[str, None]:
            try:
                yield event.model_dump_json()
                if outcome != "exhaustion":
                    await asyncio.Event().wait()
            finally:
                closed.set()

        async def dispatch(_event: EventBase) -> None:
            dispatch_started.set()
            if outcome == "dispatch_failure":
                raise dispatch_error
            if outcome == "cancellation":
                await asyncio.Event().wait()

        async def stop_listeners() -> None:
            assert closed.is_set()

        raw_stream = messages()
        patch_event_listener_manager.event_stream.return_value = raw_stream
        patch_event_listener_manager.stop.side_effect = stop_listeners
        monkeypatch.setattr(plugin_manager, "_dispatch_event", dispatch)

        if outcome == "dispatch_failure":
            with pytest.raises(ExceptionGroup) as caught:
                await asyncio.wait_for(plugin_manager.run(), timeout=1)
            assert caught.value.exceptions == (dispatch_error,)
        elif outcome == "cancellation":
            task = asyncio.create_task(plugin_manager.run())
            await asyncio.wait_for(dispatch_started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
        else:
            await asyncio.wait_for(plugin_manager.run(), timeout=1)

        assert closed.is_set()
        assert dispatch_started.is_set()
        patch_event_listener_manager.stop.assert_awaited_once()
        patch_websocket_transport.__aexit__.assert_awaited_once()

    asyncio.run(scenario())
