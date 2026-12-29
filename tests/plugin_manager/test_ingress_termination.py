"""Verify ingress shutdown independently of concurrent event dispatch."""

from __future__ import annotations

import asyncio
import sys
from contextlib import aclosing, asynccontextmanager
from typing import TYPE_CHECKING, ClassVar

import pytest
from websockets.exceptions import ConnectionClosedOK

from streamdeck.event_listener import EventListener, EventListenerManager, FatalStreamError
from tests.test_utils.fake_event_factories import KeyDownEventFactory


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator
    from unittest.mock import Mock

    import pytest_mock

    from streamdeck.manager import PluginManager
    from streamdeck.models.events import EventBase


def _assert_termination_failures(
    group: ExceptionGroup,
    *,
    fatal: bool,
    cleanup_fails: bool,
    receive_error: Exception,
    cleanup_error: Exception,
) -> None:
    failures = group.exceptions
    if fatal and cleanup_fails:
        processing, cleanup = failures
        assert isinstance(processing, ExceptionGroup)
        assert isinstance(cleanup, ExceptionGroup)
        failures = processing.exceptions + cleanup.exceptions
    if fatal:
        failure = failures[0]
        assert isinstance(failure, FatalStreamError)
        assert failure.__cause__ is receive_error
    if cleanup_fails:
        assert failures[-1] is cleanup_error


@pytest.mark.parametrize("fatal", [False, True])
@pytest.mark.parametrize("cleanup_fails", [False, True])
def test_ingress_termination_during_dispatch(
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
    mocker: pytest_mock.MockerFixture,
    fatal: bool,
    cleanup_fails: bool,
) -> None:
    """Finalize ingress promptly, drain or abort dispatch, and preserve cleanup errors."""
    receive_error = RuntimeError("receive failed")
    cleanup_error = RuntimeError("listener cleanup failed")
    stop = mocker.spy(EventListenerManager, "stop")

    async def scenario() -> None:
        first, second = KeyDownEventFactory.batch(2)
        frames = iter([first.model_dump_json(), second.model_dump_json()])
        peer_listening = asyncio.Event()
        peer_finalized = asyncio.Event()
        dispatch_started = asyncio.Event()
        dispatch_finished = asyncio.Event()
        handled: list[EventBase] = []

        class PeerListener(EventListener):
            event_models: ClassVar[list[type[EventBase]]] = []

            @asynccontextmanager
            async def open(self) -> AsyncIterator[None]:
                try:
                    yield
                finally:
                    peer_finalized.set()
                    if cleanup_fails:
                        raise cleanup_error

            async def listen(self) -> AsyncGenerator[str, None]:
                peer_listening.set()
                await asyncio.Event().wait()
                yield "unreachable"

        async def receive() -> str:
            frame = next(frames, None)
            if frame is not None:
                return frame
            await dispatch_started.wait()
            await peer_listening.wait()
            if fatal:
                raise receive_error
            raise ConnectionClosedOK(None, None)

        async def dispatch(event: EventBase) -> None:
            if event == first:
                dispatch_started.set()
                try:
                    if fatal:
                        await asyncio.Event().wait()
                    await peer_finalized.wait()
                    # The transport remains open while queued events are dispatched.
                    patch_websocket_transport.__aexit__.assert_not_awaited()
                finally:
                    dispatch_finished.set()
            handled.append(event)

        plugin_manager.register_event_listener(PeerListener())
        patch_websocket_transport.receive.side_effect = receive
        monkeypatch.setattr(plugin_manager, "_dispatch_event", dispatch)

        if fatal or cleanup_fails:
            with pytest.raises(ExceptionGroup) as caught:
                await asyncio.wait_for(plugin_manager.run(), timeout=1)
            _assert_termination_failures(
                caught.value,
                fatal=fatal,
                cleanup_fails=cleanup_fails,
                receive_error=receive_error,
                cleanup_error=cleanup_error,
            )
        else:
            await asyncio.wait_for(plugin_manager.run(), timeout=1)

        assert peer_finalized.is_set()
        assert dispatch_finished.is_set()
        assert handled == ([] if fatal else [first, second])
        stop.assert_awaited_once()
        listener_manager = stop.await_args.args[0]
        assert all(task.done() for task in listener_manager._listener_tasks)
        patch_websocket_transport.__aexit__.assert_awaited_once()

    asyncio.run(scenario())


