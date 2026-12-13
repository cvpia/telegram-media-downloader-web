from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.database import Database
from app.downloader import (
    AUTO_RETRY_FAILED_LIMIT,
    CIRCUIT_BREAKER_FAILURE_THRESHOLD,
    DOWNLOAD_CHUNK_SIZE,
    DownloaderService,
    TelegramDataUnavailableError,
    build_destination,
    build_group_destination,
    detect_media,
    file_sha256,
    format_is_allowed,
    media_extension,
    partial_download_path,
    resumable_download_offset,
)
from app.schemas import SettingsUpdate, parse_date_bound
from app.telegram_manager import TelegramManager


def test_detect_media_prefers_known_media_type():
    message = SimpleNamespace(document=None, photo=SimpleNamespace(file_unique_id="p1"))
    media_type, media = detect_media(message)
    assert media_type == "photo"
    assert media.file_unique_id == "p1"


def test_format_filter():
    configured = {"video": ["mp4", "mkv"], "document": ["all"]}
    assert format_is_allowed("video", ".mp4", configured)
    assert not format_is_allowed("video", ".avi", configured)
    assert format_is_allowed("document", ".anything", configured)
    assert format_is_allowed("photo", ".jpg", configured)


def test_media_extension_uses_file_name_then_mime_type():
    media = SimpleNamespace(mime_type="image/jpeg")
    assert media_extension("photo", media, "holiday.png") == ".png"
    assert media_extension("photo", media, None) == ".jpg"


def test_build_destination_sanitizes_and_is_bounded(tmp_path: Path):
    message = SimpleNamespace(
        id=42,
        date=datetime(2025, 3, 9, 12, 30, tzinfo=UTC),
    )
    media = SimpleNamespace(mime_type="video/mp4")
    destination = build_destination(
        tmp_path,
        ["chat_title", "year", "month", "media_type"],
        "{message_id} - {file_name}",
        "News: Daily",
        "video",
        message,
        "../../clip.mp4",
    )
    assert destination.parent == tmp_path / "News_ Daily" / "2025" / "2025-03" / "video"
    assert destination.name == "42 - clip.mp4"
    assert destination.resolve().is_relative_to(tmp_path.resolve())


def test_build_destination_does_not_escape_root(tmp_path: Path):
    message = SimpleNamespace(id=1, date=datetime(2025, 1, 1, tzinfo=UTC))
    media = SimpleNamespace(mime_type="application/pdf")
    destination = build_destination(
        tmp_path,
        ["chat_title"],
        "{file_name}",
        "..",
        "document",
        message,
        "../escape.pdf",
    )
    assert destination.resolve().is_relative_to(tmp_path.resolve())
    assert ".." not in destination.parts


def test_build_destination_uses_video_caption_then_original_extension(tmp_path: Path):
    message = SimpleNamespace(
        id=43,
        date=datetime(2025, 3, 9, 12, 30, tzinfo=UTC),
        caption="第 43 期 - 频道更新",
        text="",
    )
    media = SimpleNamespace(mime_type="video/mp4")

    destination = build_destination(
        tmp_path,
        ["media_type"],
        "{message_id} - {file_name}",
        "Demo",
        "video",
        message,
        "original-video.webm",
    )

    assert destination.name == "43 - 第 43 期 - 频道更新.webm"


def test_build_destination_uses_caption_placeholder(tmp_path: Path):
    message = SimpleNamespace(
        id=44,
        date=datetime(2025, 3, 9, 12, 30, tzinfo=UTC),
        caption="频道文字标题",
        text="",
    )

    destination = build_destination(
        tmp_path,
        [],
        "{caption}",
        "Demo",
        "video",
        message,
        "fallback.mp4",
    )

    assert destination.name == "频道文字标题.mp4"


def test_filename_template_accepts_caption_placeholder():
    payload = SettingsUpdate(filename_template="{caption}")
    assert payload.filename_template == "{caption}"


def test_parse_date_bound_is_utc_aware():
    value = parse_date_bound("2025-01-02")
    assert value is not None
    assert value.tzinfo is UTC
    assert value.hour == 0


def test_parse_proxy_url():
    proxy = TelegramManager.parse_proxy("socks5://user:pass@127.0.0.1:1080")
    assert proxy == {
        "scheme": "socks5",
        "hostname": "127.0.0.1",
        "port": 1080,
        "username": "user",
        "password": "pass",
    }

def test_downloader_snapshot_reports_speed_progress_and_disk(tmp_path: Path):
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    database = SimpleNamespace(
        download_counts=lambda: {
            "completed": 2,
            "failed": 1,
            "retry_wait": 1,
            "skipped": 1,
        },
        download_traffic_bytes=lambda: 40 * 1024 * 1024,
        list_chats=lambda: [
            {"id": 1, "enabled": True},
            {"id": 2, "enabled": False},
        ],
    )
    service = DownloaderService(database, settings, telegram=None)
    now = time.monotonic()
    service._active[1] = {
        "record_id": 1,
        "chat": "Demo",
        "message_id": 10,
        "file_name": "demo.mp4",
        "media_type": "video",
        "downloaded": 5 * 1024 * 1024,
        "total": 10 * 1024 * 1024,
        "status": "downloading",
        "started_at": time.time(),
        "speed": 1024 * 1024,
        "last_sample_at": now,
    }

    snapshot = service.snapshot()

    assert snapshot["summary"] == {
        "active_count": 1,
        "queued_count": 0,
        "pending_count": 1,
        "configured_count": 2,
        "enabled_count": 1,
        "total_speed": 1048576.0,
        "total_downloaded": 5 * 1024 * 1024,
        "total_traffic": 40 * 1024 * 1024,
        "total_size": 10 * 1024 * 1024,
        "remaining": 5 * 1024 * 1024,
        "percent": 50.0,
        "eta_seconds": 5,
        "completed_count": 2,
            "skipped_count": 1,
        "failed_count": 1,
        "retry_wait_count": 1,
        "duplicate_count": 0,
        "terminal_count": 4,
    }
    assert snapshot["transferring"][0]["percent"] == 50.0
    assert snapshot["transferring"][0]["speed"] == 1048576.0
    assert snapshot["transferring"][0]["eta_seconds"] == 5
    assert snapshot["queue"] == []
    assert snapshot["active"] == snapshot["transferring"]
    assert snapshot["resource"]["download_dir"] == str(tmp_path)
    assert snapshot["resource"]["disk_total"] > 0
    assert 0 <= snapshot["resource"]["disk_percent"] <= 100


def test_downloader_snapshot_marks_stalled_transfer_as_waiting(tmp_path: Path):
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    database = SimpleNamespace(
        recent_downloads=lambda limit: [],
        list_chats=lambda: [],
    )
    service = DownloaderService(database, settings, telegram=None)
    now = time.monotonic()
    service._active[1] = {
        "record_id": 1,
        "chat": "Demo",
        "message_id": 10,
        "file_name": "demo.mp4",
        "media_type": "video",
        "downloaded": 5 * 1024 * 1024,
        "total": 10 * 1024 * 1024,
        "status": "downloading",
        "started_at": time.time(),
        "speed": 1024 * 1024,
        "last_sample_at": now - 8,
    }

    snapshot = service.snapshot()

    assert snapshot["active"][0]["status"] == "waiting"
    assert snapshot["active"][0]["speed"] == 0.0
    assert snapshot["active"][0]["waiting_seconds"] >= 7


@pytest.mark.asyncio
async def test_channel_filter_skips_non_matching_media(tmp_path: Path, monkeypatch):
    chat = {
        "id": 1,
        "chat_ref": "-100123",
        "title": "Filtered",
        "enabled": 1,
        "last_message_id": 0,
        "date_from": None,
        "date_to": None,
        "download_filter": "media_type == 'audio'",
    }
    message = SimpleNamespace(
        id=10,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        caption="",
        text="",
        video=SimpleNamespace(file_name="video.mp4", file_size=1024),
        document=None,
        photo=None,
        audio=None,
        voice=None,
        video_note=None,
        animation=None,
    )

    class FakeClient:
        async def get_chat(self, chat_ref):
            return SimpleNamespace(id=-100123, title="Filtered")

        async def get_chat_history(self, chat_id, **kwargs):
            assert kwargs == {"min_id": 0}
            yield message

    last_messages = []
    database = SimpleNamespace(
        update_chat_metadata=lambda *args, **kwargs: None,
        resumable_downloads=lambda chat_id: [],
        set_last_message=lambda chat_id, message_id: last_messages.append(
            (chat_id, message_id)
        ),
    )
    settings = SimpleNamespace(media_types=lambda: ["video"], file_formats=lambda: {})
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, settings, telegram)
    service.state = "running"

    async def should_not_download(**kwargs):
        raise AssertionError("filtered media must not be downloaded")

    monkeypatch.setattr(service, "_download_message", should_not_download)
    await service._download_chat(chat)

    assert last_messages == [(1, 10)]


@pytest.mark.asyncio
async def test_download_slot_applies_changed_concurrency_limit(tmp_path: Path, monkeypatch):
    current_limit = {"value": 1}
    active = 0
    max_active = 0
    started = []
    first_started = asyncio.Event()
    second_started = asyncio.Event()
    release = asyncio.Event()

    async def fake_download(**kwargs):
        nonlocal active, max_active
        async with service._download_slot(
            priority=kwargs.get("download_priority", False)
        ):
            active += 1
            max_active = max(max_active, active)
            started.append(kwargs["message"].id)
            first_started.set()
            if len(started) >= 2:
                second_started.set()
            await release.wait()
            active -= 1
        return True

    settings = SimpleNamespace(max_concurrent_downloads=lambda: current_limit["value"])
    service = DownloaderService(SimpleNamespace(), settings, SimpleNamespace())
    monkeypatch.setattr(service, "_perform_download_message", fake_download)

    async def run(message_id):
        return await service._download_message(
            message=SimpleNamespace(id=message_id),
            media=SimpleNamespace(),
            media_type="video",
            file_name=f"{message_id}.mp4",
            chat_id=1,
            chat_title="Concurrent",
        )

    tasks = [asyncio.create_task(run(1)), asyncio.create_task(run(2))]
    await asyncio.wait_for(first_started.wait(), timeout=1)
    await asyncio.sleep(0.05)
    assert started == [1]
    assert max_active == 1

    current_limit["value"] = 2
    await service.refresh_concurrency_limit()
    await asyncio.wait_for(second_started.wait(), timeout=1)
    assert sorted(started) == [1, 2]
    assert max_active == 2

    release.set()
    assert await asyncio.gather(*tasks) == [True, True]
    assert service._download_slots_in_use == 0


