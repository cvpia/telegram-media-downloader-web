from __future__ import annotations

import logging

import pytest

from app.logging_config import PyrogramReconnectLogFilter, configure_logging


def _record(logger_name: str, message: str, level: int = logging.INFO) -> logging.LogRecord:
    return logging.LogRecord(
        logger_name,
        level,
        __file__,
        1,
        message,
        (),
        None,
    )


@pytest.mark.parametrize(
    ("logger_name", "message"),
    [
        ("pyrogram.connection.connection", "Connecting..."),
        ("pyrogram.connection.connection", "Connected! Production DC5 - IPv4"),
        ("pyrogram.connection.connection", "Disconnected"),
        ("pyrogram.session.session", "NetworkTask started"),
        ("pyrogram.session.session", "NetworkTask stopped"),
        ("pyrogram.session.session", "PingTask started"),
        ("pyrogram.session.session", "PingTask stopped"),
        ("pyrogram.session.session", "Session stopped"),
    ],
)
def test_reconnect_filter_hides_routine_pyrogram_info(
    logger_name: str, message: str
) -> None:
    assert PyrogramReconnectLogFilter().filter(_record(logger_name, message)) is False


def test_reconnect_filter_keeps_important_pyrogram_messages() -> None:
    log_filter = PyrogramReconnectLogFilter()

    assert log_filter.filter(
        _record("pyrogram.session.session", "Session initialized: Layer 184")
    )
    assert log_filter.filter(
        _record(
            "pyrogram.session.session",
            "Server sent transport error: 429 (transport flood)",
            logging.WARNING,
        )
    )
    assert log_filter.filter(
        _record(
            "pyrogram.connection.connection",
            "Unable to connect due to network issues",
            logging.WARNING,
        )
    )
    assert log_filter.filter(_record("app.main", "Application started"))


def test_configure_logging_does_not_duplicate_reconnect_filters() -> None:
    configure_logging()
    configure_logging()

    for logger_name in (
        "pyrogram.connection.connection",
        "pyrogram.session.session",
    ):
        filters = [
            item
            for item in logging.getLogger(logger_name).filters
            if isinstance(item, PyrogramReconnectLogFilter)
        ]
        assert len(filters) == 1


def test_configure_logging_applies_filter_to_pyrogram_loggers(caplog) -> None:
    configure_logging()
    caplog.set_level(logging.INFO)
    session_logger = logging.getLogger("pyrogram.session.session")
    connection_logger = logging.getLogger("pyrogram.connection.connection")

    connection_logger.info("Connecting...")
    connection_logger.info("Connected! Production DC5 - IPv4")
    session_logger.info("NetworkTask stopped")
    session_logger.info("Session stopped")
    session_logger.warning("Server sent transport error: 429 (transport flood)")

    assert [record.message for record in caplog.records] == [
        "Server sent transport error: 429 (transport flood)"
    ]
