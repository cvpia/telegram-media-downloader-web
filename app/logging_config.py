"""Application logging configuration and third-party log noise filters."""

from __future__ import annotations

import logging


class PyrogramReconnectLogFilter(logging.Filter):
    """Hide routine Pyrogram reconnect lifecycle messages at INFO level.

    Pyrogram writes a normal stop/start sequence whenever Telegram or an
    intermediary closes an idle TCP connection. The client reconnects itself,
    so logging those bookkeeping messages makes healthy operation look like a
    failure. Warnings and errors are always kept.
    """

    SESSION_CONNECTION_MESSAGES = frozenset(
        {
            "NetworkTask started",
            "NetworkTask stopped",
            "PingTask started",
            "PingTask stopped",
            "Session stopped",
        }
    )

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno != logging.INFO:
            return True

        message = record.getMessage()
        if record.name == "pyrogram.connection.connection":
            return not (
                message == "Connecting..."
                or message == "Disconnected"
                or message.startswith("Connected! ")
            )
        if record.name == "pyrogram.session.session":
            return message not in self.SESSION_CONNECTION_MESSAGES
        return True


def configure_logging() -> None:
    """Configure application logs without duplicate filters across reloads."""

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    log_filter = PyrogramReconnectLogFilter()
    for logger_name in (
        "pyrogram.connection.connection",
        "pyrogram.session.session",
    ):
        package_logger = logging.getLogger(logger_name)
        if not any(
            isinstance(current, PyrogramReconnectLogFilter)
            for current in package_logger.filters
        ):
            package_logger.addFilter(log_filter)