@pytest.mark.asyncio
async def test_download_slot_allows_ten_concurrent_downloads(monkeypatch):
    active = 0
    max_active = 0

    async def fake_download(**kwargs):
        nonlocal active, max_active
        async with service._download_slot(
            priority=kwargs.get("download_priority", False)
        ):
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.02)
            active -= 1
        return True

    settings = SimpleNamespace(max_concurrent_downloads=lambda: 10)
    service = DownloaderService(SimpleNamespace(), settings, SimpleNamespace())
    monkeypatch.setattr(service, "_perform_download_message", fake_download)

    tasks = [
        service._download_message(
            message=SimpleNamespace(id=message_id),
            media=SimpleNamespace(),
            media_type="video",
            file_name=f"{message_id}.mp4",
            chat_id=1,
            chat_title="Concurrent",
        )
        for message_id in range(15)
    ]

    assert await asyncio.gather(*tasks) == [True] * 15
    assert max_active == 10


@pytest.mark.asyncio
async def test_download_slot_gives_preferred_source_the_next_free_slot():
    settings = SimpleNamespace(max_concurrent_downloads=lambda: 2)
    service = DownloaderService(SimpleNamespace(), settings, telegram=None)
    started: list[str] = []
    occupied = {name: asyncio.Event() for name in ("first", "second", "normal", "priority")}
    release = {name: asyncio.Event() for name in occupied}

    async def use_slot(name: str, *, priority: bool) -> None:
        async with service._download_slot(priority=priority):
            started.append(name)
            occupied[name].set()
            await release[name].wait()

    first = asyncio.create_task(use_slot("first", priority=False))
    second = asyncio.create_task(use_slot("second", priority=False))
    await asyncio.wait_for(
        asyncio.gather(occupied["first"].wait(), occupied["second"].wait()),
        timeout=1,
    )

    normal = asyncio.create_task(use_slot("normal", priority=False))
    await asyncio.sleep(0)
    priority = asyncio.create_task(use_slot("priority", priority=True))
    await asyncio.sleep(0)

    release["first"].set()
    await asyncio.wait_for(occupied["priority"].wait(), timeout=1)
    assert started == ["first", "second", "priority"]
    assert service._download_slots_in_use == 2
    assert not occupied["normal"].is_set()

    release["second"].set()
    await asyncio.wait_for(occupied["normal"].wait(), timeout=1)
    release["normal"].set()
    release["priority"].set()
    await asyncio.gather(first, second, normal, priority)
    assert service._download_slots_in_use == 0


@pytest.mark.asyncio
async def test_download_chats_scans_sources_concurrently():
    service = DownloaderService(SimpleNamespace(), SimpleNamespace(), telegram=None)
    service.state = "running"
    both_started = asyncio.Event()
    release = asyncio.Event()
    started: list[int] = []

    async def fake_download_chat(chat):
        started.append(int(chat["id"]))
        if len(started) == 2:
            both_started.set()
        await release.wait()

    service._download_chat = fake_download_chat
    scan = asyncio.create_task(
        service._download_chats(
            [
                {"id": 2, "title": "Preferred"},
                {"id": 1, "title": "Other"},
            ],
            retry=False,
        )
    )

    await asyncio.wait_for(both_started.wait(), timeout=1)
    assert sorted(started) == [1, 2]
    release.set()
    await scan


@pytest.mark.asyncio
async def test_refresh_concurrency_updates_telegram_transmission_limit():
    limits = []
    telegram = SimpleNamespace(
        set_max_concurrent_transmissions=lambda limit: limits.append(limit)
    )
    settings = SimpleNamespace(max_concurrent_downloads=lambda: 10)
    service = DownloaderService(SimpleNamespace(), settings, telegram)

    await service.refresh_concurrency_limit()

    assert limits == [10]


@pytest.mark.asyncio
async def test_download_chat_schedules_messages_concurrently(monkeypatch):
    messages = [
        SimpleNamespace(
            id=message_id,
            date=None,
            caption="",
            text="",
            video=SimpleNamespace(file_name=f"{message_id}.mp4", file_size=1024),
            document=None,
            photo=None,
            audio=None,
            voice=None,
            video_note=None,
            animation=None,
        )
        for message_id in (3, 2, 1)
    ]

    class FakeClient:
        async def get_chat(self, chat_ref):
            return SimpleNamespace(id=-100123, title="Concurrent")

        async def get_chat_history(self, chat_id, **kwargs):
            for message in messages:
                yield message

    last_messages = []
    database = SimpleNamespace(
        update_chat_metadata=lambda *args, **kwargs: None,
        resumable_downloads=lambda chat_id: [],
        set_last_message=lambda chat_id, message_id: last_messages.append(
            (chat_id, message_id)
        ),
    )
    settings = SimpleNamespace(
        media_types=lambda: ["video"],
        file_formats=lambda: {},
        preferred_download_chat_id=lambda: 1,
    )
    fake_client = FakeClient()
    telegram = SimpleNamespace(get_client=lambda: _async_value(fake_client))
    service = DownloaderService(database, settings, telegram)
    service.state = "running"
    active = 0
    max_active = 0
    clients = []
    priorities = []

    async def fake_download(**kwargs):
        nonlocal active, max_active
        clients.append(kwargs.get("client_override"))
        priorities.append(kwargs.get("download_priority"))
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.05)
        active -= 1
        return True

    monkeypatch.setattr(service, "_download_message", fake_download)
    await asyncio.wait_for(
        service._download_chat(
            {
                "id": 1,
                "chat_ref": "-100123",
                "title": "Concurrent",
                "last_message_id": 0,
                "date_from": None,
                "date_to": None,
                "download_filter": "",
            }
        ),
        timeout=1,
    )

    assert max_active == 3
    assert clients == [fake_client, fake_client, fake_client]
    assert priorities == [True, True, True]
    assert last_messages == [(1, 3)]


@pytest.mark.asyncio
async def test_download_chat_processes_new_messages_oldest_first(
    tmp_path: Path, monkeypatch
):
    chat = {
        "id": 1,
        "chat_ref": "-100123",
        "title": "Ordered",
        "enabled": 1,
        "last_message_id": 10,
        "date_from": None,
        "date_to": None,
        "download_filter": "",
    }
    messages = [
        SimpleNamespace(id=12, date=datetime(2025, 1, 1, tzinfo=UTC)),
        SimpleNamespace(id=11, date=datetime(2025, 1, 1, tzinfo=UTC)),
    ]

    class FakeClient:
        async def get_chat(self, chat_ref):
            return SimpleNamespace(id=-100123, title="Ordered")

        async def get_chat_history(self, chat_id, **kwargs):
            assert kwargs == {"min_id": 10}
            for message in messages:
                yield message

    last_messages = []
    database = SimpleNamespace(
        update_chat_metadata=lambda *args, **kwargs: None,
        resumable_downloads=lambda chat_id: [],
        set_last_message=lambda chat_id, message_id: last_messages.append(
            (chat_id, message_id)
        ),
    )
    settings = SimpleNamespace(media_types=lambda: ["video"], file_formats=lambda: {})
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, settings, telegram)
    service.state = "running"

    monkeypatch.setattr(
        "app.downloader.detect_media",
        lambda message: None,
    )
    await service._download_chat(chat)

    assert last_messages == [(1, 12)]


async def _async_value(value):
    return value


def test_build_group_destination_uses_chat_folder_and_original_name(tmp_path: Path):
    message = SimpleNamespace(id=12, date=datetime(2025, 1, 1, tzinfo=UTC))
    media = SimpleNamespace(mime_type="video/mp4")
    destination = build_group_destination(
        tmp_path,
        "Demo: Channel",
        "video",
        media,
        "movie.mp4",
    )
    assert destination.parent == tmp_path / "Demo_ Channel"
    assert destination.name == "movie.mp4"


def test_build_group_destination_uses_video_caption(tmp_path: Path):
    message = SimpleNamespace(
        id=13,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        caption="频道视频标题",
        text="",
    )
    media = SimpleNamespace(mime_type="video/mp4")

    destination = build_group_destination(
        tmp_path,
        "Demo Channel",
        "video",
        message,
        "movie.mp4",
    )

    assert destination.parent == tmp_path / "Demo Channel"
    assert destination.name == "频道视频标题.mp4"


def test_build_destination_bounds_long_utf8_filename_and_folder(tmp_path: Path):
    message = SimpleNamespace(
        id=14,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        caption="超长频道视频标题" * 80,
        text="",
    )
    media = SimpleNamespace(mime_type="video/mp4")

    destination = build_destination(
        tmp_path,
        ["chat_title"],
        "{file_name}",
        "超长频道名称" * 60,
        "video",
        message,
        "movie.mp4",
    )

    assert destination.suffix == ".mp4"
    assert len(destination.name.encode("utf-8")) <= 180
    assert len(destination.parent.name.encode("utf-8")) <= 120


def test_build_group_destination_bounds_long_utf8_filename(tmp_path: Path):
    message = SimpleNamespace(
        id=15,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        caption="频道更新" * 120,
        text="",
    )
    media = SimpleNamespace(mime_type="video/mp4")

    destination = build_group_destination(
        tmp_path,
        "Demo",
        "video",
        message,
        "movie.mp4",
    )

    assert destination.suffix == ".mp4"
    assert len(destination.name.encode("utf-8")) <= 180


@pytest.mark.asyncio
async def test_homepage_thumbnail_backfill_is_non_blocking_and_cached(
    tmp_path: Path,
):
    calls = []

    class FakeTelegram:
        def get_cached_message_thumbnail_file(self, chat_ref, message_id):
            return None

        async def get_message_thumbnail_file(self, chat_ref, message_id):
            calls.append((chat_ref, message_id))
            return tmp_path / "thumb.jpg", "image/jpeg"

    database = SimpleNamespace(
        get_chat=lambda chat_id: {"chat_ref": "-100123"},
    )
    settings = SimpleNamespace(telegram_connected=True)
    service = DownloaderService(database, settings, FakeTelegram())

    scheduled = service.schedule_thumbnail_cache(
        [{"chat_id": 1, "message_id": 22}]
    )
    assert scheduled == 1
    task = service._thumbnail_cache_tasks[("-100123", 22)]
    await task

    assert calls == [("-100123", 22)]
    assert service._thumbnail_cache_tasks == {}


