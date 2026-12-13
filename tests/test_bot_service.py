from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from pyrogram import enums
from pyrogram.errors import ChannelInvalid, ChatForwardsRestricted

from app.bot_service import BotService, normalize_chat_ref
from app.database import Database


def _message(message_id: int, text: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        date=None,
        caption=text,
        text=text,
        audio=None,
        document=None,
        photo=None,
        video=None,
        voice=None,
        video_note=None,
        animation=None,
    )


def _service(tmp_path: Path, client=None) -> tuple[BotService, Database]:
    database = Database(tmp_path / "app.db")
    database.initialize()
    telegram = SimpleNamespace(get_client=lambda: _async_value(client))
    settings = SimpleNamespace(telegram_connected=True)
    service = BotService(
        database,
        settings,
        telegram,
        SimpleNamespace(),
        enabled=False,
    )
    return service, database


async def _async_value(value):
    return value


def test_normalize_chat_ref_supports_ids_usernames_and_links():
    assert normalize_chat_ref("-1001234567890") == "-1001234567890"
    assert normalize_chat_ref("@demo_channel") == "@demo_channel"
    assert normalize_chat_ref("https://t.me/demo_channel/10") == "@demo_channel"
    assert normalize_chat_ref("https://t.me/c/123456789/42") == "-100123456789"


def test_normalize_chat_ref_rejects_private_invite_links():
    with pytest.raises(ValueError):
        normalize_chat_ref("https://t.me/+private_invite")


@pytest.mark.asyncio
async def test_create_rule_resolves_chats_and_starts_from_earliest_history(tmp_path: Path):
    class FakeClient:
        async def get_chat(self, ref):
            return {
                "@source": SimpleNamespace(id=-100111, title="Source"),
                "@target": SimpleNamespace(id=-100222, title="Target"),
            }[ref]

    service, database = _service(tmp_path, FakeClient())

    rule = await service.create_rule(
        source_chat="@source",
        target_chat="@target",
        filter_expression="media_type == 'video'",
    )

    assert rule["source_chat"] == "-100111"
    assert rule["target_chat"] == "-100222"
    assert rule["last_message_id"] == 0
    assert database.get_forward_rule(rule["id"])["source_title"] == "Source"


@pytest.mark.asyncio
async def test_create_rule_refreshes_numeric_channel_peer_cache(tmp_path: Path):
    class FakeClient:
        ready = False

        async def get_chat(self, ref):
            if ref == -100111 and not self.ready:
                raise ChannelInvalid(
                    value=None,
                    rpc_name="channels.GetChannels",
                )
            return {
                -100111: SimpleNamespace(id=-100111, title="Source"),
                "@source": SimpleNamespace(id=-100111, title="Source"),
                "@target": SimpleNamespace(id=-100222, title="Target"),
            }[ref]

    client = FakeClient()

    async def list_dialogs(limit):
        assert limit == 1000
        client.ready = True
        return [
            {
                "id": "-100111",
                "title": "Source",
                "username": "source",
            }
        ]

    database = Database(tmp_path / "app.db")
    database.initialize()
    telegram = SimpleNamespace(
        get_client=lambda: _async_value(client),
        list_dialogs=list_dialogs,
    )
    service = BotService(
        database,
        SimpleNamespace(telegram_connected=True),
        telegram,
        SimpleNamespace(),
        enabled=False,
    )

    rule = await service.create_rule(
        source_chat="-100111",
        target_chat="@target",
    )

    assert rule["source_chat"] == "-100111"
    assert rule["source_title"] == "Source"


@pytest.mark.asyncio
async def test_copy_message_reuses_source_message_without_bot_resolution(tmp_path: Path):
    service, _ = _service(tmp_path)
    copied = []

    class FakeClient:
        async def copy_message(self, **kwargs):
            raise AssertionError("source message object should be reused")

    async def copy_message(**kwargs):
        copied.append(kwargs)

    message = SimpleNamespace(id=88, copy=copy_message)

    await service._copy_message(
        FakeClient(),
        -100111,
        "@target",
        message,
    )

    assert copied == [{"chat_id": "@target"}]


