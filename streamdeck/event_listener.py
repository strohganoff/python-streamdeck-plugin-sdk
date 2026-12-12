"""Run asynchronous event listeners and merge their output into one stream.

`EventListener` defines the interface for custom asynchronous event sources.
`EventListenerManager` runs registered listeners concurrently and forwards
their JSON messages through a shared stream, where the plugin runtime can
validate and dispatch them alongside built-in events. Listener event models
are registered separately by `PluginManager`.

A listener may raise `StopStreaming` for graceful shutdown of the merged
stream or `FatalStreamError` for exceptional shutdown.
Normal completion or another ordinary failure only ends that listener; the
manager keeps the stream open until a listener requests stream-wide shutdown
or the consumer exits the managed lifecycle. During cleanup, the manager
cancels and awaits each started task and stops its listener.
"""

from __future__ import annotations

import asyncio
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum, auto
from logging import getLogger
from typing import TYPE_CHECKING

from typing_extensions import sentinel


if sys.version_info < (3, 11):
    # ExceptionGroup is built in starting with Python 3.11.
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine
    from types import TracebackType
    from typing import Any, ClassVar

    from typing_extensions import Self

    from streamdeck.models.events import EventBase


logger = getLogger("streamdeck.event_listener")

_END_OF_STREAM = sentinel("_END_OF_STREAM")
"""Private queue marker requesting termination of the merged event stream."""


class StopStreaming(Exception):  # noqa: N818
    """Signal that the complete merged event stream should stop.

    A listener can raise this exception when its source determines that the
    plugin runtime should shut down. The listener manager treats it as a
    stream-wide control signal rather than logging it as an unexpected
    listener failure.
    """


class FatalStreamError(Exception):
    """Signal that the complete merged event stream must fail.

    Raise this from an essential listener when the runtime cannot continue.
    The manager propagates it to the stream consumer in queue order.
    """


@dataclass
class _ListenerRegistration:
    """Keep one listener together with the task that runs it, if started."""

    listener: EventListener
    task: asyncio.Task[None] | None = None
    _listener_stopped: bool = field(default=False, init=False)
    _listener_stop_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    async def stop_listener(self) -> None:
        """Serialize stop attempts and do not repeat successful cleanup."""
        async with self._listener_stop_lock:
            if self._listener_stopped:
                return

            await self.listener.stop()
            self._listener_stopped = True

    async def cleanup(self) -> list[BaseException]:
        """Stop this listener and await its task, collecting either failure."""
        task = self.task
        if task is None:
            return []

        if not task.done():
            task.cancel()

        stop_result, task_result = await asyncio.gather(
            self.stop_listener(), task, return_exceptions=True
        )
        errors: list[BaseException] = []
        if isinstance(stop_result, BaseException):
            errors.append(stop_result)
        if isinstance(task_result, BaseException) and not isinstance(
            task_result, asyncio.CancelledError
        ):
            errors.append(task_result)
        return errors


class _LifecycleState(Enum):
    """Mutually exclusive states of the single-use listener manager."""

    NEW = auto()
    RUNNING = auto()
    STOPPING = auto()
    STOPPED = auto()


