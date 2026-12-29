"""Plugin settings from CLI arguments and TOML, with module discovery."""

from __future__ import annotations

# Pydantic resolves this annotation at runtime, so Callable must remain a runtime import.
from collections.abc import Callable  # noqa: TC003
from functools import cached_property
from types import ModuleType  # noqa: TC003
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import (
    BaseModel,
    Field,
    ImportString,
)
from pydantic_settings import (
    BaseSettings,
    CliSettingsSource,
    PydanticBaseSettingsSource,
    PyprojectTomlConfigSettingsSource,
    SettingsConfigDict,
)

from streamdeck.event_handlers.actions import ActionBase

# Pydantic resolves this postponed annotation at runtime.
from streamdeck.event_handlers.scopes import ScopeName  # noqa: TC001
from streamdeck.event_listener import EventListener
from streamdeck.models.events import EventBase


if TYPE_CHECKING:
    from argparse import ArgumentParser
    from collections.abc import Iterator


def iter_module_objects(module: ModuleType) -> Iterator[object]:
    """Yield module namespace values whose names do not start with double underscores."""
    for object_name, obj in vars(module).items():
        if object_name.startswith("__"):
            continue

        yield obj


def _add_plugin_module_argument(
    parser: ArgumentParser,
    *names: str,
    **kwargs: Any,  # noqa: ANN401
) -> Any:  # noqa: ANN401
    """Register help and module options, with a short listener alias."""
    if kwargs.get("action") == "help":
        return parser.add_argument(*names, **kwargs)
    if kwargs.get("dest") == "event_listener_modules":
        return parser.add_argument(*names, "--event-listener", **kwargs)
    if kwargs.get("dest") in ("action_scripts", "websocket_event_models"):
        return parser.add_argument(*names, **kwargs)
    return None


class InjectableHandlerParamConfig(BaseModel):
    """Configuration for an injectable handler parameter."""

    resolver: ImportString[Callable[[EventBase], object]]
    """Importable resolver called with event data to provide the handler parameter value."""
    scope: ScopeName = "Plugin"
    """The minimum event scope where this injectable parameter is available."""


class StreamDeckToolConfig(BaseSettings):
    """Plugin configuration from CLI values followed by [tool.streamdeck]."""

    model_config = SettingsConfigDict(
        arbitrary_types_allowed=True,
        extra="ignore",
        cli_parse_args=True,
        cli_kebab_case=True,
        cli_ignore_unknown_args=True,
        pyproject_toml_table_header=("tool", "streamdeck"),
    )

    action_script_modules: Annotated[list[ImportString[ModuleType]], Field(alias="action_scripts")]
    event_listener_modules: list[ImportString[ModuleType]] = Field(default_factory=list)
    websocket_event_models: list[ImportString[type[EventBase]]] = Field(default_factory=list)
    injectable_handler_params: dict[str, InjectableHandlerParamConfig] = Field(default_factory=dict)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        *_sources: PydanticBaseSettingsSource,
        **_source_kwargs: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Use CLI and TOML without environment, constructor, or secrets sources."""
        return (
            CliSettingsSource(settings_cls, add_argument_method=_add_plugin_module_argument),
            PyprojectTomlConfigSettingsSource(settings_cls),
        )

    @cached_property
    def actions(self) -> list[ActionBase]:
        """Discover action instances from this configuration's modules."""
        return [
            obj
            for module in self.action_script_modules
            for obj in iter_module_objects(module)
            if isinstance(obj, ActionBase)
        ]

    @cached_property
    def _event_listener_objects(self) -> tuple[object, ...]:
        """Collect listener-module objects once for both discovery properties."""
        return tuple(
            obj for module in self.event_listener_modules for obj in iter_module_objects(module)
        )

    @cached_property
    def event_listeners(self) -> list[type[EventListener]]:
        """Discover listener classes, including imported classes, except the base."""
        return [
            obj
            for obj in self._event_listener_objects
            if isinstance(obj, type) and obj is not EventListener and issubclass(obj, EventListener)
        ]

    @cached_property
    def event_models(self) -> list[type[EventBase]]:
        """Discover event classes, including imported classes, except the base."""
        return [
            obj
            for obj in self._event_listener_objects
            if (
                isinstance(obj, type)
                and obj is not EventBase  # Exclude the base class itself.
                and issubclass(obj, EventBase)
                and getattr(obj, "__pydantic_generic_metadata__", {}).get("origin") is not EventBase
            )
        ]