def test_downloaded_video_library_pages_twenty_and_lists_empty_channels(
    tmp_path: Path,
):
    database = Database(tmp_path / "app.db")
    database.initialize()
    first_chat = database.upsert_chat("@first", "First Channel")
    second_chat = database.upsert_chat("@second", "Second Channel")
    database.upsert_chat("@empty", "Empty Channel")
    directory = tmp_path / "downloads"
    directory.mkdir()

    for index in range(25):
        path = directory / f"video-{index:02d}.mp4"
        path.write_bytes(b"video")
        record_id = database.create_download(
            first_chat["id"],
            "First Channel",
            index + 1,
            str(path),
            "video",
            5,
        )
        database.update_download(record_id, status="completed", downloaded_size=5)

    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: directory),
        telegram=None,
    )

    first_page = service.downloaded_video_library(page=1, page_size=20)
    second_page = service.downloaded_video_library(page=2, page_size=20)
    empty_page = service.downloaded_video_library(
        chat_id=second_chat["id"],
        page=1,
        page_size=20,
    )

    assert first_page["total"] == 25
    assert first_page["pages"] == 2
    assert len(first_page["videos"]) == 20
    assert len(second_page["videos"]) == 5
    assert first_page["channel_count"] == 3
    assert {group["chat_title"] for group in first_page["groups"]} == {
        "First Channel",
        "Second Channel",
        "Empty Channel",
    }
    assert empty_page["filtered_total"] == 0


def test_downloader_history_page_uses_offset_and_total(tmp_path: Path):
    calls = []
    database = SimpleNamespace(
        count_downloads=lambda **kwargs: 37,
        recent_downloads=lambda limit, offset=0, **kwargs: calls.append(
            (
                limit,
                offset,
                kwargs.get("terminal_only"),
                kwargs.get("statuses"),
            )
        )
        or [],
        download_counts=lambda: {"completed": 20, "skipped": 5, "failed": 12},
        list_chats=lambda: [],
    )
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    service = DownloaderService(database, settings, telegram=None)

    page = service.history_page(page=3, page_size=10)

    assert page == {
        "items": [],
        "total": 37,
        "page": 3,
        "page_size": 10,
        "pages": 4,
        "status": "all",
        "counts": {
            "all": 37,
            "completed": 20,
            "skipped": 5,
            "duplicates": 0,
            "failed": 12,
        },
    }
    assert calls == [(10, 20, False, None)]


def test_downloader_history_page_filters_failed_records(tmp_path: Path):
    calls = []
    database = SimpleNamespace(
        count_downloads=lambda **kwargs: calls.append(kwargs) or 4,
        recent_downloads=lambda limit, offset=0, **kwargs: calls.append(
            (limit, offset, kwargs)
        )
        or [],
        download_counts=lambda: {"completed": 8, "failed": 4},
        list_chats=lambda: [],
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: tmp_path),
        telegram=None,
    )

    page = service.history_page(page=1, page_size=10, status_filter="failed")

    assert page["status"] == "failed"
    assert page["total"] == 4
    assert page["counts"] == {
        "all": 12,
        "completed": 8,
        "skipped": 0,
        "duplicates": 0,
        "failed": 4,
    }
    assert calls[0] == {
        "terminal_only": False,
        "statuses": ("failed", "retry_wait"),
        "duplicate_only": None,
    }
    assert calls[1] == (
        10,
        0,
        {
            "terminal_only": False,
            "statuses": ("failed", "retry_wait"),
            "duplicate_only": None,
        },
    )


def test_resumable_download_offset_aligns_partial_file(tmp_path: Path):
    partial = tmp_path / "video.mp4.temp"
    partial.write_bytes(b"x" * (DOWNLOAD_CHUNK_SIZE + 321))

    offset = resumable_download_offset(partial, DOWNLOAD_CHUNK_SIZE * 2)

    assert offset == DOWNLOAD_CHUNK_SIZE
    assert partial.stat().st_size == DOWNLOAD_CHUNK_SIZE


@pytest.mark.asyncio
async def test_download_resumes_from_partial_chunk(tmp_path: Path, monkeypatch):
    payload = b"a" * DOWNLOAD_CHUNK_SIZE + b"tail"
    destination = tmp_path / "video.mp4"
    partial = partial_download_path(destination)
    partial.write_bytes(payload[:DOWNLOAD_CHUNK_SIZE])
    calls = []
    updates = []

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            calls.append((file_id, file_size, offset, limit))
            yield payload[offset * DOWNLOAD_CHUNK_SIZE :]

    database = SimpleNamespace(
        create_download=lambda *args: 7,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, SimpleNamespace(), telegram)
    monkeypatch.setattr(
        "app.downloader.FileId.decode", lambda file_id: f"decoded:{file_id}"
    )

    success = await service._perform_download_message(
        message=SimpleNamespace(id=42),
        media=SimpleNamespace(file_id="telegram-file", file_size=len(payload)),
        media_type="video",
        file_name="video.mp4",
        chat_id=1,
        chat_title="Resume Demo",
        destination_override=destination,
    )

    assert success is True
    assert calls == [("decoded:telegram-file", len(payload), 1, 1)]
    assert destination.read_bytes() == payload
    assert not partial.exists()
    assert any(update[1].get("status") == "completed" for update in updates)


@pytest.mark.asyncio
async def test_successful_download_appears_in_completed_history(tmp_path: Path, monkeypatch):
    payload = b"successful-download-record"
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@success", "Success Channel")
    destination = tmp_path / "Success Channel" / "success.mp4"

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            yield payload

    settings = SimpleNamespace(
        download_dir=lambda: tmp_path,
        max_concurrent_downloads=lambda: 3,
    )
    service = DownloaderService(
        database,
        settings,
        SimpleNamespace(get_client=lambda: _async_value(FakeClient())),
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=21),
        media=SimpleNamespace(
            file_id="telegram-success",
            file_unique_id="telegram-unique-success",
            file_size=len(payload),
        ),
        media_type="video",
        file_name="success.mp4",
        chat_id=chat["id"],
        chat_title="Success Channel",
        destination_override=destination,
    )

    all_page = service.history_page(page=1, page_size=10)
    page = service.history_page(page=1, page_size=10, status_filter="completed")
    assert success is True
    assert any(item["message_id"] == 21 for item in all_page["items"])
    assert page["total"] == 1
    assert page["items"][0]["message_id"] == 21
    assert page["items"][0]["status"] == "completed"
    assert page["items"][0]["available"] is True
    assert service.library_revision == 1


@pytest.mark.asyncio
async def test_completed_video_generates_cached_thumbnail(tmp_path):
    destination = tmp_path / "clip.mp4"
    destination.write_bytes(b"video")
    generated = []

    class FakeTelegram:
        async def cache_message_thumbnail(self, dialog_id, message, *, client=None):
            return None

        def generate_video_thumbnail(self, dialog_id, message_id, source_path):
            generated.append((dialog_id, message_id, source_path))
            return tmp_path / "cached.jpg"

    service = DownloaderService(
        SimpleNamespace(),
        SimpleNamespace(),
        FakeTelegram(),
    )

    await service._finalize_successful_download(
        chat_ref="-100123",
        message=SimpleNamespace(id=45),
        client=object(),
        media_path=destination,
        media_type="video",
    )

    assert generated == [("-100123", 45, destination)]
    assert service.library_revision == 1


@pytest.mark.asyncio
async def test_duplicate_unique_file_skips_without_network_request(
    tmp_path: Path, monkeypatch
):
    database = Database(tmp_path / "app.db")
    database.initialize()
    first_chat = database.upsert_chat("@first", "First Channel")
    second_chat = database.upsert_chat("@second", "Second Channel")
    first_file = tmp_path / "First Channel" / "original.mp4"
    first_file.parent.mkdir(parents=True)
    first_file.write_bytes(b"same-video-bytes")
    first_id = database.create_download(
        first_chat["id"],
        "First Channel",
        1,
        str(first_file),
        "video",
        len(b"same-video-bytes"),
        "telegram-unique-shared",
    )
    database.update_download(
        first_id,
        status="completed",
        downloaded_size=len(b"same-video-bytes"),
        content_hash=file_sha256(first_file),
    )

    async def unexpected_client():
        raise AssertionError("duplicate must be skipped before Telegram access")

    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 3,
        ),
        SimpleNamespace(get_client=unexpected_client),
    )
    destination = tmp_path / "Second Channel" / "renamed.mp4"

    success = await service._perform_download_message(
        message=SimpleNamespace(id=2),
        media=SimpleNamespace(
            file_id="telegram-file-2",
            file_unique_id="telegram-unique-shared",
            file_size=len(b"same-video-bytes"),
        ),
        media_type="video",
        file_name="renamed.mp4",
        chat_id=second_chat["id"],
        chat_title="Second Channel",
        destination_override=destination,
    )

    record = next(
        item for item in database.recent_downloads(limit=10)
        if item["message_id"] == 2
    )
    assert success is True
    assert record["status"] == "skipped"
    assert record["error_code"] == "Duplicate"
    assert record["duplicate_of_id"] == first_id
    assert record["downloaded_size"] == 0
    assert not destination.exists()


@pytest.mark.asyncio
async def test_deleted_completed_file_blocks_same_message_redownload(
    tmp_path: Path,
):
    payload = b"already-downloaded-video"
    database = Database(tmp_path / "app.db")
    database.initialize()
    chat = database.upsert_chat("@same-message", "Same Message")
    destination = tmp_path / "Same Message" / "same.mp4"
    destination.parent.mkdir(parents=True)
    destination.write_bytes(payload)
    record_id = database.create_download(
        chat["id"],
        "Same Message",
        40,
        str(destination),
        "video",
        len(payload),
        "same-message-unique-id",
    )
    database.update_download(
        record_id,
        status="completed",
        downloaded_size=len(payload),
        content_hash=file_sha256(destination),
    )
    original = database.get_download(record_id)
    destination.unlink()

    async def unexpected_client():
        raise AssertionError("a terminal download must not contact Telegram again")

    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 2,
        ),
        SimpleNamespace(get_client=unexpected_client),
    )

    success = await service._perform_download_message(
        message=SimpleNamespace(id=40),
        media=SimpleNamespace(
            file_id="same-message-file",
            file_unique_id="same-message-unique-id",
            file_size=len(payload),
        ),
        media_type="video",
        file_name="same.mp4",
        chat_id=chat["id"],
        chat_title="Same Message",
        destination_override=destination,
    )

    current = database.get_download(record_id)
    assert success is True
    assert not destination.exists()
    assert original is not None
    assert current is not None
    assert current["id"] == record_id
    assert current["status"] == "completed"
    assert current["started_at"] == original["started_at"]
    assert current["content_hash"] == original["content_hash"]


