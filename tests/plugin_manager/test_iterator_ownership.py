"""Verify deterministic closure of the runtime's merged event iterator."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

import pytest

from streamdeck.request_broker import RequestBroker
from tests.test_utils.fake_event_factories import KeyDownEventFactory


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from unittest.mock import Mock

    from streamdeck.manager import PluginManager
    from streamdeck.models.events import EventBase


@pytest.mark.parametrize(
    "outcome", ["exhaustion", "routing_failure", "dispatch_failure", "cancellation"]
)
def test_runtime_closes_model_iterator_before_listener_shutdown(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Close the merged iterator before leaving the listener lifetime."""

    async def scenario() -> None:
        event = KeyDownEventFactory.build()
        closed = asyncio.Event()
        dispatch_started = asyncio.Event()
        failure = RuntimeError(outcome)

        async def event_stream() -> AsyncGenerator[EventBase, None]:
            try:
                yield event
                if outcome != "exhaustion":
                    await asyncio.Event().wait()
            finally:
                closed.set()

        async def dispatch(received: EventBase) -> None:
            assert received is event
            dispatch_started.set()
            if outcome == "dispatch_failure":
                raise failure
            if outcome == "cancellation":
                await asyncio.Event().wait()

        async def stop_listeners() -> None:
            assert closed.is_set()

        model_stream = event_stream()
        patch_event_listener_manager.event_stream.return_value = model_stream
        patch_event_listener_manager.stop.side_effect = stop_listeners
        monkeypatch.setattr(plugin_manager, "_dispatch_event", dispatch)

        if outcome == "routing_failure":

            def fail_routing(_broker: RequestBroker, received: EventBase) -> None:
                assert received is event
                raise failure

            monkeypatch.setattr(RequestBroker, "resolve", fail_routing)

        if outcome in ("routing_failure", "dispatch_failure"):
            with pytest.raises(ExceptionGroup) as caught:
                await asyncio.wait_for(plugin_manager.run(), timeout=1)
            assert caught.value.exceptions == (failure,)
        elif outcome == "cancellation":
            task = asyncio.create_task(plugin_manager.run())
            await asyncio.wait_for(dispatch_started.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
        else:
            await asyncio.wait_for(plugin_manager.run(), timeout=1)

        assert closed.is_set()
        assert dispatch_started.is_set() == (outcome != "routing_failure")
        patch_event_listener_manager.stop.assert_awaited_once()
        patch_websocket_transport.__aexit__.assert_awaited_once()

    asyncio.run(scenario())
