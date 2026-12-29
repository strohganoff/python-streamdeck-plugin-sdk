"""Verify merged listener streams, failure isolation, and shutdown behavior."""

from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock

import pytest

from streamdeck.event_listener import (
    EventListener,
    EventListenerManager,
    FatalStreamError,
    StopStreaming,
)
from streamdeck.models.events import ApplicationDidLaunch, EventBase
from streamdeck.models.events.application import ApplicationPayload


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator, Coroutine
    from typing import Any


def _launch_event(application: str) -> ApplicationDidLaunch:
    return ApplicationDidLaunch(
        event="applicationDidLaunch", payload=ApplicationPayload(application=application)
    )


class ListListener(EventListener):
    """A listener that yields a fixed sequence of test messages."""

    def __init__(self, events: list[EventBase], *, delay: float = 0) -> None:
        """Configure the messages to yield and the optional delay between yields."""
        self.events = events
        self.delay = delay
        self.stopped = False

    async def listen(self) -> AsyncGenerator[EventBase, None]:
        """Yield the configured messages, optionally delaying each one."""
        for event in self.events:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield event

    @asynccontextmanager
    async def open(self) -> AsyncIterator[None]:
        """Record finalization of the owned listener lifetime."""
        try:
            yield
        finally:
            await self.finalize()

    async def finalize(self) -> None:
        """Record that the listener was stopped."""
        self.stopped = True


class StopListener(ListListener):
    """A listener that immediately requests merged-stream shutdown."""

    async def listen(self) -> AsyncGenerator[EventBase, None]:
        """Request termination of the merged event stream."""
        raise StopStreaming
        yield _launch_event("unreachable")


def test_multiple_listeners_merge_and_cleanup() -> None:
    """Verify messages from multiple listeners are merged and both listeners stop."""

    async def scenario() -> None:
        manager = EventListenerManager()
        first = ListListener([_launch_event("a"), _launch_event("b")])
        second = ListListener([_launch_event("c"), _launch_event("d")], delay=0.001)
        manager.add_listener(first)
        manager.add_listener(second)
        applications: list[str] = []
        async with manager:
            async for event in manager.event_stream():
                assert isinstance(event, ApplicationDidLaunch)
                applications.append(event.payload.application)
                if len(applications) == 4:
                    break
        assert sorted(applications) == ["a", "b", "c", "d"]
        assert first.stopped
        assert second.stopped

    asyncio.run(scenario())


def test_stop_streaming_ends_the_merged_stream() -> None:
    """Verify a stop request ends the stream and cleanup runs only once."""

    class CountingStopListener(StopListener):
        def __init__(self) -> None:
            super().__init__([])
            self.stop_calls = 0

        async def finalize(self) -> None:
            self.stop_calls += 1
            await super().finalize()

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = CountingStopListener()
        manager.add_listener(listener)
        async with manager:
            assert [event async for event in manager.event_stream()] == []
        await manager.stop()
        assert listener.stop_calls == 1

    asyncio.run(scenario())


