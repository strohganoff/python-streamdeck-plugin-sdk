"""Define shared event payloads, identifiers, controller types, and model mixins."""

from __future__ import annotations

from typing import Annotated, Generic, Literal, NamedTuple, TypeAlias, Union

from pydantic import UUID4, Field
from typing_extensions import TypedDict, TypeVar

from streamdeck.models.events.base import ConfiguredBaseModel
from streamdeck.types import (  # noqa: TC001
    ActionIdStr,
    ActionInstanceIdStr,
    DeviceIdStr,
    PluginDefinedData,
)


## Mixin classes for common event model fields.

class ActionInstanceEventMixin:
    """Mixin for events that identify an action and one of its instances."""
    action: ActionIdStr
    """Unique identifier of the action"""
    context: ActionInstanceIdStr
    """Identifies the instance of an action that caused the event, i.e. the specific key or dial."""


class DeviceSpecificEventMixin:
    """Mixin class for event models that have a device field."""
    device: DeviceIdStr
    """Unique identifier of the Stream Deck device that this event is associated with."""


class RequestCorrelationMixin:
    """Mixin for response events that may include the originating request ID."""

    id: UUID4 | None = None
    """UUIDv4 request identifier, absent for unsolicited updates."""


## Payload models and metadata used by multiple event models.

EncoderControllerType = Literal["Encoder"]
"""The 'Encoder' controller type refers to a dial or touchscreen on a 'Stream Deck +' device."""


KeypadControllerType = Literal["Keypad"]
"""The 'Keypad' controller type refers to a standard action on a Stream Deck device, e.g. buttons or a pedal."""


ControllerType = Literal[EncoderControllerType, KeypadControllerType]
"""Defines the controller type the action is applicable to."""


CT = TypeVar("CT", bound=ControllerType, default=ControllerType)


class SettingsPayloadMixin:
    """Mixin for payload models that carry plugin-defined settings."""

    settings: PluginDefinedData
    """Settings associated with a plugin or action instance."""


class BasePayload(ConfiguredBaseModel, SettingsPayloadMixin, Generic[CT]):
    """Base class for action payload models with controller and settings data."""

    controller: CT
    """Defines the controller type the action is applicable to.

    'Keypad' refers to a standard action on a Stream Deck device, e.g. buttons or a pedal.
    'Encoder' refers to a dial / touchscreen on a 'Stream Deck +' device.
    """


class CoordinatesDict(TypedDict):
    """Coordinates that identify the location of an action."""

    column: int
    """Column the action instance is located in, indexed from 0."""
    row: int
    """Row the action instance is located on, indexed from 0.

    When the device is DeviceType.StreamDeckPlus the row can be 0 for keys (Keypad),
    and will always be 0 for dials (Encoder).
    """


class Coordinates(NamedTuple):
    """Coordinates that identify the location of an action."""

    column: int
    """Column the action instance is located in, indexed from 0."""
    row: int
    """Row the action instance is located on, indexed from 0.

    When the device is DeviceType.StreamDeckPlus the row can be 0 for keys (Keypad),
    and will always be 0 for dials (Encoder).
    """


class CoordinatesPayloadMixin:
    """Mixin class for event models that have a coordinates field."""
    coordinates_obj: Annotated[
        CoordinatesDict, Field(alias="coordinates", repr=False)
    ]
    """Coordinates dictionary that identify the location of the action instance on the device."""

    @property
    def coordinates(self) -> Coordinates:
        """Coordinates that identify the location of the action instance on the device."""
        return Coordinates(**self.coordinates_obj)


class StatefulActionPayloadMixin:
    """Mixin class for payload models that have an optional state field."""
    state: int | None = None
    """Current state of the action.

    Only applicable to actions that have multiple states defined within the manifest.json file.
    """


ActionInstancePayload: TypeAlias = (
    SettingsPayloadMixin | StatefulActionPayloadMixin | CoordinatesPayloadMixin
)
"""Payload mixins that provide values copied into action-instance contexts."""


ActionInstancePayloadT = TypeVar(
    "ActionInstancePayloadT",
    bound=ActionInstancePayload,
    default=ActionInstancePayload,
)


class ActionInstancePayloadEventMixin(
    ActionInstanceEventMixin, Generic[ActionInstancePayloadT]
):
    """Mixin for action-instance event models with payloads that update action-instance context."""

    payload: ActionInstancePayloadT
    """Payload data associated with the action-instance event."""


class SingleActionPayloadMixin:
    """Mixin class for event models that have a single action payload."""

    is_in_multi_action: Annotated[Literal[False], Field(alias="isInMultiAction")]
    """Indicates that this event is not part of a multi-action."""


class MultiActionPayloadMixin:
    """Mixin class for event models that have a multi-action payload."""

    is_in_multi_action: Annotated[Literal[True], Field(alias="isInMultiAction")]
    """Indicates that this event is part of a multi-action."""


# These need to be covariant, as the Mixin classes are never meant to be instantiated themselves, only inherited from.
SingleActionPayload_co = TypeVar("SingleActionPayload_co", bound=SingleActionPayloadMixin, covariant=True)
MultiActionPayload_co = TypeVar("MultiActionPayload_co", bound=MultiActionPayloadMixin, covariant=True)

CardinalityDiscriminated = Annotated[
    Union[  # noqa: UP007
        SingleActionPayload_co,
        MultiActionPayload_co,
    ],
    Field(discriminator="is_in_multi_action"),
]
"""Generic type for a payload that either subclasses SingleActionPayloadMixin or MultiActionPayloadMixin—meaning it can be either a single action or a multi-action."""