@pytest.mark.asyncio
async def test_deleted_source_file_still_blocks_cross_channel_duplicate(
    tmp_path: Path,
):
    payload = b"deleted-duplicate-source"
    database = Database(tmp_path / "app.db")
    database.initialize()
    first_chat = database.upsert_chat("@first-deleted", "First Deleted")
    second_chat = database.upsert_chat("@second-deleted", "Second Deleted")
    first_file = tmp_path / "First Deleted" / "source.mp4"
    first_file.parent.mkdir(parents=True)
    first_file.write_bytes(payload)
    first_id = database.create_download(
        first_chat["id"],
        "First Deleted",
        1,
        str(first_file),
        "video",
        len(payload),
        "deleted-source-unique-id",
    )
    database.update_download(
        first_id,
        status="completed",
        downloaded_size=len(payload),
        content_hash=file_sha256(first_file),
    )
    first_file.unlink()

    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 2,
        ),
        SimpleNamespace(get_client=lambda: _async_value(object())),
    )
    destination = tmp_path / "Second Deleted" / "duplicate.mp4"

    success = await service._perform_download_message(
        message=SimpleNamespace(id=2),
        media=SimpleNamespace(
            file_id="duplicate-file",
            file_unique_id="deleted-source-unique-id",
            file_size=len(payload),
        ),
        media_type="video",
        file_name="duplicate.mp4",
        chat_id=second_chat["id"],
        chat_title="Second Deleted",
        destination_override=destination,
    )

    record = database.get_download_by_message(second_chat["id"], 2)
    assert success is True
    assert not destination.exists()
    assert record is not None
    assert record["status"] == "skipped"
    assert record["error_code"] == "Duplicate"
    assert record["duplicate_of_id"] == first_id


@pytest.mark.asyncio
async def test_concurrent_same_unique_file_downloads_only_once(
    tmp_path: Path, monkeypatch
):
    payload = b"same-concurrent-media"
    database = Database(tmp_path / "app.db")
    database.initialize()
    first_chat = database.upsert_chat("@first", "First Channel")
    second_chat = database.upsert_chat("@second", "Second Channel")
    calls = []

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            calls.append(offset)
            yield payload

    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 2,
        ),
        SimpleNamespace(get_client=lambda: _async_value(FakeClient())),
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    async def run(message_id, chat_id, chat_title, destination):
        return await service._download_message(
            message=SimpleNamespace(id=message_id),
            media=SimpleNamespace(
                file_id="same-file-id",
                file_unique_id="same-unique-id",
                file_size=len(payload),
            ),
            media_type="video",
            file_name=destination.name,
            chat_id=chat_id,
            chat_title=chat_title,
            destination_override=destination,
        )

    first_destination = tmp_path / "First Channel" / "one.mp4"
    second_destination = tmp_path / "Second Channel" / "two.mp4"
    results = await asyncio.gather(
        run(1, first_chat["id"], "First Channel", first_destination),
        run(2, second_chat["id"], "Second Channel", second_destination),
    )

    records = {
        item["message_id"]: item for item in database.recent_downloads(limit=10)
    }
    completed = next(item for item in records.values() if item["status"] == "completed")
    duplicate = next(item for item in records.values() if item["status"] == "skipped")
    assert results == [True, True]
    assert calls == [0]
    assert duplicate["error_code"] == "Duplicate"
    assert duplicate["duplicate_of_id"] == completed["id"]
    if completed["message_id"] == 1:
        assert first_destination.exists()
        assert not second_destination.exists()
    else:
        assert second_destination.exists()
        assert not first_destination.exists()


@pytest.mark.asyncio
async def test_duplicate_content_across_channels_skips_different_name(
    tmp_path: Path, monkeypatch
):
    payload = b"identical-content-different-name"
    database = Database(tmp_path / "app.db")
    database.initialize()
    first_chat = database.upsert_chat("@first", "First Channel")
    second_chat = database.upsert_chat("@second", "Second Channel")
    first_file = tmp_path / "First Channel" / "one.mp4"
    first_file.parent.mkdir(parents=True)
    first_file.write_bytes(payload)
    first_id = database.create_download(
        first_chat["id"],
        "First Channel",
        1,
        str(first_file),
        "video",
        len(payload),
        "telegram-unique-one",
    )
    database.update_download(
        first_id,
        status="completed",
        downloaded_size=len(payload),
    )
    calls = []

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            calls.append((offset, limit))
            yield payload

    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 3,
        ),
        telegram,
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)
    destination = tmp_path / "Second Channel" / "completely-renamed.mp4"

    success = await service._perform_download_message(
        message=SimpleNamespace(id=2),
        media=SimpleNamespace(
            file_id="telegram-file-two",
            file_unique_id="telegram-unique-two",
            file_size=len(payload),
        ),
        media_type="video",
        file_name="completely-renamed.mp4",
        chat_id=second_chat["id"],
        chat_title="Second Channel",
        destination_override=destination,
    )

    record = next(
        item for item in database.recent_downloads(limit=10)
        if item["message_id"] == 2
    )
    source = database.get_download(first_id)
    assert success is True
    assert calls == [(0, 1)]
    assert record is not None
    assert record["status"] == "skipped"
    assert record["error_code"] == "Duplicate"
    assert record["duplicate_of_id"] == first_id
    assert record["downloaded_size"] == len(payload)
    assert not destination.exists()
    assert not partial_download_path(destination).exists()
    assert source is not None
    assert source["content_hash"] == file_sha256(first_file)
    alias_duplicate = await service._find_duplicate(
        media_unique="telegram-unique-two",
        exclude_id=999,
    )
    assert alias_duplicate is not None
    assert alias_duplicate["id"] == first_id


@pytest.mark.asyncio
async def test_failed_download_keeps_partial_for_resume(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("app.downloader.DOWNLOAD_MAX_ATTEMPTS", 1)
    destination = tmp_path / "video.mp4"
    partial = partial_download_path(destination)
    updates = []

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            yield b"partial-data"
            raise RuntimeError("connection lost")

    database = SimpleNamespace(
        create_download=lambda *args: 8,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, SimpleNamespace(), telegram)
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=43),
        media=SimpleNamespace(file_id="telegram-file", file_size=20),
        media_type="video",
        file_name="video.mp4",
        chat_id=1,
        chat_title="Resume Demo",
        destination_override=destination,
    )

    assert success is False
    assert partial.read_bytes() == b"partial-data"
    assert not destination.exists()
    assert any(update[1].get("status") == "failed" for update in updates)
    assert service.last_error


@pytest.mark.asyncio
async def test_download_starts_chunk_prefetch_with_single_connection(
    tmp_path: Path, monkeypatch
):
    payload = (
        b"a" * DOWNLOAD_CHUNK_SIZE
        + b"b" * DOWNLOAD_CHUNK_SIZE
        + b"tail"
    )
    destination = tmp_path / "video.mp4"
    calls = []
    updates = []
    active = 0
    max_active = 0

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            calls.append((offset, limit))
            await asyncio.sleep(0.01)
            start = offset * DOWNLOAD_CHUNK_SIZE
            try:
                yield payload[start : start + DOWNLOAD_CHUNK_SIZE]
            finally:
                active -= 1

    database = SimpleNamespace(
        create_download=lambda *args: 10,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(
        database,
        SimpleNamespace(max_concurrent_downloads=lambda: 3),
        telegram,
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=44),
        media=SimpleNamespace(file_id="telegram-file", file_size=len(payload)),
        media_type="video",
        file_name="video.mp4",
        chat_id=1,
        chat_title="Chunked",
        destination_override=destination,
    )

    assert success is True
    assert sorted(calls) == [(0, 1), (1, 1), (2, 1)]
    assert max_active == 1
    assert destination.read_bytes() == payload
    assert any(update[1].get("status") == "completed" for update in updates)


@pytest.mark.asyncio
async def test_stalled_telegram_chunk_stops_and_keeps_partial(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("app.downloader.DOWNLOAD_MAX_ATTEMPTS", 1)
    destination = tmp_path / "video.mp4"
    updates = []
    monkeypatch.setattr("app.downloader.TELEGRAM_TRANSFER_STALL_TIMEOUT", 0.01)

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            await asyncio.sleep(1)
            yield b"late-data"

    database = SimpleNamespace(
        create_download=lambda *args: 11,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, SimpleNamespace(), telegram)
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=45),
        media=SimpleNamespace(file_id="telegram-file", file_size=20),
        media_type="video",
        file_name="video.mp4",
        chat_id=1,
        chat_title="Stalled",
        destination_override=destination,
    )

    assert success is False
    assert not destination.exists()
    failed_updates = [
        update[1] for update in updates if update[1].get("status") == "failed"
    ]
    assert failed_updates
    assert "未返回媒体数据" in failed_updates[-1]["error"]


@pytest.mark.asyncio
async def test_resume_incomplete_downloads_uses_saved_destination(
    tmp_path: Path, monkeypatch
):
    destination = tmp_path / "existing.mp4"
    record = {
        "id": 9,
        "message_id": 99,
        "file_name": str(destination),
    }
    message = SimpleNamespace(id=99)
    media = SimpleNamespace(file_name="existing.mp4", file_size=10, file_id="file")
    calls = []

    class FakeClient:
        async def get_messages(self, chat_ref, message_ids):
            calls.append(("get_messages", chat_ref, message_ids))
            return message

    database = SimpleNamespace(resumable_downloads=lambda chat_id: [record])
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    service = DownloaderService(database, settings, SimpleNamespace())
    service.state = "running"
    monkeypatch.setattr("app.downloader.detect_media", lambda value: ("video", media))

    async def fake_download(**kwargs):
        calls.append(("download", kwargs))
        return True

    monkeypatch.setattr(service, "_download_message", fake_download)

    resumed = await service._resume_incomplete_downloads(
        client=FakeClient(),
        chat={"id": 1},
        chat_ref="@resume",
        chat_title="Resume Demo",
    )

    assert resumed is True
    assert calls[0] == ("get_messages", "@resume", 99)
    assert calls[1][0] == "download"
    assert calls[1][1]["destination_override"] == destination


