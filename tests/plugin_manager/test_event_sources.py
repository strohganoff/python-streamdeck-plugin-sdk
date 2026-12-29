"""Verify model dispatch from custom listeners and WebSocket frames."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, ClassVar, Literal
from unittest.mock import call

import pytest
from websockets.exceptions import ConnectionClosedOK

from streamdeck.__main__ import run_plugin
from streamdeck.event_handlers.actions import GlobalAction
from streamdeck.event_listener import EventListener
from streamdeck.models.configs import StreamDeckToolConfig
from streamdeck.models.events import EventBase
from streamdeck.models.events.common import DeviceSpecificEventMixin
from streamdeck.models.launch import LaunchArguments
from tests.data import test_action1
from tests.data.dummy_event_listener import DummyEvent
from tests.test_launch_settings import host_args
from tests.test_utils.fake_event_factories import KeyDownEventFactory


if TYPE_CHECKING:
    from collections.abc import AsyncGenerator
    from pathlib import Path
    from unittest.mock import Mock

    import pytest_mock

    from streamdeck.manager import PluginManager


class DeviceEvent(DeviceSpecificEventMixin, EventBase[Literal["localDevice", "localDeviceUpdate"]]):
    """A listener-specific event with a device identity."""


def test_custom_listeners_dispatch_original_events(
    plugin_manager: PluginManager,
    patch_websocket_transport: Mock,
    mocker: pytest_mock.MockerFixture,
) -> None:
    """Keep event identity for built-in models and declared custom models with scoped injectables."""
    key_down = KeyDownEventFactory.build()
    device_event = DeviceEvent(event="localDeviceUpdate", device="device-id")
    wire_event = KeyDownEventFactory.build()
    frame = wire_event.model_dump_json()
    calls: list[tuple[EventBase, str]] = []

    class KeyListener(EventListener):
        async def listen(self) -> AsyncGenerator[EventBase, None]:
            yield key_down

    class DeviceListener(EventListener):
        event_models: ClassVar[list[type[EventBase]]] = [DeviceEvent]

        async def listen(self) -> AsyncGenerator[EventBase, None]:
            yield device_event

    action = GlobalAction()

    @action.on("keyDown")
    @action.on("localDeviceUpdate")
    def handle(event_data: EventBase, device_id: str) -> None:
        calls.append((event_data, device_id))

    def resolve_device_id(event: EventBase) -> str:
        assert isinstance(event, DeviceSpecificEventMixin)
        return event.device

    plugin_manager.register_event_listener(KeyListener())
    plugin_manager.register_event_listener(DeviceListener())
    plugin_manager.register_injectable_handler_param("device_id", resolve_device_id, scope="Device")
    plugin_manager.register_action(action)
    decode = mocker.spy(plugin_manager._event_adapter, "validate_json")
    patch_websocket_transport.receive.side_effect = [frame, ConnectionClosedOK(None, None)]

    asyncio.run(asyncio.wait_for(plugin_manager.run(), timeout=1))

    assert not plugin_manager._event_adapter.event_name_exists("localDeviceUpdate")
    assert len(calls) == 3
    assert any(event is key_down and device == key_down.device for event, device in calls)
    assert any(event is device_event and device == device_event.device for event, device in calls)
    assert (wire_event, wire_event.device) in calls
    decode.assert_called_once_with(frame)


def test_websocket_dispatches_builtin_and_extension_frames(
    plugin_manager: PluginManager,
    patch_websocket_transport: Mock,
    mocker: pytest_mock.MockerFixture,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Decode text and binary with the configured adapter and skip invalid frames."""
    key_down = KeyDownEventFactory.build()
    extension = DummyEvent(event="dummy", something=5)
    frames = [
        '{"event":"unknown"}',
        key_down.model_dump_json(),
        b"{",
        b'{"event":"dummy"}',
        extension.model_dump_json().encode(),
    ]
    patch_websocket_transport.receive.side_effect = [*frames, ConnectionClosedOK(None, None)]
    handled: list[EventBase] = []
    action = GlobalAction()

    @action.on("keyDown")
    @action.on("dummy")
    def handle(event_data: EventBase) -> None:
        handled.append(event_data)

    plugin_manager.register_websocket_event_model(DummyEvent)
    plugin_manager.register_action(action)
    decode = mocker.spy(plugin_manager._event_adapter, "validate_json")

    asyncio.run(asyncio.wait_for(plugin_manager.run(), timeout=1))

    assert handled == [key_down, extension]
    assert decode.call_args_list == [call(frame) for frame in frames]
    assert caplog.messages.count("Error modeling event data.") == 3


def test_custom_handler_startup_rejects_unknown_events_and_incompatible_scopes(
    plugin_manager: PluginManager,
    patch_websocket_transport: Mock,
) -> None:
    """Require a known event with the capabilities its handler needs."""

    class DeviceListener(EventListener):
        event_models: ClassVar[list[type[EventBase]]] = [DeviceEvent]

        async def listen(self) -> AsyncGenerator[EventBase, None]:
            yield DeviceEvent(event="localDevice", device="device-id")

    action = GlobalAction()

    @action.on("localDevice")
    def handle(event_data: DeviceEvent, action_context: str) -> None:
        pytest.fail("Handler ran with an incompatible injectable scope")

    with pytest.raises(KeyError, match="localDevice"):
        plugin_manager.register_action(action)

    plugin_manager.register_event_listener(DeviceListener())
    plugin_manager.register_injectable_handler_param(
        "action_context", lambda _event: "context-id", scope="ActionInstance"
    )
    plugin_manager.register_action(action)

    with pytest.raises(TypeError, match=r"requires 'ActionInstance' scope.*'localDevice'"):
        asyncio.run(plugin_manager.run())
    patch_websocket_transport.__aenter__.assert_not_awaited()


@pytest.mark.parametrize("source", ["cli", "toml", "listener"])
def test_plugin_settings_make_custom_models_available_before_actions(
    source: str,
    patch_websocket_transport: Mock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Register explicit wire models and typed listener declarations before configured actions."""
    monkeypatch.chdir(tmp_path)
    model_path = "tests.data.dummy_event_listener:DummyEvent"
    toml = '[tool.streamdeck]\naction_scripts = ["tests.data.test_action1"]\n'
    args = host_args()
    if source == "listener":
        toml += 'event_listener_modules = ["tests.data.dummy_event_listener"]\n'
    elif source == "toml":
        toml += f'websocket_event_models = ["{model_path}"]\n'
    else:
        toml += 'websocket_event_models = ["does.not.exist"]\n'
        args += ["--websocket-event-models", model_path]
    (tmp_path / "pyproject.toml").write_text(toml)

    handled: list[DummyEvent] = []
    action = GlobalAction()

    @action.on("dummy")
    def handle(event_data: DummyEvent) -> None:
        handled.append(event_data)

    monkeypatch.setattr(test_action1, "custom_action", action, raising=False)
    patch_websocket_transport.receive.side_effect = [
        '{"event":"dummy","something":17}',
        ConnectionClosedOK(None, None),
    ]

    async def scenario() -> None:
        launch = LaunchArguments(_cli_parse_args=args)
        config = StreamDeckToolConfig(_cli_parse_args=args)
        await asyncio.wait_for(run_plugin(launch, config), timeout=1)

    asyncio.run(scenario())

    assert handled == [DummyEvent(event="dummy", something=42 if source == "listener" else 17)]
