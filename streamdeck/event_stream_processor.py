"""Process a stream of validated events with sequential dispatch."""

from __future__ import annotations

import asyncio
import sys
from contextlib import aclosing
from typing import TYPE_CHECKING

from typing_extensions import sentinel

from streamdeck.models.events import EventBase


if sys.version_info >= (3, 11):
    from asyncio import TaskGroup
else:
    from taskgroup import TaskGroup


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable


_END_DISPATCH = sentinel("_END_DISPATCH")
"""Queue marker indicating that the event source has finished routing."""


class WorkerCancelledError(RuntimeError):
    """An event-processing worker was cancelled unexpectedly."""


class EventStreamProcessor:
    """Read events concurrently with sequential dispatch."""

    def __init__(
        self,
        dispatch: Callable[[EventBase], Awaitable[None]],
    ) -> None:
        """Initialize the processor with the callback used to dispatch events.

        Args:
            dispatch: Async callback that processes one validated event.
        """
        self._dispatch = dispatch

    async def _route_events(
        self,
        events: AsyncGenerator[EventBase, None],
        dispatch_queue: asyncio.Queue[object],
        routing_failed: asyncio.Event,
    ) -> None:
        """Queue validated events in stream order."""
        async with aclosing(events):
            try:
                async for event in events:
                    await dispatch_queue.put(event)
            except Exception:
                routing_failed.set()
                raise
        await dispatch_queue.put(_END_DISPATCH)

    async def _dispatch_events(
        self, dispatch_queue: asyncio.Queue[object], routing_failed: asyncio.Event
    ) -> None:
        """Dispatch queued events one at a time, awaiting each handler."""
        while True:
            item = await dispatch_queue.get()

            # A queue wakeup can reach this task before TaskGroup cancels it.
            if routing_failed.is_set() or item is _END_DISPATCH:
                return
            if not isinstance(item, EventBase):
                raise TypeError(f"Unexpected dispatch queue item: {item!r}")

            await self._dispatch(item)

    async def run(self, events: AsyncGenerator[EventBase, None]) -> None:
        """Route events concurrently and dispatch them sequentially.

        Raises:
            ExceptionGroup: If event routing or dispatch fails or a worker is independently cancelled.
        """
        dispatch_queue: asyncio.Queue[object] = asyncio.Queue()
        routing_failed = asyncio.Event()
        async with TaskGroup() as tasks:
            router = tasks.create_task(
                self._route_events(events, dispatch_queue, routing_failed),
                name="plugin-event-router",
            )
            dispatcher = tasks.create_task(
                self._dispatch_events(dispatch_queue, routing_failed),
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
                        raise WorkerCancelledError(f"{task.get_name()} was cancelled unexpectedly.")
