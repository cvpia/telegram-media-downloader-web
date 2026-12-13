"""Application logging configuration, persistence and Chinese presentation."""

from __future__ import annotations

import logging
import re
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.database import Database


LOG_LEVEL_LABELS = {
    "DEBUG": "调试",
    "INFO": "信息",
    "WARNING": "警告",
    "WARN": "警告",
    "ERROR": "错误",
    "CRITICAL": "严重",
}
LOGGER_LABELS = {
    "app.main": "网页服务",
    "app.downloader": "下载引擎",
    "app.bot_service": "Bot 服务",
    "app.telegram_manager": "Telegram 连接",
    "app.telegram_transfer": "传输通道",
    "app.network": "网络检测",
    "app.logging_config": "日志系统",
    "uvicorn.error": "Web 服务",
    "uvicorn.access": "Web 访问",
    "httpx": "网络请求",
    "httpcore": "网络连接",
    "pyrogram": "Telegram 客户端",
}
LOG_MESSAGE_TRANSLATIONS = (
    (re.compile(r"^Telegram Media Downloader (.+) started$"), "系统已启动，版本 {0}"),
    (
        re.compile(r"^Failed-resource retry scan failed; retrying next cycle$"),
        "失败资源重试异常，将在下一轮频道检查中重试",
    ),
    (
        re.compile(r"^Channel scan failed; retrying next cycle$"),
        "频道扫描失败，将在下一轮频道检查中重试",
    ),
    (re.compile(r"^Downloader stopped with an error$"), "下载服务异常停止"),
    (re.compile(r"^Download task raised unexpectedly$"), "下载任务发生未预期异常"),
    (re.compile(r"^Download task cancelled by user$"), "下载任务已由用户取消"),
    (re.compile(r"^Unable to reload message for resume$"), "恢复下载时无法重新读取 Telegram 消息"),
    (re.compile(r"^Unable to generate thumbnail for downloaded message (.+)$"), "无法为下载媒体生成缩略图：{0}"),
    (re.compile(r"^Failed to back up SQLite database before startup$"), "启动前备份数据库失败"),
)


class PyrogramReconnectLogFilter(logging.Filter):
    """Hide routine Pyrogram reconnect lifecycle messages at INFO level."""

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


class DatabaseLogHandler(logging.Handler):
    """Persist application logs for the Chinese web log console."""

    def __init__(self, database: "Database", level: int = logging.INFO):
        super().__init__(level)
        self.database = database
        self._tmd_handler = "database"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            details = None
            if record.exc_info:
                details = "".join(traceback.format_exception(*record.exc_info))
            self.database.append_app_log(
                level=record.levelname,
                logger=record.name,
                message=record.getMessage(),
                details=details,
            )
        except Exception:
            self.handleError(record)


def localize_log_message(message: str) -> str:
    text = str(message or "")
    for pattern, translated in LOG_MESSAGE_TRANSLATIONS:
        match = pattern.fullmatch(text)
        if match:
            try:
                return translated.format(*match.groups())
            except (IndexError, KeyError):
                return translated
    return text


def logger_label(logger_name: str) -> str:
    for prefix, label in LOGGER_LABELS.items():
        if logger_name == prefix or logger_name.startswith(prefix + "."):
            return label
    return logger_name or "应用"


def present_log_record(record: dict[str, Any]) -> dict[str, Any]:
    level = str(record.get("level") or "INFO").upper()
    message = str(record.get("message") or "")
    return {
        **record,
        "level": level.lower(),
        "level_label": LOG_LEVEL_LABELS.get(level, level),
        "module_label": logger_label(str(record.get("logger") or "")),
        "message_label": localize_log_message(message),
    }


def _remove_dynamic_handlers(root: logging.Logger, kind: str) -> None:
    for handler in list(root.handlers):
        if getattr(handler, "_tmd_handler", None) == kind:
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass


def configure_logging(
    log_path: Path | None = None,
    database: "Database" | None = None,
) -> None:
    """Configure console, rotating file and optional SQLite log handlers."""

    log_format = "%(asctime)s %(levelname)s %(name)s: %(message)s"
    logging.basicConfig(level=logging.INFO, format=log_format)
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    _remove_dynamic_handlers(root, "file")
    _remove_dynamic_handlers(root, "database")

    formatter = logging.Formatter(log_format)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            log_path,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        file_handler._tmd_handler = "file"
        root.addHandler(file_handler)

    if database is not None:
        database_handler = DatabaseLogHandler(database)
        database_handler.setFormatter(formatter)
        root.addHandler(database_handler)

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
