"""Define semantic identifier aliases and JSON-compatible plugin data types."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import JsonValue


if TYPE_CHECKING:
    from typing import TypeAlias


EventNameStr: TypeAlias = str
"""Type alias for the event name string.

We don't define literal string values here, as the list of available event names can be added to dynamically.
"""

ReverseDNSIdStr: TypeAlias = str
"""Reverse-DNS identifier used for plugin and action manifest IDs."""

DeviceIdStr: TypeAlias = str
"""Unique identifier string of a Stream Deck device."""

ActionIdStr: TypeAlias = ReverseDNSIdStr
"""Action identifier from the manifest, in reverse-DNS format."""

ActionInstanceIdStr: TypeAlias = str
"""Unique identifier string of a specific action instance (e.g. a key or dial)."""

PluginDefinedData: TypeAlias = dict[str, JsonValue]
"""Key-value pair data of arbitrary structure that is defined in and relevant to the plugin.

The root of the data structure will always be a dict of string keys, while the values can be any JSON-compatible type.
"""