def test_cancelling_runtime_seals_ingress_before_handler_cleanup_finishes(
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop the WebSocket reader while the dispatcher is still unwinding."""

    async def scenario() -> None:
        frames = iter([KeyDownEventFactory.build().model_dump_json()])
        dispatch_started = asyncio.Event()
        dispatch_finalizing = asyncio.Event()
        release_dispatch = asyncio.Event()
        receive_stopped = asyncio.Event()

        async def receive() -> str:
            frame = next(frames, None)
            if frame is not None:
                return frame
            try:
                return await asyncio.Future[str]()
            finally:
                receive_stopped.set()

        async def dispatch(_event: EventBase) -> None:
            try:
                dispatch_started.set()
                await asyncio.Event().wait()
            finally:
                dispatch_finalizing.set()
                await release_dispatch.wait()

        patch_websocket_transport.receive.side_effect = receive
        monkeypatch.setattr(plugin_manager, "_dispatch_event", dispatch)

        runtime = asyncio.create_task(plugin_manager.run())
        try:
            await asyncio.wait_for(dispatch_started.wait(), timeout=1)
            runtime.cancel()
            await asyncio.wait_for(dispatch_finalizing.wait(), timeout=1)
            await asyncio.wait_for(receive_stopped.wait(), timeout=1)
            assert not runtime.done()
            patch_websocket_transport.__aexit__.assert_not_awaited()
        finally:
            release_dispatch.set()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(runtime, timeout=1)
        patch_websocket_transport.__aexit__.assert_awaited_once()

    asyncio.run(scenario())


def test_handler_failure_preserves_unread_fatal_signal(
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report both failures when a handler exits before the router reads the marker."""
    dispatch_error = RuntimeError("dispatch failed")
    fatal = FatalStreamError("source failed")

    async def scenario() -> None:
        frames = iter([KeyDownEventFactory.build().model_dump_json()])
        dispatch_started = asyncio.Event()
        fatal_committed = asyncio.Event()
        stream_event_data = plugin_manager._stream_event_data

        class FailingListener(EventListener):
            event_models: ClassVar[list[type[EventBase]]] = []

            @asynccontextmanager
            async def open(self) -> AsyncIterator[None]:
                try:
                    yield
                finally:
                    fatal_committed.set()

            async def listen(self) -> AsyncGenerator[str, None]:
                await dispatch_started.wait()
                raise fatal
                yield "unreachable"

        async def pause_after_first_event(
            messages: AsyncGenerator[str | bytes, None],
        ) -> AsyncGenerator[EventBase, None]:
            async with aclosing(stream_event_data(messages)) as events:
                yield await anext(events)
                await asyncio.Event().wait()

        async def dispatch(_event: EventBase) -> None:
            dispatch_started.set()
            await fatal_committed.wait()
            raise dispatch_error

        async def receive() -> str:
            frame = next(frames, None)
            if frame is not None:
                return frame
            return await asyncio.Future[str]()

        plugin_manager.register_event_listener(FailingListener())
        patch_websocket_transport.receive.side_effect = receive
        monkeypatch.setattr(plugin_manager, "_stream_event_data", pause_after_first_event)
        monkeypatch.setattr(plugin_manager, "_dispatch_event", dispatch)

        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(plugin_manager.run(), timeout=1)

        processing, terminal_signal = caught.value.exceptions
        assert isinstance(processing, ExceptionGroup)
        assert processing.exceptions == (dispatch_error,)
        assert terminal_signal is fatal

    asyncio.run(scenario())
