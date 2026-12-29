"""Verify request correlation, timeout cleanup, and UUID response validation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from pydantic import ValidationError

from streamdeck.models.events import EventBase
from streamdeck.models.events.settings import DidReceiveGlobalSettings
from streamdeck.request_broker import AsyncEventSender, RequestBroker


if TYPE_CHECKING:
    from pydantic import JsonValue


class CustomEvent(EventBase[Literal["custom"]]):
    """A custom event with an ID that is not a request-correlation UUID."""

    id: list[str]


def test_ignore_custom_event_with_non_uuid_id() -> None:
    """Verify an event with a non-UUID ID cannot resolve a pending request."""
    broker = RequestBroker(AsyncMock(spec=AsyncEventSender))
    assert not broker.resolve(CustomEvent(event="custom", id=["not a request ID"]))


def test_timeout_raises_builtin_error_with_request_details() -> None:
    """Verify timeout errors identify the response type and remove the pending request."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        with pytest.raises(TimeoutError, match="Timed out waiting for DidReceiveGlobalSettings"):
            await broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=0.01,
            )

        request_id = sender.send_event.await_args.args[0]["id"]
        event = DidReceiveGlobalSettings.model_validate(
            {
                "event": "didReceiveGlobalSettings",
                "id": request_id,
                "payload": {"settings": {}},
            }
        )
        assert not broker.resolve(event)

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [None, 5.0])
def test_response_stream_timeout_error_is_preserved(timeout: float | None) -> None:
    """Distinguish a response-stream failure from the request's own deadline."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()
        error = asyncio.TimeoutError("event routing timed out")

        async def send(_data: dict[str, JsonValue]) -> None:
            sent.set()

        sender.send_event.side_effect = send
        task = asyncio.create_task(
            broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=timeout,
            )
        )
        await asyncio.wait_for(sent.wait(), timeout=1)
        broker.end_response_stream(error)

        with pytest.raises(type(error)) as caught:
            await asyncio.wait_for(task, timeout=1)
        assert caught.value is error
        assert not broker._pending

    asyncio.run(scenario())


def test_cancelling_timed_request_cancels_pending_future() -> None:
    """Remove the waiter and cancel its future when a timed request is cancelled."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()

        async def send(_data: dict[str, JsonValue]) -> None:
            sent.set()

        sender.send_event.side_effect = send
        task = asyncio.create_task(
            broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=5.0,
            )
        )
        await asyncio.wait_for(sent.wait(), timeout=1)
        (pending,) = broker._pending.values()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)

        assert pending.future.cancelled()
        assert not broker._pending

    asyncio.run(scenario())


@pytest.mark.parametrize("canonical_response", [False, True])
def test_correlate_uuid_response(canonical_response: bool) -> None:
    """Correlate both compact and hyphenated UUID response strings."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)

        async def send(data: dict[str, JsonValue]) -> None:
            wire_id = data["id"]
            assert isinstance(wire_id, str)
            request_id = UUID(wire_id)
            assert request_id.hex == wire_id
            assert request_id in broker._pending
            response = DidReceiveGlobalSettings.model_validate(
                {
                    "event": "didReceiveGlobalSettings",
                    "id": str(request_id) if canonical_response else wire_id,
                    "payload": {"settings": {}},
                }
            )
            assert response.id == request_id
            assert broker.resolve(response)

        sender.send_event.side_effect = send
        response = await broker.request(
            response_type=DidReceiveGlobalSettings,
            context=None,
            command={"event": "getGlobalSettings", "context": "registration"},
            timeout=1,
        )
        assert isinstance(response.id, UUID)
        assert not broker._pending

    asyncio.run(scenario())


def test_reject_non_uuid4_response_id() -> None:
    """Reject a well-formed UUID of the wrong version during validation."""
    with pytest.raises(ValidationError, match="UUID version 4 expected"):
        DidReceiveGlobalSettings.model_validate(
            {
                "event": "didReceiveGlobalSettings",
                "id": "00000000-0000-1000-8000-000000000000",
                "payload": {"settings": {}},
            }
        )


def test_unsolicited_response_has_no_id() -> None:
    """Unsolicited settings events remain valid and cannot resolve a waiter."""
    broker = RequestBroker(AsyncMock(spec=AsyncEventSender))
    response = DidReceiveGlobalSettings.model_validate(
        {
            "event": "didReceiveGlobalSettings",
            "payload": {"settings": {}},
        }
    )
    assert response.id is None
    assert not broker.resolve(response)


@pytest.mark.parametrize("exceptional_exit", [False, True])
def test_broker_context_exit_fails_pending_requests(exceptional_exit: bool) -> None:
    """Context exit fails pending requests without replacing an active body error."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()
        body_error = RuntimeError("body failed")

        async def send(_data: dict[str, JsonValue]) -> None:
            sent.set()

        sender.send_event.side_effect = send

        request_task: asyncio.Task[DidReceiveGlobalSettings] | None = None

        async def request() -> DidReceiveGlobalSettings:
            return await broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=None,
            )

        async def use_broker() -> None:
            nonlocal request_task
            async with broker as entered:
                assert entered is broker
                request_task = asyncio.create_task(request())
                await asyncio.wait_for(sent.wait(), timeout=1)
                if exceptional_exit:
                    raise body_error

        if exceptional_exit:
            with pytest.raises(RuntimeError, match="body failed") as caught:
                await use_broker()
            assert caught.value is body_error
        else:
            await use_broker()

        assert request_task is not None
        with pytest.raises(RuntimeError, match="runtime stopped before the request completed"):
            await asyncio.wait_for(request_task, timeout=1)
        assert not broker._pending
        broker.close()

    asyncio.run(scenario())