@pytest.mark.asyncio
async def test_resume_truncates_legacy_overlong_filename(
    tmp_path: Path, monkeypatch
):
    long_name = "超长频道视频标题" * 50 + ".mp4"
    stored = tmp_path / "频道" / long_name
    record = {
        "id": 10,
        "message_id": 100,
        "file_name": str(stored),
        "attempt_count": 0,
    }
    message = SimpleNamespace(id=100)
    media = SimpleNamespace(file_name=long_name, file_size=10, file_id="file")
    calls = []
    updates = []

    class FakeClient:
        async def get_messages(self, chat_ref, message_ids):
            return message

    database = SimpleNamespace(
        resumable_downloads=lambda chat_id: [record],
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    service = DownloaderService(database, settings, SimpleNamespace())
    service.state = "running"
    monkeypatch.setattr("app.downloader.detect_media", lambda value: ("video", media))

    async def fake_download(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(service, "_download_message", fake_download)

    resumed = await service._resume_incomplete_downloads(
        client=FakeClient(),
        chat={"id": 1},
        chat_ref="@resume",
        chat_title="Resume Demo",
    )

    destination = calls[0]["destination_override"]
    assert resumed is True
    assert destination != stored
    assert destination.parent == tmp_path / "频道"
    assert len(destination.name.encode("utf-8")) <= 180
    assert str(destination).endswith(".mp4")
    assert updates[0] == (10, {"file_name": str(destination)})


@pytest.mark.asyncio
async def test_start_bot_download_uses_bot_client(tmp_path: Path, monkeypatch):
    captured = {}
    message = SimpleNamespace(
        id=88,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        chat=SimpleNamespace(id=123),
        caption="",
        text="",
        audio=None,
        document=None,
        photo=None,
        video=SimpleNamespace(file_name="bot-video.mp4", file_size=10),
        voice=None,
        video_note=None,
        animation=None,
    )
    database = SimpleNamespace(
        ensure_download_chat=lambda chat_ref, title: {"id": 5}
    )
    settings = SimpleNamespace(
        download_dir=lambda: tmp_path,
        folder_parts=lambda: ["chat_title", "media_type"],
        filename_template=lambda: "{message_id} - {file_name}",
    )
    service = DownloaderService(database, settings, SimpleNamespace())

    async def fake_run_direct_download(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(service, "_run_direct_download", fake_run_direct_download)
    bot_client = SimpleNamespace(name="bot-client")

    result = await service.start_bot_download(message, bot_client, "Bot 收件箱")
    await asyncio.sleep(0)

    assert result["status"] == "queued"
    assert captured["client"] is bot_client
    assert captured["message"] is message
    assert captured["destination"] == (
        tmp_path
        / "Bot 收件箱"
        / "2025"
        / "2025-01"
        / "video"
        / "88 - bot-video.mp4"
    )


@pytest.mark.asyncio
async def test_start_direct_download_reuses_already_fetched_client(
    tmp_path: Path, monkeypatch
):
    captured = {}
    message = SimpleNamespace(
        id=89,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        chat=SimpleNamespace(id=-100123, title="Direct"),
        caption="",
        text="",
        audio=None,
        document=None,
        photo=None,
        video=SimpleNamespace(file_name="direct.mp4", file_size=10),
        voice=None,
        video_note=None,
        animation=None,
    )
    client = SimpleNamespace(
        get_messages=lambda dialog_id, message_ids: _async_value(message)
    )
    calls = []

    async def get_client():
        calls.append("get_client")
        return client

    database = SimpleNamespace(
        ensure_download_chat=lambda chat_ref, title: {"id": 6}
    )
    settings = SimpleNamespace(download_dir=lambda: tmp_path)
    service = DownloaderService(
        database,
        settings,
        SimpleNamespace(get_client=get_client),
    )

    async def fake_run_direct_download(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(service, "_run_direct_download", fake_run_direct_download)

    result = await service.start_direct_download("-100123", 89)
    await asyncio.sleep(0)

    assert result["status"] == "queued"
    assert calls == ["get_client"]
    assert captured["client"] is client
    assert captured["message"] is message


@pytest.mark.asyncio
async def test_start_direct_download_reports_terminal_duplicate(
    tmp_path: Path, monkeypatch
):
    message = SimpleNamespace(
        id=90,
        date=datetime(2025, 1, 1, tzinfo=UTC),
        chat=SimpleNamespace(id=-100123, title="Direct Duplicate"),
        caption="",
        text="",
        audio=None,
        document=None,
        photo=None,
        video=SimpleNamespace(file_name="duplicate.mp4", file_size=10),
        voice=None,
        video_note=None,
        animation=None,
    )
    client = SimpleNamespace(
        get_messages=lambda dialog_id, message_ids: _async_value(message)
    )
    database = SimpleNamespace(
        ensure_download_chat=lambda chat_ref, title: {"id": 6},
        get_download_by_message=lambda chat_id, message_id: {
            "id": 51,
            "status": "completed",
        },
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: tmp_path),
        SimpleNamespace(get_client=lambda: _async_value(client)),
    )

    async def unexpected_direct_download(**kwargs):
        raise AssertionError("terminal history must not enqueue another transfer")

    monkeypatch.setattr(service, "_run_direct_download", unexpected_direct_download)

    result = await service.start_direct_download("-100123", 90)

    assert result["status"] == "duplicate"
    assert result["duplicate"] is True
    assert result["existing_download_id"] == 51
    assert not service._direct_tasks


@pytest.mark.asyncio
async def test_download_retries_transient_empty_chunk_and_refreshes_message(
    tmp_path: Path, monkeypatch
):
    payload = b"retry-success"
    destination = tmp_path / "retry.mp4"
    updates = []
    monkeypatch.setattr("app.downloader.DOWNLOAD_RETRY_DELAYS", (0.0,))

    media = SimpleNamespace(
        file_id="stale-file", file_size=len(payload), file_name="retry.mp4"
    )
    message = SimpleNamespace(id=46, video=media)
    fresh_message = SimpleNamespace(
        id=46,
        video=SimpleNamespace(
            file_id="fresh-file", file_size=len(payload), file_name="retry.mp4"
        ),
    )

    class FakeClient:
        def __init__(self):
            self.file_calls = 0
            self.refresh_calls = 0

        async def get_messages(self, chat_ref, message_ids):
            self.refresh_calls += 1
            assert chat_ref == "@retry"
            assert message_ids == 46
            return fresh_message

        async def get_file(self, file_id, file_size, offset, limit=0):
            self.file_calls += 1
            if self.file_calls == 1:
                return
            assert offset == 0
            yield payload

    client = FakeClient()
    database = SimpleNamespace(
        create_download=lambda *args: 21,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
    )
    service = DownloaderService(database, SimpleNamespace(), SimpleNamespace())
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=message,
        media=media,
        media_type="video",
        file_name="retry.mp4",
        chat_id=1,
        chat_title="Retry",
        destination_override=destination,
        client_override=client,
        chat_ref="@retry",
    )

    assert success is True
    assert client.file_calls == 2
    assert client.refresh_calls == 1
    assert destination.read_bytes() == payload
    assert any(update[1].get("status") == "retry_wait" for update in updates)
    assert any(update[1].get("status") == "completed" for update in updates)


def test_circuit_breaker_pauses_after_consecutive_terminal_failures():
    service = DownloaderService(SimpleNamespace(), SimpleNamespace(), None)
    service.state = "running"

    for index in range(CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        service._record_terminal_failure(f"failure-{index}")

    assert service.state == "paused"
    assert "已自动暂停" in service.last_error
    service._record_terminal_success()
    assert service._consecutive_terminal_failures == 0


@pytest.mark.asyncio
async def test_run_retries_failures_once_then_scans_channels_again(monkeypatch):
    chat = {"id": 1, "title": "Demo", "enabled": 1}
    requeue_limits = []

    def requeue_failed(limit, **kwargs):
        requeue_limits.append((limit, kwargs))
        return 2

    database = SimpleNamespace(
        list_chats=lambda: [chat],
        requeue_failed_downloads=requeue_failed,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)
    service.state = "running"
    calls = []
    drain_calls = []
    monkeypatch.setattr("app.downloader.AUTO_SCAN_INTERVAL_SECONDS", 0.0)

    async def fake_resume_pending():
        drain_calls.append(service.current_chat)
        return True

    async def fake_download_chat(received_chat):
        calls.append(
            {
                "chat": received_chat,
                "current_chat": service.current_chat,
                "state": service.state,
            }
        )
        if len(calls) == 2:
            service.state = "stopped"

    monkeypatch.setattr(service, "_resume_pending_downloads", fake_resume_pending)
    monkeypatch.setattr(service, "_download_chat", fake_download_chat)

    await service._run()

    assert len(calls) == 2
    assert requeue_limits[0][0] == AUTO_RETRY_FAILED_LIMIT
    assert requeue_limits[0][1]["require_progress"] is True
    assert requeue_limits[0][1]["max_attempts"] >= 1
    assert drain_calls == ["恢复下载队列", "失败资源重试", "恢复下载队列"]
    assert calls[0]["current_chat"] is None
    assert calls[1]["current_chat"] is None
    assert service.last_check_channels == 1
    assert service.last_check_finished_at is not None
    assert service.state == "stopped"


@pytest.mark.asyncio
async def test_pause_cancels_active_download_and_keeps_partial_for_resume(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr("app.downloader.DOWNLOAD_CHUNK_SIZE", 4)
    monkeypatch.setattr("app.downloader.DOWNLOAD_MAX_ATTEMPTS", 1)
    destination = tmp_path / "paused.mp4"
    partial = partial_download_path(destination)
    updates = []
    second_read_started = asyncio.Event()
    release_second_read = asyncio.Event()

    class FakeClient:
        async def get_file(self, file_id, file_size, offset, limit=0):
            if offset == 0:
                yield b"data"
                return
            second_read_started.set()
            await release_second_read.wait()
            yield b"more"

    database = SimpleNamespace(
        create_download=lambda *args: 81,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
        is_download_excluded=lambda chat_id, message_id: False,
        list_chats=lambda: [],
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: tmp_path),
        SimpleNamespace(),
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)
    service.state = "running"

    task = asyncio.create_task(
        service._perform_download_message(
            message=SimpleNamespace(id=81),
            media=SimpleNamespace(
                file_id="file-81", file_size=8, file_unique_id="unique-81"
            ),
            media_type="video",
            file_name="paused.mp4",
            chat_id=1,
            chat_title="Paused",
            destination_override=destination,
            client_override=FakeClient(),
            chat_ref="@paused",
        )
    )
    await asyncio.wait_for(second_read_started.wait(), timeout=1)

    result = await service.pause()

    assert result["state"] == "paused"
    assert task.cancelled()
    assert partial.read_bytes() == b"data"
    assert updates[-1][1]["status"] == "retry_wait"
    assert updates[-1][1]["error_code"] == "Cancelled"


@pytest.mark.asyncio
async def test_start_pause_resume_and_stop_control_monitor_task(
    tmp_path: Path, monkeypatch
):
    chat = {"id": 1, "title": "Demo", "enabled": 1}
    database = SimpleNamespace(list_chats=lambda: [chat])
    settings = SimpleNamespace(
        telegram_connected=True,
        download_dir=lambda: tmp_path,
    )
    service = DownloaderService(database, settings, telegram=None)
    blocker = asyncio.Event()

    async def fake_run():
        await blocker.wait()

    monkeypatch.setattr(service, "_run", fake_run)

    started = await service.start()
    first_task = service._task
    assert started["state"] == "running"
    assert first_task is not None and not first_task.done()

    paused = await service.pause()
    assert paused["state"] == "paused"
    assert first_task.cancelled()

    resumed = await service.resume()
    second_task = service._task
    assert resumed["state"] == "running"
    assert second_task is not None and second_task is not first_task
    assert not second_task.done()

    stopped = await service.stop()
    assert stopped["state"] == "stopped"
    assert second_task.cancelled()


@pytest.mark.asyncio
async def test_stop_cancels_direct_download_tasks(tmp_path: Path):
    service = DownloaderService(
        SimpleNamespace(list_chats=lambda: []),
        SimpleNamespace(download_dir=lambda: tmp_path),
        telegram=None,
    )
    direct_started = asyncio.Event()

    async def direct_download():
        direct_started.set()
        await asyncio.Event().wait()

    direct_task = asyncio.create_task(direct_download())
    service._direct_tasks.add(direct_task)
    direct_task.add_done_callback(service._direct_tasks.discard)
    await asyncio.wait_for(direct_started.wait(), timeout=1)

    result = await service.stop()

    assert result["state"] == "stopped"
    assert direct_task.cancelled()
    assert direct_task not in service._direct_tasks


@pytest.mark.asyncio
async def test_check_schedule_updates_interval_and_wakes_retry_immediately():
    persisted = {"interval": 60, "next": None}

    class FakeSettings:
        telegram_connected = True

        def channel_check_interval_seconds(self):
            return persisted["interval"]

        def set_channel_check_interval_seconds(self, value):
            persisted["interval"] = value

        def next_channel_check_at(self):
            return persisted["next"]

        def set_next_channel_check_at(self, value):
            persisted["next"] = value

        def download_dir(self):
            return Path.cwd()

    database = SimpleNamespace(
        list_chats=lambda: [],
        download_counts=lambda: {},
        download_traffic_bytes=lambda: 0,
        duplicate_download_count=lambda: 0,
    )
    service = DownloaderService(database, FakeSettings(), telegram=None)
    service.state = "monitoring"
    scheduled_at = datetime.now(UTC) + timedelta(hours=2)

    result = service.update_channel_check_schedule(
        scheduled_at=scheduled_at,
        interval_seconds=300,
        update_scheduled_at=True,
    )

    assert persisted["interval"] == 300
    assert persisted["next"] == scheduled_at
    assert result["auto_scan_interval"] == 300
    assert result["next_check_scheduled_at"] == scheduled_at.isoformat().replace(
        "+00:00", "Z"
    )

    service.request_scan_now()
    await asyncio.wait_for(service._wait_for_next_check(), timeout=1)
    assert service._manual_scan_requested is False
    assert service._schedule_event.is_set() is False


def test_snapshot_merges_pending_retry_into_current_queue():
    pending_record = {
        "id": 41,
        "chat_id": 3,
        "chat_title": "Queued Channel",
        "message_id": 77,
        "file_name": "queued-video.mp4",
        "media_type": "video",
        "downloaded_size": 25,
        "total_size": 100,
        "status": "retry_wait",
        "attempt_count": 0,
        "next_retry_at": None,
        "error": None,
    }
    database = SimpleNamespace(
        list_chats=lambda: [],
        download_counts=lambda: {"retry_wait": 1},
        download_traffic_bytes=lambda: 25,
        duplicate_download_count=lambda: 0,
        pending_downloads=lambda limit: [pending_record],
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: Path.cwd()),
        telegram=None,
    )

    snapshot = service.snapshot()

    assert snapshot["summary"]["active_count"] == 0
    assert snapshot["summary"]["queued_count"] == 1
    assert snapshot["summary"]["pending_count"] == 1
    assert snapshot["transferring"] == []
    assert snapshot["queue"][0]["record_id"] == 41
    assert snapshot["queue"][0]["status"] == "queued"
    assert snapshot["queue"][0]["percent"] == 25.0
    assert snapshot["active"][0]["record_id"] == 41


@pytest.mark.asyncio
async def test_check_now_wakes_monitor_immediately():
    chat = {"id": 1, "title": "Demo", "enabled": 1}
    database = SimpleNamespace(
        list_chats=lambda: [chat],
        download_counts=lambda: {},
        download_traffic_bytes=lambda: 0,
        duplicate_download_count=lambda: 0,
    )
    settings = SimpleNamespace(
        telegram_connected=True,
        download_dir=lambda: Path.cwd(),
    )
    service = DownloaderService(database, settings, telegram=None)
    service.state = "monitoring"
    blocker = asyncio.Event()
    service._task = asyncio.create_task(blocker.wait())

    result = await service.check_now()

    assert result["check_requested"] is True
    assert service._schedule_event.is_set() is True
    assert service._manual_scan_requested is True
    service._task.cancel()
    await asyncio.gather(service._task, return_exceptions=True)


@pytest.mark.asyncio
async def test_retry_download_wakes_monitor_immediately():
    class FakeDatabase:
        def requeue_download(self, download_id):
            return download_id == 7

        def list_chats(self):
            return []

        def download_counts(self):
            return {}

        def download_traffic_bytes(self):
            return 0

        def duplicate_download_count(self):
            return 0

    settings = SimpleNamespace(
        telegram_connected=True,
        download_dir=lambda: Path.cwd(),
    )
    service = DownloaderService(FakeDatabase(), settings, telegram=None)
    service.state = "monitoring"
    blocker = asyncio.Event()
    service._task = asyncio.create_task(blocker.wait())

    result = await service.retry_download(7)

    assert result["requeued"] == 1
    assert service._schedule_event.is_set() is True
    assert service._manual_scan_requested is True
    service._task.cancel()
    await asyncio.gather(service._task, return_exceptions=True)


@pytest.mark.asyncio
async def test_retry_failed_starts_downloader_from_paused_state(
    tmp_path: Path, monkeypatch
):
    chat = {"id": 1, "title": "Demo", "enabled": 1}
    requeue_calls = []
    database = SimpleNamespace(
        list_chats=lambda: [chat],
        requeue_failed_downloads=lambda limit: requeue_calls.append(limit) or 3,
    )
    settings = SimpleNamespace(
        telegram_connected=True,
        download_dir=lambda: tmp_path,
    )
    service = DownloaderService(database, settings, telegram=None)
    service.state = "paused"
    blocker = asyncio.Event()

    async def fake_run():
        await blocker.wait()

    monkeypatch.setattr(service, "_run", fake_run)

    result = await service.retry_failed()

    assert result["state"] == "running"
    assert result["requeued"] == 3
    assert requeue_calls == [100]
    assert service._task is not None and not service._task.done()
    await service.stop()


@pytest.mark.asyncio
async def test_run_does_not_retry_failed_downloads_after_pause(monkeypatch):
    chat = {"id": 1, "title": "Demo", "enabled": 1}
    requeue_limits = []
    database = SimpleNamespace(
        list_chats=lambda: [chat],
        requeue_failed_downloads=lambda limit: requeue_limits.append(limit) or 1,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)
    service.state = "running"

    async def fake_download_chat(received_chat):
        service.state = "paused"

    monkeypatch.setattr(service, "_download_chat", fake_download_chat)

    await service._run()

    assert requeue_limits == []
    assert service.state == "paused"


@pytest.mark.asyncio
async def test_download_chat_continues_after_failed_batch_and_advances_cursor(
    monkeypatch,
):
    monkeypatch.setattr("app.downloader.DOWNLOAD_BATCH_SIZE", 2)
    messages = [
        SimpleNamespace(
            id=message_id,
            date=None,
            video=SimpleNamespace(file_name=f"{message_id}.mp4", file_size=10),
        )
        for message_id in (6, 5, 4, 3, 2, 1)
    ]

    class FakeClient:
        async def get_chat(self, chat_ref):
            return SimpleNamespace(id=-100123, title="Batches")

        async def get_chat_history(self, chat_id, **kwargs):
            for message in messages:
                yield message

    last_messages = []
    database = SimpleNamespace(
        update_chat_metadata=lambda *args, **kwargs: None,
        resumable_downloads=lambda chat_id: [],
        set_last_message=lambda chat_id, message_id: last_messages.append(
            (chat_id, message_id)
        ),
    )
    settings = SimpleNamespace(media_types=lambda: ["video"], file_formats=lambda: {})
    telegram = SimpleNamespace(get_client=lambda: _async_value(FakeClient()))
    service = DownloaderService(database, settings, telegram)
    service.state = "running"
    attempted = []

    async def fake_download(**kwargs):
        attempted.append(kwargs["message"].id)
        return False

    monkeypatch.setattr(service, "_download_message", fake_download)
    await service._download_chat(
        {
            "id": 1,
            "chat_ref": "-100123",
            "title": "Batches",
            "last_message_id": 0,
            "date_from": None,
            "date_to": None,
            "download_filter": "",
        }
    )

    assert attempted == [5, 6, 3, 4, 1, 2]
    assert last_messages == [(1, 6)]
    assert "部分任务失败" in (service.last_error or "")


def test_enabled_chats_prioritize_selected_source():
    database = SimpleNamespace(
        list_chats=lambda: [
            {"id": 1, "enabled": 1, "title": "First"},
            {"id": 2, "enabled": 1, "title": "Preferred"},
            {"id": 3, "enabled": 0, "title": "Disabled"},
            {"id": 4, "enabled": 1, "title": "Last"},
        ]
    )
    settings = SimpleNamespace(preferred_download_chat_id=lambda: 2)
    service = DownloaderService(database, settings, telegram=None)

    assert [chat["id"] for chat in service._enabled_chats_in_priority_order()] == [
        2,
        1,
        4,
    ]


@pytest.mark.asyncio
async def test_history_scan_skips_removed_messages(monkeypatch):
    message = SimpleNamespace(
        id=9,
        date=None,
        video=SimpleNamespace(file_name="removed.mp4", file_size=10),
    )
    database = SimpleNamespace(
        is_download_excluded=lambda chat_id, message_id: message_id == 9,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)
    service.state = "running"
    attempted = []

    async def fake_download(**kwargs):
        attempted.append(kwargs["message"].id)
        return True

    monkeypatch.setattr(service, "_download_message", fake_download)
    channel_filter = SimpleNamespace(matches=lambda _context: True)
    result = await service._process_history_batch(
        batch=[message],
        chat={"id": 1},
        chat_ref="@removed",
        chat_title="Removed",
        date_from=None,
        date_to=None,
        media_types={"video"},
        file_formats={},
        channel_filter=channel_filter,
    )

    assert result is True
    assert attempted == []


@pytest.mark.asyncio
async def test_download_batch_ignores_user_cancelled_item_and_runs_others():
    service = DownloaderService(SimpleNamespace(), SimpleNamespace(), telegram=None)
    completed = []

    async def cancelled():
        await asyncio.sleep(30)

    async def successful():
        completed.append("success")
        return True

    cancelled_task = asyncio.create_task(cancelled())
    cancelled_task.cancel()
    tasks = [
        cancelled_task,
        asyncio.create_task(successful()),
    ]
    assert await service._run_download_tasks(tasks) is True
    assert completed == ["success"]


@pytest.mark.asyncio
async def test_download_batch_waits_for_every_task_to_record_failure():
    service = DownloaderService(SimpleNamespace(), SimpleNamespace(), telegram=None)
    completed = []

    async def successful():
        await asyncio.sleep(0.02)
        completed.append("success")
        return True

    async def failed():
        await asyncio.sleep(0.01)
        completed.append("failed")
        return False

    tasks = [
        asyncio.create_task(successful()),
        asyncio.create_task(failed()),
    ]
    assert await service._run_download_tasks(tasks) is False
    assert set(completed) == {"success", "failed"}


@pytest.mark.asyncio
async def test_existing_complete_file_is_skipped_without_unbound_client(
    tmp_path: Path,
):
    destination = tmp_path / "already-there.mp4"
    destination.write_bytes(b"complete-video")
    updates = []
    database = SimpleNamespace(
        create_download=lambda *args: 72,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
        is_download_excluded=lambda chat_id, message_id: False,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=72),
        media=SimpleNamespace(file_id="file-72", file_size=14),
        media_type="video",
        file_name="already-there.mp4",
        chat_id=1,
        chat_title="Existing",
        destination_override=destination,
    )

    assert success is True
    assert updates[-1][0] == 72
    assert updates[-1][1]["status"] == "skipped"
    assert all(update[1].get("status") != "failed" for update in updates)


@pytest.mark.asyncio
async def test_complete_partial_file_is_finalized_without_unbound_client(
    tmp_path: Path,
):
    payload = b"complete-download"
    destination = tmp_path / "resumed.mp4"
    partial = partial_download_path(destination)
    partial.write_bytes(payload)
    updates = []
    database = SimpleNamespace(
        create_download=lambda *args: 73,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
        is_download_excluded=lambda chat_id, message_id: False,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=73),
        media=SimpleNamespace(file_id="file-73", file_size=len(payload)),
        media_type="video",
        file_name="resumed.mp4",
        chat_id=1,
        chat_title="Resumed",
        destination_override=destination,
    )

    assert success is True
    assert destination.read_bytes() == payload
    assert not partial.exists()
    assert updates[-1][0] == 73
    assert updates[-1][1]["status"] == "completed"
    assert all(update[1].get("status") != "failed" for update in updates)