@pytest.mark.asyncio
async def test_copy_message_reports_forwarding_restriction(tmp_path: Path):
    service, _ = _service(tmp_path)

    async def copy_message(**kwargs):
        raise ChatForwardsRestricted(
            value=None,
            rpc_name="messages.SendMedia",
        )

    message = SimpleNamespace(id=89, copy=copy_message)

    with pytest.raises(ValueError, match="禁止转发/保存"):
        await service._copy_message(
            SimpleNamespace(),
            -100111,
            "@target",
            message,
        )


@pytest.mark.asyncio
async def test_copy_message_reuploads_protected_video_as_new_message(tmp_path: Path):
    service, _ = _service(tmp_path)
    uploaded = []

    class FakeClient:
        async def copy_message(self, **kwargs):
            raise AssertionError("protected messages must not use copy_message")

        async def send_video(self, chat_id, video, **kwargs):
            uploaded.append((chat_id, video, kwargs))
            assert Path(video).read_bytes() == b"video"

    async def download(*, file_name):
        Path(file_name).write_bytes(b"video")
        return file_name

    message = _message(90, "")
    message.has_protected_content = True
    message.caption = "受限视频标题"
    message.caption_entities = []
    message.entities = []
    message.video = SimpleNamespace(
        file_name="original.mp4",
        mime_type="video/mp4",
        file_size=5,
        duration=61,
        width=1920,
        height=1080,
        supports_streaming=True,
    )
    message.download = download

    await service._copy_message(FakeClient(), -100111, -100222, message)

    assert len(uploaded) == 1
    chat_id, media_path, kwargs = uploaded[0]
    assert chat_id == -100222
    assert Path(media_path).suffix == ".mp4"
    assert not Path(media_path).exists()
    assert kwargs == {
        "caption": "受限视频标题",
        "parse_mode": enums.ParseMode.DISABLED,
        "duration": 61,
        "width": 1920,
        "height": 1080,
        "file_name": "original.mp4",
        "supports_streaming": True,
    }


@pytest.mark.asyncio
async def test_copy_message_falls_back_to_photo_upload_when_copy_is_restricted(
    tmp_path: Path,
):
    service, _ = _service(tmp_path)
    uploaded = []

    class FakeClient:
        async def send_photo(self, chat_id, photo, **kwargs):
            uploaded.append((chat_id, photo, kwargs))
            assert Path(photo).read_bytes() == b"photo"

    async def copy_message(**kwargs):
        raise ChatForwardsRestricted(
            value=None,
            rpc_name="messages.SendMedia",
        )

    async def download(*, file_name):
        Path(file_name).write_bytes(b"photo")
        return file_name

    message = _message(91, "")
    message.copy = copy_message
    message.caption = "photo caption"
    message.caption_entities = []
    message.entities = []
    message.photo = SimpleNamespace(file_size=5)
    message.download = download

    await service._copy_message(FakeClient(), -100111, -100222, message)

    assert len(uploaded) == 1
    chat_id, media_path, kwargs = uploaded[0]
    assert chat_id == -100222
    assert Path(media_path).suffix == ".jpg"
    assert kwargs == {
        "caption": "photo caption",
        "parse_mode": enums.ParseMode.DISABLED,
    }


@pytest.mark.asyncio
async def test_copy_message_reuploads_protected_text_without_forward_header(
    tmp_path: Path,
):
    service, _ = _service(tmp_path)
    sent = []

    class FakeClient:
        async def send_message(self, chat_id, text, **kwargs):
            sent.append((chat_id, text, kwargs))

    message = _message(92, "pure text")
    message.has_protected_content = True
    message.entities = []

    await service._copy_message(FakeClient(), -100111, -100222, message)

    assert sent == [
        (
            -100222,
            "pure text",
            {
                "parse_mode": enums.ParseMode.DISABLED,
                "entities": None,
            },
        )
    ]