def test_response_stream_end_rejects_new_waits_but_allows_sends() -> None:
    """Preserve response termination and its original cause even when no requests are pending."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        error = RuntimeError("stream ended")
        broker.end_response_stream(error)
        broker.close()

        with pytest.raises(RuntimeError, match="response stream is no longer available") as caught:
            await broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=None,
            )
        assert caught.value.__cause__ is error
        sender.send_event.assert_not_awaited()

        command: dict[str, JsonValue] = {"event": "getGlobalSettings", "context": "registration"}
        await broker.send_event(command)
        sender.send_event.assert_awaited_once_with(command)

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel_send", [False, True])
def test_failed_response_future_is_observed_if_send_does_not_finish(
    cancel_send: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retrieve abandoned response errors without replacing the send error."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        sent = asyncio.Event()
        finish_send = asyncio.Event()
        send_error = RuntimeError("send failed")
        stream_error = RuntimeError("stream ended")

        async def send(_data: dict[str, JsonValue]) -> None:
            sent.set()
            await finish_send.wait()
            raise send_error

        sender.send_event.side_effect = send
        task = asyncio.create_task(
            broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=None,
            )
        )
        await asyncio.wait_for(sent.wait(), timeout=1)
        (pending,) = broker._pending.values()
        future = pending.future
        retrieve_exception = Mock(wraps=future.exception)
        monkeypatch.setattr(future, "exception", retrieve_exception)

        broker.end_response_stream(stream_error)
        if cancel_send:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=1)
        else:
            finish_send.set()
            with pytest.raises(RuntimeError, match="send failed") as caught:
                await asyncio.wait_for(task, timeout=1)
            assert caught.value is send_error

        retrieve_exception.assert_called_once_with()
        assert not broker._pending

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [None, 5.0])
def test_response_stream_end_does_not_interrupt_in_progress_send(
    timeout: float | None,
) -> None:
    """Observe response termination after an in-progress send completes."""

    async def scenario() -> None:
        sender = AsyncMock(spec=AsyncEventSender)
        broker = RequestBroker(sender)
        send_started = asyncio.Event()
        finish_send = asyncio.Event()
        send_finished = asyncio.Event()
        stream_error = RuntimeError("stream ended")

        async def send(_data: dict[str, JsonValue]) -> None:
            send_started.set()
            await finish_send.wait()
            send_finished.set()

        sender.send_event.side_effect = send
        task = asyncio.create_task(
            broker.request(
                response_type=DidReceiveGlobalSettings,
                context=None,
                command={"event": "getGlobalSettings", "context": "registration"},
                timeout=timeout,
            )
        )
        await asyncio.wait_for(send_started.wait(), timeout=1)
        (pending,) = broker._pending.values()

        broker.end_response_stream(stream_error)
        assert pending.future.done()
        assert pending.future.exception() is stream_error
        assert not broker._pending

        # Give the request a chance to react to response termination.
        await asyncio.sleep(0)
        assert not task.done()
        assert not send_finished.is_set()

        finish_send.set()
        with pytest.raises(RuntimeError, match="stream ended") as caught:
            await asyncio.wait_for(task, timeout=1)
        assert caught.value is stream_error
        assert send_finished.is_set()
        sender.send_event.assert_awaited_once()
        assert not broker._pending

    asyncio.run(scenario())