@pytest.mark.parametrize("suppress_cancellation", [False, True])
def test_terminal_signal_ends_ingress_before_manager_exit(suppress_cancellation: bool) -> None:
    """Preserve accepted events and finalize producers without waiting for scope exit."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()
        peer_finalizing = asyncio.Event()
        reporter_finalizing = asyncio.Event()
        finish_cleanup = asyncio.Event()

        class PeerListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                yield _launch_event("before")
                listening.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    if not suppress_cancellation:
                        raise
                    yield _launch_event("after")
                pytest.fail("Consumption continued after ingress ended")

            async def finalize(self) -> None:
                peer_finalizing.set()
                await finish_cleanup.wait()
                await super().finalize()

        class ReporterListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                await listening.wait()
                raise StopStreaming
                yield _launch_event("unreachable")

            async def finalize(self) -> None:
                reporter_finalizing.set()
                await finish_cleanup.wait()
                await super().finalize()

        peer = PeerListener([])
        reporter = ReporterListener([])
        manager.add_listener(peer)
        manager.add_listener(reporter)
        async with manager:
            try:
                await asyncio.wait_for(peer_finalizing.wait(), timeout=1)
                await asyncio.wait_for(reporter_finalizing.wait(), timeout=1)
                # Ingress can end before the consumer starts iterating.
                assert [event async for event in manager.event_stream()] == [
                    _launch_event("before")
                ]
                assert manager._event_queue.empty()

                shutdown = asyncio.create_task(manager.stop())
                await asyncio.sleep(0)
                assert not shutdown.done()
            finally:
                finish_cleanup.set()
            await asyncio.wait_for(shutdown, timeout=1)

        assert peer.stopped
        assert reporter.stopped
        assert manager._event_queue.empty()

    asyncio.run(scenario())


def test_cleanup_attempts_every_listener_when_a_stop_hook_fails() -> None:
    """Verify other listeners are stopped even when a resource finalizer raises."""

    class FailingStopListener(ListListener):
        def __init__(self) -> None:
            super().__init__([])
            self.stop_calls = 0

        async def finalize(self) -> None:
            self.stop_calls += 1
            raise RuntimeError("stop failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        failing_listener = FailingStopListener()
        other_listener = ListListener([])
        manager.add_listener(failing_listener)
        manager.add_listener(other_listener)
        manager.add_listener(StopListener([]))

        async def consume() -> None:
            async with manager:
                async for _ in manager.event_stream():
                    pass

        with pytest.raises(Exception, match="Event listener cleanup failed") as exc_info:
            await consume()

        assert type(exc_info.value).__name__ == "ExceptionGroup"
        assert [str(error) for error in exc_info.value.exceptions] == ["stop failed"]
        assert failing_listener.stop_calls == 1
        assert other_listener.stopped

    asyncio.run(scenario())


def test_stop_groups_multiple_listener_cleanup_errors() -> None:
    """Verify direct shutdown groups errors from multiple resource finalizers."""

    class FailingStopListener(ListListener):
        def __init__(self, message: str) -> None:
            super().__init__([])
            self.message = message

        async def finalize(self) -> None:
            raise RuntimeError(self.message)

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingStopListener("first stop failed"))
        manager.add_listener(FailingStopListener("second stop failed"))
        await manager.start()
        await asyncio.sleep(0)

        with pytest.raises(Exception, match="Event listener cleanup failed") as exc_info:
            await manager.stop()

        assert type(exc_info.value).__name__ == "ExceptionGroup"
        assert [str(error) for error in exc_info.value.exceptions] == [
            "first stop failed",
            "second stop failed",
        ]

    asyncio.run(scenario())


def test_event_stream_groups_multiple_listener_cleanup_errors() -> None:
    """Verify stream shutdown propagates grouped listener cleanup errors."""

    class FailingStopListener(ListListener):
        def __init__(self, message: str) -> None:
            super().__init__([])
            self.message = message

        async def finalize(self) -> None:
            raise RuntimeError(self.message)

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingStopListener("first stop failed"))
        manager.add_listener(FailingStopListener("second stop failed"))
        manager.add_listener(StopListener([]))

        async def consume() -> None:
            async with manager:
                async for _ in manager.event_stream():
                    pass

        with pytest.raises(Exception, match="Event listener cleanup failed") as exc_info:
            await consume()

        assert type(exc_info.value).__name__ == "ExceptionGroup"
        assert [str(error) for error in exc_info.value.exceptions] == [
            "first stop failed",
            "second stop failed",
        ]

    asyncio.run(scenario())


def test_event_stream_error_is_grouped_when_cleanup_fails() -> None:
    """Verify consumer and listener cleanup failures are both preserved."""
    consumer_error = RuntimeError("consumer failed")

    class FailingStopListener(ListListener):
        async def finalize(self) -> None:
            raise RuntimeError("cleanup failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingStopListener([]))
        manager.add_listener(FailingStopListener([]))
        manager.add_listener(ListListener([_launch_event("first")]))

        async def consume() -> None:
            async with manager:
                async for _ in manager.event_stream():
                    raise consumer_error

        with pytest.raises(
            ExceptionGroup, match="Event listener execution and cleanup both failed"
        ) as caught:
            await consume()

        primary, cleanup = caught.value.exceptions
        assert primary is consumer_error
        assert isinstance(cleanup, ExceptionGroup)
        assert [str(error) for error in cleanup.exceptions] == ["cleanup failed", "cleanup failed"]

    asyncio.run(scenario())


def test_cleanup_does_not_group_base_exceptions() -> None:
    """Verify cancellation takes precedence over ordinary cleanup exceptions."""

    class CancelledStopListener(ListListener):
        async def finalize(self) -> None:
            raise asyncio.CancelledError

    class FailingStopListener(ListListener):
        async def finalize(self) -> None:
            raise RuntimeError("ordinary cleanup failure")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(CancelledStopListener([]))
        manager.add_listener(FailingStopListener([]))
        await manager.start()
        await asyncio.sleep(0)

        with pytest.raises(asyncio.CancelledError):
            await manager.stop()

    asyncio.run(scenario())


def test_normal_completion_does_not_end_stream_and_stop_wakes_waiter() -> None:
    """Verify exhaustion leaves the stream open until explicit shutdown."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener([_launch_event("once")])
        manager.add_listener(listener)
        await manager.start()
        stream = manager.event_stream()
        assert await anext(stream) == _launch_event("once")
        pending = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.01)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("A normally completed listener must not end the stream.")
        await manager.stop()
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(pending, timeout=1)
        await stream.aclose()
        assert listener.stopped

    asyncio.run(scenario())