class EventListenerManager:
    """Coordinate event listeners and expose their output as one async stream.

    The manager starts each registered listener in its own asyncio task and
    forwards yielded messages through a shared async queue. Consumers receive
    messages from all listeners through :meth:`event_stream`, without needing
    to know which listener produced each message. The manager also handles
    listener failures, stream-wide stop requests, cancellation, and listener
    cleanup. Use the manager as an async context manager to separate listener
    lifetimes from event iteration. Instances are single-use.
    """

    def __init__(self) -> None:
        """Initialize an empty listener registry and its shared event queue."""
        self._listeners: list[_ListenerRegistration] = []
        self._event_queue: asyncio.Queue[str | bytes | _END_OF_STREAM | FatalStreamError] = (
            asyncio.Queue()
        )
        self._state = _LifecycleState.NEW
        self._terminal_enqueued = False
        self._stop_lock = asyncio.Lock()

    def add_listener(self, listener: EventListener) -> None:
        """Register a listener before the manager starts.

        Listeners must be registered before :meth:`start` runs. Their
        `event_models` are registered separately by :class:`PluginManager`
        so messages from every source can be validated on the shared path.

        Args:
            listener: The async event source to add to the merged stream.

        Raises:
            RuntimeError: If the manager has already started or begun shutdown.
        """
        if self._state is not _LifecycleState.NEW:
            raise RuntimeError("Cannot register listeners after startup or shutdown.")
        self._listeners.append(_ListenerRegistration(listener))

    async def start(self) -> None:
        """Start the registered listener tasks, rolling back partial startup.

        Raises:
            RuntimeError: If this single-use manager has already started or stopped.
            ExceptionGroup: If startup and rollback both raise ordinary exceptions.
        """
        if self._state is not _LifecycleState.NEW:
            raise RuntimeError("The event listener manager cannot be started again.")
        self._state = _LifecycleState.RUNNING
        logger.info("Starting event stream.")
        try:
            for registration in self._listeners:
                pump: Coroutine[Any, Any, None] = self._pump(registration)
                try:
                    registration.task = asyncio.create_task(
                        pump,
                        name=f"event-listener-{type(registration.listener).__name__}",
                    )
                except BaseException:
                    pump.close()
                    raise
        except BaseException as startup_error:
            # Roll back here because a failed __aenter__ does not trigger __aexit__.
            try:
                await self.stop()
            except Exception as rollback_error:
                if isinstance(startup_error, Exception):
                    raise ExceptionGroup(
                        "Event listener startup and rollback both failed",
                        [startup_error, rollback_error],
                    ) from None
                logger.exception(
                    "Listener startup rollback failed while preserving %s",
                    type(startup_error).__name__,
                )
            raise

    async def __aenter__(self) -> Self:
        """Start the listeners and return this manager."""
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Stop listeners and preserve failures from the managed scope.

        Group simultaneous ordinary failures. Preserve cancellation and other
        non-Exception signals against ordinary cleanup failures, but let a
        new non-Exception signal raised during cleanup propagate.

        Raises:
            ExceptionGroup: If the managed scope and cleanup both fail.
        """
        try:
            await self.stop()
        except Exception as cleanup_error:
            if exc_val is None:
                raise
            if isinstance(exc_val, Exception):
                raise ExceptionGroup(
                    "Event listener execution and cleanup both failed",
                    [exc_val, cleanup_error],
                ) from None
            logger.exception(
                "Listener cleanup failed while preserving %s",
                type(exc_val).__name__,
            )

    def _enqueue_terminal(self, signal: _END_OF_STREAM | FatalStreamError) -> None:
        """Commit the first terminal signal, preserving earlier queued messages."""
        if not self._terminal_enqueued:
            self._terminal_enqueued = True
            self._event_queue.put_nowait(signal)

    async def _pump(self, registration: _ListenerRegistration) -> None:
        """Forward one listener's messages and relay stream-wide stop requests.

        A normal return simply ends this listener's task; it does not end the
        merged stream. `StopStreaming` places the manager's end-of-stream
        sentinel in the shared queue. `FatalStreamError` is forwarded to the
        stream consumer. Messages and further terminal signals after the first
        terminal signal are not queued. Other ordinary exceptions are logged and isolated
        to this listener. Cancellation is allowed to propagate so
        the manager can await task completion during cleanup.

        Args:
            registration: The event source and its task.
        """
        listener = registration.listener
        try:
            async for message in listener.listen():
                # Producers retain their managed lifetime, but no messages can
                # be delivered after the first terminal signal.
                if not self._terminal_enqueued:
                    self._event_queue.put_nowait(message)
        except StopStreaming:
            logger.debug("Event listener requested to stop streaming.")
            self._enqueue_terminal(_END_OF_STREAM)
        except FatalStreamError as exc:
            self._enqueue_terminal(exc)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "Unexpected error in listener %s. Stopping just this listener.", listener
            )
            try:
                await registration.stop_listener()
            except Exception:
                logger.exception("Failed to stop listener %s after its failure.", listener)

    async def stop(self) -> None:
        """Stop started listeners and wait for their tasks to finish.

        Wake a waiting stream consumer after previously queued messages.
        Every started listener's stop hook is attempted, even if another fails.
        Registered listeners without a task have not entered the managed lifecycle.
        Concurrent shutdown calls are serialized. Once cleanup has returned
        its outcomes, subsequent calls do nothing. If awaiting cleanup is
        interrupted, a later call can retry it.

        Raises:
            ExceptionGroup: One or more ordinary listener cleanup failures.
            BaseException: A cancellation or other non-Exception cleanup failure.
        """
        if self._state is _LifecycleState.STOPPED:
            return

        # Wake an existing consumer without changing FIFO delivery.
        if self._state is _LifecycleState.RUNNING:
            self._enqueue_terminal(_END_OF_STREAM)

        # Reject new work immediately, even while waiting for the cleanup lock.
        self._state = _LifecycleState.STOPPING
        async with self._stop_lock:
            # Another caller may have completed cleanup while we waited.
            if self._state is _LifecycleState.STOPPED:
                return

            ordinary_errors: list[Exception] = []
            first_base_exception: BaseException | None = None

            for result_errors in await asyncio.gather(
                *(registration.cleanup() for registration in self._listeners),
                return_exceptions=True,
            ):
                for error in (
                    [result_errors] if isinstance(result_errors, BaseException) else result_errors
                ):
                    logger.error(
                        "Listener cleanup failed: %s",
                        error,
                        exc_info=(type(error), error, error.__traceback__),
                    )
                    if isinstance(error, Exception):
                        ordinary_errors.append(error)
                    elif first_base_exception is None:
                        first_base_exception = error

            # Interrupted cleanup leaves the state as STOPPING so it can be retried.
            self._state = _LifecycleState.STOPPED
            if first_base_exception is not None:
                raise first_base_exception
            if ordinary_errors:
                raise ExceptionGroup("Event listener cleanup failed", ordinary_errors)

    async def _iter_messages(self) -> AsyncIterator[str | bytes]:
        """Consume messages in queue order until the first terminal signal."""
        while True:
            item = await self._event_queue.get()
            if item is _END_OF_STREAM:
                return
            if isinstance(item, FatalStreamError):
                raise item
            if not isinstance(item, (str, bytes)):
                raise TypeError(f"Unexpected event queue item: {item!r}")
            yield item

    async def event_stream(self) -> AsyncIterator[str | bytes]:
        """Yield messages from the registered listeners until shutdown.

        When called inside an explicit manager lifecycle, iteration does not
        start or stop listeners. For existing direct callers that have not
        started the manager, the iterator owns an implicit lifecycle.
        Normal completion of an individual listener does not end the stream.

        Yields:
            The `str` or `bytes` message emitted by a registered listener.

        Raises:
            RuntimeError: If the manager has already begun shutdown.
            FatalStreamError: If a listener reports a fatal stream failure.
        """
        if self._state in (_LifecycleState.STOPPING, _LifecycleState.STOPPED):
            raise RuntimeError("The event listener manager has been stopped.")
        if self._state is _LifecycleState.RUNNING:
            async for item in self._iter_messages():
                yield item
        else:
            async with self:
                async for item in self._iter_messages():
                    yield item


class EventListener(ABC):
    """Base class for async sources of plugin events.

    Subclasses yield JSON messages as strings or bytes from :meth:`listen` and
    declare the event models those messages may represent in `event_models`.
    The :class:`EventListenerManager` runs each listener as an asyncio task and
    merges its output with messages from other listeners. Implementations that
    wait for input should use cancellable async I/O and release resources in
    `stop` or in a `finally` block.
    """

    event_models: ClassVar[list[type[EventBase]]]
    """Event models this listener can yield.

    The plugin manager adds these models to its event adapter so listener
    messages can be validated and dispatched alongside built-in events. Each
    listener subclass should define this list.
    """

    @abstractmethod
    def listen(self) -> AsyncIterator[str | bytes]:
        """Listen for events and yield each message as it arrives.

        This method must return an async iterator yielding JSON strings or
        bytes. It is consumed in a task managed by :class:`EventListenerManager`;
        implementations should avoid blocking the event loop and should use
        awaitable, cancellable operations for I/O.

        Yields:
            A JSON message that can be validated against `event_models`.

        Raises:
            StopStreaming: To request graceful termination of the entire merged stream.
            FatalStreamError: To terminate the entire merged stream exceptionally.
            asyncio.CancelledError: When the runtime is shutting down.
        """

    @abstractmethod
    async def stop(self) -> None:
        """Stop the listener and release resources it owns.

        The event listener manager calls this during normal stream termination
        and cancellation, then waits for the listener task to finish. This
        hook must be safe to call repeatedly and after partial startup.
        Resources acquired before the listener is started belong to their
        acquiring scope, not the listener manager. It
        should release resources even when the listener's iterator is blocked
        on I/O.
        """
