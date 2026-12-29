"""Parse launch arguments and start the Stream Deck plugin runtime."""

from __future__ import annotations

import asyncio
import logging
import sys

from pydantic import ValidationError
from pydantic_settings import CliApp, SettingsError

from streamdeck.contexts import (
    ContextStore,
    register_context_handlers,
    register_context_injectables,
)
from streamdeck.manager import PluginManager
from streamdeck.models.configs import StreamDeckToolConfig
from streamdeck.models.launch import LaunchArguments
from streamdeck.utils.logging import configure_streamdeck_logger


logger = logging.getLogger("streamdeck")


def main(argv: list[str] | None = None) -> None:
    """Console entry point for the Pydantic Settings CLI."""
    asyncio.run(async_main(argv))


async def async_main(argv: list[str] | None = None) -> None:
    """Parse launch configuration and run the plugin inside the event loop."""
    args = sys.argv[1:] if argv is None else list(argv)
    try:
        launch = CliApp.run(LaunchArguments, cli_args=args)
    except (ValidationError, SettingsError) as exc:
        logger.error("Invalid launch arguments: %s", exc)  # noqa: TRY400
        raise SystemExit(2) from exc

    try:
        plugin_dir = str(launch.plugin_dir.resolve())
        if plugin_dir not in sys.path:
            sys.path.insert(0, plugin_dir)

        configure_streamdeck_logger(
            name="streamdeck",
            plugin_uuid=launch.info.plugin_uuid,
        )
        if launch.debug_port:
            setup_debug_mode(launch.debug_port)

        config = CliApp.run(StreamDeckToolConfig, cli_args=args)
        await run_plugin(launch, config)
    except Exception:
        logger.exception("Plugin startup or execution failed")
        raise


def setup_debug_mode(debug_port: int) -> None:
    """Setup the debug mode for the plugin and wait for the debugger to attach."""
    import debugpy  # noqa: PLC0415, T100

    debugpy.listen(debug_port)  # noqa: T100
    logger.info("Starting in debug mode. Waiting for debugger to attach on port %d...", debug_port)
    debugpy.wait_for_client()  # noqa: T100
    logger.info("Debugger attached.")


async def run_plugin(launch: LaunchArguments, config: StreamDeckToolConfig) -> None:
    """Register and run the plugin using validated launch and plugin settings."""
    manager = PluginManager(
        port=launch.port,
        plugin_uuid=launch.info.plugin_uuid,
        plugin_registration_uuid=launch.plugin_registration_uuid,
        register_event=launch.register_event,
    )

    context_store = ContextStore(
        plugin_registration_uuid=launch.plugin_registration_uuid,
        info=launch.info,
    )
    manager.register_action(register_context_handlers(context_store))

    for name, param_config in config.injectable_handler_params.items():
        manager.register_injectable_handler_param(
            name,
            param_config.resolver,
            scope=param_config.scope,
        )

    register_context_injectables(context_store, manager.register_injectable_handler_param)

    # Register custom event types before validating action handlers.
    for model in config.websocket_event_models:
        manager.register_websocket_event_model(model)

    for listener_type in config.event_listeners:
        manager.register_event_listener(listener_type())

    for action in config.actions:
        manager.register_action(action)

    logger.info("Connecting to Stream Deck on port %d", launch.port)
    await manager.run()


# Also run the plugin if this script is ran as a console script.
if __name__ == "__main__":
    main()
