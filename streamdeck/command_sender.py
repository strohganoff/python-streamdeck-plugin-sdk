from __future__ import annotations

from logging import getLogger
from typing import TYPE_CHECKING, overload

from streamdeck.models.events.settings import DidReceiveGlobalSettings, DidReceiveSettings


if TYPE_CHECKING:
    from typing import Any, Literal

    from pydantic import JsonValue

    from streamdeck.request_broker import RequestBroker
    from streamdeck.types import (
        ActionIdStr,
        ActionInstanceIdStr,
        DeviceIdStr,
        EventNameStr,
        PluginDefinedData,
    )


logger = getLogger("streamdeck.command_sender")


class StreamDeckCommandSender:
    """Build Stream Deck command messages and send them through the request broker.

    The broker forwards messages through the active WebSocket transport and
    can correlate settings response events with outstanding requests. Settings
    getters can optionally await their response before returning.
    """

    def __init__(self, request_broker: RequestBroker, plugin_registration_uuid: str):
        self._request_broker = request_broker
        self._plugin_registration_uuid = plugin_registration_uuid

    async def _send_event(self, event: EventNameStr, **kwargs: Any) -> None:
        await self._request_broker.send_event({
            "event": event,
            **kwargs,
        })

    async def set_settings(self, context: ActionInstanceIdStr, payload: PluginDefinedData) -> None:
        await self._send_event(
            event="setSettings",
            context=context,
            payload=payload,
        )

    @overload
    async def get_settings(
        self,
        context: ActionInstanceIdStr,
        *,
        wait_for_response: Literal[True],
        timeout: float | None = 5.0,
    ) -> DidReceiveSettings: ...

    @overload
    async def get_settings(
        self,
        context: ActionInstanceIdStr,
        *,
        wait_for_response: Literal[False] = False,
        timeout: float | None = 5.0,
    ) -> None: ...

    @overload
    async def get_settings(
        self,
        context: ActionInstanceIdStr,
        *,
        wait_for_response: bool,
        timeout: float | None = 5.0,
    ) -> DidReceiveSettings | None: ...

    async def get_settings(
        self,
        context: ActionInstanceIdStr,
        *,
        wait_for_response: bool = False,
        timeout: float | None = 5.0,
    ) -> DidReceiveSettings | None:
        if not wait_for_response:
            await self._send_event("getSettings", context=context)
            return None

        return await self._request_broker.request(
            response_type=DidReceiveSettings,
            context=context,
            timeout=timeout,
            command={"event": "getSettings", "context": context},
        )

    async def set_global_settings(self, payload: PluginDefinedData) -> None:
        await self._send_event(
            event="setGlobalSettings",
            context=self._plugin_registration_uuid,
            payload=payload,
        )

    @overload
    async def get_global_settings(
        self,
        *,
        wait_for_response: Literal[True],
        timeout: float | None = 5.0,
    ) -> DidReceiveGlobalSettings: ...

    @overload
    async def get_global_settings(
        self,
        *,
        wait_for_response: Literal[False] = False,
        timeout: float | None = 5.0,
    ) -> None: ...

    @overload
    async def get_global_settings(
        self,
        *,
        wait_for_response: bool,
        timeout: float | None = 5.0,
    ) -> DidReceiveGlobalSettings | None: ...

    async def get_global_settings(
        self,
        *,
        wait_for_response: bool = False,
        timeout: float | None = 5.0,
    ) -> DidReceiveGlobalSettings | None:
        if not wait_for_response:
            await self._send_event(
                "getGlobalSettings",
                context=self._plugin_registration_uuid,
            )
            return None

        return await self._request_broker.request(
            response_type=DidReceiveGlobalSettings,
            context=None,
            timeout=timeout,
            command={
                "event": "getGlobalSettings",
                "context": self._plugin_registration_uuid,
            },
        )

    async def open_url(self, context: ActionInstanceIdStr, url: str) -> None:
        await self._send_event(
            event="openUrl",
            context=context,
            payload={"url": url},
        )

    async def log_message(self, context: ActionInstanceIdStr, message: str) -> None:
        await self._send_event(
            event="logMessage",
            context=context,
            payload={"message": message},
        )

    async def set_title(
        self,
        context: ActionInstanceIdStr,
        state: int | None = None,
        target: Literal["hardware", "software", "both"] | None = None,
        title: str | None = None,
    ) -> None:
        payload: dict[str, JsonValue] = {}

        if state is not None:
            payload["state"] = state
        if target:
            payload["target"] = target
        if title:
            payload["title"] = title

        await self._send_event(
            event="setTitle",
            context=context,
            payload=payload,
        )

    async def set_image(
        self,
        context: ActionInstanceIdStr,
        image: str,  # base64 encoded image,
        target: Literal["hardware", "software", "both"],
        state: int,
    ) -> None:
        """...

        Raises:
            KeyError: Raised when user passes in an invalid `target` value.
        """
        target_code_lookup = {
            "hardware": 1,
            "software": 2,
            "both": 0,
        }
        target_code = target_code_lookup[target]

        await self._send_event(
            event="setImage",
            context=context,
            payload={
                "image": image,
                "target": target_code,
                "state": state,
            },
        )

    async def set_feedback(self, context: ActionInstanceIdStr, payload: PluginDefinedData) -> None:
        """Set's the feedback of an existing layout associated with an action instance.

        Args:
          context (str): Defines the context of the command, e.g. which action instance the command is intended for.
          payload (PluginDefinedData): Additional information supplied as part of the command.
        """
        await self._send_event(
            event="setFeedback",
            context=context,
            payload=payload,
        )

    async def set_feedback_layout(self, context: ActionInstanceIdStr, layout: str) -> None:
        """Sets the layout associated with an action instance.

        Args:
          context (str): Defines the context of the command, e.g. which action instance the command is intended for.
          layout (str): Name of a pre-defined layout, or relative path to a custom one.
        """
        await self._send_event(
            event="setFeedbackLayout",
            context=context,
            payload={"layout": layout},
        )

    async def set_trigger_description(
        self,
        context: ActionInstanceIdStr,
        rotate: str | None = None,
        push: str | None = None,
        touch: str | None = None,
        long_touch: str | None = None,
    ) -> None:
        """Sets the trigger descriptions associated with an encoder (touch display + dial) action instance.

        All descriptions args (rotate, push, touch, and long_touch) are optional;
        when one or more descriptions are defined all descriptions are updated,
        with undefined values having their description hidden in Stream Deck.

        To reset the descriptions to the default values defined within the manifest,
        an empty payload can be sent as part of the event.

        Args:
            context: ...
            rotate: Describes the rotate interaction with the dial.
                When None, the description will be hidden.
            push: Describes the push interaction with the dial.
                When None, the description will be hidden.
            touch: Describes the touch interaction with the touch display.
                When None, the description will be hidden
            long_touch: Describes the long-touch interaction with the touch display.
                When None, the description will be hidden.
        """
        await self._send_event(
            event="setTriggerDescription",
            context=context,
            payload={
                "rotate": rotate or "undefined",
                "push": push or "undefined",
                "touch": touch or "undefined",
                "longTouch": long_touch or "undefined",
            },
        )

    async def show_alert(self, context: ActionInstanceIdStr) -> None:
        """Temporarily show an alert icon on the image displayed by an instance of an action."""
        await self._send_event(
            event="showAlert",
            context=context,
        )

    async def show_ok(self, context: ActionInstanceIdStr) -> None:
        """Temporarily show an OK checkmark icon on the image displayed by an instance of an action."""
        await self._send_event(
            event="showOk",
            context=context,
        )

    async def set_state(self, context: ActionInstanceIdStr, state: int) -> None:
        await self._send_event(
            event="setState",
            context=context,
            payload={"state": state},
        )

    async def switch_to_profile(
        self,
        context: ActionInstanceIdStr,
        device: DeviceIdStr,
        profile: str | None = None,
        page: int = 0,
    ) -> None:
        """Switch to one of the preconfigured read-only profiles.

        NOTE: a plugin can only switch to read-only profiles declared in its manifest.json file.
            If the profile field is missing or empty, the Stream Deck application will switch to
            the previously selected profile.

        Args:
            device (str): A unique value to identify the device.  # TODO: What device? The one pressing the button?
            profile (str): The name of the profile to switch to.
                The name should be identical to the name provided in the manifest.json file.
            page (int):  Page to show when switching to the profile; indexed from 0.
        """
        # TODO: Should validation happen that ensures the specified profile is declared in manifest.yaml?
        payload: dict[str, str | int | None] = {}

        if profile is not None:
            payload = {
                "profile": profile,
                "page": page,
            }

        await self._send_event(
            event="switchToProfile",
            context=context,
            device=device,
            payload=payload,
        )

    async def send_to_property_inspector(
        self, context: ActionInstanceIdStr, payload: PluginDefinedData
    ) -> None:
        await self._send_event(
            event="sendToPropertyInspector",
            context=context,
            payload=payload,
        )

    async def send_to_plugin(
        self, context: ActionInstanceIdStr, action: ActionIdStr, payload: PluginDefinedData
    ) -> None:
        """Send a payload to another plugin.

        Args:
            action: The unique identifier of the receiving plugin's action.
                If your plugin supports multiple actions, you should use this value to find out
                which action was triggered.
            payload: The data that will be received by the receiving plugin.
        """
        await self._send_event(
            event="sendToPlugin",
            context=context,
            action=action,
            payload=payload,
        )

    async def send_action_registration(
        self,
        register_event: str,
    ) -> None:
        """Registers a plugin with the Stream Deck software very shortly after the plugin is started.

        Upon running a plugin's startup command, the Stream Deck software will pass in args that include a
        register event type string (almost definitely "registerPlugin") and a unique random ID, which the
        plugin needs to immediately send back as an event message in order to register itself.
        If the Stream Deck software doesn't receive this event after a very brief period, it will keep
        trying to re-run the plugin until getting the event.

        Args:
            register_event (str): The registration event type, passed in by the Stream Deck software as -registerEvent option.
                It's value will almost definitely will be "registerPlugin".
        """
        await self._send_event(
            event=register_event,
            uuid=self._plugin_registration_uuid,
        )
