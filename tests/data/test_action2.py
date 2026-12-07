"""Provide sample action-specific and global application event handlers."""

import logging

from streamdeck.event_handlers.actions import Action, GlobalAction
from streamdeck.models.events import ApplicationDidLaunch


test_action2 = Action("my-first-test-action")

test_global_action1 = GlobalAction()


@test_action2.on("applicationDidLaunch")
def handle_application_launched_event(event_data: ApplicationDidLaunch) -> None:
    """Log an application launch handled by the action."""
    logging.info("ApplicationDidLaunch event handled.")


@test_global_action1.on("applicationDidLaunch")
def handle_application_launched_event_globally(event_data: ApplicationDidLaunch) -> None:
    """Log an application launch handled by the global action."""
    logging.info("Global ApplicationDidLaunch event handled.")
