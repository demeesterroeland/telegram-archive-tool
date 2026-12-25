import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telethon.tl.types import MessageMediaPhoto

from chatsync import telegram_source
from chatsync.telegram_source import (ChatNotFound, download_media_tg,
                                      fetch_telegram, save_media_tg)

NOW = datetime(2026, 1, 20, 12, 0, tzinfo=timezone.utc)


class FakeMessage(SimpleNamespace):
    def __init__(self, id, days_ago=0, raw_text="hi", out=False, sender=None,
                 media=None, text=None):
        # Telethon's .text puts the Markdown markers back; .raw_text is as typed.
        super().__init__(id=id, date=NOW - timedelta(days=days_ago),
                         raw_text=raw_text, text=text or raw_text, out=out,
                         sender_id=7, media=media, sender=sender)

    async def get_sender(self):
        return self.sender


class FakeClient:
    """Serves messages newest first and records which ones were consumed."""

    def __init__(self, messages=(), entity_error=None, dialogs=(), by_entity=None):
        self.by_entity = by_entity or {}
        self.messages = list(messages)
        self.entity_error = entity_error
        self.dialogs = list(dialogs)
        self.consumed = []

    async def get_entity(self, chat):
        if self.entity_error:
            raise self.entity_error
        return SimpleNamespace(title=chat)

    async def iter_dialogs(self):
        for dialog in self.dialogs:
            yield dialog

    async def iter_messages(self, entity):
        self.entity = entity
        if getattr(entity, "id", None) in self.by_entity:
            for message in self.by_entity[entity.id]:
                yield message
            return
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
    [message] = fetch(FakeClient([FakeMessage(1, raw_text=None)]), tmp_path)
    assert message.date == NOW
    assert message.date.utcoffset() == NOW.astimezone().utcoffset()
    assert message.text == ""
    assert message.media is None


def test_fetch_downloads_media(tmp_path, monkeypatch):
    calls = []

    async def fake_download(client, message, media_dir):
        calls.append((message.id, media_dir))
        return {"type": "voice", "path": f"{media_dir}/a.ogg", "filename": "a.ogg"}

    monkeypatch.setattr(telegram_source, "save_media_tg", fake_download)
    [message] = fetch(FakeClient([FakeMessage(1, media=object())]), tmp_path)
    assert calls == [(1, str(tmp_path))]
    assert message.media == {"type": "voice", "path": f"{tmp_path}/a.ogg",
                             "filename": "a.ogg"}


@pytest.mark.parametrize("error", [ValueError("no such chat"), TypeError("bad")])
def test_unknown_chat_raises(tmp_path, error):
    client = FakeClient(entity_error=error)
    with pytest.raises(ChatNotFound):
        fetch(client, tmp_path)


def test_other_lookup_errors_keep_their_type(tmp_path):
    client = FakeClient(entity_error=ConnectionError("offline"))
    with pytest.raises(ConnectionError):
        fetch(client, tmp_path)


def test_fetch_keeps_text_as_typed(tmp_path):
    message = FakeMessage(1, raw_text="so bold", text="so **bold**")
    assert fetch(FakeClient([message]), tmp_path)[0].text == "so bold"


# ─── Media download ──────────────────────────────────────────────────────────

class DownloadClient:
    """Writes the start of a file, then fails if told to."""

    def __init__(self, error=None, writes=True):
        self.error = error
        self.writes = writes
        self.targets = []

    async def download_media(self, message, path):
        self.targets.append(path)
        if self.writes:
            Path(path).write_bytes(b"half" if self.error else b"whole")
        if self.error:
            raise self.error


def photo_message(raw_text="look"):
    photo = SimpleNamespace(id=5, date=NOW)
    return FakeMessage(1, raw_text=raw_text, media=MessageMediaPhoto(photo=photo))


def test_download_goes_through_a_part_file(tmp_path):
    client = DownloadClient()
    media = asyncio.run(save_media_tg(client, photo_message(), str(tmp_path)))

    assert client.targets == [media["path"] + ".part"]
    assert Path(media["path"]).read_bytes() == b"whole"
    assert [p.name for p in tmp_path.iterdir()] == [media["filename"]]


@pytest.mark.parametrize("client", [
    DownloadClient(error=ConnectionError("lost")),
    DownloadClient(writes=False),
])
def test_failed_download_leaves_no_file(tmp_path, client):
    with pytest.raises(OSError):
        asyncio.run(save_media_tg(client, photo_message(), str(tmp_path)))
    assert list(tmp_path.iterdir()) == []


def test_legacy_download_returns_none_on_failure(tmp_path):
    client = DownloadClient(error=ConnectionError("lost"))
    assert asyncio.run(
        download_media_tg(client, photo_message(), str(tmp_path))) is None


@pytest.mark.parametrize("text, expected", [
    ("look", "look\n[media download failed]"),
    ("", "[media download failed]"),
])
def test_failed_download_keeps_message_with_note(tmp_path, text, expected):
    client = FakeClient([photo_message(text)])
    client.download_media = DownloadClient(error=ConnectionError()).download_media

    [message] = fetch(client, tmp_path)

    assert (message.text, message.media) == (expected, None)


def dialog(name, entity_id):
    return SimpleNamespace(name=name, entity=SimpleNamespace(id=entity_id))


