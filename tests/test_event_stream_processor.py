"""Verify asynchronous event routing, sequential dispatch, and source cleanup."""

from __future__ import annotations

import asyncio
import sys
from typing import TYPE_CHECKING

import pytest

from streamdeck.event_listener import FatalStreamError
from streamdeck.event_stream_processor import EventStreamProcessor, WorkerCancelledError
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

        await asyncio.wait_for(EventStreamProcessor(dispatch).run(events()), timeout=1)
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
            await asyncio.wait_for(EventStreamProcessor(dispatch).run(events()), timeout=1)

        assert captured.value.exceptions == (error,)
        assert source_closed.is_set()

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

        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(EventStreamProcessor(dispatch).run(events()), timeout=1)

        assert caught.value.exceptions == (fatal,)
        assert not handled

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

        processor = EventStreamProcessor(dispatch)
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

        processor = EventStreamProcessor(dispatch)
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

        processor = EventStreamProcessor(dispatch)
        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(processor.run(events()), timeout=1)

        assert caught.value.exceptions == (error,)
        assert dispatch_finished.is_set()

    asyncio.run(scenario())
