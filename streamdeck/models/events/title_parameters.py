"""Model action title text, formatting parameters, and title change events."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from streamdeck.models.events.base import ConfiguredBaseModel, EventBase
from streamdeck.models.events.common import (
    ActionInstancePayloadEventMixin,
    BasePayload,
    CoordinatesPayloadMixin,
    DeviceSpecificEventMixin,
    StatefulActionPayloadMixin,
)


FontStyle = Literal["", "Bold Italic", "Bold", "Italic", "Regular"]
TitleAlignment = Literal["top", "middle", "bottom"]


class TitleParameters(ConfiguredBaseModel):
    """Defines aesthetic properties that determine how the title should be rendered."""

    font_family: Annotated[str, Field(alias="fontFamily")]
    """Font-family the title will be rendered with."""
    font_size: Annotated[int, Field(alias="fontSize")]
    """Font-size the title will be rendered in."""
    font_style: Annotated[FontStyle, Field(alias="fontStyle")]
    """Typography of the title."""
    font_underline: Annotated[bool, Field(alias="fontUnderline")]
    """Whether the font should be underlined."""
    show_title: Annotated[bool, Field(alias="showTitle")]
    """Whether the user has opted to show, or hide the title for this action instance."""
    title_alignment: Annotated[str, Field(alias="titleAlignment")]
    """Alignment of the title."""
    title_color: Annotated[str, Field(alias="titleColor")]
    """Color of the title, represented as a hexadecimal value."""


class TitleParametersDidChangePayload(
    BasePayload,
    CoordinatesPayloadMixin,
    StatefulActionPayloadMixin,
):
    """Action-instance event data for this event."""

    title: str
    """Title of the action, as specified by the user or dynamically by the plugin."""
    title_parameters: Annotated[TitleParameters, Field(alias="titleParameters")]
    """Defines aesthetic properties that determine how the title should be rendered."""


class TitleParametersDidChange(EventBase[Literal["titleParametersDidChange"]], ActionInstancePayloadEventMixin[TitleParametersDidChangePayload], DeviceSpecificEventMixin):  # fmt: skip
    """Occurs when the user updates an action's title settings in the Stream Deck application."""

    payload: TitleParametersDidChangePayload
