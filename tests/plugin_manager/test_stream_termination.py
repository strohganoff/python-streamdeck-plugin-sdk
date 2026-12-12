"""Verify fatal WebSocket stream termination through the real listener manager."""

import asyncio
import sys
from unittest.mock import Mock

import pytest

from streamdeck.event_listener import FatalStreamError, _LifecycleState
from streamdeck.manager import PluginManager


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


def test_fatal_websocket_failure_unwinds_runtime(
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Stop listeners before closing the transport and propagate the failure."""
    error = RuntimeError("receive failed")
    patch_websocket_transport.receive.side_effect = error

    async def close_transport(*args: object) -> None:
        manager = plugin_manager._event_listener_manager
        assert manager._state is _LifecycleState.STOPPED
        for registration in manager._listeners:
            assert registration.task is not None
            assert registration.task.done()

    patch_websocket_transport.__aexit__.side_effect = close_transport

    async def scenario() -> None:
        await asyncio.wait_for(plugin_manager.run(), timeout=1)

    with pytest.raises(ExceptionGroup) as caught:
        asyncio.run(scenario())

    (failure,) = caught.value.exceptions
    assert isinstance(failure, FatalStreamError)
    assert failure.__cause__ is error
    patch_websocket_transport.__aexit__.assert_awaited_once()
