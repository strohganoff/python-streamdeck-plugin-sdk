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
or the sole reader closes. Termination promptly interrupts
active consumption; the manager joins the tasks that own listener resources
when its managed lifetime ends.
"""

from __future__ import annotations

import asyncio
import sys
from abc import ABC, abstractmethod
from contextlib import aclosing, asynccontextmanager
from enum import Enum, auto
from logging import getLogger
from typing import TYPE_CHECKING, cast

from typing_extensions import sentinel


if sys.version_info < (3, 11):
    # ExceptionGroup is built in starting with Python 3.11.
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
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
        self._listeners: list[EventListener] = []
        self._listener_tasks: list[asyncio.Task[BaseException | None]] = []
        self._cancellable_tasks: set[asyncio.Task[BaseException | None]] = set()
        self._event_queue: asyncio.Queue[str | bytes | _END_OF_STREAM | FatalStreamError] = (
            asyncio.Queue()
        )
        self._state = _LifecycleState.NEW
        self._terminal_signal: _END_OF_STREAM | FatalStreamError | None = None

    def add_listener(self, listener: EventListener) -> None:
        """Register a listener before the manager starts.

        Listeners must be registered before :meth:`start` runs. Their
        `event_models` are registered separately by :class:`PluginManager`
        so messages from every source can be validated on the shared path.

        Args:
            listener: The async event source to add to the merged stream.
        """
        self._listeners.append(listener)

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
            for listener in self._listeners:
                runner: Coroutine[Any, Any, BaseException | None] = self._run_listener(listener)
                try:
                    task = asyncio.create_task(
                        runner,
                        name=f"event-listener-{type(listener).__name__}",
                    )
                except BaseException:
                    runner.close()
                    raise
                self._listener_tasks.append(task)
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
            except BaseException as rollback_error:
                # A new cancellation or other non-Exception signal must propagate.
                logger.exception(
                    "Listener startup rollback interrupted by %s while handling %s",
                    type(rollback_error).__name__,
                    type(startup_error).__name__,
                )
                raise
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

    def _end_ingress(self, signal: _END_OF_STREAM | FatalStreamError) -> None:
        """Commit the first terminal signal and interrupt active consumers exactly once."""
        if self._terminal_signal is not None:
            return

        self._terminal_signal = signal
        self._event_queue.put_nowait(signal)

        # The listener reporting termination is already unwinding naturally.
        current_task = asyncio.current_task()
        for task in self._cancellable_tasks:
            if task is not current_task:
                task.cancel()

    async def _run_listener(self, listener: EventListener) -> BaseException | None:  # noqa: PLR0912, PLR0915
        """Own one listener's acquisition, consumption and finalization.

        Acquisition finishes or fails before shutdown can proceed. Only event
        consumption can be cancelled by the manager. Return a finalization
        failure through the task result, retaining preceding failures through
        ordinary Python exception chaining.
        """
        # Ingress may end before this task's first scheduled execution.
        if self._state is not _LifecycleState.RUNNING or self._terminal_signal is not None:
            return None

        opened = False
        source_error: BaseException | None = None
        try:
            async with listener.open():
                opened = True
                # Ingress can end while resource acquisition is suspended.
                if (
                    cast("_LifecycleState", self._state) is not _LifecycleState.RUNNING
                    or self._terminal_signal is not None
                ):
                    return None

                try:
                    events = listener.listen()
                except BaseException as error:
                    # A synchronous generator factory can fail before entering aclosing.
                    source_error = error
                    if isinstance(error, StopStreaming):
                        logger.debug("Event listener requested to stop streaming.")
                        self._end_ingress(_END_OF_STREAM)
                    elif isinstance(error, FatalStreamError):
                        self._end_ingress(error)
                    elif isinstance(error, Exception):
                        logger.exception(
                            "Unexpected error in listener %s. Stopping just this listener.",
                            listener,
                        )
                    raise

                async with aclosing(events):
                    task = cast("asyncio.Task[BaseException | None]", asyncio.current_task())
                    self._cancellable_tasks.add(task)
                    try:
                        async for message in events:
                            # Iteration can suspend while another task ends ingress.
                            signal = cast(
                                "_END_OF_STREAM | FatalStreamError | None", self._terminal_signal
                            )
                            if signal is not None:
                                break
                            self._event_queue.put_nowait(message)
                    except StopStreaming as error:
                        source_error = error
                        logger.debug("Event listener requested to stop streaming.")
                        self._end_ingress(_END_OF_STREAM)
                        raise
                    except FatalStreamError as error:
                        source_error = error
                        self._end_ingress(error)
                        raise
                    except Exception as error:
                        if self._terminal_signal is None:
                            source_error = error
                            logger.exception(
                                "Unexpected error in listener %s. Stopping just this listener.",
                                listener,
                            )
                        raise
                    except BaseException as error:
                        # asyncio.CancelledError inherits from BaseException, not Exception.
                        # Record it so cancellation is not mistaken for a finalization failure.
                        source_error = error
                        raise
                    finally:
                        self._cancellable_tasks.remove(task)
        except BaseException as error:
            if not opened:
                source_error = error
                if isinstance(error, StopStreaming):
                    logger.debug("Event listener requested to stop streaming.")
                    self._end_ingress(_END_OF_STREAM)
                elif isinstance(error, FatalStreamError):
                    self._end_ingress(error)
                elif isinstance(error, Exception):
                    logger.exception(
                        "Unexpected error in listener %s. Stopping just this listener.",
                        listener,
                    )
            elif error is not source_error:
                logger.exception("Listener finalization failed: %s", listener)
                return error

        if source_error is not None and not isinstance(source_error, Exception):
            raise source_error
        return None

    async def stop(self) -> None:  # noqa: PLR0912
        """Interrupt listening and join every owned listener lifetime.

        Concurrent callers share the same task lifetimes. Cancellation of a
        caller is deferred until all listeners have finalized. Concurrent
        callers already waiting for shutdown observe the same cleanup outcomes.

        Raises:
            ExceptionGroup: One or more ordinary listener cleanup failures.
            BaseException: Cancellation or another non-Exception failure.
        """
        if self._state is _LifecycleState.STOPPED:
            return
        # Ingress may already have ended while the managed scope is still active.
        if self._state is not _LifecycleState.STOPPING:
            if self._state is _LifecycleState.RUNNING:
                self._end_ingress(_END_OF_STREAM)
            self._state = _LifecycleState.STOPPING

        # Join all owned tasks without forwarding cancellation to their finalizers.
        cancellation: asyncio.CancelledError | None = None
        while self._listener_tasks:
            try:
                await asyncio.wait(self._listener_tasks)
                break
            except asyncio.CancelledError as exc:
                # Defer repeated cancellation until every finalizer has finished.
                cancellation = exc if cancellation is None else cancellation

        self._state = _LifecycleState.STOPPED
        if cancellation is not None:
            # Retrieve unexpected task exceptions without replacing caller cancellation.
            for task in self._listener_tasks:
                if not task.cancelled():
                    task.exception()
            raise cancellation

        ordinary_errors: list[Exception] = []
        for task in self._listener_tasks:
            if task.cancelled():
                continue
            cleanup_error = task.result()
            if cleanup_error is None:
                continue
            if not isinstance(cleanup_error, Exception):
                raise cleanup_error
            ordinary_errors.append(cleanup_error)
        if ordinary_errors:
            raise ExceptionGroup("Event listener cleanup failed", ordinary_errors)

    async def event_stream(self) -> AsyncGenerator[str | bytes, None]:
        """Yield messages from the registered listeners until shutdown.

        The caller owns the manager's lifetime through its async context manager.
        Closing the sole reader seals admission and discards unread messages.
        The manager joins the listeners when its scope exits. Normal completion
        of an individual listener leaves the stream open.

        Yields:
            The `str` or `bytes` message emitted by a registered listener.

        Raises:
            RuntimeError: If the manager is not running.
            FatalStreamError: If a listener reports a fatal stream failure.
            TypeError: If the queue contains an unexpected item.
        """
        if self._state is not _LifecycleState.RUNNING:
            raise RuntimeError("The event listener manager is not running.")
        try:
            while True:
                item = await self._event_queue.get()
                if item is _END_OF_STREAM:
                    return
                if isinstance(item, FatalStreamError):
                    raise item
                if not isinstance(item, (str, bytes)):
                    raise TypeError(f"Unexpected event queue item: {item!r}")
                yield item
        finally:
            self._end_ingress(_END_OF_STREAM)
            while not self._event_queue.empty():
                self._event_queue.get_nowait()


class EventListener(ABC):
    """Base class for async sources of plugin events.

    Subclasses yield JSON messages as strings or bytes from :meth:`listen` and
    declare the event models those messages may represent in `event_models`.
    The :class:`EventListenerManager` runs each listener as an asyncio task and
    merges its output with messages from other listeners. Implementations are
    long-lived event producers. Use cancellable async I/O while listening and
    manage owned resources in :meth:`open`.
    """

    event_models: ClassVar[list[type[EventBase]]]
    """Event models this listener can yield.

    The plugin manager adds these models to its event adapter so listener
    messages can be validated and dispatched alongside built-in events. Each
    listener subclass should define this list.
    """

    @asynccontextmanager
    async def open(self) -> AsyncIterator[None]:
        """Establish the listener's optional resource context.

        Override to acquire and release owned resources in one lexical scope.
        Acquisition must finish or fail in a reasonable time; shutdown waits
        for it to complete. Roll back partial acquisition on failure. The
        manager closes the event generator before exiting this context.
        Do not suppress exceptions raised by the managed execution.
        """
        yield

    @abstractmethod
    def listen(self) -> AsyncGenerator[str | bytes, None]:
        """Listen for events and yield each message as it arrives.

        This method must return an async generator yielding JSON strings or
        bytes. It is consumed in a task managed by :class:`EventListenerManager`;
        implementations should avoid blocking the event loop and should use
        awaitable, cancellable operations for I/O. Wait for events indefinitely;
        keep mandatory resource release in :meth:`open`.

        Yields:
            A JSON message that can be validated against `event_models`.

        Raises:
            StopStreaming: To request graceful termination of the entire merged stream.
            FatalStreamError: To report an exceptional stream-wide failure.
            asyncio.CancelledError: When the runtime is shutting down.
        """
