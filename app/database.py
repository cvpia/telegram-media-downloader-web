"""Small SQLite persistence layer for settings, chats and download history."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


_UNSET = object()
DIALOG_CACHE_KEY = "telegram_dialog_cache"
APP_LOG_RETENTION_LIMIT = 20000
APP_LOG_MESSAGE_LIMIT = 12000


class Database:
    """Thread-safe SQLite wrapper.

    The workload is intentionally small, so synchronous SQLite calls are kept
    behind a lock instead of introducing an ORM and another async layer.
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=NORMAL")
        return connection

    def backup_to(self, destination: Path) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._connect() as source, sqlite3.connect(destination) as target:
            source.backup(target)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        schema = """
        CREATE TABLE IF NOT EXISTS app_settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS chats (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_ref TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_message_id INTEGER NOT NULL DEFAULT 0,
            date_from TEXT,
            date_to TEXT,
            download_filter TEXT NOT NULL DEFAULT '',
            visible INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS downloads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id INTEGER NOT NULL,
            chat_title TEXT NOT NULL DEFAULT '',
            message_id INTEGER NOT NULL,
            file_name TEXT NOT NULL DEFAULT '',
            media_type TEXT NOT NULL DEFAULT '',
            total_size INTEGER NOT NULL DEFAULT 0,
            downloaded_size INTEGER NOT NULL DEFAULT 0,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            error TEXT,
            error_code TEXT,
            next_retry_at TEXT,
            retry_requested_at TEXT,
            media_unique_id TEXT,
            content_hash TEXT,
            duplicate_of_id INTEGER,
            started_at TEXT NOT NULL,
            finished_at TEXT,
            FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE,
            UNIQUE(chat_id, message_id)
        );

        CREATE TABLE IF NOT EXISTS download_exclusions (
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY(chat_id, message_id),
            FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS app_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            level TEXT NOT NULL,
            logger TEXT NOT NULL,
            message TEXT NOT NULL,
            details TEXT
        );

        CREATE TABLE IF NOT EXISTS forward_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_chat TEXT NOT NULL,
            source_title TEXT NOT NULL DEFAULT '',
            target_chat TEXT NOT NULL,
            target_title TEXT NOT NULL DEFAULT '',
            filter_expression TEXT NOT NULL DEFAULT '',
            enabled INTEGER NOT NULL DEFAULT 1,
            last_message_id INTEGER NOT NULL DEFAULT 0,
            forwarded_count INTEGER NOT NULL DEFAULT 0,
            last_checked_at TEXT,
            last_forwarded_at TEXT,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_downloads_started_at
            ON downloads(started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_downloads_status_started_at
            ON downloads(status, started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_forward_rules_enabled
            ON forward_rules(enabled);
        CREATE INDEX IF NOT EXISTS idx_app_logs_level_id
            ON app_logs(level, id DESC);
        CREATE INDEX IF NOT EXISTS idx_app_logs_logger_id
            ON app_logs(logger, id DESC);
        """
        with self._lock, self._connect() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(schema)
            chat_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(chats)")
            }
            if "download_filter" not in chat_columns:
                connection.execute(
                    "ALTER TABLE chats ADD COLUMN download_filter TEXT NOT NULL DEFAULT ''"
                )
            if "visible" not in chat_columns:
                connection.execute(
                    "ALTER TABLE chats ADD COLUMN visible INTEGER NOT NULL DEFAULT 1"
                )
            download_columns = {
                row["name"]
                for row in connection.execute("PRAGMA table_info(downloads)")
            }
            if "attempt_count" not in download_columns:
                connection.execute(
                    "ALTER TABLE downloads ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0"
                )
            if "error_code" not in download_columns:
                connection.execute("ALTER TABLE downloads ADD COLUMN error_code TEXT")
            if "next_retry_at" not in download_columns:
                connection.execute("ALTER TABLE downloads ADD COLUMN next_retry_at TEXT")
            if "retry_requested_at" not in download_columns:
                connection.execute(
                    "ALTER TABLE downloads ADD COLUMN retry_requested_at TEXT"
                )
            if "media_unique_id" not in download_columns:
                connection.execute(
                    "ALTER TABLE downloads ADD COLUMN media_unique_id TEXT"
                )
            if "content_hash" not in download_columns:
                connection.execute("ALTER TABLE downloads ADD COLUMN content_hash TEXT")
            if "duplicate_of_id" not in download_columns:
                connection.execute(
                    "ALTER TABLE downloads ADD COLUMN duplicate_of_id INTEGER"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_downloads_unique_id
                    ON downloads(media_unique_id, status)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_downloads_content_hash
                    ON downloads(content_hash, status)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_downloads_size_status
                    ON downloads(total_size, status)
                """
            )

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
        if row is None:
            return default
        return json.loads(row["value"])

    def set_setting(self, key: str, value: Any) -> None:
        encoded = json.dumps(value, ensure_ascii=False)
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO app_settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, encoded, utc_now()),
            )

    def set_settings(self, values: dict[str, Any]) -> None:
        now = utc_now()
        rows = [(key, json.dumps(value, ensure_ascii=False), now) for key, value in values.items()]
        with self._lock, self._connect() as connection:
            connection.executemany(
                """
                INSERT INTO app_settings(key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                rows,
            )

    def get_dialog_cache(self) -> dict[str, Any]:
        cached = self.get_setting(DIALOG_CACHE_KEY, {})
        if not isinstance(cached, dict):
            return {"dialogs": [], "cached_at": 0}
        dialogs = cached.get("dialogs", [])
        if not isinstance(dialogs, list):
            dialogs = []
        cleaned = [
            dialog
            for dialog in dialogs
            if isinstance(dialog, dict) and dialog.get("id") and dialog.get("title")
        ]
        try:
            cached_at = int(cached.get("cached_at", 0) or 0)
        except (TypeError, ValueError):
            cached_at = 0
        return {"dialogs": cleaned, "cached_at": cached_at}

    def save_dialog_cache(self, dialogs: list[dict[str, Any]]) -> dict[str, Any]:
        payload = {
            "dialogs": dialogs,
            "cached_at": int(datetime.now(UTC).timestamp() * 1000),
        }
        self.set_setting(DIALOG_CACHE_KEY, payload)
        return payload

    def list_chats(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM chats WHERE visible = 1 ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_chat(self, chat_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM chats WHERE id = ?", (chat_id,)
            ).fetchone()
        return dict(row) if row else None

    def upsert_chat(
        self,
        chat_ref: str,
        title: str = "",
        date_from: str | None = None,
        date_to: str | None = None,
        download_filter: str = "",
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chats(
                    chat_ref, title, date_from, date_to, download_filter,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_ref) DO UPDATE SET
                    title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE chats.title END,
                    visible = 1,
                    date_from = excluded.date_from,
                    date_to = excluded.date_to,
                    download_filter = CASE
                        WHEN excluded.download_filter <> '' THEN excluded.download_filter
                        ELSE chats.download_filter
                    END,
                    updated_at = excluded.updated_at
                """,
                (chat_ref, title, date_from, date_to, download_filter, now, now),
            )
            row = connection.execute(
                "SELECT * FROM chats WHERE chat_ref = ?", (chat_ref,)
            ).fetchone()
        return dict(row)

    def ensure_download_chat(self, chat_ref: str, title: str = "") -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO chats(
                    chat_ref, title, enabled, visible, created_at, updated_at
                )
                VALUES (?, ?, 0, 0, ?, ?)
                ON CONFLICT(chat_ref) DO UPDATE SET
                    title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE chats.title END,
                    updated_at = excluded.updated_at
                """,
                (chat_ref, title, now, now),
            )
            row = connection.execute(
                "SELECT * FROM chats WHERE chat_ref = ?", (chat_ref,)
            ).fetchone()
        return dict(row)

    def update_chat_metadata(
        self,
        chat_id: int,
        *,
        title: str | None = None,
        enabled: bool | None = None,
        date_from: Any = _UNSET,
        date_to: Any = _UNSET,
        download_filter: Any = _UNSET,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if title is not None:
            fields.append("title = ?")
            values.append(title)
        if enabled is not None:
            fields.append("enabled = ?")
            values.append(1 if enabled else 0)
        if date_from is not _UNSET:
            fields.append("date_from = ?")
            values.append(date_from or None)
        if date_to is not _UNSET:
            fields.append("date_to = ?")
            values.append(date_to or None)
        if download_filter is not _UNSET:
            fields.append("download_filter = ?")
            values.append(download_filter or "")
        if not fields:
            return
        fields.append("updated_at = ?")
        values.append(utc_now())
        values.append(chat_id)
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE chats SET {', '.join(fields)} WHERE id = ?", values
            )

    def set_last_message(self, chat_id: int, message_id: int) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE chats
                SET last_message_id = MAX(last_message_id, ?), updated_at = ?
                WHERE id = ?
                """,
                (message_id, utc_now(), chat_id),
            )

    def delete_chat(self, chat_id: int) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute("DELETE FROM chats WHERE id = ?", (chat_id,))
        return cursor.rowcount > 0

    def list_forward_rules(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        where = "WHERE enabled = 1" if enabled_only else ""
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM forward_rules {where} ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_forward_rule(self, rule_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM forward_rules WHERE id = ?", (rule_id,)
            ).fetchone()
        return dict(row) if row else None

    def create_forward_rule(
        self,
        *,
        source_chat: str,
        source_title: str,
        target_chat: str,
        target_title: str,
        filter_expression: str,
        enabled: bool,
        last_message_id: int,
    ) -> dict[str, Any]:
        now = utc_now()
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO forward_rules(
                    source_chat, source_title, target_chat, target_title,
                    filter_expression, enabled, last_message_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    source_chat,
                    source_title,
                    target_chat,
                    target_title,
                    filter_expression,
                    int(enabled),
                    last_message_id,
                    now,
                    now,
                ),
            )
            rule_id = int(cursor.lastrowid)
        rule = self.get_forward_rule(rule_id)
        if rule is None:
            raise RuntimeError("Unable to create forward rule")
        return rule

    def update_forward_rule(self, rule_id: int, **updates: Any) -> dict[str, Any] | None:
        allowed = {
            "source_chat",
            "source_title",
            "target_chat",
            "target_title",
            "filter_expression",
            "enabled",
            "last_message_id",
        }
        fields: list[str] = []
        values: list[Any] = []
        for key, value in updates.items():
            if key not in allowed or value is None:
                continue
            fields.append(f"{key} = ?")
            values.append(int(value) if key in {"enabled", "last_message_id"} else value)
        if not fields:
            return self.get_forward_rule(rule_id)
        fields.append("updated_at = ?")
        values.extend((utc_now(), rule_id))
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE forward_rules SET {', '.join(fields)} WHERE id = ?", values
            )
        return self.get_forward_rule(rule_id)

    def delete_forward_rule(self, rule_id: int) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM forward_rules WHERE id = ?", (rule_id,)
            )
        return cursor.rowcount > 0

    def record_forward_result(
        self,
        rule_id: int,
        *,
        last_message_id: int,
        forwarded_count: int = 0,
        error: str | None = None,
    ) -> None:
        now = utc_now()
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                UPDATE forward_rules
                SET last_message_id = MAX(last_message_id, ?),
                    forwarded_count = forwarded_count + ?,
                    last_checked_at = ?,
                    last_forwarded_at = CASE WHEN ? > 0 THEN ? ELSE last_forwarded_at END,
                    last_error = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    last_message_id,
                    max(0, forwarded_count),
                    now,
                    forwarded_count,
                    now,
                    error,
                    now,
                    rule_id,
                ),
            )

    def create_download(
        self,
        chat_id: int,
        chat_title: str,
        message_id: int,
        file_name: str,
        media_type: str,
        total_size: int,
        media_unique_id: str | None = None,
    ) -> int:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO downloads(
                    chat_id, chat_title, message_id, file_name, media_type,
                    total_size, downloaded_size, attempt_count, status,
                    retry_requested_at, media_unique_id, content_hash,
                    duplicate_of_id, started_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 'downloading', NULL, ?, NULL, NULL, ?)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    chat_title = excluded.chat_title,
                    file_name = excluded.file_name,
                    media_type = excluded.media_type,
                    total_size = excluded.total_size,
                    status = 'downloading',
                    media_unique_id = excluded.media_unique_id,
                    content_hash = NULL,
                    duplicate_of_id = NULL,
                    error = NULL,
                    error_code = NULL,
                    next_retry_at = NULL,
                    retry_requested_at = NULL,
                    finished_at = NULL
                """,
                (
                    chat_id,
                    chat_title,
                    message_id,
                    file_name,
                    media_type,
                    total_size,
                    media_unique_id,
                    utc_now(),
                ),
            )
            row = connection.execute(
                "SELECT id FROM downloads WHERE chat_id = ? AND message_id = ?",
                (chat_id, message_id),
            ).fetchone()
            if row is not None:
                return int(row["id"])
        raise RuntimeError("Unable to create download record")

    def update_download(
        self,
        download_id: int,
        *,
        status: str | None = None,
        downloaded_size: int | None = None,
        file_name: str | None = None,
        error: str | None | object = _UNSET,
        error_code: str | None | object = _UNSET,
        attempt_count: int | None = None,
        next_retry_at: str | None | object = _UNSET,
        media_unique_id: str | None = None,
        content_hash: str | None = None,
        duplicate_of_id: int | None = None,
    ) -> None:
        fields: list[str] = []
        values: list[Any] = []
        if status is not None:
            fields.append("status = ?")
            values.append(status)
            if status in {"completed", "skipped", "failed"}:
                fields.append("finished_at = ?")
                values.append(utc_now())
            else:
                fields.append("finished_at = NULL")
        if downloaded_size is not None:
            fields.append("downloaded_size = ?")
            values.append(downloaded_size)
        if file_name is not None:
            fields.append("file_name = ?")
            values.append(file_name)
        if attempt_count is not None:
            fields.append("attempt_count = ?")
            values.append(max(0, int(attempt_count)))
        if error is not _UNSET:
            fields.append("error = ?")
            values.append(error)
        if error_code is not _UNSET:
            fields.append("error_code = ?")
            values.append(error_code)
        if next_retry_at is not _UNSET:
            fields.append("next_retry_at = ?")
            values.append(next_retry_at)
        if media_unique_id is not None:
            fields.append("media_unique_id = ?")
            values.append(media_unique_id)
        if content_hash is not None:
            fields.append("content_hash = ?")
            values.append(content_hash)
        if duplicate_of_id is not None:
            fields.append("duplicate_of_id = ?")
            values.append(duplicate_of_id)
        if not fields:
            return
        values.append(download_id)
        with self._lock, self._connect() as connection:
            connection.execute(
                f"UPDATE downloads SET {', '.join(fields)} WHERE id = ?", values
            )

    def get_download(self, download_id: int) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM downloads WHERE id = ?", (download_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_download_by_message(
        self, chat_id: int, message_id: int
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT * FROM downloads
                WHERE chat_id = ? AND message_id = ?
                """,
                (chat_id, message_id),
            ).fetchone()
        return dict(row) if row else None

    def is_download_excluded(self, chat_id: int, message_id: int) -> bool:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT 1 FROM download_exclusions
                WHERE chat_id = ? AND message_id = ?
                """,
                (chat_id, message_id),
            ).fetchone()
        return row is not None

    def exclude_download_message(self, chat_id: int, message_id: int) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                """
                INSERT INTO download_exclusions(chat_id, message_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, message_id, utc_now()),
            )

    def delete_download_and_exclude(self, download_id: int) -> dict[str, Any] | None:
        """Remove a queued record and remember the Telegram message as ignored."""

        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM downloads WHERE id = ?", (download_id,)
            ).fetchone()
            if row is None:
                return None
            record = dict(row)
            connection.execute(
                """
                INSERT INTO download_exclusions(chat_id, message_id, created_at)
                VALUES (?, ?, ?)
                ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (record["chat_id"], record["message_id"], utc_now()),
            )
            connection.execute("DELETE FROM downloads WHERE id = ?", (download_id,))
        return record

    def requeue_download(self, download_id: int) -> bool:
        """Requeue one abnormal download without touching unrelated records."""

        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE downloads
                SET status = 'retry_wait',
                    error = NULL,
                    error_code = NULL,
                    next_retry_at = NULL,
                    retry_requested_at = ?,
                    attempt_count = 0,
                    finished_at = NULL
                WHERE id = ? AND status IN ('failed', 'retry_wait')
                """,
                (utc_now(), download_id),
            )
        return cursor.rowcount > 0

    def resumable_downloads(
        self,
        chat_id: int,
        *,
        zero_byte_max_age_seconds: int | None = None,
    ) -> list[dict[str, Any]]:
        """Return resumable records without revisiting stale zero-byte failures."""

        clauses = [
            "chat_id = ?",
            "status IN ('downloading', 'retry_wait')",
        ]
        values: list[Any] = [chat_id]
        if zero_byte_max_age_seconds is not None:
            cutoff = datetime.now(UTC) - timedelta(
                seconds=max(0, int(zero_byte_max_age_seconds))
            )
            clauses.append(
                "(downloaded_size > 0 OR retry_requested_at IS NOT NULL "
                "OR julianday(started_at) >= julianday(?))"
            )
            values.append(cutoff.isoformat())
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM downloads
                WHERE {' AND '.join(clauses)}
                ORDER BY CASE WHEN downloaded_size > 0 THEN 0 ELSE 1 END,
                         message_id ASC
                """,
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def completed_downloads_matching(
        self,
        *,
        media_unique_id: str | None = None,
        total_size: int | None = None,
        content_hash: str | None = None,
        exclude_id: int | None = None,
        limit: int = 100,
        include_duplicates: bool = False,
    ) -> list[dict[str, Any]]:
        """Find completed downloads with matching Telegram/file fingerprints."""

        clauses = [
            "status IN ('completed', 'skipped')",
            "file_name <> ''",
        ]
        if not include_duplicates:
            clauses.append("COALESCE(error_code, '') <> 'Duplicate'")
        values: list[Any] = []
        if media_unique_id:
            clauses.append("media_unique_id = ?")
            values.append(media_unique_id)
        if total_size is not None:
            clauses.append("total_size = ?")
            values.append(max(0, int(total_size)))
        if content_hash:
            clauses.append("content_hash = ?")
            values.append(content_hash)
        if exclude_id is not None:
            clauses.append("id <> ?")
            values.append(int(exclude_id))
        values.append(max(1, min(int(limit), 1000)))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM downloads
                WHERE {' AND '.join(clauses)}
                ORDER BY id ASC
                LIMIT ?
                """,
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def duplicate_download_count(self) -> int:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS count FROM downloads
                WHERE status = 'skipped' AND error_code = 'Duplicate'
                """
            ).fetchone()
        return int(row["count"])

    def download_counts(self) -> dict[str, int]:
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                "SELECT status, COUNT(*) AS count FROM downloads GROUP BY status"
            ).fetchall()
        return {str(row["status"]): int(row["count"]) for row in rows}

    def download_traffic_bytes(self) -> int:
        """Return the total bytes recorded across active and historical downloads."""
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT COALESCE(SUM(downloaded_size), 0) AS total FROM downloads"
            ).fetchone()
        return int(row["total"] or 0)

    def requeue_failed_downloads(
        self,
        limit: int = 100,
        *,
        require_progress: bool = False,
        max_attempts: int | None = None,
    ) -> int:
        """Requeue terminal failures, optionally excluding exhausted zero-byte media."""

        limit = max(1, min(int(limit), 500))
        clauses = ["status = 'failed'"]
        values: list[Any] = []
        if require_progress:
            clauses.append("downloaded_size > 0")
        if max_attempts is not None:
            clauses.append("COALESCE(attempt_count, 0) < ?")
            values.append(max(1, int(max_attempts)))
        values = [utc_now(), *values, limit]
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                f"""
                UPDATE downloads
                SET status = 'retry_wait',
                    error = NULL,
                    error_code = NULL,
                    next_retry_at = NULL,
                    retry_requested_at = ?,
                    attempt_count = 0,
                    finished_at = NULL
                WHERE id IN (
                    SELECT id FROM downloads
                    WHERE {' AND '.join(clauses)}
                    ORDER BY finished_at DESC, id DESC
                    LIMIT ?
                )
                """,
                values,
            )
            return max(0, cursor.rowcount)

    def pending_downloads(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return records waiting for a transfer slot or a manual retry."""

        limit = max(1, min(int(limit), 500))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM downloads
                WHERE status IN ('downloading', 'retry_wait')
                ORDER BY CASE status WHEN 'downloading' THEN 0 ELSE 1 END,
                         COALESCE(retry_requested_at, started_at) ASC,
                         id ASC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def recent_downloads(
        self,
        limit: int = 100,
        offset: int = 0,
        *,
        terminal_only: bool = False,
        statuses: tuple[str, ...] | None = None,
        media_types: tuple[str, ...] | None = None,
        duplicate_only: bool | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        if terminal_only:
            clauses.append("status NOT IN ('downloading', 'retry_wait')")
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            values.extend(statuses)
        if media_types:
            placeholders = ", ".join("?" for _ in media_types)
            clauses.append(f"media_type IN ({placeholders})")
            values.extend(media_types)
        if duplicate_only is True:
            clauses.append("COALESCE(error_code, '') = 'Duplicate'")
        elif duplicate_only is False:
            clauses.append("COALESCE(error_code, '') <> 'Duplicate'")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.extend((limit, max(0, offset)))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM downloads {where} ORDER BY started_at DESC LIMIT ? OFFSET ?",
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def count_downloads(
        self,
        *,
        terminal_only: bool = False,
        statuses: tuple[str, ...] | None = None,
        duplicate_only: bool | None = None,
    ) -> int:
        clauses: list[str] = []
        values: list[Any] = []
        if terminal_only:
            clauses.append("status NOT IN ('downloading', 'retry_wait')")
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            values.extend(statuses)
        if duplicate_only is True:
            clauses.append("COALESCE(error_code, '') = 'Duplicate'")
        elif duplicate_only is False:
            clauses.append("COALESCE(error_code, '') <> 'Duplicate'")
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS count FROM downloads{where}", values
            ).fetchone()
        return int(row["count"])

    def append_app_log(
        self,
        *,
        level: str,
        logger: str,
        message: str,
        details: str | None = None,
    ) -> int:
        """Persist one application log entry and keep the visual log bounded."""

        created_at = utc_now()
        normalized_level = str(level or "INFO").upper()
        normalized_logger = str(logger or "app")[:240]
        normalized_message = str(message or "")[:APP_LOG_MESSAGE_LIMIT]
        normalized_details = (
            str(details)[:APP_LOG_MESSAGE_LIMIT] if details else None
        )
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO app_logs(created_at, level, logger, message, details)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    normalized_level,
                    normalized_logger,
                    normalized_message,
                    normalized_details,
                ),
            )
            log_id = int(cursor.lastrowid)
            if log_id % 200 == 0:
                connection.execute(
                    """
                    DELETE FROM app_logs
                    WHERE id <= (
                        SELECT id FROM app_logs
                        ORDER BY id DESC
                        LIMIT 1 OFFSET ?
                    )
                    """,
                    (APP_LOG_RETENTION_LIMIT,),
                )
        return log_id

    @staticmethod
    def _app_log_level_clause(level: str) -> tuple[str, list[Any]]:
        normalized = str(level or "all").lower()
        if normalized == "info":
            return "level = ?", ["INFO"]
        if normalized == "warning":
            return "level IN (?, ?)", ["WARNING", "WARN"]
        if normalized == "error":
            return "level IN (?, ?)", ["ERROR", "CRITICAL"]
        return "", []

    def recent_app_logs(
        self,
        *,
        level: str = "all",
        query: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        values: list[Any] = []
        level_clause, level_values = self._app_log_level_clause(level)
        if level_clause:
            clauses.append(level_clause)
            values.extend(level_values)
        search = str(query or "").strip()
        if search:
            clauses.append(
                "(message LIKE ? OR logger LIKE ? OR COALESCE(details, '') LIKE ?)"
            )
            pattern = f"%{search}%"
            values.extend((pattern, pattern, pattern))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        values.extend((max(1, min(int(limit), 200)), max(0, int(offset))))
        with self._lock, self._connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM app_logs {where} ORDER BY id DESC LIMIT ? OFFSET ?",
                values,
            ).fetchall()
        return [dict(row) for row in rows]

    def count_app_logs(self, *, level: str = "all", query: str = "") -> int:
        clauses: list[str] = []
        values: list[Any] = []
        level_clause, level_values = self._app_log_level_clause(level)
        if level_clause:
            clauses.append(level_clause)
            values.extend(level_values)
        search = str(query or "").strip()
        if search:
            clauses.append(
                "(message LIKE ? OR logger LIKE ? OR COALESCE(details, '') LIKE ?)"
            )
            pattern = f"%{search}%"
            values.extend((pattern, pattern, pattern))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as connection:
            row = connection.execute(
                f"SELECT COUNT(*) AS count FROM app_logs {where}", values
            ).fetchone()
        return int(row["count"])

    def app_log_counts(self) -> dict[str, int]:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS total,
                       SUM(CASE WHEN level = 'INFO' THEN 1 ELSE 0 END) AS info,
                       SUM(CASE WHEN level IN ('WARNING', 'WARN') THEN 1 ELSE 0 END)
                           AS warning,
                       SUM(CASE WHEN level IN ('ERROR', 'CRITICAL') THEN 1 ELSE 0 END)
                           AS error
                FROM app_logs
                """
            ).fetchone()
        return {
            "all": int(row["total"] or 0),
            "info": int(row["info"] or 0),
            "warning": int(row["warning"] or 0),
            "error": int(row["error"] or 0),
        }
