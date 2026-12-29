"""Verify plugin manager registration, dispatch, and cleanup with mocked dependencies."""

import asyncio
import sys
from collections.abc import AsyncGenerator, Callable
from unittest.mock import Mock, call, create_autospec

import pytest
import pytest_mock
from websockets.exceptions import ConnectionClosedOK

from streamdeck.event_handlers.actions import Action
from streamdeck.event_listener import EventListenerManager
from streamdeck.manager import EventAdapter, PluginManager
from streamdeck.models.events import (  # , event_adapter
    DEFAULT_EVENT_MODELS,
    DEFAULT_EVENT_NAMES,
    EventBase,
)
from streamdeck.request_broker import RequestBroker
from streamdeck.websocket import WebSocketEventListener, WebSocketTransport


if sys.version_info < (3, 11):
    from exceptiongroup import ExceptionGroup


def test_plugin_manager_register_action(plugin_manager: PluginManager) -> None:
    """Test that an action can be registered in the PluginManager."""
    assert len(plugin_manager._handlers_registry._plugin_event_handler_catalogs) == 0

    action = Action("my-fake-action-uuid")
    plugin_manager.register_action(action)

    assert len(plugin_manager._handlers_registry._plugin_event_handler_catalogs) == 1
    assert plugin_manager._handlers_registry._plugin_event_handler_catalogs[0] == action


def test_plugin_manager_register_event_listener(plugin_manager: PluginManager) -> None:
    """Test that an event listener can be registered in the PluginManager."""
    mock_event_model_class = Mock(get_model_event_names=lambda: ["fake_event_name"])
    listener = Mock(event_models=[mock_event_model_class])

    assert not plugin_manager._configured_listeners

    plugin_manager.register_event_listener(listener)

    assert plugin_manager._configured_listeners == [listener]

    # Validate that the PluginManager's EventAdapter has the event model class properly registered.
    assert len(plugin_manager._event_adapter._models) == len(DEFAULT_EVENT_MODELS) + 1
    assert mock_event_model_class in plugin_manager._event_adapter._models
    # Also validate that the event name is in the set of registered event names.
    assert len(plugin_manager._event_adapter._event_names) == len(DEFAULT_EVENT_NAMES) + 1
    assert "fake_event_name" in plugin_manager._event_adapter._event_names


