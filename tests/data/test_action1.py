import logging

from streamdeck.command_sender import StreamDeckCommandSender
from streamdeck.event_handlers.actions import Action
from streamdeck.models.events import KeyDown, WillAppear


test_action1 = Action("my-first-test-action")


@test_action1.on("keyDown")
def handle_key_down_event(event_data: KeyDown) -> None:
    logging.info("KeyDown event handled.")


@test_action1.on("willAppear")
def handle_will_appear_event(event_data: WillAppear, command_sender: StreamDeckCommandSender) -> None:
    logging.info("WillAppear event handled. %s", command_sender)
