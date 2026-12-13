"""Asynchronous media download service built on Pyrogram."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import re
import shutil
import time
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from pyrogram.file_id import FileId

from app.database import Database
from app.download_filter import build_filter_context, compile_download_filter
from app.schemas import parse_date_bound
from app.settings_service import (
    DEFAULT_FILENAME_TEMPLATE,
    DEFAULT_FOLDER_PARTS,
    SettingsService,
)
from app.telegram_manager import TelegramManager
from app.telegram_transfer import AdaptiveTransferGate


logger = logging.getLogger(__name__)

MEDIA_TYPES = ("audio", "document", "photo", "video", "voice", "video_note", "animation")
FORMAT_FILTERED_TYPES = {"audio", "document", "video", "animation"}
EXTENSION_OVERRIDES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "audio/mpeg": ".mp3",
    "audio/ogg": ".ogg",
    "audio/mp4": ".m4a",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "application/pdf": ".pdf",
}
INVALID_PATH_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
TELEGRAM_TRANSFER_STALL_TIMEOUT = 45.0
DOWNLOAD_NO_PROGRESS_TIMEOUT_SECONDS = 90.0
DOWNLOAD_ZERO_BYTE_RESUME_GRACE_SECONDS = 6 * 60 * 60
DOWNLOAD_BATCH_SIZE = 24
DOWNLOAD_MAX_ATTEMPTS = 4
DOWNLOAD_RETRY_DELAYS = (2.0, 8.0, 25.0)
CIRCUIT_BREAKER_FAILURE_THRESHOLD = 5
DOWNLOAD_PROGRESS_PERSIST_SECONDS = 2.0
RESOURCE_SNAPSHOT_TTL_SECONDS = 5.0
AUTO_RETRY_FAILED_LIMIT = 500
CONTENT_HASH_CHUNK_SIZE = 1024 * 1024
LIBRARY_PAGE_SIZE = 20
LIBRARY_MAX_RECORDS = 100000
AUTO_SCAN_INTERVAL_SECONDS = 60.0
MAX_FOLDER_COMPONENT_BYTES = 120
MAX_FILENAME_BYTES = 180
MAX_DESTINATION_PATH_BYTES = 240
MIN_FILENAME_BYTES = 24


class PermanentDownloadError(RuntimeError):
    """A failure that retrying the same Telegram message cannot resolve."""


class TelegramDataUnavailableError(RuntimeError):
    """Telegram opened the transfer but returned no media data."""


def detect_media(message: Any) -> tuple[str, Any] | None:
    for media_type in MEDIA_TYPES:
        media = getattr(message, media_type, None)
        if media is not None:
            return media_type, media
    return None


def media_extension(media_type: str, media: Any, file_name: str | None) -> str:
    if file_name:
        suffix = Path(file_name).suffix
        if suffix and re.fullmatch(r"\.[A-Za-z0-9]{1,12}", suffix):
            return suffix.lower()
    mime_type = str(getattr(media, "mime_type", "") or "").lower()
    if mime_type in EXTENSION_OVERRIDES:
        return EXTENSION_OVERRIDES[mime_type]
    guessed = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip()) if mime_type else None
    if guessed:
        return guessed.lower()
    return {
        "photo": ".jpg",
        "voice": ".ogg",
        "video_note": ".mp4",
        "video": ".mp4",
        "audio": ".mp3",
        "animation": ".mp4",
        "document": ".bin",
    }.get(media_type, ".bin")


def message_caption(message: Any) -> str:
    """Return the visible message text used for media naming."""
    return str(
        getattr(message, "caption", None)
        or getattr(message, "text", None)
        or ""
    ).strip()


def media_name_stem(media_type: str, message: Any, file_name: str | None) -> str:
    """Prefer the channel message text for videos, then the original file name."""
    original_name = file_name or f"{media_type}_{getattr(message, 'id', 'file')}"
    original_stem = Path(original_name).stem or (
        f"{media_type}_{getattr(message, 'id', 'file')}"
    )
    if media_type == "video":
        caption = message_caption(message)
        if caption:
            return caption
    return original_stem


def media_unique_id(media: Any) -> str:
    """Return Telegram's stable file identifier when available."""

    return str(getattr(media, "file_unique_id", "") or "").strip()


def file_sha256(path: Path, chunk_size: int = CONTENT_HASH_CHUNK_SIZE) -> str:
    """Compute a SHA-256 fingerprint without loading the file into memory."""

    digest = hashlib.sha256()
    with path.open("rb") as file:
        while chunk := file.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def format_is_allowed(
    media_type: str,
    extension: str,
    configured: dict[str, list[str]],
) -> bool:
    if media_type not in FORMAT_FILTERED_TYPES:
        return True
    allowed = [str(item).lower().lstrip(".") for item in configured.get(media_type, ["all"])]
    return "all" in allowed or extension.lower().lstrip(".") in allowed


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """Trim text without splitting a UTF-8 character or exceeding a byte limit."""

    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[: max(0, max_bytes)].decode("utf-8", errors="ignore").rstrip(" .")


def sanitize_component(
    value: str,
    fallback: str = "untitled",
    *,
    max_bytes: int = MAX_FOLDER_COMPONENT_BYTES,
) -> str:
    value = INVALID_PATH_CHARS.sub("_", value).strip().strip(".")
    value = re.sub(r"\s+", " ", value)
    if not value:
        value = fallback
    return _truncate_utf8(value, max(1, int(max_bytes))) or fallback


def sanitize_filename(
    value: str,
    fallback: str = "untitled",
    *,
    max_bytes: int = MAX_FILENAME_BYTES,
) -> str:
    """Return a file name bounded in UTF-8 bytes while preserving its extension."""

    value = INVALID_PATH_CHARS.sub("_", value).strip().strip(".")
    value = re.sub(r"\s+", " ", value)
    suffix = Path(value).suffix
    if not re.fullmatch(r"\.[A-Za-z0-9]{1,12}", suffix or ""):
        suffix = ""
    stem = value[: -len(suffix)] if suffix else value
    stem = stem.strip().strip(".")
    suffix_bytes = len(suffix.encode("utf-8"))
    if max_bytes <= suffix_bytes + 1:
        suffix = ""
        suffix_bytes = 0
    clean_stem = _truncate_utf8(stem, max(1, max_bytes - suffix_bytes))
    if not clean_stem:
        clean_stem = sanitize_component(
            fallback,
            max_bytes=max(1, max_bytes - suffix_bytes),
        )
    return f"{clean_stem}{suffix}"


def safe_destination(root: Path, parts: list[str], file_name: str) -> Path:
    root = root.resolve()
    clean_parts = [sanitize_component(part) for part in parts]
    directory = root.joinpath(*clean_parts)
    # Leave room for the complete path and the ".temp" suffix used while
    # downloading. This keeps native Windows installs below the legacy path
    # limit even when the download root itself is already deeply nested.
    path_budget = (
        MAX_DESTINATION_PATH_BYTES
        - len(str(directory).encode("utf-8"))
        - 1
        - len(".temp")
    )
    filename_bytes = min(
        MAX_FILENAME_BYTES,
        max(MIN_FILENAME_BYTES, path_budget),
    )
    candidate = directory / sanitize_filename(file_name, max_bytes=filename_bytes)
    resolved = candidate.resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ValueError("目标路径越界") from exc
    return resolved


def normalize_destination_path(root: Path, stored_path: str | Path) -> Path:
    """Resolve a persisted download path and re-apply current filename limits."""

    root = root.resolve()
    stored = Path(str(stored_path))
    absolute = stored if stored.is_absolute() else root / stored
    try:
        relative = absolute.relative_to(root)
    except ValueError as exc:
        raise ValueError("下载记录路径不在当前下载目录内，无法继续") from exc
    parts = list(relative.parts)
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("下载记录路径无效，无法继续")
    return safe_destination(root, parts[:-1], parts[-1])


def partial_download_path(destination: Path) -> Path:
    return destination.with_name(f"{destination.name}.temp")


def resumable_download_offset(partial: Path, total_size: int = 0) -> int:
    """Return a Telegram chunk-aligned offset while keeping the partial file."""
    try:
        size = partial.stat().st_size
    except OSError:
        return 0
    if total_size > 0:
        size = min(size, total_size)
    offset = size - (size % DOWNLOAD_CHUNK_SIZE)
    try:
        with partial.open("r+b") as file:
            file.truncate(offset)
    except OSError:
        return 0
    return offset


def build_destination(
    root: Path,
    folder_parts: list[str],
    filename_template: str,
    chat_title: str,
    media_type: str,
    message: Any,
    file_name: str | None,
) -> Path:
    message_date = message.date or datetime.now(UTC)
    if isinstance(message_date, str):
        message_date = datetime.fromisoformat(message_date)
    date_values = {
        "year": message_date.strftime("%Y"),
        "month": message_date.strftime("%Y-%m"),
        "date": message_date.strftime("%Y-%m-%d"),
    }
    parts: list[str] = []
    for part in folder_parts:
        if part == "chat_title":
            parts.append(chat_title or "unknown_chat")
        elif part == "media_type":
            parts.append(media_type)
        else:
            parts.append(date_values[part])

    stem = media_name_stem(media_type, message, file_name)
    caption = message_caption(message) or stem
    extension = media_extension(media_type, message, file_name)
    rendered = filename_template.format(
        message_id=message.id,
        file_name=stem,
        caption=caption,
        media_type=media_type,
        date=message_date.strftime("%Y%m%d_%H%M%S"),
    )
    rendered = sanitize_component(
        rendered,
        fallback=f"{message.id}",
        max_bytes=MAX_FILENAME_BYTES - len(extension.encode("utf-8")),
    )
    return safe_destination(root, parts, f"{rendered}{extension}")


def ensure_bot_folder_parts(folder_parts: list[str]) -> list[str]:
    """Guarantee date-based folders for files received by the Bot."""

    parts = list(dict.fromkeys(folder_parts))
    for required in ("chat_title", "year", "month"):
        if required in parts:
            continue
        if required == "chat_title":
            parts.insert(0, required)
            continue
        insert_at = parts.index("chat_title") + 1
        if required == "month" and "year" in parts:
            insert_at = max(insert_at, parts.index("year") + 1)
        parts.insert(insert_at, required)
    return parts


def build_group_destination(
    root: Path,
    chat_title: str,
    media_type: str,
    message: Any,
    file_name: str | None,
) -> Path:
    extension = media_extension(media_type, message, file_name)
    stem = media_name_stem(media_type, message, file_name)
    clean_name = f"{stem}{extension}"
    return safe_destination(root, [chat_title or "unknown_chat"], clean_name)


