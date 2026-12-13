from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from app.database import Database


def test_initialize_migrates_download_retry_columns(tmp_path: Path):
    path = tmp_path / "app.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE chats (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_ref TEXT NOT NULL UNIQUE,
                title TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                last_message_id INTEGER NOT NULL DEFAULT 0,
                date_from TEXT,
                date_to TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE downloads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                chat_title TEXT NOT NULL DEFAULT '',
                message_id INTEGER NOT NULL,
                file_name TEXT NOT NULL DEFAULT '',
                media_type TEXT NOT NULL DEFAULT '',
                total_size INTEGER NOT NULL DEFAULT 0,
                downloaded_size INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                error TEXT,
                started_at TEXT NOT NULL,
                finished_at TEXT,
                UNIQUE(chat_id, message_id),
                FOREIGN KEY(chat_id) REFERENCES chats(id) ON DELETE CASCADE
            );
            INSERT INTO chats(
                id, chat_ref, title, enabled, last_message_id, created_at, updated_at
            ) VALUES (1, '@legacy', 'Legacy', 1, 0, '2026-01-01', '2026-01-01');
            INSERT INTO downloads(
                id, chat_id, chat_title, message_id, file_name, media_type,
                total_size, downloaded_size, status, error, started_at
            ) VALUES (
                1, 1, 'Legacy', 10, '/downloads/legacy.mp4', 'video',
                1024, 0, 'failed', 'network', '2026-01-01'
            );
            """
        )

    database = Database(path)
    database.initialize()

    with sqlite3.connect(path) as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(downloads)")
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
    assert {
        "attempt_count",
        "error_code",
        "next_retry_at",
        "retry_requested_at",
        "media_unique_id",
        "content_hash",
        "duplicate_of_id",
    } <= columns
    assert "download_exclusions" in tables
    assert "app_logs" in tables

    record = database.get_download(1)
    assert record is not None
    assert record["status"] == "failed"
    assert record["attempt_count"] == 0
    assert database.download_counts()["failed"] == 1

    assert database.requeue_failed_downloads(10) == 1
    retried = database.get_download(1)
    assert retried is not None
    assert retried["status"] == "retry_wait"
    assert retried["error"] is None
    assert retried["finished_at"] is None


def test_dialog_cache_round_trip(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()

    saved = database.save_dialog_cache(
        [
            {"id": "1", "title": "Cached", "type": "channel"},
            {"id": "", "title": "Invalid", "type": "channel"},
        ]
    )

    assert saved["cached_at"] > 0
    assert database.get_dialog_cache()["dialogs"] == [
        {"id": "1", "title": "Cached", "type": "channel"}
    ]


def test_download_history_filters_and_traffic_total(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@history", "History")
    completed_id = database.create_download(
        chat["id"], "History", 1, "/downloads/one.mp4", "video", 100
    )
    failed_id = database.create_download(
        chat["id"], "History", 2, "/downloads/two.mp4", "video", 200
    )
    skipped_id = database.create_download(
        chat["id"], "History", 3, "/downloads/three.mp4", "video", 300
    )
    audio_id = database.create_download(
        chat["id"], "History", 4, "/downloads/four.mp3", "audio", 25
    )
    database.update_download(completed_id, status="completed", downloaded_size=100)
    database.update_download(failed_id, status="failed", downloaded_size=50)
    database.update_download(skipped_id, status="skipped", downloaded_size=300)
    database.update_download(audio_id, status="completed", downloaded_size=25)

    success = database.recent_downloads(
        terminal_only=True,
        statuses=("completed", "skipped"),
    )
    failed = database.recent_downloads(
        terminal_only=True,
        statuses=("failed",),
    )

    assert {item["id"] for item in success} == {completed_id, skipped_id, audio_id}
    assert [item["id"] for item in failed] == [failed_id]
    videos = database.recent_downloads(
        terminal_only=True,
        statuses=("completed", "skipped"),
        media_types=("video",),
    )
    assert {item["id"] for item in videos} == {completed_id, skipped_id}
    assert database.count_downloads(
        terminal_only=True,
        statuses=("failed",),
    ) == 1
    assert database.download_traffic_bytes() == 475


def test_download_history_separates_skipped_and_duplicate_records(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@categories", "Categories")
    source_id = database.create_download(
        chat["id"], "Categories", 1, "/downloads/source.mp4", "video", 100
    )
    skipped_id = database.create_download(
        chat["id"], "Categories", 2, "/downloads/skipped.mp4", "video", 100
    )
    duplicate_id = database.create_download(
        chat["id"], "Categories", 3, "/downloads/duplicate.mp4", "video", 100
    )
    database.update_download(source_id, status="completed", downloaded_size=100)
    database.update_download(skipped_id, status="skipped", downloaded_size=100)
    database.update_download(
        duplicate_id,
        status="skipped",
        error_code="Duplicate",
        duplicate_of_id=source_id,
    )

    skipped = database.recent_downloads(
        statuses=("skipped",),
        duplicate_only=False,
    )
    duplicate = database.recent_downloads(
        statuses=("skipped",),
        duplicate_only=True,
    )

    assert [item["id"] for item in skipped] == [skipped_id]
    assert [item["id"] for item in duplicate] == [duplicate_id]
    assert database.count_downloads(
        statuses=("skipped",),
        duplicate_only=False,
    ) == 1
    assert database.count_downloads(
        statuses=("skipped",),
        duplicate_only=True,
    ) == 1


def test_deleting_download_excludes_future_scans_and_single_retry(
    tmp_path: Path,
):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@exclude", "Exclude")
    record_id = database.create_download(
        chat["id"], "Exclude", 7, "/downloads/exclude.mp4", "video", 100
    )
    original = database.get_download(record_id)
    assert original is not None
    original_started_at = original["started_at"]

    database.update_download(record_id, status="failed", error="network")
    assert database.requeue_download(record_id)
    retried = database.get_download(record_id)
    assert retried is not None
    assert retried["status"] == "retry_wait"
    assert retried["started_at"] == original_started_at

    database.create_download(
        chat["id"], "Exclude", 7, "/downloads/exclude.mp4", "video", 100
    )
    restarted = database.get_download(record_id)
    assert restarted is not None
    assert restarted["started_at"] == original_started_at

    removed = database.delete_download_and_exclude(record_id)
    assert removed is not None
    assert removed["id"] == record_id
    assert database.get_download(record_id) is None
    assert database.is_download_excluded(chat["id"], 7)

    database.exclude_download_message(chat["id"], 7)
    assert database.is_download_excluded(chat["id"], 7)


def test_single_requeue_only_accepts_abnormal_downloads(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@requeue", "Requeue")
    record_id = database.create_download(
        chat["id"], "Requeue", 8, "/downloads/requeue.mp4", "video", 100
    )

    assert database.requeue_download(record_id) is False
    database.update_download(record_id, status="failed", error="network")
    assert database.requeue_download(record_id) is True


def test_pending_downloads_lists_only_queue_records(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@pending", "Pending")
    downloading_id = database.create_download(
        chat["id"], "Pending", 21, "/downloads/downloading.mp4", "video", 100
    )
    retry_id = database.create_download(
        chat["id"], "Pending", 22, "/downloads/retry.mp4", "video", 100
    )
    completed_id = database.create_download(
        chat["id"], "Pending", 23, "/downloads/done.mp4", "video", 100
    )
    database.update_download(retry_id, status="failed", error="network")
    assert database.requeue_download(retry_id) is True
    database.update_download(completed_id, status="completed", downloaded_size=100)

    pending = database.pending_downloads()

    assert {item["id"] for item in pending} == {downloading_id, retry_id}
    assert next(item for item in pending if item["id"] == retry_id)["status"] == "retry_wait"


def test_get_download_by_message_preserves_terminal_history(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@history", "History")
    record_id = database.create_download(
        chat["id"], "History", 11, "/downloads/history.mp4", "video", 100
    )
    database.update_download(record_id, status="completed", downloaded_size=100)

    record = database.get_download_by_message(chat["id"], 11)

    assert record is not None
    assert record["id"] == record_id
    assert record["status"] == "completed"
    assert database.get_download_by_message(chat["id"], 12) is None


def test_completed_download_fingerprint_lookup_ignores_duplicate_records(
    tmp_path: Path,
):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@fingerprint", "Fingerprint")
    source_id = database.create_download(
        chat["id"],
        "Fingerprint",
        1,
        "/downloads/source.mp4",
        "video",
        100,
        "telegram-unique",
    )
    database.update_download(
        source_id,
        status="completed",
        content_hash="a" * 64,
    )
    duplicate_id = database.create_download(
        chat["id"],
        "Fingerprint",
        2,
        "/downloads/renamed.mp4",
        "video",
        100,
        "telegram-other",
    )
    database.update_download(
        duplicate_id,
        status="skipped",
        error_code="Duplicate",
        duplicate_of_id=source_id,
        content_hash="a" * 64,
    )

    by_unique = database.completed_downloads_matching(
        media_unique_id="telegram-unique"
    )
    by_hash = database.completed_downloads_matching(
        content_hash="a" * 64,
        total_size=100,
    )
    alias = database.completed_downloads_matching(
        media_unique_id="telegram-other",
        include_duplicates=True,
    )

    assert [item["id"] for item in by_unique] == [source_id]
    assert [item["id"] for item in by_hash] == [source_id]
    assert [item["id"] for item in alias] == [duplicate_id]
    assert database.duplicate_download_count() == 1


def test_database_backup_preserves_settings_and_channels(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    database.set_setting("admin_password_hash", "hash")
    database.upsert_chat("@persisted", "Persisted Channel")
    backup_path = tmp_path / "app.db.previous"

    database.backup_to(backup_path)

    backup = Database(backup_path)
    assert backup.get_setting("admin_password_hash") == "hash"
    assert [chat["chat_ref"] for chat in backup.list_chats()] == ["@persisted"]


def test_resumable_downloads_skips_stale_zero_byte_records(tmp_path: Path):
    path = tmp_path / "app.db"
    database = Database(path)
    database.initialize()
    chat = database.upsert_chat("@resume", "Resume")
    recent_zero = database.create_download(
        chat["id"], "Resume", 1, "/downloads/recent.mp4", "video", 20
    )
    stale_zero = database.create_download(
        chat["id"], "Resume", 2, "/downloads/stale.mp4", "video", 20
    )
    partial = database.create_download(
        chat["id"], "Resume", 3, "/downloads/partial.mp4", "video", 20
    )
    database.update_download(recent_zero, status="retry_wait")
    database.update_download(stale_zero, status="retry_wait")
    database.update_download(partial, status="retry_wait", downloaded_size=5)
    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE downloads SET started_at = ? WHERE id = ?",
            ((datetime.now(UTC) - timedelta(days=2)).isoformat(), stale_zero),
        )

    records = database.resumable_downloads(
        chat["id"], zero_byte_max_age_seconds=3600
    )

    assert [record["id"] for record in records] == [partial, recent_zero]


def test_manual_requeue_makes_stale_zero_byte_download_resumable(
    tmp_path: Path,
):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@manual-retry", "Manual Retry")
    record_id = database.create_download(
        chat["id"], "Manual Retry", 9, "/downloads/retry.mp4", "video", 100
    )
    database.update_download(record_id, status="failed", error="network")
    with sqlite3.connect(database.path) as connection:
        connection.execute(
            "UPDATE downloads SET started_at = ? WHERE id = ?",
            ((datetime.now(UTC) - timedelta(days=2)).isoformat(), record_id),
        )

    assert database.resumable_downloads(
        chat["id"], zero_byte_max_age_seconds=3600
    ) == []
    assert database.requeue_download(record_id) is True
    retried = database.get_download(record_id)
    assert retried is not None
    assert retried["retry_requested_at"] is not None
    assert [
        record["id"]
        for record in database.resumable_downloads(
            chat["id"], zero_byte_max_age_seconds=3600
        )
    ] == [record_id]

    database.create_download(
        chat["id"], "Manual Retry", 9, "/downloads/retry.mp4", "video", 100
    )
    restarted = database.get_download(record_id)
    assert restarted is not None
    assert restarted["status"] == "downloading"
    assert restarted["retry_requested_at"] is None


def test_app_logs_round_trip_and_counts(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()

    database.append_app_log(
        level="INFO", logger="app.main", message="Telegram Media Downloader 3.20.0 started"
    )
    database.append_app_log(
        level="WARNING", logger="app.downloader", message="频道扫描失败"
    )
    database.append_app_log(
        level="ERROR",
        logger="app.telegram_manager",
        message="连接失败",
        details="Traceback: timeout",
    )

    records = database.recent_app_logs(limit=10)
    assert [record["level"] for record in records] == ["ERROR", "WARNING", "INFO"]
    assert database.count_app_logs(level="warning") == 1
    assert database.count_app_logs(level="error", query="timeout") == 1
    assert database.count_app_logs(query="频道") == 1
    assert database.app_log_counts() == {
        "all": 3,
        "info": 1,
        "warning": 1,
        "error": 1,
    }


def test_automatic_requeue_skips_zero_byte_and_exhausted_failures(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@retry", "Retry")
    zero_byte = database.create_download(
        chat["id"], "Retry", 1, "/downloads/zero.mp4", "video", 20
    )
    exhausted_partial = database.create_download(
        chat["id"], "Retry", 2, "/downloads/partial.mp4", "video", 20
    )
    retryable_partial = database.create_download(
        chat["id"], "Retry", 3, "/downloads/pending.mp4", "video", 20
    )
    database.update_download(zero_byte, status="failed", attempt_count=4)
    database.update_download(
        exhausted_partial, status="failed", downloaded_size=5, attempt_count=4
    )
    database.update_download(
        retryable_partial, status="failed", downloaded_size=6, attempt_count=1
    )

    requeued = database.requeue_failed_downloads(
        10, require_progress=True, max_attempts=4
    )

    assert requeued == 1
    assert database.get_download(zero_byte)["status"] == "failed"
    assert database.get_download(exhausted_partial)["status"] == "failed"
    assert database.get_download(retryable_partial)["status"] == "retry_wait"