@pytest.mark.usefixtures("patch_websocket_transport", "patch_event_listener_manager")
def test_plugin_manager_sends_registration_event(
    mock_command_sender: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Test that StreamDeckCommandSender.send_action_registration() method is called with correct arguments within the PluginManager.run() method.

    When the PluginManager.run() method is called, it should register the plugin with the StreamDeck software by sending an action registration event via the StreamDeckCommandSender instance.

    NOTE: The WebSocketTransport and EventListenerManager are mocked so as to be essentially ignored in this test.
    """
    asyncio.run(plugin_manager.run())

    mock_command_sender.send_action_registration.assert_called_once_with(
        register_event=plugin_manager._register_event,
    )


def test_plugin_manager_preserves_cancellation_when_cleanup_fails(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Close the WebSocket and preserve cancellation if listener cleanup fails."""

    async def run_and_cancel() -> None:
        stream_started = asyncio.Event()

        async def blocked_stream() -> AsyncGenerator[str, None]:
            stream_started.set()
            await asyncio.Event().wait()
            yield "{}"

        patch_event_listener_manager.event_stream.return_value = blocked_stream()
        patch_event_listener_manager.stop.side_effect = RuntimeError("cleanup failure")

        run_task = asyncio.create_task(plugin_manager.run())
        await asyncio.wait_for(stream_started.wait(), timeout=1)
        run_task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await run_task

    asyncio.run(run_and_cancel())

    patch_websocket_transport.__aexit__.assert_awaited_once()
    patch_event_listener_manager.stop.assert_awaited_once()


def test_plugin_manager_adds_websocket_event_listener(
    patch_event_listener_manager: Mock,
    patch_websocket_transport: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Start configured listeners before the reader for the active WebSocket."""
    configured_listener = Mock(event_models=[])
    plugin_manager.register_event_listener(configured_listener)
    asyncio.run(plugin_manager.run())

    patch_websocket_transport.__aenter__.assert_awaited_once()
    patch_websocket_transport.__aexit__.assert_awaited_once()
    configured_call, websocket_call = patch_event_listener_manager.add_listener.call_args_list
    assert configured_call == call(configured_listener)
    listener = websocket_call.args[0]
    assert isinstance(listener, WebSocketEventListener)
    assert listener._transport is patch_websocket_transport


@pytest.mark.integration
@pytest.mark.usefixtures("patch_websocket_transport")
def test_plugin_manager_process_event(
    mock_event_listener_manager_with_fake_events: tuple[Mock, list[EventBase]],
    mocker: pytest_mock.MockerFixture,
    plugin_manager_factory: Callable[[], PluginManager],
) -> None:
    """Test that PluginManager processes events correctly, calling event_adapter.validate_json and handlers_registry.get_event_handlers."""
    mock_event_listener_mgr, fake_event_messages = mock_event_listener_manager_with_fake_events
    fake_event_message = fake_event_messages[0]

    plugin_manager = plugin_manager_factory()
    validate_json_spy = mocker.spy(EventAdapter, "validate_json")
    get_event_handlers_spy = mocker.spy(plugin_manager._handlers_registry, "get_event_handlers")

    asyncio.run(plugin_manager.run())

    # First check that the EventListenerManager's event_stream() method was called.
    # This has been stubbed to return the fake_event_message's json string.
    mock_event_listener_mgr.event_stream.assert_called_once()

    # Check that the event_adapter.validate_json method was called with the stub json string returned by listen().
    # Since this is an instance method, the first argument is the instance itself.
    validate_json_spy.assert_called_once_with(
        plugin_manager._event_adapter, fake_event_message.model_dump_json()
    )
    # Check that the validate_json method returns the same event type model as the fake_event_message.
    assert validate_json_spy.spy_return == fake_event_message

    # Startup validation inspects registered event bindings before dispatch queries for this event.
    assert get_event_handlers_spy.call_args_list == [
        call(event_name=fake_event_message.event, event_action_uuid=fake_event_message.action),
    ]


def test_plugin_manager_stops_listeners_before_closing_websocket(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    mock_command_sender: Mock,
    plugin_manager: PluginManager,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Close listeners, then the broker, then the transport."""
    calls: list[str] = []

    async def registration(**kwargs: object) -> None:
        calls.append("register")

    async def enter_listeners() -> Mock:
        calls.append("start listeners")
        return patch_event_listener_manager

    async def stop_listeners() -> None:
        calls.append("stop listeners")

    close = RequestBroker.close

    def close_broker(broker: RequestBroker) -> None:
        calls.append("close broker")
        close(broker)

    monkeypatch.setattr(RequestBroker, "close", close_broker)

    async def close_client(*args: object) -> None:
        calls.append("close client")

    mock_command_sender.send_action_registration.side_effect = registration
    patch_event_listener_manager.__aenter__.side_effect = enter_listeners
    patch_event_listener_manager.stop.side_effect = stop_listeners
    patch_websocket_transport.__aexit__.side_effect = close_client

    asyncio.run(plugin_manager.run())

    assert calls == [
        "register",
        "start listeners",
        "stop listeners",
        "close broker",
        "close client",
    ]
    patch_event_listener_manager.stop.assert_awaited_once()


def test_plugin_manager_does_not_start_or_stop_listeners_if_registration_fails(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    mock_command_sender: Mock,
    plugin_manager: PluginManager,
) -> None:
    """Close the transport without starting listeners when registration fails."""
    mock_command_sender.send_action_registration.side_effect = RuntimeError("registration failed")

    with pytest.raises(RuntimeError, match="registration failed"):
        asyncio.run(plugin_manager.run())

    patch_event_listener_manager.add_listener.assert_not_called()
    patch_event_listener_manager.__aenter__.assert_not_awaited()
    patch_event_listener_manager.__aexit__.assert_not_awaited()
    patch_event_listener_manager.stop.assert_not_awaited()
    patch_websocket_transport.__aexit__.assert_awaited_once()


@pytest.mark.parametrize("registration_fails", [False, True])
def test_plugin_manager_uses_fresh_listener_scope_for_each_run(
    mocker: pytest_mock.MockerFixture,
    plugin_manager: PluginManager,
    registration_fails: bool,
) -> None:
    """Use a new reader after a completed run or failed registration."""
    first_transport = create_autospec(WebSocketTransport, spec_set=True)
    second_transport = create_autospec(WebSocketTransport, spec_set=True)
    for transport in (first_transport, second_transport):
        transport.__aenter__.return_value = transport
        transport.__aexit__.return_value = False

    if registration_fails:
        first_transport.send_event.side_effect = RuntimeError("registration failed")
    first_transport.receive.side_effect = ConnectionClosedOK(None, None)
    second_transport.receive.side_effect = ConnectionClosedOK(None, None)
    transport_factory = mocker.patch(
        "streamdeck.manager.WebSocketTransport",
        side_effect=[first_transport, second_transport],
    )
    start = mocker.spy(EventListenerManager, "start")
    initial_models = list(plugin_manager._event_adapter._models)

    async def scenario() -> None:
        if registration_fails:
            with pytest.raises(RuntimeError, match="registration failed"):
                await asyncio.wait_for(plugin_manager.run(), timeout=1)
            start.assert_not_awaited()
        else:
            await asyncio.wait_for(plugin_manager.run(), timeout=1)

        first_transport.__aexit__.assert_awaited_once()

        await asyncio.wait_for(plugin_manager.run(), timeout=1)

        assert transport_factory.call_count == 2
        assert first_transport.receive.await_count == int(not registration_fails)
        second_transport.send_event.assert_awaited_once()
        second_transport.receive.assert_awaited_once()
        second_transport.__aexit__.assert_awaited_once()
        assert not plugin_manager._configured_listeners
        assert plugin_manager._event_adapter._models == initial_models

        managers = [start_call.args[0] for start_call in start.await_args_list]
        transports = (
            [second_transport] if registration_fails else [first_transport, second_transport]
        )
        assert len(set(managers)) == len(transports)
        for manager, transport in zip(managers, transports, strict=True):
            (listener,) = manager._listeners
            assert isinstance(listener, WebSocketEventListener)
            assert listener._transport is transport
            (task,) = manager._listener_tasks
            assert task.done()

    asyncio.run(scenario())


def test_plugin_manager_does_not_start_listeners_if_connection_fails(
    patch_websocket_transport: Mock,
    patch_event_listener_manager: Mock,
    mock_command_sender: Mock,
    plugin_manager: PluginManager,
) -> None:
    """A failed connection does not enter the listener lifecycle."""
    patch_websocket_transport.__aenter__.side_effect = ConnectionRefusedError("connection failed")

    with pytest.raises(ConnectionRefusedError, match="connection failed"):
        asyncio.run(plugin_manager.run())

    mock_command_sender.send_action_registration.assert_not_awaited()
    patch_event_listener_manager.__aenter__.assert_not_awaited()
    patch_event_listener_manager.stop.assert_not_awaited()
    patch_websocket_transport.__aexit__.assert_not_awaited()


def test_plugin_manager_groups_processing_and_listener_cleanup_failures(
    mock_event_listener_manager_with_fake_events: tuple[Mock, list[EventBase]],
    patch_websocket_transport: Mock,
    plugin_manager_factory: Callable[[], PluginManager],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Preserve processor failures and stop listeners before closing the transport."""
    listener_manager, _ = mock_event_listener_manager_with_fake_events
    plugin_manager = plugin_manager_factory()
    dispatch_error = RuntimeError("dispatch failed")
    cleanup_error = RuntimeError("listener cleanup failed")
    calls: list[str] = []

    async def fail_dispatch(_event: EventBase) -> None:
        raise dispatch_error

    async def stop_listeners() -> None:
        calls.append("stop listeners")
        raise cleanup_error

    async def close_transport(*args: object) -> None:
        calls.append("close transport")

    monkeypatch.setattr(plugin_manager, "_dispatch_event", fail_dispatch)
    listener_manager.stop.side_effect = stop_listeners
    patch_websocket_transport.__aexit__.side_effect = close_transport

    with pytest.raises(
        ExceptionGroup, match="Event listener execution and cleanup both failed"
    ) as caught:
        asyncio.run(plugin_manager.run())

    processing, cleanup = caught.value.exceptions
    assert isinstance(processing, ExceptionGroup)
    assert processing.exceptions == (dispatch_error,)
    assert cleanup is cleanup_error
    assert calls == ["stop listeners", "close transport"]
    listener_manager.stop.assert_awaited_once()
    patch_websocket_transport.__aexit__.assert_awaited_once()
