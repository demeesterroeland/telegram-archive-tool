import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from chatsync import telegram_source
from chatsync.telegram_source import ChatNotFound, fetch_telegram

NOW = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)


class FakeMessage(SimpleNamespace):
    def __init__(self, id, days_ago=0, text="hi", out=False, sender=None, media=None):
        super().__init__(id=id, date=NOW - timedelta(days=days_ago), text=text,
                         out=out, sender_id=7, media=media, sender=sender)

    async def get_sender(self):
        return self.sender


class FakeClient:
    """Serves messages newest first and records which ones were consumed."""

    def __init__(self, messages=(), entity_error=None):
        self.messages = list(messages)
        self.entity_error = entity_error
        self.consumed = []

    async def get_entity(self, chat):
        if self.entity_error:
            raise self.entity_error
        return SimpleNamespace(title=chat)

    async def iter_messages(self, entity):
        for message in self.messages:
            self.consumed.append(message.id)
            yield message


def fetch(client, tmp_path, since=None):
    return asyncio.run(fetch_telegram(client, "Bob", tmp_path, since))


def test_fetch_stops_at_since(tmp_path):
    client = FakeClient([FakeMessage(4, 1), FakeMessage(3, 5),
                         FakeMessage(2, 10), FakeMessage(1, 11)])
    messages = fetch(client, tmp_path, NOW - timedelta(days=7))
    assert [m.key for m in messages] == ["tg:4", "tg:3"]
    assert client.consumed == [4, 3, 2]


def test_fetch_without_since_returns_all(tmp_path):
    client = FakeClient([FakeMessage(2, 1), FakeMessage(1, 4000)])
    assert [m.key for m in fetch(client, tmp_path)] == ["tg:2", "tg:1"]


def test_fetch_marks_me_and_keys(tmp_path):
    [message] = fetch(FakeClient([FakeMessage(42, out=True)]), tmp_path)
    assert (message.sender, message.key) == ("Me", "tg:42")


def test_fetch_names_other_sender(tmp_path):
    alice = SimpleNamespace(id=7, first_name="Alice", last_name=None)
    client = FakeClient([FakeMessage(2, sender=alice), FakeMessage(1, sender=None)])
    assert [m.sender for m in fetch(client, tmp_path)] == ["Alice", "7"]


def test_fetch_converts_date_and_missing_text(tmp_path):
    [message] = fetch(FakeClient([FakeMessage(1, text=None)]), tmp_path)
    assert message.date == NOW
    assert message.date.utcoffset() == NOW.astimezone().utcoffset()
    assert message.text == ""
    assert message.media is None


def test_fetch_downloads_media(tmp_path, monkeypatch):
    calls = []

    async def fake_download(client, message, media_dir):
        calls.append((message.id, media_dir))
        return {"type": "voice", "path": f"{media_dir}/a.ogg", "filename": "a.ogg"}

    monkeypatch.setattr(telegram_source, "download_media_tg", fake_download)
    [message] = fetch(FakeClient([FakeMessage(1, media=object())]), tmp_path)
    assert calls == [(1, str(tmp_path))]
    assert message.media == {"type": "voice", "path": f"{tmp_path}/a.ogg",
                             "filename": "a.ogg"}


def test_unknown_chat_raises(tmp_path):
    client = FakeClient(entity_error=ValueError("no such chat"))
    with pytest.raises(ChatNotFound):
        fetch(client, tmp_path)
