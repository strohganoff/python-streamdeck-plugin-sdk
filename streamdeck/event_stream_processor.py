"""Route validated events to request waiters and sequential handlers."""

from __future__ import annotations

import asyncio
import sys
from contextlib import aclosing
from typing import TYPE_CHECKING

from typing_extensions import sentinel

from streamdeck.models.events import EventBase
from streamdeck.request_broker import ResponseStreamEndedError


if sys.version_info >= (3, 11):
    from asyncio import TaskGroup
else:
    from taskgroup import TaskGroup


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from streamdeck.request_broker import RequestBroker


_END_DISPATCH = sentinel("_END_DISPATCH")
"""Queue marker indicating that the event source has finished routing."""


class WorkerCancelledError(RuntimeError):
    """An event-processing worker was cancelled unexpectedly."""


class EventStreamProcessor:
    """Coordinate response routing and sequential event dispatch."""

    def __init__(
        self,
        request_broker: RequestBroker,
        dispatch: Callable[[EventBase], Awaitable[None]],
    ) -> None:
        """Initialize response routing and event dispatch.

        Args:
            request_broker: Broker that resolves matching response events and
                fails outstanding requests when the event stream ends.
            dispatch: Async callback that processes one validated event.
        """
        self._request_broker = request_broker
        self._dispatch = dispatch

    async def _route_events(
        self,
        events: AsyncGenerator[EventBase, None],
        dispatch_queue: asyncio.Queue[object],
        routing_failure: asyncio.Future[Exception],
    ) -> None:
        """Resolve response waiters, then queue events for normal dispatch."""
        try:
            async with aclosing(events):
                try:
                    async for event in events:
                        self._request_broker.resolve(event)
                        await dispatch_queue.put(event)
                except Exception as cause:
                    # Stop dispatch before iterator cleanup or task-group cancellation.
                    routing_failure.set_result(cause)
                    self._request_broker.end_response_stream(ResponseStreamEndedError(cause))
                    raise
        except asyncio.CancelledError:
            self._request_broker.end_response_stream(
                RuntimeError("The event router was cancelled.")
            )
            raise
        else:
            self._request_broker.end_response_stream(
                RuntimeError("The event stream ended before the request completed.")
            )
            await dispatch_queue.put(_END_DISPATCH)

    async def _dispatch_events(
        self,
        dispatch_queue: asyncio.Queue[object],
        routing_failure: asyncio.Future[Exception],
    ) -> None:
        """Dispatch queued events one at a time, awaiting each handler."""
        while True:
            item = await dispatch_queue.get()

            if item is _END_DISPATCH or routing_failure.done():
                return
            if not isinstance(item, EventBase):
                raise TypeError(f"Unexpected dispatch queue item: {item!r}")

            try:
                await self._dispatch(item)
            except ResponseStreamEndedError as error:
                # The router reports the original failure through the task group.
                if routing_failure.done() and error.cause is routing_failure.result():
                    return
                raise

    async def run(self, events: AsyncGenerator[EventBase, None]) -> None:
        """Route events concurrently and dispatch them sequentially.

        Raises:
            ExceptionGroup: If event routing or dispatch fails or a worker is independently cancelled.
        """
        dispatch_queue: asyncio.Queue[object] = asyncio.Queue()
        routing_failure: asyncio.Future[Exception] = asyncio.get_running_loop().create_future()
        try:
            async with TaskGroup() as tasks:
                router = tasks.create_task(
                    self._route_events(events, dispatch_queue, routing_failure),
                    name="plugin-event-router",
                )
                dispatcher = tasks.create_task(
                    self._dispatch_events(dispatch_queue, routing_failure),
                    name="plugin-event-dispatcher",
                )

                pending = {router, dispatcher}
                while pending:
                    done, pending = await asyncio.wait(
                        pending,
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    # Let TaskGroup propagate ordinary failures without adding a
                    # cancellation error for a sibling that it has cancelled.
                    if any(task.exception() is not None for task in done if not task.cancelled()):
                        break

                    for task in done:
                        if task.cancelled():
                            raise WorkerCancelledError(
                                f"{task.get_name()} was cancelled unexpectedly."
                            )
        finally:
            # A worker can be cancelled before its coroutine starts.
            # Preserve any termination reason already recorded by the router.
            self._request_broker.end_response_stream(
                RuntimeError("Event stream processing stopped.")
            )