@pytest.mark.parametrize("invalid_yield", [False, True])
def test_listener_failure_isolated_and_logged(
    caplog: pytest.LogCaptureFixture, invalid_yield: bool
) -> None:
    """Verify a failing listener does not prevent another listener from yielding."""

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            if not invalid_yield:
                raise ValueError("broken")
            yield cast("EventBase", '{"event": "applicationDidLaunch"}')
            pytest.fail("Consumption continued after an invalid yield")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingListener([]))
        survivor = ListListener([_launch_event("survived")])
        manager.add_listener(survivor)
        async with manager:
            stream = manager.event_stream()
            assert await anext(stream) == _launch_event("survived")
            await stream.aclose()
        assert survivor.stopped

    asyncio.run(scenario())
    (record,) = [r for r in caplog.records if "Stopping just this listener" in r.message]
    assert record.exc_info is not None
    assert isinstance(record.exc_info[1], TypeError if invalid_yield else ValueError)


def test_event_stream_requires_explicit_startup() -> None:
    """Iteration before startup fails without starting any listeners."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener([_launch_event("first")])
        manager.add_listener(listener)

        with pytest.raises(RuntimeError, match="is not running"):
            await anext(manager.event_stream())
        assert not manager._listener_tasks
        assert not listener.stopped

        async with manager:
            stream = manager.event_stream()
            assert await anext(stream) == _launch_event("first")
            await stream.aclose()
        assert listener.stopped

    asyncio.run(scenario())


def test_explicit_lifecycle_owns_listener_tasks() -> None:
    """Closing the reader stops admission while the scope still owns finalization."""

    async def scenario() -> None:
        manager = EventListenerManager()
        finalizing = asyncio.Event()
        finish = asyncio.Event()

        class BlockingListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                yield _launch_event("first")
                yield _launch_event("unread")
                await asyncio.Event().wait()

            async def finalize(self) -> None:
                finalizing.set()
                await finish.wait()
                await super().finalize()

        listener = BlockingListener([])
        manager.add_listener(listener)
        async with manager as active:
            assert active is manager
            stream = manager.event_stream()
            try:
                assert await anext(stream) == _launch_event("first")
                assert manager._event_queue.qsize() == 1
                await stream.aclose()
                await asyncio.wait_for(finalizing.wait(), timeout=1)
                assert manager._event_queue.empty()
                assert not manager._listener_tasks[0].done()
            finally:
                finish.set()
        assert listener.stopped
        task = manager._listener_tasks[0]
        assert task.done()

    asyncio.run(scenario())


def test_closing_reader_preserves_unread_fatal_signal() -> None:
    """Discard unread frames and retain the committed fatal cause."""
    fatal = FatalStreamError("source failed")

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            yield _launch_event("first")
            yield _launch_event("unread")
            raise fatal

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingListener([]))
        async with manager:
            stream = manager.event_stream()
            assert await anext(stream) == _launch_event("first")
            await stream.aclose()
            assert manager._event_queue.empty()
            assert manager._terminal_signal is fatal

    asyncio.run(scenario())


def test_stop_before_start_leaves_registered_listeners_untouched() -> None:
    """Registration alone does not transfer ownership of listener resources."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener([])
        manager.add_listener(listener)
        await manager.stop()
        assert not listener.stopped
        assert not manager._listener_tasks
        with pytest.raises(RuntimeError, match="cannot be started again"):
            await manager.start()
        with pytest.raises(RuntimeError, match="is not running"):
            await anext(manager.event_stream())

    asyncio.run(scenario())


