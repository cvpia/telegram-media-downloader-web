"""Telegram user-session login and client lifecycle management."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import secrets
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Callable
from urllib.parse import unquote, urlparse

from pyrogram import Client, raw, utils
from pyrogram.errors import (
    BadMsgNotification,
    FloodWait,
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    SessionPasswordNeeded,
)

from app.settings_service import SettingsService


logger = logging.getLogger(__name__)
TELEGRAM_STREAM_CHUNK_SIZE = 1024 * 1024
TELEGRAM_STREAM_RETRY_ATTEMPTS = 3
TELEGRAM_STREAM_RETRY_DELAYS = (0.25, 0.75)
TELEGRAM_CONNECT_TIMEOUT_SECONDS = 20.0
TELEGRAM_CONNECTION_COOLDOWN_SECONDS = 30.0


@dataclass
class PendingLogin:
    login_id: str
    client: Client
    phone_number: str
    phone_code_hash: str
    needs_password: bool = False


class TelegramManager:
    def __init__(self, settings: SettingsService, session_dir: Path):
        self.settings = settings
        self.session_dir = session_dir
        self._pending: dict[str, PendingLogin] = {}
        self._client: Client | None = None
        self._lock = asyncio.Lock()
        self._preview_lock = asyncio.Lock()
        self._thumbnail_semaphore = asyncio.Semaphore(4)
        self._dialog_peers: dict[str, Any] = {}
        self._message_objects: dict[tuple[str, int], Any] = {}
        self._message_cache: dict[
            tuple[str, int, int], tuple[float, list[dict[str, Any]]]
        ] = {}
        self._recent_message_cache_ttl = 30.0
        self._older_message_cache_ttl = 300.0
        self._connection_retry_at = 0.0
        self._connection_error = ""

    @property
    def session_path(self) -> Path:
        return self.session_dir / "downloader.session"

    def has_session_file(self) -> bool:
        return self.session_path.exists()

    @staticmethod
    def parse_proxy(proxy_url: str) -> dict[str, Any] | None:
        if not proxy_url:
            return None
        parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
        if parsed.scheme not in {"socks4", "socks5", "http", "https"}:
            raise ValueError("代理协议必须是 socks4、socks5、http 或 https")
        if not parsed.hostname or not parsed.port:
            raise ValueError("代理地址必须包含主机和端口")
        proxy: dict[str, Any] = {
            "scheme": parsed.scheme,
            "hostname": parsed.hostname,
            "port": parsed.port,
        }
        if parsed.username:
            proxy["username"] = unquote(parsed.username)
        if parsed.password:
            proxy["password"] = unquote(parsed.password)
        return proxy

    def _download_concurrency(self) -> int:
        if self.settings is None:
            return 1
        return max(1, min(int(self.settings.max_concurrent_downloads()), 10))

    def set_max_concurrent_transmissions(self, limit: int) -> None:
        limit = max(1, min(int(limit), 10))
        if self._client is None:
            return
        self._client.max_concurrent_transmissions = limit
        self._client.get_file_semaphore = asyncio.Semaphore(limit)


    def _new_client(
        self,
        name: str,
        api_id: int,
        api_hash: str,
        *,
        bot_token: str | None = None,
    ) -> Client:
        options: dict[str, Any] = {
            "api_id": api_id,
            "api_hash": api_hash,
            "workdir": str(self.session_dir),
            "no_updates": not bool(bot_token),
            "proxy": self.parse_proxy(self.settings.get_proxy_url()),
            "sleep_threshold": 10,
            "max_concurrent_transmissions": self._download_concurrency(),
        }
        if bot_token:
            options["bot_token"] = bot_token
        return Client(name, **options)

    def create_bot_client(self, bot_token: str) -> Client:
        api_id, api_hash = self.settings.get_loader_credentials()
        if not api_id or not api_hash:
            raise ValueError("Telegram API 凭据尚未配置")
        return self._new_client(
            "media_downloader_bot",
            api_id,
            api_hash,
            bot_token=bot_token,
        )

    @staticmethod
    def is_clock_sync_error(exception: BadMsgNotification) -> bool:
        message = str(exception)
        return any(code in message for code in ("[16]", "[17]", "[20]"))

    async def _send_login_code(
        self,
        client_name: str,
        phone_number: str,
        api_id: int,
        api_hash: str,
    ):
        last_error: BadMsgNotification | None = None
        for attempt in range(2):
            client = self._new_client(client_name, api_id, api_hash)
            await client.connect()
            try:
                return client, await client.send_code(phone_number)
            except BadMsgNotification as exc:
                last_error = exc
                try:
                    await client.disconnect()
                except Exception:
                    pass
                if attempt == 0 and self.is_clock_sync_error(exc):
                    logger.warning("Telegram clock sync mismatch; retrying send_code once")
                    await asyncio.sleep(0.5)
                    continue
                break
            except Exception:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                raise
        raise ValueError(
            "Telegram 客户端与服务器时间不同步。请同步 Windows 系统时间后重试"
        ) from last_error
    async def start_login(self, phone_number: str) -> dict[str, Any]:
        api_id, api_hash = self.settings.get_loader_credentials()
        if not api_id or not api_hash:
            raise ValueError("请先保存 Telegram API ID 和 API Hash")

        await self._discard_pending()

        login_id = secrets.token_urlsafe(18)
        client, sent_code = await self._send_login_code(
            f"login_{login_id}", phone_number, api_id, api_hash
        )
        record = PendingLogin(
            login_id=login_id,
            client=client,
            phone_number=phone_number,
            phone_code_hash=sent_code.phone_code_hash,
        )
        async with self._lock:
            self._pending[login_id] = record
        return {
            "login_id": login_id,
            "next_step": "code",
            "code_type": str(getattr(sent_code, "type", "telegram")),
        }

    async def submit_code(self, login_id: str, code: str) -> dict[str, Any]:
        record = await self._get_pending(login_id)
        try:
            await record.client.sign_in(
                record.phone_number,
                record.phone_code_hash,
                code,
            )
        except SessionPasswordNeeded:
            record.needs_password = True
            return {"next_step": "password"}
        except PhoneCodeInvalid as exc:
            raise ValueError("验证码错误，请重新输入") from exc
        except PhoneCodeExpired as exc:
            raise ValueError("验证码已过期，请重新发送") from exc
        except FloodWait as exc:
            raise ValueError(f"操作过于频繁，请等待 {exc.value} 秒") from exc
        except BadMsgNotification as exc:
            if self.is_clock_sync_error(exc):
                raise ValueError(
                    "Telegram 客户端与服务器时间不同步，请同步 Windows 系统时间后重试"
                ) from exc
            raise

        return await self._finish_login(record)

    async def submit_password(self, login_id: str, password: str) -> dict[str, Any]:
        record = await self._get_pending(login_id)
        if not record.needs_password:
            raise ValueError("当前登录不需要两步验证密码")
        try:
            await record.client.check_password(password)
        except PasswordHashInvalid as exc:
            raise ValueError("两步验证密码错误") from exc
        except BadMsgNotification as exc:
            if self.is_clock_sync_error(exc):
                raise ValueError(
                    "Telegram 客户端与服务器时间不同步，请同步 Windows 系统时间后重试"
                ) from exc
            raise
        return await self._finish_login(record)

    async def _finish_login(self, record: PendingLogin) -> dict[str, Any]:
        me = await record.client.get_me()
        await record.client.disconnect()

        source = self.session_dir / f"login_{record.login_id}.session"
        if not source.exists():
            raise RuntimeError("Telegram 会话文件未生成")
        for stale in (
            self.session_path,
            self.session_path.with_suffix(".session-journal"),
        ):
            if stale.exists():
                stale.unlink()
        source.replace(self.session_path)
        async with self._lock:
            self._pending.pop(record.login_id, None)
        self.settings.set_telegram_connected(True)
        return {
            "next_step": "complete",
            "user": {
                "id": me.id,
                "username": me.username or "",
                "first_name": me.first_name or "",
                "last_name": me.last_name or "",
            },
        }

    async def _get_pending(self, login_id: str) -> PendingLogin:
        async with self._lock:
            record = self._pending.get(login_id)
        if record is None:
            raise ValueError("登录会话不存在或已过期，请重新发送验证码")
        return record

    async def _discard_pending(self) -> None:
        async with self._lock:
            records = list(self._pending.values())
            self._pending.clear()
        for record in records:
            try:
                await record.client.disconnect()
            except Exception:
                pass
            session_file = self.session_dir / f"login_{record.login_id}.session"
            if session_file.exists():
                session_file.unlink()

    async def get_client(self) -> Client:
        async with self._lock:
            if self._client is not None and self._client.is_connected:
                return self._client
            if time.monotonic() < self._connection_retry_at:
                raise ConnectionError(
                    self._connection_error
                    or "Telegram 网络暂时不可用，请稍后重试"
                )
            api_id, api_hash = self.settings.get_loader_credentials()
            if not api_id or not api_hash:
                raise ValueError("Telegram API 凭据尚未配置")
            if not self.session_path.exists():
                raise ValueError("Telegram 尚未登录，请先完成登录向导")
            client = self._new_client("downloader", api_id, api_hash)
            try:
                await asyncio.wait_for(
                    client.connect(),
                    timeout=TELEGRAM_CONNECT_TIMEOUT_SECONDS,
                )
                await asyncio.wait_for(
                    client.get_me(),
                    timeout=TELEGRAM_CONNECT_TIMEOUT_SECONDS,
                )
            except (TimeoutError, OSError, ConnectionError) as exc:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                self._connection_error = (
                    "无法连接 Telegram，请检查网络或代理后再试"
                )
                self._connection_retry_at = (
                    time.monotonic() + TELEGRAM_CONNECTION_COOLDOWN_SECONDS
                )
                raise ConnectionError(self._connection_error) from exc
            except Exception as exc:
                try:
                    await client.disconnect()
                except Exception:
                    pass
                raise ValueError("Telegram 会话已失效，请重新登录") from exc
            self._client = client
            self._connection_retry_at = 0.0
            self._connection_error = ""
            return client

    def is_network_connected(self) -> bool:
        return bool(self._client is not None and self._client.is_connected)

    @staticmethod
    def _dialog_info(peer: Any, users: dict, chats: dict) -> dict[str, Any] | None:
        def avatar_fields(photo: Any, peer_id: str) -> dict[str, Any]:
            photo_id = getattr(photo, "photo_id", None)
            return {
                "has_photo": photo_id is not None,
                "avatar_url": (
                    f"/api/telegram/dialogs/{peer_id}/avatar?v={photo_id}"
                    if photo_id is not None
                    else ""
                ),
            }

        if isinstance(peer, raw.types.PeerUser):
            user = users.get(peer.user_id)
            if user is None:
                return None
            title = " ".join(
                part for part in (user.first_name, user.last_name) if part
            ) or user.username or f"User {user.id}"
            peer_id = str(utils.get_peer_id(peer))
            return {
                "id": peer_id,
                "title": title,
                "type": "bot" if getattr(user, "bot", False) else "private",
                "username": user.username or "",
                **avatar_fields(getattr(user, "photo", None), peer_id),
            }
        if isinstance(peer, raw.types.PeerChat):
            chat = chats.get(peer.chat_id)
            if chat is None:
                return None
            peer_id = str(utils.get_peer_id(peer))
            return {
                "id": peer_id,
                "title": chat.title or f"Chat {chat.id}",
                "type": "group",
                "username": "",
                **avatar_fields(getattr(chat, "photo", None), peer_id),
            }
        if isinstance(peer, raw.types.PeerChannel):
            chat = chats.get(peer.channel_id)
            if chat is None:
                return None
            peer_id = str(utils.get_peer_id(peer))
            return {
                "id": peer_id,
                "title": chat.title or f"Channel {chat.id}",
                "type": "supergroup" if getattr(chat, "megagroup", False) else "channel",
                "username": getattr(chat, "username", "") or "",
                **avatar_fields(getattr(chat, "photo", None), peer_id),
            }
        return None

    @staticmethod
    def _input_peer(peer: Any, users: dict, chats: dict) -> Any:
        if isinstance(peer, raw.types.PeerUser):
            user = users.get(peer.user_id)
            if user is not None:
                return raw.types.InputPeerUser(
                    user_id=user.id, access_hash=user.access_hash
                )
        if isinstance(peer, raw.types.PeerChat):
            chat = chats.get(peer.chat_id)
            if chat is not None:
                return raw.types.InputPeerChat(chat_id=chat.id)
        if isinstance(peer, raw.types.PeerChannel):
            chat = chats.get(peer.channel_id)
            if chat is not None:
                return raw.types.InputPeerChannel(
                    channel_id=chat.id, access_hash=chat.access_hash
                )
        return raw.types.InputPeerEmpty()

    async def list_dialogs(self, limit: int = 300) -> list[dict[str, Any]]:
        client = await self.get_client()
        dialogs: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        offset_date = 0
        offset_id = 0
        offset_peer = raw.types.InputPeerEmpty()

        while len(dialogs) < limit:
            page_size = min(100, limit - len(dialogs))
            response = await client.invoke(
                raw.functions.messages.GetDialogs(
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_peer=offset_peer,
                    limit=page_size,
                    hash=0,
                ),
                sleep_threshold=30,
            )
            # Pyrogram resolves numeric channel ids through its peer cache.
            # GetDialogs already returns full access hashes, so persist them
            # before later rules use the numeric ids shown by the Web UI.
            await client.fetch_peers([*response.users, *response.chats])
            users = {user.id: user for user in response.users}
            chats = {chat.id: chat for chat in response.chats}
            messages = {message.id: message for message in response.messages}
            page_dialogs = 0
            new_dialogs = 0
            for dialog in response.dialogs:
                if not isinstance(dialog, raw.types.Dialog):
                    continue
                page_dialogs += 1
                item = self._dialog_info(dialog.peer, users, chats)
                if item is not None and item["id"] not in seen_ids:
                    seen_ids.add(item["id"])
                    dialogs.append(item)
                    new_dialogs += 1
                    self._dialog_peers[item["id"]] = self._input_peer(
                        dialog.peer, users, chats
                    )
            if page_dialogs < page_size or new_dialogs == 0:
                break
            last_dialog = next(
                (
                    dialog
                    for dialog in reversed(response.dialogs)
                    if isinstance(dialog, raw.types.Dialog)
                ),
                None,
            )
            if last_dialog is None or not last_dialog.top_message:
                break
            offset_id = int(last_dialog.top_message)
            last_message = messages.get(offset_id)
            last_message_date = (
                getattr(last_message, "date", None) if last_message is not None else None
            )
            if isinstance(last_message_date, int):
                offset_date = last_message_date
            elif last_message_date is not None:
                offset_date = utils.datetime_to_timestamp(last_message_date)
            else:
                offset_date = 0
            offset_peer = self._input_peer(last_dialog.peer, users, chats)

        storage = getattr(client, "storage", None)
        save = getattr(storage, "save", None)
        if callable(save):
            try:
                await save()
            except Exception:
                logger.warning("Unable to persist Telegram peer cache", exc_info=True)

        dialogs.sort(
            key=lambda item: (
                item["type"] not in {"channel", "supergroup", "group"},
                item["title"].lower(),
            )
        )
        return dialogs

    async def get_dialog_avatar(self, dialog_id: str) -> tuple[bytes, str] | None:
        client = await self.get_client()
        chat = await client.get_chat(dialog_id, force_full=False)
        photo = getattr(chat, "photo", None)
        if photo is None:
            return None
        file_id = getattr(photo, "small_file_id", None) or getattr(
            photo, "big_file_id", None
        )
        if not file_id:
            return None
        downloaded = await client.download_media(file_id, in_memory=True)
        if downloaded is None:
            return None
        try:
            data = (
                downloaded.getvalue()
                if hasattr(downloaded, "getvalue")
                else downloaded.read()
            )
            name = (getattr(downloaded, "name", "") or "").lower()
        finally:
            close = getattr(downloaded, "close", None)
            if close is not None:
                close()
        if not data:
            return None
        media_type = "image/png" if name.endswith(".png") else "image/jpeg"
        return bytes(data), media_type

    @staticmethod
    def _message_info(message: Any) -> dict[str, Any]:
        user = getattr(message, "from_user", None)
        sender_chat = getattr(message, "sender_chat", None)
        sender = ""
        if user is not None:
            sender = " ".join(
                part
                for part in (
                    getattr(user, "first_name", ""),
                    getattr(user, "last_name", ""),
                )
                if part
            ) or getattr(user, "username", "") or str(getattr(user, "id", ""))
        elif sender_chat is not None:
            sender = getattr(sender_chat, "title", "") or ""

        media = getattr(message, "media", None)
        media_type = getattr(media, "value", "") if media is not None else ""
        media_labels = {
            "photo": "图片",
            "video": "视频",
            "document": "文件",
            "audio": "音频",
            "voice": "语音",
            "video_note": "视频消息",
            "animation": "GIF / 动画",
            "sticker": "贴纸",
        }
        text = getattr(message, "text", "") or getattr(message, "caption", "") or ""
        media_name = ""
        if media_type and media_type != "photo":
            content = getattr(message, media_type, None)
            media_name = getattr(content, "file_name", "") or ""
        if not text:
            text = f"[{media_labels.get(media_type, '媒体' if media_type else '消息')}]"

        date = getattr(message, "date", None)
        if isinstance(date, datetime):
            message_date = date.isoformat()
        elif isinstance(date, int):
            message_date = utils.timestamp_to_datetime(date).isoformat()
        else:
            message_date = ""

        return {
            "id": int(getattr(message, "id", 0)),
            "date": message_date,
            "sender": sender,
            "text": text,
            "media_type": media_type,
            "media_label": media_labels.get(media_type, ""),
            "media_name": media_name,
            "has_media": media is not None,
        }

    @staticmethod
    def _message_media(message: Any) -> tuple[str, Any | None]:
        for candidate in (
            "photo",
            "video",
            "audio",
            "document",
            "voice",
            "video_note",
            "animation",
        ):
            value = getattr(message, candidate, None)
            if value is not None:
                return candidate, value
        return "", None

    @classmethod
    def _message_thumbnail(cls, message: Any) -> Any | None:
        _, media = cls._message_media(message)
        thumbs = getattr(media, "thumbs", None) if media is not None else None
        if not thumbs:
            return None
        return max(
            thumbs,
            key=lambda thumb: (
                int(getattr(thumb, "width", 0) or 0)
                * int(getattr(thumb, "height", 0) or 0),
                int(getattr(thumb, "file_size", 0) or 0),
            ),
        )

    def _remember_message(self, dialog_id: str, message: Any) -> None:
        key = (str(dialog_id), int(getattr(message, "id", 0)))
        self._message_objects[key] = message
        if len(self._message_objects) > 3000:
            self._message_objects.pop(next(iter(self._message_objects)))

    async def _get_message_object(
        self,
        client: Client,
        dialog_id: int | str,
        message_id: int,
        *,
        cache_key: str | None = None,
        refresh: bool = False,
    ) -> Any:
        key = (str(cache_key if cache_key is not None else dialog_id), int(message_id))
        if refresh:
            self._message_objects.pop(key, None)
        else:
            cached = self._message_objects.get(key)
            if cached is not None:
                return cached
        message = await client.get_messages(dialog_id, message_ids=message_id)
        if isinstance(message, list):
            message = message[0] if message else None
        if message is None:
            raise ValueError("消息不存在或已被删除")
        self._remember_message(key[0], message)
        return message

    async def list_dialog_messages(
        self,
        dialog_id: str,
        limit: int = 30,
        before_id: int | None = None,
    ) -> list[dict[str, Any]]:
        message_limit = max(1, min(int(limit), 100))
        offset_id = int(before_id or 0)
        cache_key = (str(dialog_id), message_limit, offset_id)
        cache_ttl = (
            self._older_message_cache_ttl
            if before_id is not None
            else self._recent_message_cache_ttl
        )
        cached = self._message_cache.get(cache_key)
        if cached is not None and time.monotonic() - cached[0] < cache_ttl:
            return [dict(item) for item in cached[1]]

        client = await self.get_client()
        messages: list[dict[str, Any]] = []
        peer = self._dialog_peers.get(str(dialog_id))
        if peer is None:
            raw_messages: list[Any] = []
            kwargs: dict[str, Any] = {}
            if before_id is not None:
                kwargs["offset_id"] = offset_id
            async for message in client.get_chat_history(
                dialog_id, limit=message_limit, **kwargs
            ):
                raw_messages.append(message)
        else:
            response = await client.invoke(
                raw.functions.messages.GetHistory(
                    peer=peer,
                    offset_id=offset_id,
                    offset_date=0,
                    add_offset=0,
                    limit=message_limit,
                    max_id=0,
                    min_id=0,
                    hash=0,
                ),
                sleep_threshold=30,
            )
            raw_messages = await utils.parse_messages(client, response, replies=0)

        for message in raw_messages:
            item = self._message_info(message)
            self._remember_message(dialog_id, message)
            if (
                item["media_type"] in {"photo", "video", "video_note", "animation"}
                and self._message_thumbnail(message) is not None
            ):
                item["preview_url"] = (
                    f"/api/telegram/dialogs/{dialog_id}/messages/{item['id']}/thumbnail"
                )
            else:
                item["preview_url"] = ""
            messages.append(item)
        messages.reverse()
        self._message_cache[cache_key] = (time.monotonic(), messages)
        if len(self._message_cache) > 240:
            self._message_cache.pop(next(iter(self._message_cache)))
        return messages

    async def get_message_thumbnail_file(
        self, dialog_id: str, message_id: int
    ) -> tuple[Path, str]:
        cached = self.get_cached_message_thumbnail_file(dialog_id, message_id)
        if cached is not None:
            return cached, "image/jpeg"
        client = await self.get_client()
        message = await self._get_message_object(client, dialog_id, message_id)
        target = await self.cache_message_thumbnail(
            dialog_id,
            message,
            client=client,
        )
        if target is None:
            raise ValueError("该消息没有可用缩略图")
        return target, "image/jpeg"

    @staticmethod
    def _thumbnail_cache_directory(session_dir: Path, dialog_id: str) -> Path:
        return (
            session_dir
            / "thumbnail_cache"
            / re.sub(r"[^0-9A-Za-z_.-]", "_", str(dialog_id))
        )

    def get_cached_message_thumbnail_file(
        self, dialog_id: str, message_id: int
    ) -> Path | None:
        """Return an existing local thumbnail without requiring Telegram access."""

        cache_dir = self._thumbnail_cache_directory(self.session_dir, dialog_id)
        if not cache_dir.is_dir():
            return None
        try:
            matches = sorted(
                cache_dir.glob(f"{int(message_id)}-*.jpg"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:
            return None
        for path in matches:
            try:
                if (
                    path.is_file()
                    and ".part." not in path.name
                    and path.stat().st_size > 0
                ):
                    return path
            except OSError:
                continue
        return None

    async def cache_message_thumbnail(
        self,
        dialog_id: str,
        message: Any,
        *,
        client: Client | None = None,
    ) -> Path | None:
        """Persist the largest Telegram thumbnail for offline library cards."""

        message_id = int(getattr(message, "id", 0) or 0)
        if not message_id:
            return None
        cached = self.get_cached_message_thumbnail_file(dialog_id, message_id)
        if cached is not None:
            return cached
        thumbnail = self._message_thumbnail(message)
        if thumbnail is None:
            return None
        if client is None:
            client = await self.get_client()

        cache_dir = self._thumbnail_cache_directory(self.session_dir, dialog_id)
        cache_dir.mkdir(parents=True, exist_ok=True)
        unique_id = re.sub(
            r"[^0-9A-Za-z_.-]",
            "_",
            str(getattr(thumbnail, "file_unique_id", "") or message_id),
        )[:24]
        target = cache_dir / f"{message_id}-{unique_id}.jpg"
        async with self._thumbnail_semaphore:
            if not target.exists() or target.stat().st_size == 0:
                temporary = target.with_suffix(target.suffix + ".part")
                if temporary.exists():
                    temporary.unlink()
                downloaded = await client.download_media(
                    thumbnail.file_id, file_name=str(temporary), block=True
                )
                if downloaded is None or not temporary.exists():
                    raise RuntimeError("Telegram 缩略图缓存下载失败")
                temporary.replace(target)
        return target

    @staticmethod
    def _ffmpeg_executable() -> str:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()

    def generate_video_thumbnail(
        self,
        dialog_id: str,
        message_id: int,
        source_path: Path,
    ) -> Path | None:
        """Generate and cache a poster frame from the downloaded video."""

        message_id = int(message_id)
        if message_id <= 0 or not source_path.is_file():
            return None
        cached = self.get_cached_message_thumbnail_file(dialog_id, message_id)
        if cached is not None:
            return cached

        cache_dir = self._thumbnail_cache_directory(self.session_dir, dialog_id)
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{message_id}-local.jpg"
        temporary = cache_dir / f"{message_id}-local.part.jpg"

        def render(seek_seconds: str) -> bool:
            command = [
                self._ffmpeg_executable(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-ss",
                seek_seconds,
                "-i",
                str(source_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:360:force_original_aspect_ratio=decrease",
                "-q:v",
                "3",
                str(temporary),
            ]
            try:
                result = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError):
                logger.warning(
                    "Unable to generate thumbnail for message %s",
                    message_id,
                    exc_info=True,
                )
                return False
            if (
                result.returncode != 0
                or not temporary.is_file()
                or temporary.stat().st_size <= 0
            ):
                logger.info(
                    "ffmpeg could not render a thumbnail for message %s: %s",
                    message_id,
                    str(getattr(result, "stderr", "") or "")[-500:].strip(),
                )
                temporary.unlink(missing_ok=True)
                return False
            return True

        try:
            if render("0.5") or render("0"):
                temporary.replace(target)
                return target
        except Exception:
            logger.warning(
                "Unable to cache generated thumbnail for message %s",
                message_id,
                exc_info=True,
            )
        finally:
            temporary.unlink(missing_ok=True)
        return None

    async def get_message_media_stream(
        self,
        dialog_id: str,
        message_id: int,
        *,
        client: Client | None = None,
        cache_key: str | None = None,
    ) -> tuple[Callable[[int, int], AsyncIterator[bytes]], str, int]:
        if client is None:
            client = await self.get_client()
        message = await self._get_message_object(
            client, dialog_id, message_id, cache_key=cache_key
        )
        media_type, media = self._message_media(message)
        if media is None:
            raise ValueError("该消息不包含可播放媒体")

        total_size = int(getattr(media, "file_size", 0) or 0)
        if total_size <= 0:
            raise ValueError("无法读取媒体文件大小")

        file_name = str(getattr(media, "file_name", "") or "")
        mime_type = (
            str(getattr(media, "mime_type", "") or "")
            or mimetypes.guess_type(file_name)[0]
            or {
                "photo": "image/jpeg",
                "video": "video/mp4",
                "video_note": "video/mp4",
                "animation": "video/mp4",
                "audio": "audio/mpeg",
                "voice": "audio/ogg",
            }.get(media_type)
            or "application/octet-stream"
        )

        def stream_range(start: int, end: int) -> AsyncIterator[bytes]:
            start = max(0, int(start))
            end = min(int(end), total_size - 1)
            if start > end or start >= total_size:
                raise ValueError("请求范围超出媒体大小")

            async def chunks() -> AsyncIterator[bytes]:
                cursor = start
                attempt = 0
                while cursor <= end:
                    attempt += 1
                    try:
                        active_message = message
                        if attempt > 1:
                            active_message = await self._get_message_object(
                                client,
                                dialog_id,
                                message_id,
                                cache_key=cache_key,
                                refresh=True,
                            )
                        remaining = end - cursor + 1
                        chunk_offset = cursor // TELEGRAM_STREAM_CHUNK_SIZE
                        chunk_limit = max(
                            1,
                            end // TELEGRAM_STREAM_CHUNK_SIZE - chunk_offset + 1,
                        )
                        skip = cursor % TELEGRAM_STREAM_CHUNK_SIZE
                        first = True
                        async for chunk in client.stream_media(
                            active_message,
                            offset=chunk_offset,
                            limit=chunk_limit,
                        ):
                            data = bytes(chunk)
                            if first:
                                data = data[skip:]
                                first = False
                            if not data:
                                continue
                            if len(data) > remaining:
                                data = data[:remaining]
                            cursor += len(data)
                            yield data
                            if cursor > end:
                                return
                            remaining = end - cursor + 1
                        raise RuntimeError("Telegram 在线播放流提前结束")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        if attempt >= TELEGRAM_STREAM_RETRY_ATTEMPTS:
                            raise
                        delay = TELEGRAM_STREAM_RETRY_DELAYS[
                            min(attempt - 1, len(TELEGRAM_STREAM_RETRY_DELAYS) - 1)
                        ]
                        logger.warning(
                            "Telegram media stream interrupted for message %s at byte %s; retrying (%s/%s): %s",
                            message_id,
                            cursor,
                            attempt,
                            TELEGRAM_STREAM_RETRY_ATTEMPTS,
                            exc,
                        )
                        await asyncio.sleep(delay)

            return chunks()

        return stream_range, mime_type, total_size

    async def get_message_media_file(
        self, dialog_id: str, message_id: int
    ) -> tuple[Path, str]:
        client = await self.get_client()
        message = await self._get_message_object(client, dialog_id, message_id)
        media_type, media = self._message_media(message)
        if media is None:
            raise ValueError("该消息不包含可预览媒体")

        file_name = str(getattr(media, "file_name", "") or "")
        suffix = Path(file_name).suffix.lower()
        if not suffix:
            mime_type = str(getattr(media, "mime_type", "") or "")
            suffix = {
                "photo": ".jpg",
                "video": ".mp4",
                "video_note": ".mp4",
                "animation": ".mp4",
                "audio": ".mp3",
                "voice": ".ogg",
            }.get(media_type) or (mimetypes.guess_extension(mime_type) if mime_type else None) or ".bin"
        cache_dir = self.session_dir / "preview_cache" / re.sub(r"[^0-9A-Za-z_.-]", "_", str(dialog_id))
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = cache_dir / f"{message_id}{suffix}"
        async with self._preview_lock:
            if not target.exists() or target.stat().st_size == 0:
                temporary = target.with_suffix(target.suffix + ".part")
                if temporary.exists():
                    temporary.unlink()
                downloaded = await client.download_media(
                    message, file_name=str(temporary), block=True
                )
                if downloaded is None or not temporary.exists():
                    raise RuntimeError("Telegram 媒体缓存下载失败")
                temporary.replace(target)
        mime_type = (
            mimetypes.guess_type(str(target))[0]
            or getattr(media, "mime_type", None)
            or "application/octet-stream"
        )
        return target, str(mime_type)

    async def logout(self) -> None:
        self._dialog_peers.clear()
        self._message_objects.clear()
        self._message_cache.clear()
        async with self._lock:
            client = self._client
            self._client = None
        if client is not None:
            try:
                if client.is_connected:
                    await client.log_out()
            except Exception:
                pass
            finally:
                try:
                    await client.disconnect()
                except Exception:
                    pass
        for path in self.session_dir.glob("downloader.session*"):
            if path.exists():
                path.unlink()
        self.settings.set_telegram_connected(False)

    async def close(self) -> None:
        await self._discard_pending()
        async with self._lock:
            client = self._client
            self._client = None
        if client is not None and client.is_connected:
            storage = getattr(client, "storage", None)
            save = getattr(storage, "save", None)
            if callable(save):
                try:
                    await save()
                except Exception:
                    logger.warning("Unable to persist Telegram peer cache", exc_info=True)
            await client.disconnect()