@pytest.mark.asyncio
async def test_collect_after_returns_oldest_unprocessed_batch(tmp_path: Path):
    class FakeClient:
        async def get_chat_history(self, chat_id, *, limit, offset_id, min_id):
            batches = {
                0: [_message(6), _message(5), _message(4)],
                4: [_message(3), _message(2), _message(1)],
            }
            for message in batches.get(offset_id, []):
                yield message

    messages = await BotService._collect_after(
        FakeClient(), -100111, 0, max_messages=3
    )

    assert [message.id for message in messages] == [1, 2, 3]


@pytest.mark.asyncio
async def test_update_rule_allows_resetting_checkpoint_to_earliest(tmp_path: Path):
    service, database = _service(tmp_path)
    rule = database.create_forward_rule(
        source_chat="-100111",
        source_title="Source",
        target_chat="-100222",
        target_title="Target",
        filter_expression="",
        enabled=True,
        last_message_id=500,
    )

    updated = await service.update_rule(rule["id"], start_message_id=0)

    assert updated is not None
    assert updated["last_message_id"] == 0


@pytest.mark.asyncio
async def test_check_rule_forwards_new_matching_messages_in_order(tmp_path: Path):
    copied = []

    class FakeClient:
        async def get_chat_history(self, chat_id, **kwargs):
            if kwargs.get("offset_id"):
                return
            for message in (_message(13, "three"), _message(12, "two"), _message(11, "one")):
                yield message

        async def copy_message(self, chat_id, from_chat_id, message_id):
            copied.append((chat_id, from_chat_id, message_id))

    service, database = _service(tmp_path, FakeClient())
    rule = database.create_forward_rule(
        source_chat="-100111",
        source_title="Source",
        target_chat="-100222",
        target_title="Target",
        filter_expression="message_id >= 12",
        enabled=True,
        last_message_id=10,
    )

    result = await service.check_rule(rule["id"])

    assert copied == [(-100222, -100111, 12), (-100222, -100111, 13)]
    assert result == {
        "rule_id": rule["id"],
        "forwarded": 2,
        "skipped": 1,
        "checked": 3,
    }
    updated = database.get_forward_rule(rule["id"])
    assert updated["last_message_id"] == 13
    assert updated["forwarded_count"] == 2
    assert updated["last_error"] is None


@pytest.mark.asyncio
async def test_check_rule_repairs_channel_invalid_peer_before_forwarding(tmp_path: Path):
    copied = []

    class FakeClient:
        ready = False

        async def resolve_peer(self, chat_id):
            if not self.ready:
                raise ChannelInvalid(
                    value=None,
                    rpc_name="channels.GetChannels",
                )
            return chat_id

        async def get_chat(self, chat_id):
            if not self.ready:
                raise ChannelInvalid(
                    value=None,
                    rpc_name="channels.GetChannels",
                )
            return SimpleNamespace(id=int(chat_id), title=f"Chat {chat_id}")

        async def get_chat_history(self, chat_id, **kwargs):
            if not kwargs.get("offset_id"):
                yield _message(11, "one")

        async def copy_message(self, chat_id, from_chat_id, message_id):
            copied.append((chat_id, from_chat_id, message_id))

    client = FakeClient()
    refresh_calls = 0

    async def list_dialogs(limit):
        nonlocal refresh_calls
        assert limit == 1000
        refresh_calls += 1
        client.ready = True
        return [
            {"id": "-100111", "title": "Source", "username": "source"},
            {"id": "-100222", "title": "Target", "username": "target"},
        ]

    database = Database(tmp_path / "app.db")
    database.initialize()
    service = BotService(
        database,
        SimpleNamespace(telegram_connected=True),
        SimpleNamespace(
            get_client=lambda: _async_value(client),
            list_dialogs=list_dialogs,
        ),
        SimpleNamespace(),
        enabled=False,
    )
    rule = database.create_forward_rule(
        source_chat="-100111",
        source_title="Source",
        target_chat="-100222",
        target_title="Target",
        filter_expression="",
        enabled=True,
        last_message_id=10,
    )

    result = await service.check_rule(rule["id"])

    assert refresh_calls == 1
    assert copied == [(-100222, -100111, 11)]
    assert result["forwarded"] == 1
    assert database.get_forward_rule(rule["id"])["last_error"] is None