@pytest.mark.asyncio
async def test_download_preparation_failure_creates_failed_record(
    tmp_path: Path, monkeypatch
):
    updates = []
    database = SimpleNamespace(
        create_download=lambda *args: 71,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
        is_download_excluded=lambda chat_id, message_id: False,
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)

    async def fail_duplicate(**_kwargs):
        raise OSError("disk unavailable")

    monkeypatch.setattr(service, "_find_duplicate", fail_duplicate)
    success = await service._perform_download_message(
        message=SimpleNamespace(id=71),
        media=SimpleNamespace(file_id="file-71", file_size=10),
        media_type="video",
        file_name="video.mp4",
        chat_id=1,
        chat_title="Failure",
        destination_override=tmp_path / "video.mp4",
    )

    assert success is False
    assert updates[-1][0] == 71
    assert updates[-1][1]["status"] == "failed"
    assert updates[-1][1]["error_code"] == "OSError"
    assert "下载准备失败" in updates[-1][1]["error"]


@pytest.mark.asyncio
async def test_remove_download_cancels_task_during_preparation(tmp_path: Path):
    entered = asyncio.Event()
    blocker = asyncio.Event()
    updates = []
    database = SimpleNamespace(
        create_download=lambda *args: 74,
        update_download=lambda download_id, **kwargs: updates.append(
            (download_id, kwargs)
        ),
        is_download_excluded=lambda chat_id, message_id: False,
        delete_download_and_exclude=lambda download_id: {
            "id": download_id,
            "chat_id": 1,
            "message_id": 74,
        },
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)

    async def slow_duplicate(**_kwargs):
        entered.set()
        await blocker.wait()
        return None

    service._find_duplicate = slow_duplicate
    task = asyncio.create_task(
        service._perform_download_message(
            message=SimpleNamespace(id=74),
            media=SimpleNamespace(file_id="file-74", file_size=10),
            media_type="video",
            file_name="preparing.mp4",
            chat_id=1,
            chat_title="Preparing",
            destination_override=tmp_path / "preparing.mp4",
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=1)

    removed = await service.remove_download(74)

    assert removed is not None
    with pytest.raises(asyncio.CancelledError):
        await task
    assert 74 not in service._active_tasks
    assert updates[-1][1]["status"] == "retry_wait"


@pytest.mark.asyncio
async def test_remove_download_cancels_active_task():
    database = SimpleNamespace(
        delete_download_and_exclude=lambda download_id: {
            "id": download_id,
            "chat_id": 1,
            "message_id": 9,
        }
    )
    service = DownloaderService(database, SimpleNamespace(), telegram=None)
    task = asyncio.create_task(asyncio.sleep(30))
    service._active_tasks[9] = task

    removed = await service.remove_download(9)
    await asyncio.sleep(0)

    assert removed is not None
    assert removed["id"] == 9
    assert task.cancelled()


@pytest.mark.asyncio
async def test_resume_continues_after_failed_record_batch(tmp_path: Path, monkeypatch):
    records = [
        {"id": 1, "message_id": 11, "file_name": str(tmp_path / "one.mp4"), "attempt_count": 0},
        {"id": 2, "message_id": 12, "file_name": str(tmp_path / "two.mp4"), "attempt_count": 0},
    ]
    messages = {
        11: SimpleNamespace(id=11),
        12: SimpleNamespace(id=12),
    }
    media = SimpleNamespace(file_name="video.mp4", file_size=10, file_id="file")
    calls = []

    class FakeClient:
        async def get_messages(self, chat_ref, message_ids):
            return messages[message_ids]

    database = SimpleNamespace(
        resumable_downloads=lambda *args, **kwargs: records,
        update_download=lambda *args, **kwargs: None,
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: tmp_path),
        SimpleNamespace(),
    )
    service.state = "running"
    monkeypatch.setattr("app.downloader.DOWNLOAD_BATCH_SIZE", 1)
    monkeypatch.setattr("app.downloader.detect_media", lambda value: ("video", media))

    async def fake_download(**kwargs):
        calls.append(kwargs["message"].id)
        return kwargs["message"].id == 12

    monkeypatch.setattr(service, "_download_message", fake_download)

    resumed = await service._resume_incomplete_downloads(
        client=FakeClient(),
        chat={"id": 1},
        chat_ref="@resume",
        chat_title="Resume",
    )

    assert resumed is False
    assert calls == [11, 12]


