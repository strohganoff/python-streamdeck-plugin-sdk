"""Correlate asynchronous Stream Deck command requests with response events."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from logging import getLogger
from typing import TYPE_CHECKING, Generic, Protocol, TypeVar, cast
from uuid import UUID, uuid4

from streamdeck.models.events import EventBase


if TYPE_CHECKING:
    from types import TracebackType

    from pydantic import UUID4, JsonValue
    from typing_extensions import Self


logger = getLogger("streamdeck.request_broker")

ResponseEventT = TypeVar("ResponseEventT", bound=EventBase)
"""Event type expected to resolve a pending request."""


class ResponseStreamEndedError(RuntimeError):
    """A response is unavailable because event routing failed."""

    def __init__(self, cause: Exception) -> None:
        """Preserve the routing failure that ended response delivery."""
        super().__init__("The response stream is no longer available.")
        self.cause = cause
        self.__cause__ = cause


@dataclass
class _PendingRequest(Generic[ResponseEventT]):
    """Store the response details for one outstanding command request."""

    response_type: type[ResponseEventT]
    """Event class expected to resolve this request."""

    context: str | None
    """Optional context value that the response event must match."""

    future: asyncio.Future[ResponseEventT]
    """Future completed when the matching event arrives or the request fails."""


class AsyncEventSender(Protocol):
    """Narrow transport capability used by the request broker."""

    async def send_event(self, data: dict[str, JsonValue]) -> None:
        """Send a command event through the active transport.

        Args:
            data: JSON-compatible command event payload to send.

        Returns:
            None: This operation completes after the transport accepts the
                payload for sending.
        """
        ...


class RequestBroker:
    """Send Stream Deck commands and correlate response events by request ID.

    The broker observes validated events from the runtime's event router. It
    forwards outbound messages through its sender, but does not read from the
    WebSocket or consume events from normal dispatch. Its managed lifetime
    ends outstanding response waits without closing the transport.
    """

    def __init__(self, sender: AsyncEventSender) -> None:
        """Initialize the broker with the capability used to send commands.

        Args:
            sender: Async sender that forwards command payloads to the active
                WebSocket transport.
        """
        self._sender = sender
        self._pending: dict[UUID4, _PendingRequest[EventBase]] = {}
        # None while responses are available; otherwise the first termination reason.
        self._response_stream_error: Exception | None = None

    async def __aenter__(self) -> Self:
        """Enter the managed lifetime of the broker."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Fail outstanding requests on exit without suppressing failures."""
        self.close()

    async def send_event(self, data: dict[str, JsonValue]) -> None:
        """Send a one-way command through the active WebSocket transport."""
        await self._sender.send_event(data)

    async def request(
        self,
        *,
        response_type: type[ResponseEventT],
        context: str | None,
        command: dict[str, JsonValue],
        timeout: float | None,
    ) -> ResponseEventT:
        """Register a waiter, send its command, and await its matching event.

        The waiter is installed before ``send`` is awaited so an immediate
        response cannot arrive before the request is registered. The response
        deadline starts after sending. Ending response delivery fails the waiter
        without interrupting an in-progress send; a send failure or cancellation
        takes precedence over the response failure.

        Raises:
            RuntimeError: If response delivery has ended.
        """
        if self._response_stream_error is not None:
            if isinstance(self._response_stream_error, ResponseStreamEndedError):
                raise ResponseStreamEndedError(self._response_stream_error.cause)
            msg = "The response stream is no longer available."
            raise RuntimeError(msg) from self._response_stream_error

        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be greater than zero or None")

        request_id: UUID4 = uuid4()
        future: asyncio.Future[ResponseEventT] = asyncio.get_running_loop().create_future()
        pending = _PendingRequest(
            response_type=response_type,
            context=context,
            future=future,
        )
        self._pending[request_id] = cast("_PendingRequest[EventBase]", pending)

        try:
            await self.send_event({**command, "id": request_id.hex})
            if timeout is None:
                return await future
            done, _ = await asyncio.wait([future], timeout=timeout)
            if not done:
                msg = f"Timed out waiting for {response_type.__name__} (request id {request_id})."
                raise TimeoutError(msg)
            return future.result()
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                # Sending may fail or be cancelled after response routing
                # has already failed this future. Retrieve its exception
                # without replacing the error from the send operation.
                future.exception()

    def resolve(self, event: EventBase) -> bool:
        """Resolve the matching request, if this event carries its request ID."""
        request_id = getattr(event, "id", None)
        if not isinstance(request_id, UUID):
            return False

        pending = self._pending.get(request_id)
        if pending is None:
            return False

        if not isinstance(event, pending.response_type):
            logger.warning(
                "Response event %s did not match request %s expecting %s.",
                event.event,
                request_id,
                pending.response_type.__name__,
            )
            return False

        if pending.context is not None and getattr(event, "context", None) != pending.context:
            logger.warning("Response event context did not match request %s.", request_id)
            return False

        if pending.future.done():
            return False

        pending.future.set_result(event)
        return True

    def end_response_stream(self, error: Exception) -> None:
        """Fail outstanding requests and reject new waits without disabling sends.

        The event router can stop before the dispatcher finishes handling queued
        events. Failing pending requests alone would allow a later handler to
        start a new wait for a response that can no longer arrive. Record the
        termination error immediately so those requests fail instead of hanging.

        Preserve the first termination reason on repeated calls, including
        when the broker's context exits after the response stream has ended.
        """
        if self._response_stream_error is not None:
            return

        self._response_stream_error = error
        self._fail_pending_requests(error)

    def close(self) -> None:
        """End response delivery when the managed broker lifetime ends."""
        self.end_response_stream(
            RuntimeError("The plugin runtime stopped before the request completed.")
        )

    def _fail_pending_requests(self, error: Exception) -> None:
        """Fail every outstanding request and empty the registry."""
        if not self._pending:
            return

        pending_requests = list(self._pending.values())
        self._pending.clear()
        for pending in pending_requests:
            if not pending.future.done():
                if isinstance(error, ResponseStreamEndedError):
                    pending.future.set_exception(ResponseStreamEndedError(error.cause))
                else:
                    pending.future.set_exception(error)
