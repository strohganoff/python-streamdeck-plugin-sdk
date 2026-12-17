"""Verify fatal WebSocket stream termination through the real listener manager."""

import asyncio
import sys
from unittest.mock import Mock

import pytest
import pytest_mock

from streamdeck.event_listener import EventListenerManager, FatalStreamError, _LifecycleState
from streamdeck.manager import PluginManager


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


def test_fatal_websocket_failure_unwinds_runtime(
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
    mocker: pytest_mock.MockerFixture,
) -> None:
    """Stop listeners before closing the transport and propagate the failure."""
    error = RuntimeError("receive failed")
    patch_websocket_transport.receive.side_effect = error
    stop = mocker.spy(EventListenerManager, "stop")

    async def close_transport(*args: object) -> None:
        stop.assert_awaited_once()
        manager = stop.await_args.args[0]
        assert manager._state is _LifecycleState.STOPPED
        for task in manager._listener_tasks:
            assert task.done()

    patch_websocket_transport.__aexit__.side_effect = close_transport

    async def scenario() -> None:
        await asyncio.wait_for(plugin_manager.run(), timeout=1)

    with pytest.raises(ExceptionGroup) as caught:
        asyncio.run(scenario())

    (failure,) = caught.value.exceptions
    assert isinstance(failure, FatalStreamError)
    assert failure.__cause__ is error
    patch_websocket_transport.__aexit__.assert_awaited_once()
