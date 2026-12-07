"""This module contains tests for configuring loggers for the Elgato Stream Deck plugins.

The tests validate that the logger configurations correctly create log files for both local plugin-specific logging and
centralized Stream Deck logging.
"""

import logging
from pathlib import Path

import platformdirs
import pytest

from streamdeck.utils.logging import configure_local_logger, configure_streamdeck_logger


@pytest.fixture
def fake_plugin_local_log_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Fixture to set up a fake local log directory for plugin-specific logging.

    This fixture uses `monkeypatch` to replace the `platformdirs.user_data_path` function, redirecting it to use a
    temporary path for testing purposes.

    Args:
        monkeypatch (pytest.MonkeyPatch): The pytest monkeypatch object for modifying module attributes.
        tmp_path (Path): A temporary path provided by pytest for file operations.

    Returns:
        Path: The temporary path used for local plugin logging.
    """
    monkeypatch.setattr(
        platformdirs, "user_data_path", value=(lambda plugin_uuid: tmp_path / plugin_uuid)
    )
    return tmp_path


@pytest.fixture
def fake_streamdeck_log_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Fixture to set up a fake Stream Deck log directory for centralized logging.

    This fixture uses `monkeypatch` to replace the `platformdirs.user_log_path` function, redirecting it to use a
    temporary path for testing purposes.

    Args:
        monkeypatch (pytest.MonkeyPatch): The pytest monkeypatch object for modifying module attributes.
        tmp_path (Path): A temporary path provided by pytest for file operations.

    Returns:
        Path: The temporary path used for Stream Deck logging.
    """
    monkeypatch.setattr(platformdirs, "user_log_path", value=(lambda appname: tmp_path / appname))
    return tmp_path


def test_local_logger(fake_plugin_local_log_dir: Path) -> None:
    """Test the configuration of a local plugin-specific logger.

    This test verifies that a logger configured for a specific plugin writes logs to the correct local directory.

    Args:
        fake_plugin_local_log_dir (Path): The fake local log directory path provided by the fixture.
    """
    fake_logger_name = "TEST-PLUGIN-FILE"
    fake_plugin_uuid = "com.test.spotifier"
    log_statement = "Test log."

    configure_local_logger(name=fake_logger_name, plugin_uuid=fake_plugin_uuid)
    logger = logging.getLogger(fake_logger_name)

    logger.info(log_statement)

    plugin_component_name = fake_plugin_uuid.rsplit(".", maxsplit=1)[-1]

    log_file = (
        fake_plugin_local_log_dir
        / "com.elgato.StreamDeck/Plugins"
        / f"{fake_plugin_uuid}.sdPlugin"
        / f"logs/{plugin_component_name}.log"
    )

    assert log_file.exists()

    with log_file.open("r") as f:
        actual_log_file_output = f.read()
        # We don't want to make too many assumptions here about the format of the log output.
        assert "INFO" in actual_log_file_output
        assert log_statement in actual_log_file_output
        # Probably don't need to assert that the logger's name is in the log.
        # assert fake_name in actual_log_file_output


def test_streamdeck_logger(fake_streamdeck_log_dir: Path) -> None:
    """Test the configuration of a centralized Stream Deck logger.

    This test verifies that a logger configured for the Stream Deck writes logs to the correct centralized directory.

    Args:
        fake_streamdeck_log_dir (Path): The fake Stream Deck log directory path provided by the fixture.
    """
    fake_logger_name = "my_test_name"
    fake_plugin_uuid = "com.test.plugin"
    log_statement = "Testing 123..."

    configure_streamdeck_logger(name=fake_logger_name, plugin_uuid=fake_plugin_uuid)
    logger = logging.getLogger(fake_logger_name)

    logger.info(log_statement)

    log_file = fake_streamdeck_log_dir / "ElgatoStreamDeck" / f"{fake_plugin_uuid}.log"

    assert log_file.exists()
    with log_file.open("r") as f:
        actual_log_file_output = f.read()
        # We don't want to make too many assumptions here about the format of the log output.
        assert "INFO" in actual_log_file_output
        assert log_statement in actual_log_file_output
        # Probably don't need to assert that the logger's name is in the log.
        assert fake_logger_name in actual_log_file_output
