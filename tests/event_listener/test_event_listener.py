"""Verify merged listener streams, failure isolation, and shutdown behavior."""

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, ClassVar, cast
from unittest.mock import AsyncMock

import pytest

from streamdeck.event_listener import EventListener, EventListenerManager, StopStreaming
from streamdeck.models.events import ApplicationDidLaunch, EventBase


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Coroutine
    from typing import Any


class ListListener(EventListener):
    """A listener that yields a fixed sequence of test messages."""

    event_models: ClassVar[list[type[EventBase]]] = [ApplicationDidLaunch]

    def __init__(self, events: list[str], *, delay: float = 0) -> None:
        """Configure the messages to yield and the optional delay between yields."""
        self.events = events
        self.delay = delay
        self.stopped = False

    async def listen(self) -> AsyncIterator[str]:
        """Yield the configured messages, optionally delaying each one."""
        for event in self.events:
            if self.delay:
                await asyncio.sleep(self.delay)
            yield event

    async def stop(self) -> None:
        """Record that the listener was stopped."""
        self.stopped = True


class StopListener(ListListener):
    """A listener that immediately requests merged-stream shutdown."""

    async def listen(self) -> AsyncIterator[str]:
        """Request termination of the merged event stream."""
        raise StopStreaming
        yield "unreachable"


def test_multiple_listeners_merge_and_cleanup() -> None:
    """Verify messages from multiple listeners are merged and both listeners stop."""

    async def scenario() -> None:
        manager = EventListenerManager()
        first = ListListener(["a", "b"])
        second = ListListener(["c", "d"], delay=0.001)
        manager.add_listener(first)
        manager.add_listener(second)
        events: list[str] = []
        async for event in manager.event_stream():
            events.append(event)
            if len(events) == 4:
                break
        await manager.stop()
        assert set(events) == {"a", "b", "c", "d"}
        assert first.stopped
        assert second.stopped

    asyncio.run(scenario())


def test_stop_streaming_ends_the_merged_stream() -> None:
    """Verify a stop request ends the stream and cleanup runs only once."""

    class CountingStopListener(StopListener):
        def __init__(self) -> None:
            super().__init__([])
            self.stop_calls = 0

        async def stop(self) -> None:
            self.stop_calls += 1
            await super().stop()

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = CountingStopListener()
        manager.add_listener(listener)
        assert [event async for event in manager.event_stream()] == []
        await manager.stop()
        assert listener.stop_calls == 1

    asyncio.run(scenario())


def test_cleanup_attempts_every_listener_when_a_stop_hook_fails() -> None:
    """Verify other listeners are stopped even when a stop hook raises."""

    class FailingStopListener(ListListener):
        def __init__(self) -> None:
            super().__init__([])
            self.stop_calls = 0

        async def stop(self) -> None:
            self.stop_calls += 1
            raise RuntimeError("stop failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(StopListener([]))
        failing_listener = FailingStopListener()
        other_listener = ListListener([])
        manager.add_listener(failing_listener)
        manager.add_listener(other_listener)

        with pytest.raises(Exception, match="Event listener cleanup failed") as exc_info:
            async for _ in manager.event_stream():
                pass

        assert type(exc_info.value).__name__ == "ExceptionGroup"
        assert [str(error) for error in exc_info.value.exceptions] == ["stop failed"]
        assert failing_listener.stop_calls == 1
        assert other_listener.stopped

    asyncio.run(scenario())


def test_stop_groups_multiple_listener_cleanup_errors() -> None:
    """Verify direct shutdown groups errors from multiple stop hooks."""

    class FailingStopListener(ListListener):
        def __init__(self, message: str) -> None:
            super().__init__([])
            self.message = message

        async def stop(self) -> None:
            raise RuntimeError(self.message)

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingStopListener("first stop failed"))
        manager.add_listener(FailingStopListener("second stop failed"))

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

        async def stop(self) -> None:
            raise RuntimeError(self.message)

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(StopListener([]))
        manager.add_listener(FailingStopListener("first stop failed"))
        manager.add_listener(FailingStopListener("second stop failed"))

        with pytest.raises(Exception, match="Event listener cleanup failed") as exc_info:
            async for _ in manager.event_stream():
                pass

        assert type(exc_info.value).__name__ == "ExceptionGroup"
        assert [str(error) for error in exc_info.value.exceptions] == [
            "first stop failed",
            "second stop failed",
        ]

    asyncio.run(scenario())


def test_event_stream_error_is_grouped_when_cleanup_fails() -> None:
    """Verify an invalid queue item and cleanup failures are both preserved."""

    class FailingStopListener(ListListener):
        async def stop(self) -> None:
            raise RuntimeError("cleanup failed")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingStopListener([]))
        manager.add_listener(FailingStopListener([]))
        manager._event_queue.put_nowait(cast("str", 123))

        with pytest.raises(
            ExceptionGroup, match="Event listener execution and cleanup both failed"
        ) as caught:
            async for _ in manager.event_stream():
                pass

        primary, cleanup = caught.value.exceptions
        assert isinstance(primary, TypeError)
        assert "Unexpected event queue item" in str(primary)
        assert isinstance(cleanup, ExceptionGroup)
        assert [str(error) for error in cleanup.exceptions] == ["cleanup failed", "cleanup failed"]

    asyncio.run(scenario())


def test_cleanup_does_not_group_base_exceptions() -> None:
    """Verify cancellation takes precedence over ordinary cleanup exceptions."""

    class CancelledStopListener(ListListener):
        async def stop(self) -> None:
            raise asyncio.CancelledError

    class FailingStopListener(ListListener):
        async def stop(self) -> None:
            raise RuntimeError("ordinary cleanup failure")

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(CancelledStopListener([]))
        manager.add_listener(FailingStopListener([]))

        with pytest.raises(asyncio.CancelledError):
            await manager.stop()

    asyncio.run(scenario())


