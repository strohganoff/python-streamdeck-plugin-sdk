"""Verify asynchronous event routing, sequential dispatch, and source cleanup."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from streamdeck.command_sender import StreamDeckCommandSender
from streamdeck.event_listener import FatalStreamError
from streamdeck.event_stream_processor import EventStreamProcessor, WorkerCancelledError
from streamdeck.models.events.settings import DidReceiveGlobalSettings
from streamdeck.request_broker import AsyncEventSender, RequestBroker, ResponseStreamEndedError
from tests.test_utils.fake_event_factories import KeyDownEventFactory


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from streamdeck.models.events import EventBase


def test_processor_reads_ahead_and_dispatches_in_order() -> None:
    """Verify routing reads ahead while handlers still dispatch events in order."""

    async def scenario() -> None:
        first, second = KeyDownEventFactory.batch(2)
        source_drained = asyncio.Event()
        handled: list[EventBase] = []

        async def events() -> AsyncGenerator[EventBase, None]:
            yield first
            yield second
            source_drained.set()

        async def dispatch(event: EventBase) -> None:
            if event is first:
                await source_drained.wait()
                assert not handled
            handled.append(event)

        await asyncio.wait_for(
            EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch).run(
                events()
            ),
            timeout=1,
        )
        assert handled == [first, second]

    asyncio.run(scenario())


def test_dispatch_failure_closes_the_event_source() -> None:
    """Verify a dispatch failure closes the async event source."""

    async def scenario() -> None:
        error = RuntimeError("dispatch failed")
        source_closed = asyncio.Event()

        async def events() -> AsyncGenerator[EventBase, None]:
            try:
                yield KeyDownEventFactory.build()
                await asyncio.Event().wait()
            finally:
                source_closed.set()

        async def dispatch(_event: EventBase) -> None:
            raise error

        with pytest.raises(ExceptionGroup) as captured:
            await asyncio.wait_for(
                EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch).run(
                    events()
                ),
                timeout=1,
            )

        assert captured.value.exceptions == (error,)
        assert source_closed.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancelled_worker", ["router", "dispatcher"])
def test_independent_worker_cancellation_stops_processor(cancelled_worker: str) -> None:
    """An independently cancelled worker must not leave its sibling waiting."""

    async def scenario() -> None:
        source_closed = asyncio.Event()
        dispatch_started = asyncio.Event()
        dispatch_finished = asyncio.Event()

        async def events() -> AsyncGenerator[EventBase, None]:
            try:
                yield KeyDownEventFactory.build()
                await dispatch_started.wait()
                if cancelled_worker == "router":
                    raise asyncio.CancelledError
                await asyncio.Event().wait()
            finally:
                source_closed.set()

        async def dispatch(_event: EventBase) -> None:
            dispatch_started.set()
            try:
                if cancelled_worker == "dispatcher":
                    raise asyncio.CancelledError
                await asyncio.Event().wait()
            finally:
                dispatch_finished.set()

        processor = EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch)
        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(processor.run(events()), timeout=1)

        (failure,) = caught.value.exceptions
        assert isinstance(failure, WorkerCancelledError)
        assert f"plugin-event-{cancelled_worker}" in str(failure)
        assert source_closed.is_set()
        assert dispatch_finished.is_set()

    asyncio.run(scenario())


def test_external_processor_cancellation_is_preserved() -> None:
    """External cancellation must cancel both workers without wrapping it."""

    async def scenario() -> None:
        source_closed = asyncio.Event()
        dispatch_started = asyncio.Event()
        dispatch_finished = asyncio.Event()

        async def events() -> AsyncGenerator[EventBase, None]:
            try:
                yield KeyDownEventFactory.build()
                await asyncio.Event().wait()
            finally:
                source_closed.set()

        async def dispatch(_event: EventBase) -> None:
            dispatch_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                dispatch_finished.set()

        processor = EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch)
        task = asyncio.create_task(processor.run(events()))
        await asyncio.wait_for(dispatch_started.wait(), timeout=1)
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)

        assert source_closed.is_set()
        assert dispatch_finished.is_set()

    asyncio.run(scenario())


def test_router_failure_cancels_dispatcher() -> None:
    """An ordinary source failure must cancel dispatch and retain its identity."""

    async def scenario() -> None:
        error = RuntimeError("routing failed")
        dispatch_started = asyncio.Event()
        dispatch_finished = asyncio.Event()

        async def events() -> AsyncGenerator[EventBase, None]:
            yield KeyDownEventFactory.build()
            await dispatch_started.wait()
            raise error

        async def dispatch(_event: EventBase) -> None:
            dispatch_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                dispatch_finished.set()

        processor = EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch)
        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(processor.run(events()), timeout=1)

        assert caught.value.exceptions == (error,)
        assert dispatch_finished.is_set()

    asyncio.run(scenario())


def test_fatal_routing_failure_prevents_queued_dispatch() -> None:
    """Apply the cutoff before task-group cancellation reaches the dispatcher."""

    async def scenario() -> None:
        first, second = KeyDownEventFactory.batch(2)
        fatal = FatalStreamError("source failed")
        handled: list[EventBase] = []

        async def events() -> AsyncGenerator[EventBase, None]:
            # Let the dispatcher block on the queue before routing the batch.
            await asyncio.sleep(0)
            yield first
            yield second
            raise fatal

        async def dispatch(event: EventBase) -> None:
            handled.append(event)

        processor = EventStreamProcessor(RequestBroker(AsyncMock(spec=AsyncEventSender)), dispatch)
        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(processor.run(events()), timeout=1)

        assert caught.value.exceptions == (fatal,)
        assert not handled

    asyncio.run(scenario())


@pytest.mark.parametrize("handler_fails", [False, True])
def test_fatal_routing_failure_releases_settings_wait(handler_fails: bool) -> None:
    """Report the routing failure once and preserve an independent handler failure."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        commands = StreamDeckCommandSender(broker, "registration")
        first, second = KeyDownEventFactory.batch(2)
        sent = asyncio.Event()
        fatal = FatalStreamError("source failed")
        handler_error = RuntimeError("handler failed during unwind")
        response_errors: list[ResponseStreamEndedError] = []

        async def send(_data: object) -> None:
            sent.set()

        sender.send_event.side_effect = send

        async def events() -> AsyncGenerator[EventBase, None]:
            yield first
            await sent.wait()
            yield second
            raise fatal

        async def dispatch(event: EventBase) -> None:
            assert event is first
            try:
                await commands.get_settings(first.context, wait_for_response=True, timeout=None)
            except ResponseStreamEndedError as error:
                response_errors.append(error)
                with pytest.raises(ResponseStreamEndedError) as later:
                    await commands.get_settings(first.context, wait_for_response=True, timeout=None)
                response_errors.append(later.value)
                if handler_fails:
                    raise handler_error from error
                raise

        processor = EventStreamProcessor(broker, dispatch)
        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(processor.run(events()), timeout=1)

        if handler_fails:
            assert len(caught.value.exceptions) == 2
            assert set(caught.value.exceptions) == {fatal, handler_error}
        else:
            assert caught.value.exceptions == (fatal,)
        pending_error, later_error = response_errors
        assert pending_error is not later_error
        assert pending_error.__cause__ is later_error.__cause__ is fatal
        sender.send_event.assert_awaited_once()
        assert not broker._pending

    asyncio.run(scenario())


