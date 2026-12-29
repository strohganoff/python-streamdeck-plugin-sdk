"""Verify outbound Stream Deck command payloads and settings response correlation."""

from __future__ import annotations

import asyncio
from unittest.mock import Mock

import pytest

from streamdeck.command_sender import StreamDeckCommandSender
from streamdeck.models.events.settings import DidReceiveGlobalSettings
from streamdeck.request_broker import RequestBroker
from streamdeck.websocket import WebSocketTransport


@pytest.fixture
def mock_client() -> Mock:
    """Fixture to mock the WebSocketTransport."""
    return Mock(spec=WebSocketTransport)


@pytest.fixture
def command_sender(mock_client: Mock, plugin_registration_uuid: str) -> StreamDeckCommandSender:
    """Fixture to provide an instance of StreamDeckCommandSender with a mocked client."""
    return StreamDeckCommandSender(
        request_broker=RequestBroker(mock_client), plugin_registration_uuid=plugin_registration_uuid
    )


@pytest.mark.parametrize(
    ("method_name", "context", "extra_args", "expected_event", "expected_payload"),
    [
        (
            "get_global_settings",
            None,  # get_global_settings uses the command_sender's own plugin_registration_uuid attribute as the context.
            {},
            "getGlobalSettings",
            {},
        ),
        ("get_settings", "fake_context", {}, "getSettings", {}),
        (
            "log_message",
            "fake_context",
            {"message": "fake log message..."},
            "logMessage",
            {"payload": {"message": "fake log message..."}},
        ),
        (
            "open_url",
            "fake_context",
            {"url": "http://example.com"},
            "openUrl",
            {"payload": {"url": "http://example.com"}},
        ),
        ("show_alert", "fake_context", {}, "showAlert", {}),
        ("show_ok", "fake_context", {}, "showOk", {}),
        (
            "send_to_plugin",
            "fake_context",
            {"action": "fake_action", "payload": {"key": "value"}},
            "sendToPlugin",
            {"action": "fake_action", "payload": {"key": "value"}},
        ),
        (
            "send_to_property_inspector",
            "fake_context",
            {"payload": {"key": "value"}},
            "sendToPropertyInspector",
            {"payload": {"key": "value"}},
        ),
        (
            "set_feedback",
            "fake_context",
            {"payload": {"key": "value"}},
            "setFeedback",
            {"payload": {"key": "value"}},
        ),
        (
            "set_feedback_layout",
            "fake_context",
            {"layout": "fake layout"},
            "setFeedbackLayout",
            {"payload": {"layout": "fake layout"}},
        ),
        (
            "set_image",
            "fake_context",
            {"state": "fake_state", "image": "fake-base64encodedstring", "target": "hardware"},
            "setImage",
            {"payload": {"state": "fake_state", "image": "fake-base64encodedstring", "target": 1}},
        ),
        (
            "set_title",
            "fake_context",
            {"state": "fake_state", "target": "fake_title", "title": "fake_title"},
            "setTitle",
            {"payload": {"state": "fake_state", "target": "fake_title", "title": "fake_title"}},
        ),
        (
            "set_trigger_description",
            "fake_context",
            {
                "rotate": "fake rotate description",
                "push": "fake push description",
                "touch": "fake touch description",
                "long_touch": "fake long touch description",
            },
            "setTriggerDescription",
            {
                "payload": {
                    "rotate": "fake rotate description",
                    "push": "fake push description",
                    "touch": "fake touch description",
                    "longTouch": "fake long touch description",
                }
            },
        ),
        (
            "set_global_settings",
            None,  # set_global_settings uses the command_sender's own plugin_registration_uuid attribute as the context.
            {"payload": {"key": "value"}},
            "setGlobalSettings",
            {"payload": {"key": "value"}},
        ),
        (
            "set_settings",
            "fake_context",
            {"payload": {"key": "value"}},
            "setSettings",
            {"payload": {"key": "value"}},
        ),
        (
            "set_state",
            "fake_context",
            {"state": 1},
            "setState",
            {"payload": {"state": 1}},
        ),
        (
            "switch_to_profile",
            "fake_context",
            {"device": "fake device", "profile": "fake profile", "page": 4},
            "switchToProfile",
            {"device": "fake device", "payload": {"profile": "fake profile", "page": 4}},
        ),
    ],
)
def test_command_sender_methods(
    command_sender: StreamDeckCommandSender,
    mock_client: Mock,
    method_name: str,
    context: str | None,
    extra_args: dict,
    expected_event: str,
    expected_payload: dict,
):
    """Parameterized test for StreamDeckCommandSender methods that send events."""
    # First, assert the command_sender object has the provided method name (i.e. "set_settings")
    assert hasattr(command_sender, method_name)

    method = getattr(command_sender, method_name)
    if context is not None:
        result = asyncio.run(method(context, **extra_args))
    else:
        result = asyncio.run(method(**extra_args))
    assert result is None

    # Build the expected data structure to send through the WebSocket
    expected_data = {
        "context": context or command_sender._plugin_registration_uuid,
        "event": expected_event,
        **expected_payload,
    }

    # Assert that the client's send_event method was called with the expected data
    mock_client.send_event.assert_called_once_with(expected_data)


def test_send_action_registration_payload(
    command_sender: StreamDeckCommandSender,
    mock_client: Mock,
) -> None:
    """Send the registration event and registration UUID in the wire payload."""
    asyncio.run(command_sender.send_action_registration(register_event="registerPlugin"))

    mock_client.send_event.assert_called_once_with(
        {
            "event": "registerPlugin",
            "uuid": command_sender._plugin_registration_uuid,
        }
    )


def test_wait_for_global_settings_returns_correlated_response(
    mock_client: Mock,
    plugin_registration_uuid: str,
) -> None:
    """Verify the global settings getter returns the response matched by request ID."""
    broker = RequestBroker(mock_client)
    sender = StreamDeckCommandSender(broker, plugin_registration_uuid)

    async def send(data: dict[str, str]) -> None:
        assert data["event"] == "getGlobalSettings"
        assert data["context"] == plugin_registration_uuid
        assert broker.resolve(
            DidReceiveGlobalSettings.model_validate(
                {
                    "event": "didReceiveGlobalSettings",
                    "id": data["id"],
                    "payload": {"settings": {"enabled": True}},
                }
            )
        )

    mock_client.send_event.side_effect = send
    response = asyncio.run(sender.get_global_settings(wait_for_response=True))
    assert response.payload.settings == {"enabled": True}