def test_normal_completion_does_not_end_stream_and_stop_cancels_waiter() -> None:
    """Verify listener exhaustion leaves the stream open until the waiter is cancelled."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener(["once"])
        manager.add_listener(listener)
        stream = manager.event_stream()
        assert await anext(stream) == "once"
        pending = asyncio.create_task(anext(stream))
        try:
            await asyncio.wait_for(asyncio.shield(pending), timeout=0.01)
        except asyncio.TimeoutError:
            pass
        else:
            raise AssertionError("A normally completed listener must not end the stream.")
        await manager.stop()
        pending.cancel()
        with suppress(asyncio.CancelledError, StopAsyncIteration):
            await pending
        await stream.aclose()
        assert listener.stopped

    asyncio.run(scenario())


def test_listener_failure_isolated_and_logged() -> None:
    """Verify a failing listener does not prevent another listener from yielding."""

    class FailingListener(ListListener):
        async def listen(self) -> AsyncIterator[str]:
            raise ValueError("broken")
            yield "unreachable"

    async def scenario() -> None:
        manager = EventListenerManager()
        manager.add_listener(FailingListener([]))
        survivor = ListListener(["survived"])
        manager.add_listener(survivor)
        stream = manager.event_stream()
        assert await anext(stream) == "survived"
        await stream.aclose()
        assert survivor.stopped

    asyncio.run(scenario())


def test_explicit_lifecycle_owns_listener_tasks() -> None:
    """Closing an iterator does not stop listeners in an explicit scope."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener(["first", "second"])
        manager.add_listener(listener)
        async with manager as active:
            assert active is manager
            stream = manager.event_stream()
            assert await anext(stream) == "first"
            await stream.aclose()
            assert not listener.stopped
        assert listener.stopped
        task = manager._listeners[0].task
        assert task is not None
        assert task.done()

    asyncio.run(scenario())


def test_context_exit_only_awaits_externally_owned_listener_task() -> None:
    """Leave resources owned by an outer context untouched."""

    async def scenario() -> None:
        manager = EventListenerManager()
        started = asyncio.Event()
        finished = asyncio.Event()

        class ExternalListener(ListListener):
            async def listen(self) -> AsyncIterator[str]:
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    finished.set()
                yield "unreachable"

        listener = ExternalListener([])
        manager.add_listener(listener, manage_cleanup=False)
        async with manager:
            await asyncio.wait_for(started.wait(), timeout=1)
        assert finished.is_set()
        assert not listener.stopped

    asyncio.run(scenario())


def test_context_preserves_body_cancellation_when_cleanup_fails(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An ordinary stop failure cannot replace cancellation."""

    async def scenario() -> None:
        manager = EventListenerManager()
        listener = ListListener([])
        listener.stop = AsyncMock(side_effect=RuntimeError("cleanup failed"))
        manager.add_listener(listener)
        cancellation = asyncio.CancelledError("body cancelled")

        with pytest.raises(asyncio.CancelledError) as caught:
            async with manager:
                raise cancellation

        assert caught.value is cancellation
        listener.stop.assert_awaited_once()

    asyncio.run(scenario())
    assert "Listener cleanup failed while preserving CancelledError" in caplog.text


def test_start_rolls_back_partial_task_creation(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failure starting a later listener still cleans up every registration."""

    async def scenario() -> None:
        manager = EventListenerManager()
        first = ListListener([])
        second = ListListener([])
        manager.add_listener(first)
        manager.add_listener(second)
        create_task = asyncio.create_task

        def fail_second(coroutine: Coroutine[Any, Any, None], *, name: str) -> asyncio.Task[None]:
            if manager._listeners[0].task is not None:
                raise RuntimeError("task creation failed")
            return create_task(coroutine, name=name)

        monkeypatch.setattr("streamdeck.event_listener.asyncio.create_task", fail_second)
        with pytest.raises(RuntimeError, match="task creation failed"):
            async with manager:
                pytest.fail("Startup unexpectedly succeeded")

        task = manager._listeners[0].task
        assert task is not None and task.done()
        assert first.stopped
        assert second.stopped

    asyncio.run(scenario())


def test_interrupted_stop_can_be_retried() -> None:
    """Do not mark cleanup complete if the task awaiting it is cancelled."""

    async def scenario() -> None:
        manager = EventListenerManager()
        started = asyncio.Event()
        listener = ListListener([])

        async def blocking_stop() -> None:
            started.set()
            await asyncio.Event().wait()

        stop = AsyncMock(side_effect=blocking_stop)
        listener.stop = stop
        manager.add_listener(listener)
        await manager.start()

        shutdown = asyncio.create_task(manager.stop())
        await asyncio.wait_for(started.wait(), timeout=1)
        shutdown.cancel()
        with pytest.raises(asyncio.CancelledError):
            await shutdown

        assert not manager._cleanup_complete
        stop.side_effect = None
        await manager.stop()
        assert manager._cleanup_complete
        assert stop.await_count == 2
        await manager.stop()
        assert stop.await_count == 2

    asyncio.run(scenario())


def test_manager_is_single_use() -> None:
    """Reject registration and reentry once the manager has started."""

    async def scenario() -> None:
        manager = EventListenerManager()
        async with manager:
            with pytest.raises(RuntimeError, match="Cannot register"):
                manager.add_listener(ListListener([]))
            with pytest.raises(RuntimeError, match="cannot be started again"):
                await manager.start()
        with pytest.raises(RuntimeError, match="cannot be started again"):
            await manager.start()

    asyncio.run(scenario())