def test_context_preserves_body_cancellation_when_cleanup_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ordinary stop failure cannot replace cancellation."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener([])
        listener.finalize = AsyncMock(side_effect=RuntimeError("cleanup failed"))
        manager.add_listener(listener)
        cancellation = asyncio.CancelledError("body cancelled")

        async def consume() -> None:
            async with manager:
                await asyncio.sleep(0)
                raise cancellation

        with pytest.raises(asyncio.CancelledError) as caught:
            await consume()

        assert caught.value is cancellation
        listener.finalize.assert_awaited_once()

    asyncio.run(scenario())
    assert "Listener cleanup failed while preserving CancelledError" in caplog.text


def test_start_rolls_back_partial_task_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure starting a later listener rolls back the tasks already created."""

    async def scenario() -> None:
        manager = EventListenerManager()
        first = ListListener([])
        second = ListListener([])
        manager.add_listener(first)
        manager.add_listener(second)
        create_task = asyncio.create_task

        def fail_second(
            coroutine: Coroutine[Any, Any, BaseException | None], *, name: str
        ) -> asyncio.Task[BaseException | None]:
            if manager._listener_tasks:
                raise RuntimeError("task creation failed")
            return create_task(coroutine, name=name)

        monkeypatch.setattr("streamdeck.event_listener.asyncio.create_task", fail_second)
        with pytest.raises(RuntimeError, match="task creation failed"):
            async with manager:
                pytest.fail("Startup unexpectedly succeeded")

        task = manager._listener_tasks[0]
        assert task.done()
        assert not first.stopped
        assert not second.stopped

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("startup_error", "rollback_error"),
    [
        (RuntimeError("task creation failed"), RuntimeError("rollback failed")),
        (asyncio.CancelledError("startup cancelled"), RuntimeError("rollback failed")),
        (RuntimeError("task creation failed"), asyncio.CancelledError("rollback cancelled")),
    ],
)
def test_startup_rollback_preserves_failure_policy(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    startup_error: BaseException,
    rollback_error: BaseException,
) -> None:
    """Roll back started listeners and distinguish startup failures from context exit."""

    async def scenario() -> None:
        manager = EventListenerManager()
        first = ListListener([])
        stop = manager.stop

        async def fail_rollback() -> None:
            await stop()
            if isinstance(rollback_error, Exception):
                raise ExceptionGroup("Event listener cleanup failed", [rollback_error])
            raise rollback_error

        manager.stop = AsyncMock(side_effect=fail_rollback)
        second = ListListener([])
        manager.add_listener(first)
        manager.add_listener(second)
        create_task = asyncio.create_task

        def fail_second(
            coroutine: Coroutine[Any, Any, BaseException | None], *, name: str
        ) -> asyncio.Task[BaseException | None]:
            if manager._listener_tasks:
                raise startup_error
            return create_task(coroutine, name=name)

        monkeypatch.setattr("streamdeck.event_listener.asyncio.create_task", fail_second)

        if isinstance(rollback_error, asyncio.CancelledError):
            with pytest.raises(asyncio.CancelledError) as caught:
                await manager.start()
            assert caught.value is rollback_error
            assert "Listener startup rollback interrupted by CancelledError" in caplog.text
        elif isinstance(startup_error, Exception):
            with pytest.raises(
                ExceptionGroup, match="Event listener startup and rollback both failed"
            ) as caught:
                await manager.start()
            primary, rollback = caught.value.exceptions
            assert primary is startup_error
            assert isinstance(rollback, ExceptionGroup)
            assert rollback.exceptions == (rollback_error,)
        else:
            with pytest.raises(asyncio.CancelledError) as cancelled:
                await manager.start()
            assert cancelled.value is startup_error
            assert "Listener startup rollback failed while preserving CancelledError" in caplog.text

        manager.stop.assert_awaited_once()
        assert not first.stopped
        assert not second.stopped
        task = manager._listener_tasks[0]
        assert task.done()

    asyncio.run(scenario())


def test_cancelled_stop_joins_finalization_without_retry() -> None:
    """Repeated caller cancellation cannot interrupt or abandon finalization."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()
        started = asyncio.Event()
        finish = asyncio.Event()

        class BlockingListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                listening.set()
                await asyncio.Event().wait()
                yield _launch_event("unreachable")

        listener = BlockingListener([])

        async def blocking_finalize() -> None:
            started.set()
            await finish.wait()

        finalize = AsyncMock(side_effect=blocking_finalize)
        listener.finalize = finalize
        manager.add_listener(listener)
        await manager.start()
        await asyncio.wait_for(listening.wait(), timeout=1)

        shutdown = asyncio.create_task(manager.stop())
        await asyncio.wait_for(started.wait(), timeout=1)
        shutdown.cancel()
        await asyncio.sleep(0)
        assert not shutdown.done()
        shutdown.cancel()
        await asyncio.sleep(0)
        assert not shutdown.done()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(shutdown, timeout=1)

        await manager.stop()
        finalize.assert_awaited_once()
        assert all(task.done() for task in manager._listener_tasks)

    asyncio.run(scenario())