def test_stream_end_fails_pending_and_later_requests_before_dispatch_finishes() -> None:
    """The dispatcher can drain without hanging on a response that cannot arrive."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()
        handled: list[EventBase] = []

        async def send(_data: object) -> None:
            sent.set()

        sender.send_event.side_effect = send

        async def events() -> AsyncGenerator[EventBase, None]:
            yield KeyDownEventFactory.build()
            await sent.wait()
            yield KeyDownEventFactory.build()

        async def request() -> DidReceiveGlobalSettings:
            return await broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=None,
            )

        async def dispatch(event: EventBase) -> None:
            if not handled:
                with pytest.raises(RuntimeError, match="event stream ended"):
                    await request()
            else:
                with pytest.raises(RuntimeError, match="response stream is no longer available"):
                    await request()
            handled.append(event)

        async with broker:
            await asyncio.wait_for(EventStreamProcessor(broker, dispatch).run(events()), timeout=1)

        assert len(handled) == 2
        sender.send_event.assert_awaited_once()
        assert not broker._pending

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_parent", [False, True])
def test_router_cancellation_ends_response_availability(cancel_parent: bool) -> None:
    """Fail independent requests before the enclosing broker scope exits."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()
        routing_started = asyncio.Event()
        cancel_router = asyncio.Event()

        async def send(_data: object) -> None:
            sent.set()

        sender.send_event.side_effect = send

        async def events() -> AsyncGenerator[EventBase, None]:
            yield KeyDownEventFactory.build()
            routing_started.set()
            await cancel_router.wait()
            raise asyncio.CancelledError

        async def request() -> DidReceiveGlobalSettings:
            return await broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=None,
            )

        async with broker:
            processor = EventStreamProcessor(broker, AsyncMock())
            processing = asyncio.create_task(processor.run(events()))
            await asyncio.wait_for(routing_started.wait(), timeout=1)
            pending = asyncio.create_task(request())
            await asyncio.wait_for(sent.wait(), timeout=1)

            if cancel_parent:
                processing.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(processing, timeout=1)
            else:
                cancel_router.set()
                with pytest.raises(ExceptionGroup) as caught:
                    await asyncio.wait_for(processing, timeout=1)
                assert isinstance(caught.value.exceptions[0], WorkerCancelledError)

            with pytest.raises(RuntimeError, match="event router was cancelled"):
                await asyncio.wait_for(pending, timeout=1)
            with pytest.raises(RuntimeError, match="response stream is no longer available"):
                await request()
            assert not broker._pending
            await broker.send_event({"event": "showOk"})
            assert sender.send_event.await_count == 2

    asyncio.run(scenario())