@pytest.mark.asyncio
async def test_download_chat_scans_new_messages_after_resume_failure(monkeypatch):
    message = SimpleNamespace(
        id=2,
        date=None,
        video=SimpleNamespace(file_name="new.mp4", file_size=10),
    )

    class FakeClient:
        async def get_chat(self, chat_ref):
            return SimpleNamespace(id=-1001, title="Channel")

        async def get_chat_history(self, chat_id, **kwargs):
            yield message

    last_messages = []
    database = SimpleNamespace(
        update_chat_metadata=lambda *args, **kwargs: None,
        set_last_message=lambda chat_id, message_id: last_messages.append(
            (chat_id, message_id)
        ),
    )
    service = DownloaderService(
        database,
        SimpleNamespace(media_types=lambda: ["video"], file_formats=lambda: {}),
        SimpleNamespace(get_client=lambda: _async_value(FakeClient())),
    )
    service.state = "running"
    processed = []

    async def resume_failed(**kwargs):
        return False

    async def process_batch(**kwargs):
        processed.extend(item.id for item in kwargs["batch"])
        return True

    monkeypatch.setattr(service, "_resume_incomplete_downloads", resume_failed)
    monkeypatch.setattr(service, "_process_history_batch", process_batch)

    await service._download_chat(
        {
            "id": 1,
            "chat_ref": "-1001",
            "title": "Channel",
            "last_message_id": 1,
            "date_from": None,
            "date_to": None,
            "download_filter": "",
        }
    )

    assert processed == [2]
    assert last_messages == [(1, 2)]