class DownloaderService:
    def __init__(
        self,
        database: Database,
        settings: SettingsService,
        telegram: TelegramManager,
    ):
        self.database = database
        self.settings = settings
        self.telegram = telegram
        self.state = "stopped"
        self.last_error: str | None = None
        self.current_chat: str | None = None
        self.next_scan_at: float | None = None
        self._schedule_event = asyncio.Event()
        self._manual_scan_requested = False
        self._next_check_override = self._load_next_check_override()
        self._task: asyncio.Task[None] | None = None
        self._active: dict[int, dict[str, Any]] = {}
        self._active_tasks: dict[int, asyncio.Task[Any]] = {}
        self._active_lock = asyncio.Lock()
        self._concurrency_condition = asyncio.Condition()
        self._download_slots_in_use = 0
        self._priority_download_waiters = 0
        self._direct_tasks: set[asyncio.Task[None]] = set()
        self._thumbnail_cache_tasks: dict[tuple[str, int], asyncio.Task[None]] = {}
        self._library_revision = 0
        self._consecutive_terminal_failures = 0
        self._resource_cache: dict[str, Any] | None = None
        self._resource_cache_at = 0.0
        self.last_check_started_at: str | None = None
        self.last_check_finished_at: str | None = None
        self.last_check_channels = 0
        self.last_check_new_tasks = 0
        self._duplicate_lock = asyncio.Lock()
        self._active_unique_claims: dict[str, asyncio.Future[None]] = {}
        self._transfer_gate = AdaptiveTransferGate(
            self._configured_concurrency_limit,
            initial_concurrency=1,
        )
        self._resume_client_resolver: Any | None = None

    @property
    def library_revision(self) -> int:
        return self._library_revision

    def _configured_check_interval(self) -> float:
        getter = getattr(self.settings, "channel_check_interval_seconds", None)
        if not callable(getter):
            return AUTO_SCAN_INTERVAL_SECONDS
        try:
            return max(10.0, float(getter()))
        except (TypeError, ValueError):
            return AUTO_SCAN_INTERVAL_SECONDS

    def _load_next_check_override(self) -> float | None:
        getter = getattr(self.settings, "next_channel_check_at", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        if value is None:
            return None
        try:
            return float(value.timestamp())
        except (AttributeError, TypeError, ValueError):
            return None

    def _clear_next_check_override(self, *, persist: bool = True) -> None:
        self._next_check_override = None
        if persist:
            setter = getattr(self.settings, "set_next_channel_check_at", None)
            if callable(setter):
                setter(None)

    def _next_check_target(self) -> float:
        if self._next_check_override is not None:
            return self._next_check_override
        now = time.time()
        target = now + self._configured_check_interval()
        pending_loader = getattr(self.database, "pending_downloads", None)
        if not callable(pending_loader):
            return target
        try:
            pending = pending_loader(500)
        except TypeError:
            pending = pending_loader()
        for record in pending:
            retry_at = self._record_datetime(record.get("next_retry_at"))
            if retry_at is not None:
                target = min(target, max(now, retry_at.timestamp()))
        return target

    def request_scan_now(self) -> None:
        """Wake the monitor so a manually queued retry is processed immediately."""

        self._manual_scan_requested = True
        self._schedule_event.set()

    def set_resume_client_resolver(self, resolver: Any | None) -> None:
        """Register clients for hidden sources such as the Bot inbox."""

        self._resume_client_resolver = resolver if callable(resolver) else None

    def _resume_client_for(self, chat_ref: str) -> Any | None:
        resolver = self._resume_client_resolver
        if not callable(resolver):
            return None
        try:
            return resolver(chat_ref)
        except Exception:
            logger.exception("Unable to resolve a resume client for %s", chat_ref)
            return None

    def update_channel_check_schedule(
        self,
        *,
        scheduled_at: datetime | None = None,
        interval_seconds: int | None = None,
        update_scheduled_at: bool = False,
    ) -> dict[str, Any]:
        if interval_seconds is not None:
            setter = getattr(self.settings, "set_channel_check_interval_seconds", None)
            if callable(setter):
                setter(int(interval_seconds))
        if update_scheduled_at:
            setter = getattr(self.settings, "set_next_channel_check_at", None)
            if callable(setter):
                setter(scheduled_at)
            self._next_check_override = (
                scheduled_at.timestamp() if scheduled_at is not None else None
            )
            if self.state in {"monitoring", "paused"}:
                self.next_scan_at = self._next_check_override
        self._schedule_event.set()
        return self.snapshot()

    async def _wait_for_next_check(self) -> None:
        """Wait until the configured absolute or interval-based check time."""

        while self.state in {"running", "monitoring", "paused"}:
            if self.state == "stopped":
                raise asyncio.CancelledError
            if self.state == "paused":
                await asyncio.sleep(0.25)
                continue
            target = self._next_check_target()
            self.next_scan_at = target
            delay = max(0.0, target - time.time())
            if delay <= 0:
                self.next_scan_at = None
                if self._manual_scan_requested:
                    self._manual_scan_requested = False
                    return
                if self._next_check_override is not None:
                    self._clear_next_check_override()
                return
            try:
                await asyncio.wait_for(
                    self._schedule_event.wait(),
                    timeout=min(delay, 0.5),
                )
            except TimeoutError:
                continue
            self._schedule_event.clear()
            if self._manual_scan_requested:
                self._manual_scan_requested = False
                self.next_scan_at = None
                return
        if self.state == "stopped":
            raise asyncio.CancelledError

    def _preferred_chat_id(self) -> int | None:
        getter = getattr(self.settings, "preferred_download_chat_id", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception:
            return None
        try:
            chat_id = int(value) if value is not None else 0
        except (TypeError, ValueError):
            return None
        return chat_id if chat_id > 0 else None

    def _enabled_chats_in_priority_order(self) -> list[dict[str, Any]]:
        chats = [chat for chat in self.database.list_chats() if chat["enabled"]]
        preferred = self._preferred_chat_id()
        if preferred is None:
            return chats
        return sorted(chats, key=lambda chat: int(chat["id"]) != preferred)

    @staticmethod
    def _queued_snapshot(item: dict[str, Any], now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(UTC)
        total = max(0, int(item.get("total_size") or 0))
        downloaded = max(0, int(item.get("downloaded_size") or 0))
        if total:
            downloaded = min(downloaded, total)
        retry_seconds = None
        retry_at = item.get("next_retry_at")
        if retry_at:
            try:
                parsed = datetime.fromisoformat(str(retry_at).replace("Z", "+00:00"))
                retry_seconds = round(max(0.0, (parsed - now).total_seconds()), 1)
            except (TypeError, ValueError):
                retry_seconds = None
        status = (
            "retrying"
            if retry_seconds is not None and retry_seconds > 0
            else "queued"
        )
        return {
            "record_id": int(item["id"]),
            "chat": str(item.get("chat_title") or "未知频道"),
            "chat_id": int(item.get("chat_id") or 0),
            "message_id": int(item.get("message_id") or 0),
            "file_name": str(item.get("file_name") or ""),
            "media_type": str(item.get("media_type") or "document"),
            "downloaded": downloaded,
            "total": total,
            "remaining": max(0, total - downloaded),
            "percent": round(downloaded / total * 100, 1) if total else 0.0,
            "speed": 0.0,
            "eta_seconds": None,
            "status": status,
            "attempt": max(0, int(item.get("attempt_count") or 0)),
            "max_attempts": DOWNLOAD_MAX_ATTEMPTS,
            "retry_at": retry_at,
            "retry_seconds": retry_seconds,
            "waiting_seconds": retry_seconds,
            "error": item.get("error"),
        }

    def _download_record_total(self) -> int:
        counter = getattr(self.database, "download_counts", None)
        if not callable(counter):
            return 0
        return sum(int(value or 0) for value in counter().values())

    @staticmethod
    def _active_snapshot(item: dict[str, Any], now: float | None = None) -> dict[str, Any]:
        now = time.monotonic() if now is None else now
        item = dict(item)
        total = max(0, int(item.get("total") or 0))
        downloaded = max(0, int(item.get("downloaded") or 0))
        if total:
            downloaded = min(downloaded, total)
        speed = max(0.0, float(item.get("speed") or 0))
        sample_at = float(item.get("last_sample_at") or now)
        if now - sample_at > 3:
            speed = 0.0
        if item.get("status") == "retrying":
            retry_at = float(item.get("retry_at") or now)
            item["status"] = "retrying"
            item["retry_seconds"] = round(max(0.0, retry_at - now), 1)
            item["waiting_seconds"] = item["retry_seconds"]
        elif not bool(item.get("slot_acquired", True)):
            elapsed = max(0.0, now - sample_at)
            item["status"] = "queued"
            item["retry_seconds"] = None
            item["waiting_seconds"] = round(elapsed)
        else:
            waiting = now - sample_at >= 3 and (
                total <= 0 or downloaded < total
            )
            if waiting:
                item["status"] = "waiting"
                item["waiting_seconds"] = round(now - sample_at)
            else:
                item["status"] = "downloading"
        remaining = max(0, total - downloaded)
        item.update(
            {
                "percent": round(downloaded / total * 100, 1) if total else 0.0,
                "speed": round(speed, 1),
                "remaining": remaining,
                "eta_seconds": (
                    round(remaining / speed) if speed > 0 and remaining else None
                ),
            }
        )
        return item

    def _resource_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        if (
            self._resource_cache is not None
            and now - self._resource_cache_at < RESOURCE_SNAPSHOT_TTL_SECONDS
        ):
            return dict(self._resource_cache)
        download_dir = self.settings.download_dir()
        resource: dict[str, Any] = {
            "download_dir": str(download_dir),
            "disk_total": 0,
            "disk_used": 0,
            "disk_free": 0,
            "disk_percent": 0.0,
        }
        try:
            usage = shutil.disk_usage(download_dir)
        except OSError:
            return resource
        resource.update(
            {
                "disk_total": usage.total,
                "disk_used": usage.used,
                "disk_free": usage.free,
                "disk_percent": round(usage.used / usage.total * 100, 1)
                if usage.total
                else 0.0,
            }
        )
        self._resource_cache = dict(resource)
        self._resource_cache_at = now
        return resource

    def snapshot(self) -> dict[str, Any]:
        chats = self.database.list_chats()
        preferred_chat_id = self._preferred_chat_id()
        counter = getattr(self.database, "download_counts", None)
        counts = counter() if callable(counter) else {}
        traffic_counter = getattr(self.database, "download_traffic_bytes", None)
        total_traffic = int(traffic_counter() or 0) if callable(traffic_counter) else 0
        duplicate_counter = getattr(self.database, "duplicate_download_count", None)
        duplicate_count = (
            int(duplicate_counter() or 0) if callable(duplicate_counter) else 0
        )
        now = time.monotonic()
        transferring: list[dict[str, Any]] = []
        queue: list[dict[str, Any]] = []
        active_items = [self._active_snapshot(item, now) for item in self._active.values()]
        active_ids = {
            int(item["record_id"])
            for item in active_items
            if item.get("record_id")
        }
        for item in active_items:
            if item.get("status") in {"queued", "retrying"}:
                queue.append(item)
            else:
                transferring.append(item)
        pending_loader = getattr(self.database, "pending_downloads", None)
        pending = pending_loader(500) if callable(pending_loader) else []
        for record in pending:
            record_id = int(record.get("id") or 0)
            if record_id <= 0 or record_id in active_ids:
                continue
            queue.append(self._queued_snapshot(record))
            active_ids.add(record_id)
        # Preserve the legacy combined list for API consumers while the Web UI
        # uses the explicit transferring and queue collections below.
        active = [*transferring, *queue]
        all_pending = active
        total_downloaded = sum(int(item.get("downloaded") or 0) for item in all_pending)
        total_size = sum(int(item.get("total") or 0) for item in all_pending)
        total_speed = sum(float(item.get("speed") or 0) for item in all_pending)
        remaining = sum(int(item.get("remaining") or 0) for item in all_pending)
        terminal_count = sum(
            int(counts.get(status, 0))
            for status in ("completed", "skipped", "failed")
        )
        return {
            "state": self.state,
            "library_revision": self._library_revision,
            "current_chat": self.current_chat,
            "last_error": self.last_error,
            "last_check_started_at": self.last_check_started_at,
            "last_check_finished_at": self.last_check_finished_at,
            "last_check_channels": self.last_check_channels,
            "last_check_new_tasks": self.last_check_new_tasks,
            "next_scan_at": self.next_scan_at,
            "auto_scan_interval": self._configured_check_interval(),
            "next_check_scheduled_at": (
                datetime.fromtimestamp(
                    self._next_check_override, tz=UTC
                ).isoformat().replace("+00:00", "Z")
                if self._next_check_override is not None
                else None
            ),
            "preferred_chat_id": preferred_chat_id,
            "transferring": transferring,
            "queue": queue,
            "active": active,
            "chats": chats,
            "summary": {
                "active_count": len(transferring),
                "queued_count": len(queue),
                "pending_count": len(active),
                "configured_count": len(chats),
                "enabled_count": sum(bool(chat.get("enabled")) for chat in chats),
                "total_speed": round(total_speed, 1),
                "total_downloaded": total_downloaded,
                "total_traffic": total_traffic,
                "total_size": total_size,
                "remaining": remaining,
                "percent": round(total_downloaded / total_size * 100, 1)
                if total_size
                else 0.0,
                "eta_seconds": (
                    round(remaining / total_speed)
                    if total_speed > 0 and remaining
                    else None
                ),
                "completed_count": int(counts.get("completed", 0)),
                "skipped_count": int(counts.get("skipped", 0)),
                "failed_count": int(counts.get("failed", 0)),
                "retry_wait_count": int(counts.get("retry_wait", 0)),
                "duplicate_count": duplicate_count,
                "terminal_count": terminal_count,
            },
            "resource": self._resource_snapshot(),
        }

    def history_page(
        self,
        page: int = 1,
        page_size: int = 10,
        status_filter: str = "all",
    ) -> dict[str, Any]:
        page_size = max(1, min(int(page_size), 50))
        aliases = {"success": "completed", "duplicate": "duplicates"}
        status_filter = aliases.get(status_filter, status_filter)
        if status_filter not in {
            "all",
            "completed",
            "skipped",
            "duplicates",
            "failed",
        }:
            status_filter = "all"
        statuses = {
            "completed": ("completed",),
            "skipped": ("skipped",),
            "duplicates": ("skipped",),
            "failed": ("failed", "retry_wait"),
        }.get(status_filter)
        duplicate_only = {
            "skipped": False,
            "duplicates": True,
        }.get(status_filter)
        total = self.database.count_downloads(
            terminal_only=False,
            statuses=statuses,
            duplicate_only=duplicate_only,
        )
        pages = max(1, (total + page_size - 1) // page_size)
        page = max(1, min(int(page), pages))
        items = self.database.recent_downloads(
            page_size,
            offset=(page - 1) * page_size,
            terminal_only=False,
            statuses=statuses,
            duplicate_only=duplicate_only,
        )
        counter = getattr(self.database, "download_counts", None)
        counts = counter() if callable(counter) else {}
        duplicate_counter = getattr(self.database, "duplicate_download_count", None)
        duplicate_count = (
            int(duplicate_counter() or 0) if callable(duplicate_counter) else 0
        )
        completed_count = int(counts.get("completed", 0))
        skipped_count = max(0, int(counts.get("skipped", 0)) - duplicate_count)
        failed_count = int(counts.get("failed", 0)) + int(
            counts.get("retry_wait", 0)
        )
        for item in items:
            item["available"] = self._is_local_file_available(item)
        return {
            "items": items,
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": pages,
            "status": status_filter,
            "counts": {
                "all": sum(
                    int(counts.get(status, 0))
                    for status in (
                        "downloading",
                        "retry_wait",
                        "completed",
                        "skipped",
                        "failed",
                    )
                ),
                "completed": completed_count,
                "skipped": skipped_count,
                "duplicates": duplicate_count,
                "failed": failed_count,
            },
        }

    def _local_file_path(self, record: dict[str, Any]) -> Path | None:
        raw_path = str(record.get("file_name") or "").strip()
        if not raw_path:
            return None
        root = self.settings.download_dir().resolve()
        path = Path(raw_path).resolve()
        try:
            path.relative_to(root)
        except ValueError:
            return None
        return path

    def _is_local_file_available(self, record: dict[str, Any]) -> bool:
        path = self._local_file_path(record)
        return bool(path and path.is_file())

    def _finished_download_for_message(
        self, chat_id: int, message_id: int
    ) -> dict[str, Any] | None:
        """Return a terminal history record even when its local file was deleted."""

        getter = getattr(self.database, "get_download_by_message", None)
        if not callable(getter):
            return None
        record = getter(int(chat_id), int(message_id))
        if record is not None and record.get("status") in {"completed", "skipped"}:
            return record
        return None

    def _duplicate_source(self, record: dict[str, Any]) -> dict[str, Any] | None:
        """Resolve a historical record to its durable duplicate identity."""

        if self._is_local_file_available(record):
            return record
        duplicate_of_id = record.get("duplicate_of_id")
        getter = getattr(self.database, "get_download", None)
        if duplicate_of_id and callable(getter):
            source = getter(int(duplicate_of_id))
            if source is not None and source.get("status") in {"completed", "skipped"}:
                return source
        if record.get("status") in {"completed", "skipped"}:
            # Fingerprints remain authoritative after a user deletes the local
            # file. Otherwise the next scan/download would recreate the same
            # file and defeat duplicate detection.
            return record
        return None

    async def _find_duplicate(
        self,
        *,
        media_unique: str = "",
        total_size: int | None = None,
        content_hash: str | None = None,
        exclude_id: int,
    ) -> dict[str, Any] | None:
        """Find a historical download with the same Telegram ID or content hash."""

        finder = getattr(self.database, "completed_downloads_matching", None)
        if not callable(finder):
            return None
        if media_unique:
            unique_matches = finder(
                media_unique_id=media_unique,
                exclude_id=exclude_id,
                limit=50,
                include_duplicates=True,
            )
            for candidate in unique_matches:
                source = self._duplicate_source(candidate)
                if source is not None:
                    return source

        if not content_hash or not total_size or total_size <= 0:
            return None
        hash_matches = finder(
            content_hash=content_hash,
            total_size=total_size,
            exclude_id=exclude_id,
            limit=50,
            include_duplicates=True,
        )
        for candidate in hash_matches:
            source = self._duplicate_source(candidate)
            if source is not None:
                return source

        size_matches = finder(
            total_size=total_size,
            exclude_id=exclude_id,
            limit=500,
            include_duplicates=True,
        )
        for candidate in size_matches:
            source = self._duplicate_source(candidate)
            if source is None:
                continue
            candidate_hash = str(source.get("content_hash") or "")
            if not candidate_hash:
                path = self._local_file_path(source)
                if path is None:
                    continue
                try:
                    candidate_hash = await asyncio.to_thread(file_sha256, path)
                except OSError:
                    continue
                self.database.update_download(
                    int(source["id"]), content_hash=candidate_hash
                )
            if candidate_hash == content_hash:
                return source
        return None

    def _mark_duplicate(
        self,
        *,
        record_id: int,
        destination: Path,
        duplicate: dict[str, Any],
        media_unique: str,
        content_hash: str | None,
        downloaded_size: int,
    ) -> None:
        duplicate_id = int(duplicate["id"])
        duplicate_name = Path(str(duplicate.get("file_name") or "")).name
        duplicate_channel = str(duplicate.get("chat_title") or "未知频道")
        message = (
            f"检测到重复文件，已跳过：与记录 #{duplicate_id} 内容相同"
            f"（{duplicate_channel} / {duplicate_name}）"
        )
        self.database.update_download(
            record_id,
            status="skipped",
            downloaded_size=downloaded_size,
            file_name=str(destination),
            error=message,
            error_code="Duplicate",
            next_retry_at=None,
            media_unique_id=media_unique or None,
            content_hash=content_hash,
            duplicate_of_id=duplicate_id,
        )
        self._record_terminal_success()

    @staticmethod
    def _format_size(value: int) -> str:
        size = max(0, int(value or 0))
        units = ("B", "KB", "MB", "GB", "TB")
        index = 0
        amount = float(size)
        while amount >= 1024 and index < len(units) - 1:
            amount /= 1024
            index += 1
        if index == 0:
            return f"{amount:.0f} {units[index]}"
        return f"{amount:.1f} {units[index]}"

    def downloaded_video_library(
        self,
        page: int = 1,
        page_size: int = LIBRARY_PAGE_SIZE,
        chat_id: int | None = None,
    ) -> dict[str, Any]:
        """Return a paged, local-only video library and every configured channel."""

        page_size = max(1, min(int(page_size), 100))
        rows = self.database.recent_downloads(
            LIBRARY_MAX_RECORDS,
            terminal_only=True,
            statuses=("completed", "skipped"),
            media_types=("video", "video_note", "animation"),
        )
        groups: dict[int, dict[str, Any]] = {}
        videos: list[dict[str, Any]] = []
        for row in rows:
            path = self._local_file_path(row)
            if path is None or not path.is_file():
                continue
            chat_id_value = int(row["chat_id"])
            group = groups.get(chat_id_value)
            if group is None:
                group = {
                    "chat_id": chat_id_value,
                    "chat_title": str(row.get("chat_title") or "未知频道"),
                    "videos": [],
                    "count": 0,
                    "latest_at": "",
                }
                groups[chat_id_value] = group
            media_type = str(row.get("media_type") or "video")
            finished_at = str(
                row.get("finished_at") or row.get("started_at") or ""
            )
            try:
                file_size = int(
                    row.get("downloaded_size")
                    or row.get("total_size")
                    or path.stat().st_size
                )
            except OSError:
                file_size = int(
                    row.get("downloaded_size") or row.get("total_size") or 0
                )
            video = {
                "id": int(row["id"]),
                "chat_id": chat_id_value,
                "chat_title": group["chat_title"],
                "message_id": int(row["message_id"]),
                "title": path.stem,
                "file_name": path.name,
                "extension": path.suffix.lstrip(".").upper() or "VIDEO",
                "media_type": media_type,
                "size": file_size,
                "size_label": self._format_size(file_size),
                "finished_at": finished_at,
                "finished_label": finished_at.replace("T", " ")[:16],
                "thumbnail_url": f"/api/downloads/{int(row['id'])}/thumbnail?cached=1",
            }
            group["videos"].append(video)
            group["latest_at"] = max(str(group["latest_at"]), finished_at)
            videos.append(video)

        list_chats = getattr(self.database, "list_chats", None)
        if callable(list_chats):
            for chat in list_chats():
                chat_id_value = int(chat["id"])
                if chat_id_value in groups:
                    if not groups[chat_id_value].get("chat_title"):
                        groups[chat_id_value]["chat_title"] = str(
                            chat.get("title") or "未知频道"
                        )
                    continue
                groups[chat_id_value] = {
                    "chat_id": chat_id_value,
                    "chat_title": str(chat.get("title") or "未知频道"),
                    "videos": [],
                    "count": 0,
                    "latest_at": "",
                }

        for group in groups.values():
            group["count"] = len(group["videos"])
            group["videos"].sort(
                key=lambda item: (item["finished_at"], item["id"]), reverse=True
            )
        videos.sort(key=lambda item: (item["finished_at"], item["id"]), reverse=True)
        grouped = sorted(
            groups.values(),
            key=lambda group: (
                int(group["count"] > 0),
                str(group.get("latest_at") or ""),
                str(group.get("chat_title") or ""),
            ),
            reverse=True,
        )

        selected_chat_id = int(chat_id) if chat_id is not None else None
        if selected_chat_id is not None and selected_chat_id not in groups:
            selected_chat_id = None
        filtered = (
            [video for video in videos if video["chat_id"] == selected_chat_id]
            if selected_chat_id is not None
            else videos
        )
        pages = max(1, (len(filtered) + page_size - 1) // page_size)
        page = max(1, min(int(page), pages))
        offset = (page - 1) * page_size
        return {
            "groups": grouped,
            "videos": filtered[offset : offset + page_size],
            "total": len(videos),
            "filtered_total": len(filtered),
            "channel_count": len(grouped),
            "page": page,
            "pages": pages,
            "page_size": page_size,
            "selected_chat_id": selected_chat_id,
            "previous_page": max(1, page - 1),
            "next_page": min(pages, page + 1),
        }

    def downloaded_video_groups(self, limit: int = 500) -> dict[str, Any]:
        """Compatibility wrapper for callers that need the unpaged group view."""

        library = self.downloaded_video_library(
            page=1,
            page_size=max(1, min(int(limit), LIBRARY_MAX_RECORDS)),
        )
        return {
            "groups": library["groups"],
            "channel_count": library["channel_count"],
            "total": library["total"],
        }

    def _has_download_activity(self) -> bool:
        return bool(
            (self._task is not None and not self._task.done())
            or any(not task.done() for task in self._active_tasks.values())
            or any(not task.done() for task in self._direct_tasks)
        )

    async def _cancel_download_activity(self) -> None:
        """Cancel monitor, channel, and direct downloads as one control action."""

        current = asyncio.current_task()
        tasks = {
            task
            for task in (
                self._task,
                *self._active_tasks.values(),
                *self._direct_tasks,
            )
            if task is not None and task is not current and not task.done()
        }
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def start(self) -> dict[str, Any]:
        if self._task and not self._task.done():
            if self.state in {"paused", "stopped"}:
                self.state = "running"
            return self.snapshot()
        if not self.settings.telegram_connected:
            raise ValueError("请先完成 Telegram 登录")
        chats = self._enabled_chats_in_priority_order()
        if not chats:
            raise ValueError("请至少添加一个启用的下载频道")
        self.state = "running"
        self.last_error = None
        self.next_scan_at = None
        self._schedule_event.clear()
        self._manual_scan_requested = False
        self._next_check_override = self._load_next_check_override()
        if (
            self._next_check_override is not None
            and self._next_check_override <= time.time()
        ):
            self._clear_next_check_override()
        self._consecutive_terminal_failures = 0
        self._task = asyncio.create_task(self._run(), name="telegram-downloader")
        return self.snapshot()

    async def pause(self) -> dict[str, Any]:
        if (
            self.state in {"running", "monitoring", "paused"}
            or self._has_download_activity()
        ):
            self.state = "paused"
            self.current_chat = None
            self.next_scan_at = None
            await self._cancel_download_activity()
        return self.snapshot()

    async def resume(self) -> dict[str, Any]:
        if self.state == "paused" and self._task and not self._task.done():
            self.state = "running"
            return self.snapshot()
        if self.state != "running":
            return await self.start()
        return self.snapshot()

    async def retry_failed(self, limit: int = 100) -> dict[str, Any]:
        if not self.settings.telegram_connected:
            raise ValueError("请先完成 Telegram 登录")
        if not self._enabled_chats_in_priority_order():
            raise ValueError("请至少添加一个启用的下载频道")
        requeue = getattr(self.database, "requeue_failed_downloads", None)
        requeued = requeue(limit) if callable(requeue) else 0
        if not requeued:
            result = self.snapshot()
            result["requeued"] = 0
            return result
        self.request_scan_now()
        logger.info("已重新排队 %s 个失败下载任务，并立即唤醒频道检查", requeued)
        if self._task and not self._task.done():
            if self.state == "paused":
                self.state = "running"
            result = self.snapshot()
            result["requeued"] = requeued
            return result
        result = await self.start()
        result["requeued"] = requeued
        return result

    async def check_now(self) -> dict[str, Any]:
        """Wake automatic channel monitoring immediately."""

        if not self.settings.telegram_connected:
            raise ValueError("请先完成 Telegram 登录")
        if not self._enabled_chats_in_priority_order():
            raise ValueError("请至少添加一个启用的下载频道")
        if self._task and not self._task.done():
            if self.state == "paused":
                self.state = "running"
            self.request_scan_now()
            result = self.snapshot()
        else:
            result = await self.start()
        result["check_requested"] = True
        logger.info("已请求立即检查频道更新")
        return result

    async def retry_download(self, download_id: int) -> dict[str, Any]:
        if not self.settings.telegram_connected:
            raise ValueError("请先完成 Telegram 登录")
        requeue = getattr(self.database, "requeue_download", None)
        if not callable(requeue) or not requeue(int(download_id)):
            raise ValueError("该下载记录当前不可重试")
        self.request_scan_now()
        logger.info("下载记录 #%s 已重新加入队列，并立即唤醒频道检查", download_id)
        if self._task and not self._task.done():
            if self.state == "paused":
                self.state = "running"
            result = self.snapshot()
            result["requeued"] = 1
            return result
        result = await self.start()
        result["requeued"] = 1
        return result

    async def remove_download(self, download_id: int) -> dict[str, Any] | None:
        """Delete a queue item, cancel it, and prevent future scanning."""

        remover = getattr(self.database, "delete_download_and_exclude", None)
        if not callable(remover):
            return None
        record = remover(int(download_id))
        if record is None:
            return None
        task = self._active_tasks.pop(int(download_id), None)
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
        async with self._active_lock:
            self._active.pop(int(download_id), None)
        return record

    async def stop(self) -> dict[str, Any]:
        self.state = "stopped"
        self.current_chat = None
        self.next_scan_at = None
        await self._cancel_download_activity()
        return self.snapshot()

    async def close(self) -> None:
        for task in list(self._thumbnail_cache_tasks.values()):
            task.cancel()
        if self._thumbnail_cache_tasks:
            await asyncio.gather(
                *self._thumbnail_cache_tasks.values(),
                return_exceptions=True,
            )
        for task in list(self._direct_tasks):
            task.cancel()
        if self._direct_tasks:
            await asyncio.gather(*self._direct_tasks, return_exceptions=True)
        await self.stop()

    async def refresh_concurrency_limit(self) -> None:
        limit = self._configured_concurrency_limit()
        update_transmissions = getattr(
            self.telegram, "set_max_concurrent_transmissions", None
        )
        if callable(update_transmissions):
            update_transmissions(limit)
        await self._transfer_gate.set_limit(limit)
        async with self._concurrency_condition:
            self._concurrency_condition.notify_all()

    @asynccontextmanager
    async def _claim_unique_transfer(self, media_unique: str):
        """Serialize identical Telegram files so only the first one downloads."""

        if not media_unique:
            yield
            return
        loop = asyncio.get_running_loop()
        claim: asyncio.Future[None] | None = None
        while claim is None:
            async with self._duplicate_lock:
                existing = self._active_unique_claims.get(media_unique)
                if existing is None:
                    claim = loop.create_future()
                    self._active_unique_claims[media_unique] = claim
                else:
                    wait_for = existing
            if claim is None:
                await wait_for
        try:
            yield
        finally:
            async with self._duplicate_lock:
                if self._active_unique_claims.get(media_unique) is claim:
                    self._active_unique_claims.pop(media_unique, None)
                if not claim.done():
                    claim.set_result(None)

    @asynccontextmanager
    async def _download_slot(self, *, priority: bool = False):
        limit = self._configured_concurrency_limit()
        async with self._concurrency_condition:
            if priority:
                self._priority_download_waiters += 1
                self._concurrency_condition.notify_all()
            try:
                while True:
                    limit = self._configured_concurrency_limit()
                    higher_priority_waiting = (
                        not priority and self._priority_download_waiters > 0
                    )
                    if (
                        self._download_slots_in_use < limit
                        and not higher_priority_waiting
                    ):
                        break
                    await self._concurrency_condition.wait()
                self._download_slots_in_use += 1
            finally:
                if priority:
                    self._priority_download_waiters = max(
                        0, self._priority_download_waiters - 1
                    )
                    self._concurrency_condition.notify_all()
        try:
            yield
        finally:
            async with self._concurrency_condition:
                self._download_slots_in_use = max(0, self._download_slots_in_use - 1)
                self._concurrency_condition.notify_all()

    def _configured_concurrency_limit(self) -> int:
        getter = getattr(self.settings, "max_concurrent_downloads", None)
        value = getter() if callable(getter) else 1
        return max(1, min(int(value), 10))

    def _record_terminal_failure(
        self, error: str, *, count_toward_circuit: bool = True
    ) -> None:
        if not count_toward_circuit:
            logger.warning(
                "Media-specific no-progress failure did not trip the circuit breaker: %s",
                error,
            )
            return
        self._consecutive_terminal_failures += 1
        if (
            self._consecutive_terminal_failures
            < CIRCUIT_BREAKER_FAILURE_THRESHOLD
        ):
            return
        self.state = "paused"
        self.last_error = (
            "连续 "
            f"{self._consecutive_terminal_failures} 个下载任务失败，已自动暂停，"
            f"避免继续产生错误记录。最近错误：{error}"
        )
        logger.error(self.last_error)

    def _record_terminal_success(self) -> None:
        self._consecutive_terminal_failures = 0

    async def _run_download_tasks(
        self, tasks: list[asyncio.Task[bool]]
    ) -> bool:
        """Run a bounded batch to completion without isolating user removals."""

        if not tasks:
            return True
        results = await asyncio.gather(*tasks, return_exceptions=True)
        succeeded = True
        for result in results:
            if isinstance(result, asyncio.CancelledError):
                # remove_download() cancels one active item on purpose. Treat
                # that as a completed user action instead of tearing down the
                # whole monitor task or failing the rest of the batch.
                logger.info("Download task cancelled by user")
                continue
            if isinstance(result, Exception):
                logger.error(
                    "Download task raised unexpectedly",
                    exc_info=(type(result), result, result.__traceback__),
                )
                succeeded = False
            elif not bool(result):
                succeeded = False
        return succeeded

    async def _run(self) -> None:
        """Continuously scan enabled channels, then idle until the next scan."""

        auto_retry_performed = False
        try:
            while self.state == "running":
                chats = self._enabled_chats_in_priority_order()
                if not chats:
                    raise ValueError("请至少添加一个启用的下载频道")
                self.last_check_started_at = datetime.now(UTC).isoformat().replace(
                    "+00:00", "Z"
                )
                self.last_check_finished_at = None
                self.last_check_new_tasks = 0
                records_before = self._download_record_total()
                self.current_chat = "恢复下载队列"
                await self._resume_pending_downloads()
                if self.state != "running":
                    break
                self.current_chat = None
                await self._download_chats(chats, retry=False)
                records_after = self._download_record_total()
                self.last_check_finished_at = datetime.now(UTC).isoformat().replace(
                    "+00:00", "Z"
                )
                self.last_check_channels = len(chats)
                self.last_check_new_tasks = max(0, records_after - records_before)
                logger.info(
                    "频道检查完成：扫描 %s 个来源，新增 %s 条任务",
                    self.last_check_channels,
                    self.last_check_new_tasks,
                )
                if self.state != "running":
                    break

                requeue = getattr(self.database, "requeue_failed_downloads", None)
                if not auto_retry_performed and callable(requeue):
                    auto_retry_performed = True
                    try:
                        requeued = int(
                            requeue(
                                AUTO_RETRY_FAILED_LIMIT,
                                require_progress=True,
                                max_attempts=DOWNLOAD_MAX_ATTEMPTS,
                            )
                            or 0
                        )
                    except TypeError:
                        # Compatibility for lightweight database doubles.
                        requeued = int(requeue(AUTO_RETRY_FAILED_LIMIT) or 0)
                    if requeued:
                        self.current_chat = "失败资源重试"
                        await self._resume_pending_downloads()
                if self.state != "running":
                    break

                self.current_chat = None
                self.state = "monitoring"
                await self._wait_for_next_check()
                if self.state == "monitoring":
                    self.state = "running"
                if self.state != "running":
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Downloader stopped with an error")
            self.last_error = str(exc)
            self.state = "error"
        finally:
            self.current_chat = None
            self.next_scan_at = None

    async def _download_chats(
        self,
        chats: list[dict[str, Any]],
        *,
        retry: bool,
    ) -> None:
        """Scan channels concurrently so idle priority channels do not serialize the queue."""

        async def scan(chat: dict[str, Any]) -> None:
            await self._wait_if_paused()
            try:
                await self._download_chat(chat)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                phase = "重试" if retry else "扫描"
                self.last_error = (
                    f"频道“{chat.get('title') or chat.get('chat_ref')}”{phase}异常：{exc}"
                )
                logger.exception(
                    "Failed-resource retry scan failed; retrying next cycle"
                    if retry
                    else "Channel scan failed; retrying next cycle"
                )

        tasks = [
            asyncio.create_task(
                scan(chat),
                name=(
                    f"channel-retry-{chat.get('id')}"
                    if retry
                    else f"channel-scan-{chat.get('id')}"
                ),
            )
            for chat in chats
        ]
        if tasks:
            await asyncio.gather(*tasks)

    async def start_direct_download(
        self,
        dialog_id: str,
        message_id: int,
        chat_title: str = "",
    ) -> dict[str, Any]:
        client = await self.telegram.get_client()
        message = await client.get_messages(dialog_id, message_ids=message_id)
        if isinstance(message, list):
            message = message[0] if message else None
        if message is None:
            raise ValueError("消息不存在或已被删除")
        detected = detect_media(message)
        if detected is None:
            raise ValueError("该消息不包含可下载媒体")
        media_type, media = detected
        file_name = getattr(media, "file_name", None)
        resolved_title = (
            chat_title
            or getattr(getattr(message, "chat", None), "title", None)
            or getattr(getattr(message, "chat", None), "username", None)
            or str(dialog_id)
        )
        hidden_chat = self.database.ensure_download_chat(
            str(dialog_id), str(resolved_title)
        )
        destination = build_group_destination(
            self.settings.download_dir(),
            str(resolved_title),
            media_type,
            message,
            file_name,
        )
        existing = self._finished_download_for_message(
            int(hidden_chat["id"]), int(message_id)
        )
        if existing is not None:
            return {
                "ok": True,
                "status": "duplicate",
                "duplicate": True,
                "existing_download_id": int(existing["id"]),
                "message_id": message_id,
                "media_type": media_type,
                "chat_title": str(resolved_title),
                "file_name": destination.name,
                "relative_path": str(
                    destination.relative_to(self.settings.download_dir())
                ),
            }
        task = asyncio.create_task(
            self._run_direct_download(
                message=message,
                media=media,
                media_type=media_type,
                file_name=file_name,
                chat_id=int(hidden_chat["id"]),
                chat_title=str(resolved_title),
                destination=destination,
                client=client,
                chat_ref=dialog_id,
            ),
            name=f"telegram-direct-download-{message_id}",
        )
        self._direct_tasks.add(task)
        task.add_done_callback(self._direct_tasks.discard)
        return {
            "ok": True,
            "status": "queued",
            "message_id": message_id,
            "media_type": media_type,
            "chat_title": str(resolved_title),
            "file_name": destination.name,
            "relative_path": str(destination.relative_to(self.settings.download_dir())),
        }

    async def _run_direct_download(
        self,
        *,
        message: Any,
        media: Any,
        media_type: str,
        file_name: str | None,
        chat_id: int,
        chat_title: str,
        destination: Path,
        client: Any | None = None,
        chat_ref: int | str | None = None,
    ) -> None:
        try:
            await self._download_message(
                message=message,
                media=media,
                media_type=media_type,
                file_name=file_name,
                chat_id=chat_id,
                chat_title=chat_title,
                destination_override=destination,
                client_override=client,
                chat_ref=chat_ref,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Direct download failed")
            self.last_error = f"{chat_title} / {message.id}: {exc}"

    async def start_bot_download(
        self,
        message: Any,
        client: Any,
        chat_title: str = "Bot 收件箱",
    ) -> dict[str, Any]:
        detected = detect_media(message)
        if detected is None:
            raise ValueError("消息不包含可下载媒体")
        media_type, media = detected
        file_name = getattr(media, "file_name", None)
        hidden_chat = self.database.ensure_download_chat(
            f"bot:{getattr(message.chat, 'id', 'inbox')}", chat_title
        )
        folder_parts_getter = getattr(self.settings, "folder_parts", None)
        filename_template_getter = getattr(self.settings, "filename_template", None)
        folder_parts = ensure_bot_folder_parts(
            list(folder_parts_getter())
            if callable(folder_parts_getter)
            else list(DEFAULT_FOLDER_PARTS)
        )
        filename_template = (
            str(filename_template_getter())
            if callable(filename_template_getter)
            else DEFAULT_FILENAME_TEMPLATE
        )
        destination = build_destination(
            self.settings.download_dir(),
            folder_parts,
            filename_template,
            chat_title,
            media_type,
            message,
            file_name,
        )
        task = asyncio.create_task(
            self._run_direct_download(
                message=message,
                media=media,
                media_type=media_type,
                file_name=file_name,
                chat_id=int(hidden_chat["id"]),
                chat_title=chat_title,
                destination=destination,
                client=client,
                chat_ref=getattr(getattr(message, "chat", None), "id", None),
            ),
            name=f"telegram-bot-download-{getattr(message, 'id', 0)}",
        )
        self._direct_tasks.add(task)
        task.add_done_callback(self._direct_tasks.discard)
        return {
            "ok": True,
            "status": "queued",
            "message_id": getattr(message, "id", 0),
            "media_type": media_type,
            "file_name": destination.name,
        }

    async def _sleep_with_control(self, delay: float, respect_control: bool) -> None:
        if not respect_control:
            await asyncio.sleep(max(0.0, delay))
            return
        remaining = max(0.0, float(delay))
        while remaining > 0:
            if self.state == "stopped":
                raise asyncio.CancelledError
            if self.state == "paused":
                await asyncio.sleep(0.25)
                continue
            interval = min(0.25, remaining)
            await asyncio.sleep(interval)
            remaining -= interval

    async def _wait_if_paused(self) -> None:
        while self.state == "paused":
            await asyncio.sleep(0.5)
        if self.state == "stopped":
            raise asyncio.CancelledError

    @staticmethod
    def _record_datetime(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    def _pending_record_state(
        self,
        record: dict[str, Any],
        *,
        now: datetime | None = None,
    ) -> str:
        now = now or datetime.now(UTC)
        downloaded = max(0, int(record.get("downloaded_size") or 0))
        retry_requested = str(record.get("retry_requested_at") or "").strip()
        started_at = self._record_datetime(record.get("started_at"))
        if downloaded <= 0 and not retry_requested and started_at is not None:
            stale_before = now - timedelta(
                seconds=DOWNLOAD_ZERO_BYTE_RESUME_GRACE_SECONDS
            )
            if started_at < stale_before:
                return "stale"
        retry_at = self._record_datetime(record.get("next_retry_at"))
        if retry_at is not None and retry_at > now:
            return "waiting"
        return "ready"

    def _fail_pending_record(
        self,
        record: dict[str, Any],
        *,
        error: str,
        error_code: str,
    ) -> None:
        updater = getattr(self.database, "update_download", None)
        record_id = int(record.get("id") or 0)
        if record_id <= 0 or not callable(updater):
            return
        updater(
            record_id,
            status="failed",
            error=error,
            error_code=error_code,
            next_retry_at=None,
        )

    def _keep_pending_record_retryable(
        self,
        record: dict[str, Any],
        *,
        error: str,
        error_code: str,
    ) -> None:
        updater = getattr(self.database, "update_download", None)
        record_id = int(record.get("id") or 0)
        if record_id <= 0 or not callable(updater):
            return
        updater(
            record_id,
            status="retry_wait",
            error=error,
            error_code=error_code,
            next_retry_at=None,
        )

    async def _resume_pending_downloads(self) -> bool:
        """Resume every due queue record, including hidden Bot sources.

        The channel scan and the download queue are intentionally separate:
        disabled or hidden sources may still have unfinished records that must
        continue after a process restart.
        """

        loader = getattr(self.database, "pending_downloads", None)
        if not callable(loader):
            return True
        try:
            records = loader(500)
        except TypeError:
            records = loader()
        if not records:
            return True

        now = datetime.now(UTC)
        active_ids = set(self._active) | set(self._active_tasks)
        grouped: dict[int, list[dict[str, Any]]] = {}
        for record in records:
            record_id = int(record.get("id") or 0)
            if record_id <= 0 or record_id in active_ids:
                continue
            state = self._pending_record_state(record, now=now)
            if state == "stale":
                self._fail_pending_record(
                    record,
                    error=(
                        "任务超过 6 小时没有任何下载进度，已停止自动恢复；"
                        "可在下载记录中手动重试"
                    ),
                    error_code="StaleZeroByte",
                )
                logger.warning(
                    "Marked stale zero-byte queue record %s as failed", record_id
                )
                continue
            if state != "ready":
                continue
            chat_id = int(record.get("chat_id") or 0)
            if chat_id <= 0:
                self._fail_pending_record(
                    record,
                    error="下载记录缺少频道信息，无法恢复",
                    error_code="ChatMissing",
                )
                continue
            grouped.setdefault(chat_id, []).append(record)

        all_succeeded = True
        for chat_id, chat_records in grouped.items():
            await self._wait_if_paused()
            get_chat = getattr(self.database, "get_chat", None)
            chat = get_chat(chat_id) if callable(get_chat) else None
            if chat is None:
                for record in chat_records:
                    self._fail_pending_record(
                        record,
                        error="下载来源已不存在，无法恢复任务",
                        error_code="ChatMissing",
                    )
                all_succeeded = False
                continue

            raw_ref = str(chat.get("chat_ref") or "").strip()
            if not raw_ref:
                for record in chat_records:
                    self._fail_pending_record(
                        record,
                        error="下载来源缺少 Telegram 会话地址，无法恢复任务",
                        error_code="ChatReferenceMissing",
                    )
                all_succeeded = False
                continue

            client: Any | None = None
            effective_ref: int | str = raw_ref
            if raw_ref.startswith("bot:"):
                client = self._resume_client_for(raw_ref)
                bot_ref = raw_ref.split(":", 1)[1].strip()
                if re.fullmatch(r"-?\d+", bot_ref):
                    effective_ref = int(bot_ref)
                else:
                    effective_ref = bot_ref
                if client is None:
                    for record in chat_records:
                        self._keep_pending_record_retryable(
                            record,
                            error="Telegram Bot 尚未就绪，队列将在 Bot 启动后继续",
                            error_code="BotClientUnavailable",
                        )
                    all_succeeded = False
                    continue
            else:
                try:
                    client = await self.telegram.get_client()
                except Exception as exc:
                    for record in chat_records:
                        self._keep_pending_record_retryable(
                            record,
                            error=f"恢复下载失败：{exc}",
                            error_code=exc.__class__.__name__,
                        )
                    all_succeeded = False
                    continue
                if re.fullmatch(r"-?\d+", raw_ref):
                    effective_ref = int(raw_ref)

            title = str(chat.get("title") or chat_records[0].get("chat_title") or "")
            priority = chat_id == self._preferred_chat_id()
            try:
                resumed = await self._resume_download_records(
                    chat_records,
                    client=client,
                    chat_ref=effective_ref,
                    chat_title=title,
                    priority=priority,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Unable to resume pending queue for chat %s", chat_id)
                for record in chat_records:
                    self._keep_pending_record_retryable(
                        record,
                        error=f"恢复下载失败：{exc}",
                        error_code=exc.__class__.__name__,
                    )
                resumed = False
            if not resumed:
                all_succeeded = False
        return all_succeeded

    async def _resume_incomplete_downloads(
        self,
        *,
        client: Any,
        chat: dict[str, Any],
        chat_ref: int | str,
        chat_title: str,
        priority: bool = False,
    ) -> bool:
        resumable = getattr(self.database, "resumable_downloads", None)
        if not callable(resumable):
            return True
        try:
            records = resumable(
                chat["id"],
                zero_byte_max_age_seconds=DOWNLOAD_ZERO_BYTE_RESUME_GRACE_SECONDS,
            )
        except TypeError:
            # Compatibility for lightweight database doubles.
            records = resumable(chat["id"])
        return await self._resume_download_records(
            records,
            client=client,
            chat_ref=chat_ref,
            chat_title=chat_title,
            priority=priority,
        )

    async def _resume_download_records(
        self,
        records: list[dict[str, Any]],
        *,
        client: Any,
        chat_ref: int | str,
        chat_title: str,
        priority: bool = False,
    ) -> bool:
        if not records:
            return True
        all_succeeded = True
        root = self.settings.download_dir().resolve()
        now = datetime.now(UTC)
        for offset in range(0, len(records), DOWNLOAD_BATCH_SIZE):
            await self._wait_if_paused()
            tasks: list[asyncio.Task[bool]] = []
            for record in records[offset : offset + DOWNLOAD_BATCH_SIZE]:
                await self._wait_if_paused()
                record_id = int(record["id"])
                if record_id in self._active or record_id in self._active_tasks:
                    continue
                state = self._pending_record_state(record, now=now)
                if state == "stale":
                    self._fail_pending_record(
                        record,
                        error=(
                            "任务超过 6 小时没有任何下载进度，已停止自动恢复；"
                            "可在下载记录中手动重试"
                        ),
                        error_code="StaleZeroByte",
                    )
                    continue
                if state != "ready":
                    continue
                try:
                    destination = normalize_destination_path(
                        root,
                        record.get("file_name", ""),
                    )
                except (OSError, ValueError):
                    self.database.update_download(
                        record_id,
                        status="failed",
                        error="下载记录路径不在当前下载目录内，无法继续",
                        error_code="InvalidDownloadPath",
                    )
                    continue
                if str(destination) != str(record.get("file_name", "")):
                    self.database.update_download(
                        record_id,
                        file_name=str(destination),
                    )

                try:
                    message = await client.get_messages(
                        chat_ref, message_ids=int(record["message_id"])
                    )
                except Exception as exc:
                    logger.exception("Unable to reload message for resume")
                    self.database.update_download(
                        record_id,
                        status="retry_wait",
                        attempt_count=max(1, int(record.get("attempt_count") or 0)),
                        error=f"恢复下载失败：{exc}",
                        error_code=exc.__class__.__name__,
                        next_retry_at=None,
                    )
                    self.last_error = f"{chat_title}: 恢复下载失败：{exc}"
                    all_succeeded = False
                    continue
                if isinstance(message, list):
                    message = message[0] if message else None
                if message is None:
                    self.database.update_download(
                        record_id,
                        status="failed",
                        error="原 Telegram 消息不存在，无法继续下载",
                        error_code="MessageMissing",
                    )
                    continue

                detected = detect_media(message)
                if detected is None:
                    self.database.update_download(
                        record_id,
                        status="failed",
                        error="原 Telegram 消息已不包含可下载媒体",
                        error_code="MediaMissing",
                    )
                    continue

                media_type, media = detected
                tasks.append(
                    asyncio.create_task(
                        self._download_message(
                            message=message,
                            media=media,
                            media_type=media_type,
                            file_name=getattr(media, "file_name", None),
                            chat_id=int(record.get("chat_id") or 0),
                            chat_title=chat_title,
                            destination_override=destination,
                            client_override=client,
                            chat_ref=chat_ref,
                            previous_attempts=int(record.get("attempt_count") or 0),
                            respect_control=True,
                            download_priority=priority,
                        ),
                        name=f"resume-{record_id}",
                    )
                )
            if tasks and not await self._run_download_tasks(tasks):
                all_succeeded = False
        return all_succeeded

    async def _process_history_batch(
        self,
        *,
        batch: list[Any],
        chat: dict[str, Any],
        chat_ref: int | str,
        chat_title: str,
        date_from: Any,
        date_to: Any,
        media_types: set[str],
        file_formats: dict[str, list[str]],
        channel_filter: Any,
        client: Any | None = None,
        priority: bool = False,
    ) -> bool:
        tasks: list[asyncio.Task[bool]] = []
        for message in reversed(batch):
            await self._wait_if_paused()
            is_excluded = getattr(self.database, "is_download_excluded", None)
            if callable(is_excluded) and is_excluded(chat["id"], message.id):
                continue
            message_date = message.date
            if message_date is not None:
                if message_date.tzinfo is None:
                    message_date = message_date.replace(tzinfo=UTC)
                if date_from and message_date < date_from:
                    continue
                if date_to and message_date > date_to:
                    continue

            detected = detect_media(message)
            if detected is None:
                continue
            media_type, media = detected
            if media_type not in media_types:
                continue

            file_name = getattr(media, "file_name", None)
            extension = media_extension(media_type, media, file_name)
            if not format_is_allowed(media_type, extension, file_formats):
                continue
            filter_context = build_filter_context(
                message, media_type, media, file_name, extension
            )
            if not channel_filter.matches(filter_context):
                continue

            tasks.append(
                asyncio.create_task(
                    self._download_message(
                        message=message,
                        media=media,
                        media_type=media_type,
                        file_name=file_name,
                        chat_id=chat["id"],
                        chat_title=chat_title,
                        client_override=client,
                        chat_ref=chat_ref,
                        respect_control=True,
                        download_priority=priority,
                    ),
                    name=f"download-{chat['id']}-{message.id}",
                )
            )
        if not tasks:
            return True
        return await self._run_download_tasks(tasks)

    async def _download_chat(self, chat: dict[str, Any]) -> None:
        client = await self.telegram.get_client()
        chat_ref: int | str = chat["chat_ref"]
        if isinstance(chat_ref, str) and re.fullmatch(r"-?\d+", chat_ref):
            chat_ref = int(chat_ref)

        telegram_chat = await client.get_chat(chat_ref)
        title = (
            getattr(telegram_chat, "title", None)
            or getattr(telegram_chat, "username", None)
            or chat["title"]
            or str(chat_ref)
        )
        self.database.update_chat_metadata(chat["id"], title=str(title))
        self.current_chat = str(title)
        priority = int(chat["id"]) == self._preferred_chat_id()

        date_from = parse_date_bound(chat.get("date_from"))
        date_to = parse_date_bound(chat.get("date_to"), end_of_day=True)
        media_types = set(self.settings.media_types())
        file_formats = self.settings.file_formats()
        try:
            channel_filter = compile_download_filter(chat.get("download_filter"))
        except ValueError as exc:
            raise ValueError(f"频道“{title}”的下载规则无效: {exc}") from exc

        last_message_id = int(chat["last_message_id"])
        highest_message_id = last_message_id
        batch: list[Any] = []
        batch_failed = False
        async for message in client.get_chat_history(
            telegram_chat.id,
            min_id=last_message_id,
        ):
            await self._wait_if_paused()
            if message.id <= last_message_id:
                continue
            highest_message_id = max(highest_message_id, int(message.id))
            batch.append(message)
            if len(batch) < DOWNLOAD_BATCH_SIZE:
                continue
            if not await self._process_history_batch(
                batch=batch,
                chat=chat,
                chat_ref=chat_ref,
                chat_title=str(title),
                date_from=date_from,
                date_to=date_to,
                media_types=media_types,
                file_formats=file_formats,
                channel_filter=channel_filter,
                client=client,
                priority=priority,
            ):
                # Every item in the batch has already persisted its own
                # failure state. Keep scanning so one bad media item cannot
                # block all older messages in the channel.
                batch_failed = True
            batch.clear()

        if batch and not await self._process_history_batch(
            batch=batch,
            chat=chat,
            chat_ref=chat_ref,
            chat_title=str(title),
            date_from=date_from,
            date_to=date_to,
            media_types=media_types,
            file_formats=file_formats,
            channel_filter=channel_filter,
            client=client,
            priority=priority,
        ):
            batch_failed = True
        if highest_message_id > last_message_id:
            # The high-water mark represents messages that have been examined,
            # not only messages that downloaded successfully. Failed messages
            # remain retryable in the database and must not be scanned forever.
            self.database.set_last_message(chat["id"], highest_message_id)
        if batch_failed and not self.last_error:
            self.last_error = (
                f"频道“{title}”部分任务失败，已保留失败记录并继续扫描后续消息"
            )

    async def _download_message(
        self,
        *,
        message: Any,
        media: Any,
        media_type: str,
        file_name: str | None,
        chat_id: int,
        chat_title: str,
        destination_override: Path | None = None,
        client_override: Any | None = None,
        chat_ref: int | str | None = None,
        previous_attempts: int = 0,
        respect_control: bool = False,
        download_priority: bool = False,
    ) -> bool:
        async with self._claim_unique_transfer(media_unique_id(media)):
            return await self._perform_download_message(
                message=message,
                media=media,
                media_type=media_type,
                file_name=file_name,
                chat_id=chat_id,
                chat_title=chat_title,
                destination_override=destination_override,
                client_override=client_override,
                chat_ref=chat_ref,
                previous_attempts=previous_attempts,
                respect_control=respect_control,
                download_priority=download_priority,
            )

    async def _read_telegram_chunk(
        self,
        client: Any,
        decoded_file_id: Any,
        file_size: int,
        chunk_index: int,
    ) -> bytes:
        async def read_one() -> bytes:
            chunks = client.get_file(
                decoded_file_id,
                file_size=file_size,
                limit=1,
                offset=chunk_index,
            )
            async with aclosing(chunks):
                async for chunk in chunks:
                    return bytes(chunk)
            return b""

        try:
            return await asyncio.wait_for(
                read_one(), timeout=TELEGRAM_TRANSFER_STALL_TIMEOUT
            )
        except TimeoutError as exc:
            raise TelegramDataUnavailableError(
                "Telegram 连续 "
                f"{TELEGRAM_TRANSFER_STALL_TIMEOUT:g} 秒未返回媒体数据，"
                "已停止本次下载；临时文件已保留，可稍后继续"
            ) from exc

    def schedule_thumbnail_cache(self, videos: list[dict[str, Any]]) -> int:
        """Warm missing homepage thumbnails without blocking page rendering."""

        if not videos or self.telegram is None:
            return 0
        if not bool(getattr(self.settings, "telegram_connected", False)):
            return 0
        get_chat = getattr(self.database, "get_chat", None)
        if not callable(get_chat):
            return 0
        get_cached = getattr(
            self.telegram, "get_cached_message_thumbnail_file", None
        )
        cache_thumbnail = getattr(
            self.telegram, "get_message_thumbnail_file", None
        )
        if not callable(cache_thumbnail):
            return 0
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return 0

        scheduled = 0
        for video in videos:
            try:
                chat_id = int(video.get("chat_id") or 0)
                message_id = int(video.get("message_id") or 0)
            except (TypeError, ValueError):
                continue
            if not chat_id or not message_id:
                continue
            chat = get_chat(chat_id)
            chat_ref = str((chat or {}).get("chat_ref") or "").strip()
            if not chat_ref:
                continue
            key = (chat_ref, message_id)
            active = self._thumbnail_cache_tasks.get(key)
            if active is not None and not active.done():
                continue
            if callable(get_cached):
                try:
                    if get_cached(chat_ref, message_id) is not None:
                        continue
                except Exception:
                    logger.debug(
                        "Unable to inspect cached thumbnail for message %s",
                        message_id,
                        exc_info=True,
                    )
            task = loop.create_task(
                self._warm_message_thumbnail(chat_ref, message_id, key),
                name=f"thumbnail-cache-{message_id}",
            )
            self._thumbnail_cache_tasks[key] = task
            scheduled += 1
        return scheduled

    async def _warm_message_thumbnail(
        self,
        chat_ref: str,
        message_id: int,
        key: tuple[str, int],
    ) -> None:
        try:
            cache_thumbnail = getattr(
                self.telegram, "get_message_thumbnail_file", None
            )
            if callable(cache_thumbnail):
                await asyncio.wait_for(
                    cache_thumbnail(chat_ref, message_id),
                    timeout=20.0,
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.info(
                "Unable to backfill thumbnail for message %s",
                message_id,
                exc_info=True,
            )
        finally:
            self._thumbnail_cache_tasks.pop(key, None)

    async def _cache_message_thumbnail(
        self,
        *,
        chat_ref: int | str | None,
        message: Any,
        client: Any | None,
        media_path: Path | None,
        media_type: str,
    ) -> None:
        if chat_ref is None or self.telegram is None:
            return
        message_id = int(getattr(message, "id", 0) or 0)
        cached = False
        cache_thumbnail = getattr(self.telegram, "cache_message_thumbnail", None)
        if callable(cache_thumbnail):
            try:
                cached_path = await asyncio.wait_for(
                    cache_thumbnail(str(chat_ref), message, client=client),
                    timeout=12.0,
                )
                cached = cached_path is not None
            except asyncio.CancelledError:
                # The media and database record are already complete at this
                # point; a stop request must not turn that into a retry record.
                return
            except Exception:
                logger.warning(
                    "Unable to cache Telegram thumbnail for message %s",
                    message_id or "unknown",
                    exc_info=True,
                )
        if cached or media_type not in {"video", "video_note", "animation"}:
            return
        generator = getattr(self.telegram, "generate_video_thumbnail", None)
        if not callable(generator) or media_path is None:
            return
        try:
            await asyncio.wait_for(
                asyncio.to_thread(
                    generator,
                    str(chat_ref),
                    message_id,
                    media_path,
                ),
                timeout=25.0,
            )
        except asyncio.CancelledError:
            return
        except Exception:
            logger.warning(
                "Unable to generate thumbnail for downloaded message %s",
                message_id or "unknown",
                exc_info=True,
            )

    async def _finalize_successful_download(
        self,
        *,
        chat_ref: int | str | None,
        message: Any,
        client: Any | None,
        media_path: Path | None,
        media_type: str,
    ) -> None:
        try:
            await self._cache_message_thumbnail(
                chat_ref=chat_ref,
                message=message,
                client=client,
                media_path=media_path,
                media_type=media_type,
            )
        finally:
            # Homepage SSE clients reload only after the cache attempt so the
            # newly completed card can render its thumbnail immediately.
            self._library_revision += 1

    async def _perform_download_message(
        self,
        *,
        message: Any,
        media: Any,
        media_type: str,
        file_name: str | None,
        chat_id: int,
        chat_title: str,
        destination_override: Path | None = None,
        client_override: Any | None = None,
        chat_ref: int | str | None = None,
        previous_attempts: int = 0,
        respect_control: bool = False,
        download_priority: bool = False,
    ) -> bool:
        is_excluded = getattr(self.database, "is_download_excluded", None)
        if callable(is_excluded) and is_excluded(chat_id, message.id):
            return True
        if self._finished_download_for_message(chat_id, message.id) is not None:
            self._record_terminal_success()
            return True
        destination = destination_override or build_destination(
            self.settings.download_dir(),
            self.settings.folder_parts(),
            self.settings.filename_template(),
            chat_title,
            media_type,
            message,
            file_name,
        )
        total_size = int(getattr(media, "file_size", 0) or 0)
        media_unique = media_unique_id(media)
        record_id = self.database.create_download(
            chat_id,
            chat_title,
            message.id,
            str(destination),
            media_type,
            total_size,
            media_unique or None,
        )
        partial = partial_download_path(destination)

        def file_size(path: Path) -> int:
            try:
                return path.stat().st_size
            except OSError:
                return 0

        client = client_override
        current_task = asyncio.current_task()
        if current_task is not None:
            self._active_tasks[record_id] = current_task
        download_started = False
        try:
            destination.parent.mkdir(parents=True, exist_ok=True)
            duplicate = await self._find_duplicate(
                media_unique=media_unique,
                exclude_id=record_id,
            )
            if duplicate is not None:
                self._mark_duplicate(
                    record_id=record_id,
                    destination=destination,
                    duplicate=duplicate,
                    media_unique=media_unique,
                    content_hash=None,
                    downloaded_size=0,
                )
                return True

            final_size = file_size(destination)
            if final_size > 0 and (total_size <= 0 or final_size >= total_size):
                self.database.update_download(
                    record_id,
                    status="skipped",
                    downloaded_size=final_size,
                    error=None,
                    error_code=None,
                    next_retry_at=None,
                )
                self._record_terminal_success()
                await self._finalize_successful_download(
                    chat_ref=chat_ref,
                    message=message,
                    client=client,
                    media_path=destination,
                    media_type=media_type,
                )
                return True

            # Preserve files written directly by older versions so they can resume.
            if final_size > file_size(partial):
                if partial.exists():
                    partial.unlink()
                destination.replace(partial)

            partial_size = file_size(partial)
            if total_size > 0 and partial_size >= total_size:
                with partial.open("r+b") as file:
                    file.truncate(total_size)
                partial.replace(destination)
                self.database.update_download(
                    record_id,
                    status="completed",
                    downloaded_size=total_size,
                    file_name=str(destination),
                    error=None,
                    error_code=None,
                    next_retry_at=None,
                )
                self._record_terminal_success()
                await self._finalize_successful_download(
                    chat_ref=chat_ref,
                    message=message,
                    client=client,
                    media_path=destination,
                    media_type=media_type,
                )
                return True
            download_started = True
        except asyncio.CancelledError:
            self.database.update_download(
                record_id,
                status="retry_wait",
                error="下载已取消，临时文件已保留，可继续下载",
                error_code="Cancelled",
                next_retry_at=None,
            )
            raise
        except Exception as exc:
            error_text = str(exc) or exc.__class__.__name__
            final_error = f"{error_text}（下载准备失败）"
            self.database.update_download(
                record_id,
                status="failed",
                error=final_error,
                error_code=exc.__class__.__name__,
                next_retry_at=None,
            )
            self.last_error = f"{chat_title}: {message.id}: {final_error}"
            self._record_terminal_failure(self.last_error)
            return False
        finally:
            if not download_started:
                self._active_tasks.pop(record_id, None)

        start_size = resumable_download_offset(partial, total_size)
        max_attempts = max(1, int(DOWNLOAD_MAX_ATTEMPTS))
        attempt = min(max(0, int(previous_attempts)), max_attempts - 1)
        active = {
            "record_id": record_id,
            "chat": chat_title,
            "message_id": message.id,
            "file_name": destination.name,
            "media_type": media_type,
            "downloaded": start_size,
            "total": total_size,
            "status": "queued",
            "slot_acquired": False,
            "attempt": min(max_attempts, attempt + 1),
            "max_attempts": max_attempts,
            "retry_at": None,
            "retry_seconds": None,
            "error": None,
            "started_at": time.time(),
            "updated_at": time.time(),
            "speed": 0.0,
            "last_sample_at": time.monotonic(),
            "last_sample_bytes": start_size,
            "transfer_limit": self._transfer_gate.current_limit,
        }
        async with self._active_lock:
            self._active[record_id] = active

        downloaded = start_size
        last_update = 0.0
        last_persist = time.monotonic() - DOWNLOAD_PROGRESS_PERSIST_SECONDS
        last_progress_at = time.monotonic()

        def update_progress(force: bool = False) -> None:
            nonlocal last_update, last_persist
            now = time.monotonic()
            if not force and now - last_update < 0.5:
                return
            active["downloaded"] = downloaded
            active["total"] = total_size
            active["updated_at"] = time.time()
            elapsed = now - float(active["last_sample_at"])
            delta = downloaded - int(active["last_sample_bytes"])
            if elapsed > 0:
                active["speed"] = max(0.0, delta / elapsed)
            active["last_sample_at"] = now
            active["last_sample_bytes"] = downloaded
            active["transfer_limit"] = self._transfer_gate.current_limit
            if force or now - last_persist >= DOWNLOAD_PROGRESS_PERSIST_SECONDS:
                self.database.update_download(record_id, downloaded_size=downloaded)
                last_persist = now
            last_update = now

        try:
            while attempt < max_attempts:
                attempt += 1
                try:
                    async with self._download_slot(priority=download_priority):
                        active["slot_acquired"] = True
                        if client is None:
                            client = await self.telegram.get_client()

                        # File references and peer metadata can expire. Reload the
                        # message immediately before each retry so Telegram issues
                        # a fresh file reference instead of repeating a stale one.
                        if attempt > 1 and chat_ref is not None:
                            refreshed = await client.get_messages(
                                chat_ref, message_ids=message.id
                            )
                            if isinstance(refreshed, list):
                                refreshed = refreshed[0] if refreshed else None
                            if refreshed is None:
                                raise PermanentDownloadError(
                                    "原 Telegram 消息不存在，无法继续下载"
                                )
                            detected = detect_media(refreshed)
                            if detected is None:
                                raise PermanentDownloadError(
                                    "原 Telegram 消息已不包含可下载媒体"
                                )
                            message = refreshed
                            media_type, media = detected
                            file_name = getattr(media, "file_name", None)
                            total_size = int(getattr(media, "file_size", 0) or 0)
                            media_unique = media_unique_id(media)

                        start_size = resumable_download_offset(partial, total_size)
                        downloaded = start_size
                        now = time.monotonic()
                        active.update(
                            {
                                "downloaded": downloaded,
                                "total": total_size,
                                "status": "downloading",
                                "attempt": attempt,
                                "max_attempts": max_attempts,
                                "retry_at": None,
                                "retry_seconds": None,
                                "error": None,
                                "speed": 0.0,
                                "last_sample_at": now,
                                "last_sample_bytes": downloaded,
                            }
                        )
                        self.database.update_download(
                            record_id,
                            status="downloading",
                            downloaded_size=downloaded,
                            attempt_count=attempt,
                            error=None,
                            error_code=None,
                            next_retry_at=None,
                            media_unique_id=media_unique or None,
                        )

                        file_id = getattr(media, "file_id", None)
                        if not file_id:
                            raise RuntimeError("媒体文件标识缺失，无法下载")
                        decoded_file_id = FileId.decode(str(file_id))
                        chunk_index = start_size // DOWNLOAD_CHUNK_SIZE
                        chunk_total = (
                            (total_size + DOWNLOAD_CHUNK_SIZE - 1)
                            // DOWNLOAD_CHUNK_SIZE
                            if total_size > 0
                            else None
                        )
                        pending_chunks: dict[int, asyncio.Task[bytes]] = {}

                        async def read_chunk(index: int) -> bytes:
                            async with self._transfer_gate.slot():
                                return await self._read_telegram_chunk(
                                    client,
                                    decoded_file_id,
                                    total_size,
                                    index,
                                )

                        def schedule_chunks(next_index: int) -> int:
                            window = max(1, self._configured_concurrency_limit())
                            while (
                                (chunk_total is None or next_index < chunk_total)
                                and len(pending_chunks) < window
                            ):
                                pending_chunks[next_index] = asyncio.create_task(
                                    read_chunk(next_index),
                                    name=(
                                        f"get-file-{chat_id}-{message.id}-{next_index}"
                                    ),
                                )
                                next_index += 1
                            return next_index

                        next_chunk_index = chunk_index
                        try:
                            with partial.open("ab") as file:
                                while (
                                    chunk_total is None
                                    or chunk_index < chunk_total
                                ):
                                    next_chunk_index = schedule_chunks(
                                        next_chunk_index
                                    )
                                    chunk = await pending_chunks.pop(chunk_index)
                                    if not chunk:
                                        raise TelegramDataUnavailableError(
                                            "Telegram 未返回数据块，可能被限流或网络中断"
                                        )
                                    if len(chunk) > DOWNLOAD_CHUNK_SIZE:
                                        raise RuntimeError(
                                            "Telegram 返回的数据块超过预期大小"
                                        )
                                    file.write(chunk)
                                    file.flush()
                                    downloaded += len(chunk)
                                    last_progress_at = time.monotonic()
                                    chunk_index += 1
                                    next_chunk_index = max(
                                        next_chunk_index, chunk_index
                                    )
                                    if total_size > 0 and downloaded > total_size:
                                        raise RuntimeError(
                                            "Telegram 返回的数据超过预期文件大小"
                                        )
                                    update_progress()
                                    if len(chunk) < DOWNLOAD_CHUNK_SIZE:
                                        break
                        finally:
                            for task in pending_chunks.values():
                                if not task.done():
                                    task.cancel()
                            if pending_chunks:
                                await asyncio.gather(
                                    *pending_chunks.values(),
                                    return_exceptions=True,
                                )

                        update_progress(force=True)
                        completed_size = file_size(partial)
                        if total_size > 0 and completed_size != total_size:
                            raise RuntimeError(
                                f"下载不完整：已接收 {completed_size} / {total_size} 字节"
                            )
                        if completed_size <= 0:
                            raise RuntimeError("Telegram 未返回下载文件")
                        content_hash = await asyncio.to_thread(file_sha256, partial)
                        async with self._duplicate_lock:
                            duplicate = await self._find_duplicate(
                                media_unique=media_unique,
                                total_size=completed_size,
                                content_hash=content_hash,
                                exclude_id=record_id,
                            )
                            if duplicate is not None:
                                self._mark_duplicate(
                                    record_id=record_id,
                                    destination=destination,
                                    duplicate=duplicate,
                                    media_unique=media_unique,
                                    content_hash=content_hash,
                                    downloaded_size=completed_size,
                                )
                                try:
                                    partial.unlink(missing_ok=True)
                                except OSError:
                                    pass
                                return True
                            partial.replace(destination)
                            self.database.update_download(
                                record_id,
                                status="completed",
                                downloaded_size=completed_size,
                                file_name=str(destination),
                                attempt_count=attempt,
                                error=None,
                                error_code=None,
                                next_retry_at=None,
                                media_unique_id=media_unique or None,
                                content_hash=content_hash,
                            )
                        self._record_terminal_success()
                        await self._finalize_successful_download(
                            chat_ref=chat_ref,
                            message=message,
                            client=client,
                            media_path=destination,
                            media_type=media_type,
                        )
                        return True

                except asyncio.CancelledError:
                    self.database.update_download(
                        record_id,
                        status="retry_wait",
                        downloaded_size=file_size(partial),
                        attempt_count=attempt,
                        error="下载已停止，临时文件已保留，可继续下载",
                        error_code="Cancelled",
                        next_retry_at=None,
                    )
                    raise
                except Exception as exc:
                    downloaded = file_size(partial)
                    update_progress(force=True)
                    error_text = str(exc) or exc.__class__.__name__
                    self.last_error = f"{chat_title}: {message.id}: {error_text}"
                    no_progress_for = max(
                        0.0, time.monotonic() - last_progress_at
                    )
                    no_progress_exhausted = (
                        no_progress_for >= DOWNLOAD_NO_PROGRESS_TIMEOUT_SECONDS
                    )
                    retryable = (
                        not isinstance(exc, PermanentDownloadError)
                        and not no_progress_exhausted
                    )
                    if retryable and attempt < max_attempts:
                        delay_index = min(
                            attempt - 1, len(DOWNLOAD_RETRY_DELAYS) - 1
                        )
                        delay = max(0.0, float(DOWNLOAD_RETRY_DELAYS[delay_index]))
                        retry_at = datetime.now(UTC) + timedelta(seconds=delay)
                        self.database.update_download(
                            record_id,
                            status="retry_wait",
                            downloaded_size=downloaded,
                            attempt_count=attempt,
                            error=(
                                f"{error_text}（第 {attempt}/{max_attempts} 次失败，"
                                f"{delay:g} 秒后重试）"
                            ),
                            error_code=exc.__class__.__name__,
                            next_retry_at=retry_at.isoformat(),
                        )
                        active.update(
                            {
                                "downloaded": downloaded,
                                "status": "retrying",
                                "attempt": attempt,
                                "retry_at": time.monotonic() + delay,
                                "retry_seconds": delay,
                                "error": error_text,
                                "speed": 0.0,
                                "last_sample_at": time.monotonic(),
                                "last_sample_bytes": downloaded,
                            }
                        )
                        logger.warning(
                            "Download attempt %s/%s failed for message %s: %s; retrying in %ss",
                            attempt,
                            max_attempts,
                            message.id,
                            error_text,
                            delay,
                        )
                        await self._sleep_with_control(delay, respect_control)
                        continue

                    if no_progress_exhausted:
                        final_error = (
                            f"{error_text}（已尝试 {attempt} 次，"
                            f"连续 {no_progress_for:.0f} 秒无进度，已停止自动重试；"
                            "临时文件已保留）"
                        )
                    else:
                        final_error = (
                            f"{error_text}（已尝试 {attempt} 次，临时文件已保留）"
                        )
                    self.database.update_download(
                        record_id,
                        status="failed",
                        downloaded_size=downloaded,
                        attempt_count=attempt,
                        error=final_error,
                        error_code=exc.__class__.__name__,
                        next_retry_at=None,
                    )
                    self.last_error = f"{chat_title}: {message.id}: {final_error}"
                    resource_unavailable = (
                        isinstance(exc, TelegramDataUnavailableError)
                        and downloaded <= 0
                    )
                    self._record_terminal_failure(
                        self.last_error,
                        count_toward_circuit=not resource_unavailable,
                    )
                    return False
            return False
        finally:
            self._active_tasks.pop(record_id, None)
            async with self._active_lock:
                self._active.pop(record_id, None)