def test_empty_manager_is_single_use() -> None:
    """Lifecycle state must not depend on the presence of listener tasks."""

    async def scenario() -> None:
        manager = EventListenerManager()
        async with manager:
            with pytest.raises(RuntimeError, match="cannot be started again"):
                await manager.start()

        with pytest.raises(RuntimeError, match="cannot be started again"):
            await manager.start()
        with pytest.raises(RuntimeError, match="is not running"):
            await anext(manager.event_stream())

    asyncio.run(scenario())


def test_concurrent_stop_calls_wait_for_one_cleanup() -> None:
    """Concurrent callers wait for cleanup rather than invoking it twice."""

    async def scenario() -> None:
        manager = EventListenerManager()
        cleanup_started = asyncio.Event()
        finish_cleanup = asyncio.Event()
        second_entered = asyncio.Event()
        listener = ListListener([])

        async def blocking_stop() -> None:
            cleanup_started.set()
            await finish_cleanup.wait()

        stop = AsyncMock(side_effect=blocking_stop)
        listener.finalize = stop
        manager.add_listener(listener)
        await manager.start()
        await asyncio.sleep(0)

        async def second_stop() -> None:
            second_entered.set()
            await manager.stop()

        first = asyncio.create_task(manager.stop())
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)
        second = asyncio.create_task(second_stop())
        await asyncio.wait_for(second_entered.wait(), timeout=1)

        assert not second.done()
        with pytest.raises(RuntimeError, match="is not running"):
            await anext(manager.event_stream())

        finish_cleanup.set()
        await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
        await manager.stop()
        stop.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_first", [False, True])