@pytest.mark.asyncio
async def test_check_rule_keeps_failed_message_as_next_checkpoint(tmp_path: Path):
    class FakeClient:
        async def get_chat_history(self, chat_id, **kwargs):
            if not kwargs.get("offset_id"):
                yield _message(11, "one")

        async def copy_message(self, chat_id, from_chat_id, message_id):
            raise RuntimeError("flood wait")

    service, database = _service(tmp_path, FakeClient())
    rule = database.create_forward_rule(
        source_chat="-100111",
        source_title="Source",
        target_chat="-100222",
        target_title="Target",
        filter_expression="",
        enabled=True,
        last_message_id=10,
    )

    with pytest.raises(RuntimeError, match="flood wait"):
        await service.check_rule(rule["id"])

    updated = database.get_forward_rule(rule["id"])
    assert updated["last_message_id"] == 10
    assert updated["last_error"] == "flood wait"


@pytest.mark.asyncio
async def test_bot_service_starts_handlers_and_reports_status(tmp_path: Path):
    database = Database(tmp_path / "app.db")
    database.initialize()

    class FakeUserClient:
        async def get_me(self):
            return SimpleNamespace(id=77)

    class FakeBot:
        def __init__(self):
            self.is_connected = False
            self.handlers = []
            self.commands = []

        def add_handler(self, handler):
            self.handlers.append(handler)

        async def start(self):
            self.is_connected = True

        async def stop(self):
            self.is_connected = False

        async def get_me(self):
            return SimpleNamespace(id=9001, username="demo_bot")

        async def set_bot_commands(self, commands):
            self.commands = commands

    bot_client = FakeBot()
    telegram = SimpleNamespace(
        get_client=lambda: _async_value(FakeUserClient()),
        create_bot_client=lambda token: bot_client,
    )
    settings = SimpleNamespace(
        get_bot_token=lambda: "123:token",
        telegram_connected=True,
    )
    service = BotService(
        database,
        settings,
        telegram,
        SimpleNamespace(),
        enabled=True,
        monitor_interval=60,
    )

    status = await service.start()

    assert status["running"] is True
    assert status["username"] == "demo_bot"
    assert len(bot_client.handlers) == 2
    assert [command.command for command in bot_client.commands] == [
        "start",
        "help",
        "download",
        "forward",
        "listen_forward",
        "stop_listen",
    ]
    await service.stop()


@pytest.mark.asyncio
async def test_bot_help_only_responds_to_owner(tmp_path: Path):
    service, _ = _service(tmp_path)
    service._owner_id = 77
    sent = []

    class FakeBot:
        async def send_message(self, chat_id, text):
            sent.append((chat_id, text))

    bot = FakeBot()
    await service._handle_command(
        bot,
        SimpleNamespace(
            chat=SimpleNamespace(id=10),
            from_user=SimpleNamespace(id=88),
            text="/start",
        ),
    )
    assert sent == []

    await service._handle_command(
        bot,
        SimpleNamespace(
            chat=SimpleNamespace(id=10),
            from_user=SimpleNamespace(id=77),
            text="/start",
        ),
    )
    assert sent and "/listen_forward" in sent[0][1]

def test_resume_client_for_only_returns_connected_bot_client(tmp_path: Path):
    service, _ = _service(tmp_path)
    connected = SimpleNamespace(is_connected=True)
    service._bot = connected

    assert service.resume_client_for("bot:123") is connected
    assert service.resume_client_for("@channel") is None

    service._bot = SimpleNamespace(is_connected=False)
    assert service.resume_client_for("bot:123") is None