@pytest.mark.asyncio
async def test_retry_backoff_releases_download_slot(tmp_path: Path, monkeypatch):
    payload = b"retry-ok"
    destination = tmp_path / "retry.mp4"
    updates = []
    first_attempt = asyncio.Event()
    slot_acquired = asyncio.Event()
    monkeypatch.setattr("app.downloader.DOWNLOAD_RETRY_DELAYS", (0.25,))
    monkeypatch.setattr("app.downloader.DOWNLOAD_MAX_ATTEMPTS", 2)
    monkeypatch.setattr("app.downloader.DOWNLOAD_NO_PROGRESS_TIMEOUT_SECONDS", 10.0)

    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def get_file(self, file_id, file_size, offset, limit=0):
            self.calls += 1
            if self.calls == 1:
                first_attempt.set()
                if False:
                    yield b""
                return
            yield payload

    class FakeDatabase:
        def create_download(self, *args):
            return 31

        def update_download(self, download_id, **kwargs):
            updates.append((download_id, kwargs))

    client = FakeClient()
    service = DownloaderService(
        FakeDatabase(),
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 1,
        ),
        SimpleNamespace(),
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)
    task = asyncio.create_task(
        service._download_message(
            message=SimpleNamespace(id=51),
            media=SimpleNamespace(
                file_id="file", file_size=len(payload), file_name="retry.mp4"
            ),
            media_type="video",
            file_name="retry.mp4",
            chat_id=1,
            chat_title="Retry",
            destination_override=destination,
            client_override=client,
        )
    )
    await asyncio.wait_for(first_attempt.wait(), timeout=1)
    await asyncio.sleep(0.02)

    async def probe_slot():
        async with service._download_slot():
            slot_acquired.set()

    probe = asyncio.create_task(probe_slot())
    await asyncio.wait_for(slot_acquired.wait(), timeout=0.5)
    assert not task.done()
    await probe
    assert await asyncio.wait_for(task, timeout=2) is True
    assert client.calls == 2
    assert destination.read_bytes() == payload
    assert service._download_slots_in_use == 0
    assert any(update[1].get("status") == "retry_wait" for update in updates)


@pytest.mark.asyncio
async def test_no_progress_retry_budget_stops_automatic_retries(tmp_path: Path, monkeypatch):
    destination = tmp_path / "stalled.mp4"
    updates = []
    monkeypatch.setattr("app.downloader.TELEGRAM_TRANSFER_STALL_TIMEOUT", 0.02)
    monkeypatch.setattr("app.downloader.DOWNLOAD_NO_PROGRESS_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr("app.downloader.DOWNLOAD_MAX_ATTEMPTS", 4)
    monkeypatch.setattr("app.downloader.DOWNLOAD_RETRY_DELAYS", (0.0, 0.0, 0.0))

    class FakeClient:
        def __init__(self):
            self.calls = 0

        async def get_file(self, file_id, file_size, offset, limit=0):
            self.calls += 1
            await asyncio.sleep(1)
            if False:
                yield b""
            return

    client = FakeClient()
    service = DownloaderService(
        SimpleNamespace(
            create_download=lambda *args: 41,
            update_download=lambda download_id, **kwargs: updates.append(
                (download_id, kwargs)
            ),
        ),
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 1,
        ),
        SimpleNamespace(),
    )
    monkeypatch.setattr("app.downloader.FileId.decode", lambda file_id: file_id)

    success = await service._perform_download_message(
        message=SimpleNamespace(id=61),
        media=SimpleNamespace(file_id="file", file_size=10, file_name="stalled.mp4"),
        media_type="video",
        file_name="stalled.mp4",
        chat_id=1,
        chat_title="Stalled",
        destination_override=destination,
        client_override=client,
    )

    assert success is False
    assert client.calls == 1
    failed = [update[1] for update in updates if update[1].get("status") == "failed"]
    assert failed
    assert failed[-1]["error_code"] == TelegramDataUnavailableError.__name__
    assert "无进度" in failed[-1]["error"]
    assert "已停止自动重试" in failed[-1]["error"]


def test_media_specific_no_data_failures_do_not_trip_circuit_breaker():
    service = DownloaderService(SimpleNamespace(), SimpleNamespace(), None)
    service.state = "running"

    for index in range(CIRCUIT_BREAKER_FAILURE_THRESHOLD):
        service._record_terminal_failure(
            f"no-data-{index}", count_toward_circuit=False
        )

    assert service.state == "running"
    assert service._consecutive_terminal_failures == 0

@pytest.mark.asyncio
async def test_resume_pending_downloads_includes_hidden_bot_source(
    tmp_path: Path, monkeypatch
):
    now = datetime.now(UTC)
    destination = tmp_path / "Bot 收件箱" / "clip.mp4"
    record = {
        "id": 51,
        "chat_id": 3,
        "chat_title": "Bot 收件箱",
        "message_id": 77,
        "file_name": str(destination),
        "media_type": "video",
        "downloaded_size": 1024,
        "total_size": 4096,
        "status": "retry_wait",
        "attempt_count": 1,
        "started_at": now.isoformat(),
        "next_retry_at": None,
        "retry_requested_at": None,
    }
    message = SimpleNamespace(id=77, chat=SimpleNamespace(id=123))
    media = SimpleNamespace(file_name="clip.mp4", file_size=4096, file_id="file-77")
    calls = []
    updates = []

    class FakeBotClient:
        async def get_messages(self, chat_ref, message_ids):
            calls.append(("get_messages", chat_ref, message_ids))
            return message

    bot_client = FakeBotClient()
    database = SimpleNamespace(
        pending_downloads=lambda limit: [record],
        get_chat=lambda chat_id: {
            "id": 3,
            "chat_ref": "bot:123",
            "title": "Bot 收件箱",
        },
        update_download=lambda record_id, **kwargs: updates.append(
            (record_id, kwargs)
        ),
    )
    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            preferred_download_chat_id=lambda: None,
        ),
        SimpleNamespace(get_client=lambda: _async_value(SimpleNamespace())),
    )
    service.state = "running"
    service.set_resume_client_resolver(
        lambda chat_ref: bot_client if chat_ref == "bot:123" else None
    )
    monkeypatch.setattr(
        "app.downloader.detect_media", lambda value: ("video", media)
    )

    async def fake_download(**kwargs):
        calls.append(("download", kwargs))
        return True

    monkeypatch.setattr(service, "_download_message", fake_download)

    resumed = await service._resume_pending_downloads()

    assert resumed is True
    assert calls[0] == ("get_messages", 123, 77)
    assert calls[1][0] == "download"
    assert calls[1][1]["client_override"] is bot_client
    assert calls[1][1]["chat_ref"] == 123
    assert calls[1][1]["chat_id"] == 3
    assert calls[1][1]["destination_override"] == destination
    assert updates == []


@pytest.mark.asyncio
async def test_resume_pending_downloads_fails_stale_zero_byte_queue(
    tmp_path: Path,
):
    record = {
        "id": 52,
        "chat_id": 8,
        "chat_title": "Stale",
        "message_id": 78,
        "file_name": str(tmp_path / "stale.mp4"),
        "media_type": "video",
        "downloaded_size": 0,
        "total_size": 100,
        "status": "retry_wait",
        "attempt_count": 1,
        "started_at": (datetime.now(UTC) - timedelta(hours=7)).isoformat(),
        "next_retry_at": None,
        "retry_requested_at": None,
    }
    updates = []
    database = SimpleNamespace(
        pending_downloads=lambda limit: [record],
        update_download=lambda record_id, **kwargs: updates.append(
            (record_id, kwargs)
        ),
    )
    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            preferred_download_chat_id=lambda: None,
        ),
        telegram=None,
    )
    service.state = "running"

    resumed = await service._resume_pending_downloads()

    assert resumed is True
    assert updates == [
        (
            52,
            {
                "status": "failed",
                "error": (
                    "任务超过 6 小时没有任何下载进度，已停止自动恢复；"
                    "可在下载记录中手动重试"
                ),
                "error_code": "StaleZeroByte",
                "next_retry_at": None,
            },
        )
    ]


def test_next_check_target_wakes_for_pending_retry_before_scan_interval(
    tmp_path: Path,
):
    retry_at = datetime.now(UTC) + timedelta(seconds=4)
    database = SimpleNamespace(
        pending_downloads=lambda limit: [
            {
                "id": 61,
                "status": "retry_wait",
                "next_retry_at": retry_at.isoformat(),
            }
        ]
    )
    service = DownloaderService(
        database,
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            channel_check_interval_seconds=lambda: 600,
        ),
        telegram=None,
    )

    target = service._next_check_target()

    assert abs(target - retry_at.timestamp()) < 1

def test_downloader_starts_chunk_transfer_conservatively(tmp_path: Path):
    service = DownloaderService(
        SimpleNamespace(),
        SimpleNamespace(
            download_dir=lambda: tmp_path,
            max_concurrent_downloads=lambda: 3,
        ),
        telegram=None,
    )

    assert service._transfer_gate.current_limit == 1

def test_snapshot_places_slot_waiting_active_item_in_queue(tmp_path: Path):
    database = SimpleNamespace(
        list_chats=lambda: [],
        download_counts=lambda: {"downloading": 1},
        download_traffic_bytes=lambda: 0,
        duplicate_download_count=lambda: 0,
        pending_downloads=lambda limit: [],
    )
    service = DownloaderService(
        database,
        SimpleNamespace(download_dir=lambda: tmp_path),
        telegram=None,
    )
    service._active[71] = {
        "record_id": 71,
        "chat": "Bot 收件箱",
        "message_id": 90,
        "file_name": "queued.mp4",
        "media_type": "video",
        "downloaded": 0,
        "total": 100,
        "status": "queued",
        "slot_acquired": False,
        "started_at": time.time(),
        "speed": 0.0,
        "last_sample_at": time.monotonic() - 5,
    }

    snapshot = service.snapshot()

    assert snapshot["transferring"] == []
    assert snapshot["queue"][0]["record_id"] == 71
    assert snapshot["queue"][0]["status"] == "queued"
    assert snapshot["summary"]["active_count"] == 0
    assert snapshot["summary"]["queued_count"] == 1