def test_group_title_is_found_among_dialogs(tmp_path):
    client = FakeClient(entity_error=ValueError("not cached"),
                        dialogs=[dialog("Bobby", 1), dialog("Bob", 2)])
    fetch(client, tmp_path)
    assert client.entity.id == 2


def test_title_shared_by_two_chats_is_refused(tmp_path):
    client = FakeClient(entity_error=ValueError("not cached"),
                        dialogs=[dialog("Bob", 1), dialog("Bob", 2)])
    with pytest.raises(ChatNotFound, match="not unique"):
        fetch(client, tmp_path)


def test_migrated_group_uses_live_chat_and_adds_old_messages(tmp_path):
    old = SimpleNamespace(id=7, deactivated=True,
                          migrated_to=SimpleNamespace(channel_id=2))
    live = SimpleNamespace(id=2)
    client = FakeClient(
        entity_error=ValueError("not cached"),
        dialogs=[SimpleNamespace(name="Bob", entity=live),
                 SimpleNamespace(name="Bob", entity=old)],
        by_entity={2: [FakeMessage(1, raw_text="new", out=True)],
                   7: [FakeMessage(1, days_ago=1, raw_text="old", out=True)]})
    messages = fetch(client, tmp_path)
    assert [(m.key, m.text) for m in messages] == [("tg:1", "new"), ("tg:7:1", "old")]


def test_deferred_fetch_lists_missing_files_without_downloading(tmp_path, monkeypatch):
    import chatsync.telegram_source as ts

    def info(message, media_dir):
        return {"type": "photo", "filename": f"{message.id}.jpg",
                "path": str(Path(media_dir) / f"{message.id}.jpg")}

    async def no_download(*args):
        raise AssertionError("downloaded during the text pass")

    monkeypatch.setattr(ts, "media_info_tg", info)
    monkeypatch.setattr(ts, "_download", no_download)
    (tmp_path / "1.jpg").write_bytes(b"already here")
    client = FakeClient([FakeMessage(2, media=object()), FakeMessage(1, media=object())])
    downloads = []

    messages = asyncio.run(fetch_telegram(client, "Bob", tmp_path, None, downloads))

    assert [m.media["filename"] for m in messages] == ["2.jpg", "1.jpg"]
    assert [(msg.id, path) for msg, path in downloads] == [(2, str(tmp_path / "2.jpg"))]


def test_download_all_counts_failures(tmp_path, monkeypatch):
    import chatsync.telegram_source as ts

    done = []

    async def download(client, message, path):
        if message == "bad":
            raise ConnectionError("lost")
        done.append(path)

    monkeypatch.setattr(ts, "_download", download)
    pairs = [("ok", str(tmp_path / "a")), ("bad", str(tmp_path / "b"))]
    assert asyncio.run(ts.download_all(None, pairs)) == 1
    assert done == [str(tmp_path / "a")]


def test_missing_media_of_stored_messages_is_queued(tmp_path, monkeypatch):
    import chatsync.telegram_source as ts

    def info(message, media_dir):
        return {"type": "voice", "filename": f"{message.id}.ogg",
                "path": str(Path(media_dir) / f"{message.id}.ogg")}

    monkeypatch.setattr(ts, "media_info_tg", info)
    old = SimpleNamespace(id=7, deactivated=True,
                          migrated_to=SimpleNamespace(channel_id=2))
    live = SimpleNamespace(id=2)
    stored = {(2, 5): FakeMessage(5, media=object()),
              (2, 6): FakeMessage(6, media=object()),
              (7, 3): FakeMessage(3, media=object()),
              (2, 9): FakeMessage(9, media=object())}
    requests = []

    class Client(FakeClient):
        async def get_messages(self, entity, ids):
            requests.append((entity.id, list(ids)))
            # Message 8 was deleted: Telegram answers None.
            return [stored.get((entity.id, i)) for i in ids]

    client = Client(
        entity_error=ValueError("not cached"),
        dialogs=[SimpleNamespace(name="Bob", entity=live),
                 SimpleNamespace(name="Bob", entity=old)],
        by_entity={2: [FakeMessage(9, media=object())], 7: []})
    (tmp_path / "6.ogg").write_bytes(b"already here")
    downloads = []

    asyncio.run(fetch_telegram(client, "Bob", tmp_path, NOW, downloads,
                               ("tg:5", "tg:6", "tg:8", "tg:9", "tg:7:3",
                                "tg:4:1")))

    assert sorted(requests) == [(2, [5, 6, 8, 9]), (7, [3])]
    # 9 is in the window and queued once; 6 is on disk; 4 is no source here.
    assert sorted(path for _, path in downloads) == [
        str(tmp_path / n) for n in ("3.ogg", "5.ogg", "9.ogg")]


def test_missing_media_is_asked_in_batches_of_100(tmp_path, monkeypatch):
    sizes = []

    class Client(FakeClient):
        async def get_messages(self, entity, ids):
            sizes.append(len(ids))
            return [None] * len(ids)

    missing = tuple(f"tg:{i}" for i in range(1, 251))
    asyncio.run(fetch_telegram(Client(), "Bob", tmp_path, None, [], missing))
    assert sizes == [100, 100, 50]