def test_concurrent_stop_callers_observe_cleanup_failure(cancel_first: bool) -> None:
    """Each waiting caller receives cleanup failures unless itself cancelled."""
    cleanup_error = RuntimeError("cleanup failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        cleanup_started = asyncio.Event()
        finish_cleanup = asyncio.Event()
        second_entered = asyncio.Event()
        listener = ListListener([])

        async def failing_finalize() -> None:
            cleanup_started.set()
            await finish_cleanup.wait()
            raise cleanup_error

        listener.finalize = AsyncMock(side_effect=failing_finalize)
        manager.add_listener(listener)
        await manager.start()
        await asyncio.wait_for(cleanup_started.wait(), timeout=1)

        async def second_stop() -> None:
            second_entered.set()
            await manager.stop()

        first = asyncio.create_task(manager.stop())
        second = asyncio.create_task(second_stop())
        await asyncio.wait_for(second_entered.wait(), timeout=1)
        if cancel_first:
            first.cancel()
            await asyncio.sleep(0)
            assert not first.done()

        finish_cleanup.set()
        first_result, second_result = await asyncio.wait_for(
            asyncio.gather(first, second, return_exceptions=True), timeout=1
        )
        if cancel_first:
            assert isinstance(first_result, asyncio.CancelledError)
        else:
            assert isinstance(first_result, ExceptionGroup)
            assert first_result.exceptions == (cleanup_error,)
        assert isinstance(second_result, ExceptionGroup)
        assert second_result.exceptions == (cleanup_error,)
        listener.finalize.assert_awaited_once()
        await manager.stop()

    asyncio.run(scenario())


def test_manager_is_single_use() -> None:
    """Reject reentry once the manager has started."""

    async def scenario() -> None:
        manager = EventListenerManager()
        async with manager:
            with pytest.raises(RuntimeError, match="cannot be started again"):
                await manager.start()
        with pytest.raises(RuntimeError, match="cannot be started again"):
            await manager.start()

    asyncio.run(scenario())


def test_failed_listener_is_not_stopped_again_at_shutdown() -> None:
    """Successful failure cleanup is not repeated at manager shutdown."""

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            raise ValueError("broken")
            yield _launch_event("unreachable")

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = FailingListener([])
        listener.finalize = AsyncMock()
        manager.add_listener(listener)
        async with manager:
            task = manager._listener_tasks[0]
            assert await asyncio.wait_for(task, timeout=1) is None
            listener.finalize.assert_awaited_once()
        listener.finalize.assert_awaited_once()

    asyncio.run(scenario())


def test_failure_cleanup_is_not_interrupted_by_manager_shutdown() -> None:
    """An isolated source failure finalizes once even during global shutdown."""

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            raise ValueError("broken")
            yield _launch_event("unreachable")

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = FailingListener([])
        started = asyncio.Event()
        finish = asyncio.Event()

        async def finalize() -> None:
            started.set()
            await finish.wait()

        listener.finalize = AsyncMock(side_effect=finalize)
        manager.add_listener(listener)
        await manager.start()
        await asyncio.wait_for(started.wait(), timeout=1)
        shutdown = asyncio.create_task(manager.stop())
        await asyncio.sleep(0)
        assert not shutdown.done()
        finish.set()
        await asyncio.wait_for(shutdown, timeout=1)
        listener.finalize.assert_awaited_once()

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal_signal", [False, True])
def test_shutdown_before_listener_task_starts_skips_acquisition(terminal_signal: bool) -> None:
    """Immediate termination skips resources of listeners that have not started."""

    async def scenario() -> None:
        manager = EventListenerManager()
        opened = False

        class OpeningListener(ListListener):
            @asynccontextmanager
            async def open(self) -> AsyncIterator[None]:
                nonlocal opened
                opened = True
                yield

        if terminal_signal:
            manager.add_listener(StopListener([]))
        manager.add_listener(OpeningListener([]))
        await manager.start()
        if terminal_signal:
            assert [event async for event in manager.event_stream()] == []
        await manager.stop()
        assert not opened
        assert all(task.done() for task in manager._listener_tasks)

    asyncio.run(scenario())


@pytest.mark.parametrize("terminal_signal", [False, True])
def test_shutdown_waits_for_acquisition_without_starting_consumption(
    terminal_signal: bool,
) -> None:
    """Opening a resource is protected; no listening begins after termination."""

    async def scenario() -> None:
        manager = EventListenerManager()
        opening = asyncio.Event()
        finish_open = asyncio.Event()
        released = asyncio.Event()

        class OpeningListener(ListListener):
            @asynccontextmanager
            async def open(self) -> AsyncIterator[None]:
                opening.set()
                await finish_open.wait()
                try:
                    yield
                finally:
                    released.set()

            async def listen(self) -> AsyncGenerator[EventBase, None]:
                pytest.fail("Consumption started after shutdown")
                yield _launch_event("unreachable")

        class ReporterListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                await opening.wait()
                raise StopStreaming
                yield _launch_event("unreachable")

        manager.add_listener(OpeningListener([]))
        if terminal_signal:
            manager.add_listener(ReporterListener([]))
        await manager.start()
        await asyncio.wait_for(opening.wait(), timeout=1)
        if terminal_signal:
            assert [event async for event in manager.event_stream()] == []
            # The resource must finish acquisition and release before stop is called.
            finish_open.set()
            await asyncio.wait_for(released.wait(), timeout=1)
            await manager.stop()
        else:
            shutdown = asyncio.create_task(manager.stop())
            await asyncio.sleep(0)
            assert not shutdown.done()
            finish_open.set()
            await asyncio.wait_for(shutdown, timeout=1)
        assert released.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize("fail_during_pull", [False, True])
def test_iterator_closes_before_resource_context(fail_during_pull: bool) -> None:
    """Closing a cancelled reader finishes before releasing its resources."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()
        calls: list[str] = []
        cleanup_error = RuntimeError("iterator cleanup failed during cancelled pull")

        class OwnedListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                try:
                    listening.set()
                    await asyncio.Event().wait()
                    yield _launch_event("unreachable")
                finally:
                    calls.append("iterator")
                    if fail_during_pull:
                        raise cleanup_error

            async def finalize(self) -> None:
                calls.append("resource")

        manager.add_listener(OwnedListener([]))
        await manager.start()
        await asyncio.wait_for(listening.wait(), timeout=1)
        if fail_during_pull:
            with pytest.raises(ExceptionGroup, match="Event listener cleanup failed") as caught:
                await manager.stop()
            assert caught.value.exceptions == (cleanup_error,)
        else:
            await manager.stop()
        assert calls == ["iterator", "resource"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("iterator_error_type", "resource_error_type"),
    [
        (ValueError, RuntimeError),
        (RuntimeError, asyncio.CancelledError),
        (asyncio.CancelledError, RuntimeError),
    ],
)
def test_nested_finalization_failures_are_chained(
    iterator_error_type: type[BaseException],
    resource_error_type: type[BaseException],
) -> None:
    """Propagate the outer finalization failure with the inner failure chained."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()
        calls: list[str] = []
        iterator_error = iterator_error_type("iterator cleanup failed")
        resource_error = resource_error_type("resource cleanup failed")

        class FailingListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                try:
                    listening.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        # Suspend at a yield so the failure occurs during explicit aclose().
                        yield _launch_event("after cancellation")
                finally:
                    calls.append("iterator")
                    raise iterator_error

            async def finalize(self) -> None:
                calls.append("resource")
                raise resource_error

        manager.add_listener(FailingListener([]))
        await manager.start()
        await asyncio.wait_for(listening.wait(), timeout=1)

        if isinstance(resource_error, Exception):
            with pytest.raises(ExceptionGroup) as caught:
                await manager.stop()
            assert caught.value.exceptions == (resource_error,)
        else:
            with pytest.raises(type(resource_error)) as caught_base:
                await manager.stop()
            assert caught_base.value is resource_error

        assert calls == ["iterator", "resource"]
        assert resource_error.__context__ is iterator_error
        assert manager._listener_tasks[0].result() is resource_error

    asyncio.run(scenario())


def test_source_and_finalization_failures_are_preserved(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Report cleanup failure with the source failure chained to it."""
    source_error = ValueError("source failed")
    cleanup_error = RuntimeError("resource cleanup failed")

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            raise source_error
            yield _launch_event("unreachable")

        async def finalize(self) -> None:
            raise cleanup_error

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingListener([]))
        manager.add_listener(ListListener([_launch_event("healthy")]))
        await manager.start()
        stream = manager.event_stream()
        assert await asyncio.wait_for(anext(stream), timeout=1) == _launch_event("healthy")
        await stream.aclose()
        # The finalization failure is logged before shutdown collects task results.
        assert await asyncio.wait_for(manager._listener_tasks[0], timeout=1) is cleanup_error
        records = [
            record
            for record in caplog.records
            if record.getMessage().startswith("Listener finalization failed:")
        ]
        (record,) = records
        assert record.exc_info is not None
        assert record.exc_info[1] is cleanup_error

        with pytest.raises(ExceptionGroup) as caught:
            await manager.stop()
        assert caught.value.exceptions == (cleanup_error,)
        assert cleanup_error.__context__ is source_error
        assert (
            sum(
                record.getMessage().startswith("Listener finalization failed:")
                for record in caplog.records
            )
            == 1
        )
        assert any(
            record.exc_info is not None and record.exc_info[1] is source_error
            for record in caplog.records
        )

    asyncio.run(scenario())


def test_generator_factory_failure_is_isolated() -> None:
    """A synchronous factory returning an async generator may fail at creation."""

    class FailingFactoryListener(ListListener):
        def listen(self) -> AsyncGenerator[EventBase, None]:
            raise RuntimeError("generator construction failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = FailingFactoryListener([])
        manager.add_listener(listener)
        manager.add_listener(ListListener([_launch_event("healthy")]))
        async with manager:
            stream = manager.event_stream()
            assert await asyncio.wait_for(anext(stream), timeout=1) == _launch_event("healthy")
            await stream.aclose()
        assert listener.stopped

    asyncio.run(scenario())


def test_acquisition_failure_is_isolated() -> None:
    """An opening failure does not end the merged stream or start consumption."""

    class FailingOpenListener(ListListener):
        @asynccontextmanager
        async def open(self) -> AsyncIterator[None]:
            raise RuntimeError("open failed")
            yield

        async def listen(self) -> AsyncGenerator[EventBase, None]:
            pytest.fail("Consumption started after acquisition failed")
            yield _launch_event("unreachable")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingOpenListener([]))
        manager.add_listener(ListListener([_launch_event("healthy")]))
        async with manager:
            stream = manager.event_stream()
            assert await asyncio.wait_for(anext(stream), timeout=1) == _launch_event("healthy")
            await stream.aclose()

    asyncio.run(scenario())


def test_fatal_listener_failure_terminates_merged_stream() -> None:
    """Deliver earlier messages, propagate the fatal error, and stop every listener."""
    error = FatalStreamError("Essential source failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()

        class PeerListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                listening.set()
                await asyncio.Event().wait()
                yield _launch_event("unreachable")

        class FailingListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                await listening.wait()
                yield _launch_event("first")
                raise error

        failing = FailingListener([])
        other = PeerListener([])
        manager.add_listener(other)
        manager.add_listener(failing)

        async with manager:
            stream = manager.event_stream()
            assert await asyncio.wait_for(anext(stream), timeout=1) == _launch_event("first")
            with pytest.raises(FatalStreamError) as caught:
                await asyncio.wait_for(anext(stream), timeout=1)
            assert caught.value is error

            # Fatal ingress termination also finalizes active peers before scope exit.
            await asyncio.wait_for(asyncio.wait(manager._listener_tasks), timeout=1)
            assert failing.stopped
            assert other.stopped

    asyncio.run(scenario())


@pytest.mark.parametrize("failure_stage", ["acquisition", "factory"])
def test_fatal_listener_startup_failure_ends_ingress(failure_stage: str) -> None:
    """Propagate fatal acquisition or generator construction failures to the consumer."""
    error = FatalStreamError("Essential source startup failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()

        class PeerListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                listening.set()
                await asyncio.Event().wait()
                yield _launch_event("unreachable")

        class FailingListener(ListListener):
            @asynccontextmanager
            async def open(self) -> AsyncIterator[None]:
                await listening.wait()
                async with super().open():
                    if failure_stage == "acquisition":
                        raise error
                    yield

            def listen(self) -> AsyncGenerator[EventBase, None]:
                raise error

        peer = PeerListener([])
        failing = FailingListener([])
        manager.add_listener(peer)
        manager.add_listener(failing)

        async with manager:
            with pytest.raises(FatalStreamError) as caught:
                await asyncio.wait_for(anext(manager.event_stream()), timeout=1)
            assert caught.value is error
            await asyncio.wait_for(asyncio.wait(manager._listener_tasks), timeout=1)
            assert peer.stopped
            assert failing.stopped

    asyncio.run(scenario())


def test_fatal_listener_failure_groups_with_cleanup_failure() -> None:
    """Preserve the fatal stream failure and an ordinary cleanup failure."""
    error = FatalStreamError("Essential source failed")
    cleanup_error = RuntimeError("Cleanup failed")

    class FailingListener(ListListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            raise error
            yield _launch_event("unreachable")

        async def finalize(self) -> None:
            raise cleanup_error

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingListener([]))

        async def consume() -> None:
            async with manager:
                async for _ in manager.event_stream():
                    pass

        with pytest.raises(ExceptionGroup) as caught:
            await asyncio.wait_for(consume(), timeout=1)

        primary, cleanup = caught.value.exceptions
        assert primary is error
        assert isinstance(cleanup, ExceptionGroup)
        assert cleanup.exceptions == (cleanup_error,)

    asyncio.run(scenario())


@pytest.mark.parametrize("first_is_fatal", [False, True])
def test_terminal_signal_prevents_later_queue_items(first_is_fatal: bool) -> None:
    """The first terminal signal preserves earlier messages and rejects later items."""
    first_error = FatalStreamError("first fatal failure")

    async def scenario() -> None:
        manager = EventListenerManager()
        listening = asyncio.Event()

        class FirstListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                await listening.wait()
                yield _launch_event("before")
                if first_is_fatal:
                    raise first_error
                raise StopStreaming

        class LateListener(ListListener):
            async def listen(self) -> AsyncGenerator[EventBase, None]:
                listening.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    # A peer may report another terminal signal during cancellation.
                    if first_is_fatal:
                        raise StopStreaming from None
                    raise FatalStreamError("later fatal failure") from None
                yield _launch_event("unreachable")

        manager.add_listener(LateListener([]))
        manager.add_listener(FirstListener([]))

        async with manager:
            late_task = manager._listener_tasks[0]
            first_task = manager._listener_tasks[1]
            await asyncio.wait_for(first_task, timeout=1)
            stream = manager.event_stream()
            assert await asyncio.wait_for(anext(stream), timeout=1) == _launch_event("before")
            if first_is_fatal:
                with pytest.raises(FatalStreamError) as caught:
                    await asyncio.wait_for(anext(stream), timeout=1)
                assert caught.value is first_error
            else:
                with pytest.raises(StopAsyncIteration):
                    await asyncio.wait_for(anext(stream), timeout=1)

            # The cancelled peer's terminal signal must not replace the first.
            await asyncio.wait_for(late_task, timeout=1)
            assert manager._event_queue.empty()

        # Explicit shutdown must not enqueue a second terminal signal.
        assert manager._event_queue.empty()

    asyncio.run(scenario())
