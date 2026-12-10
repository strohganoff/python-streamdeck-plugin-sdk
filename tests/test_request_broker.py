"""Verify request correlation, timeout cleanup, and UUID response validation."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Literal
from unittest.mock import AsyncMock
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
