import asyncio
import fcntl
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import telethon

from chatsync import cli, config, runner
from chatsync.config import ChatConfig, SyncConfig
from chatsync.signal_source import SignalExportError
from chatsync.store import Message, load_store, save_store
from chatsync.telegram_source import ChatNotFound

REPO_ROOT = Path(__file__).resolve().parent.parent
DAY0 = datetime(2026, 12, 24, 8, 0, tzinfo=timezone(timedelta(hours=1)))
ALICE = ChatConfig("signal", "Alice", "alice")
BOB = ChatConfig("telegram", "Bob", "bob")
NOTIFY = cli.notify  # the real one; the sandbox replaces it


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch):
    """Keep every test away from the real archive, sessions and desktop."""
    notifications = []
    monkeypatch.setattr(config, "DEFAULT_ARCHIVE_DIR", tmp_path / "archive")
    monkeypatch.setattr(cli, "SESSIONS_DIR", tmp_path / "sessions")
    monkeypatch.setattr(cli, "notify", notifications.append)
    monkeypatch.delenv("CHAT_ARCHIVE_SYNC_CONFIG", raising=False)
    return notifications


def _config(tmp_path, *chats):
    return SyncConfig(
        output_dir=tmp_path / "private" / "chats", transcription="large-v3-turbo",
        describe_images=False, telegram_session="test", window_days=7,
        chats=list(chats or (ALICE, BOB)), archive_dir=tmp_path / "archive",
    )


def _config_file(tmp_path):
    path = tmp_path / "sync.toml"
    path.write_text(
        f'output_dir = "{tmp_path / "private" / "chats"}"\n'
        'telegram_session = "test"\n'
        "describe_images = false\n"
        '[[chat]]\nplatform = "signal"\nname = "Alice"\nslug = "alice"\n'
        '[[chat]]\nplatform = "telegram"\nname = "Bob"\nslug = "bob"\n',
        encoding="utf-8")
    return path


def _msg(key, sender="Alice", text="Hello", date=DAY0 - timedelta(hours=1), **kw):
    return Message(key=key, date=date, sender=sender, text=text, **kw)


def _signal(chats, since, archive_dir=None):
    return {c.slug: [_msg("sig:1")] for c in chats}


def _telegram(chat, since):
    return [_msg("tg:1", sender="Bob", text="Hi")]


def _raise(error):
    def fetch(*args, **kwargs):
        raise error

    return fetch


def _store(tmp_path, chat):
    path = tmp_path / "archive" / chat.platform / "output" / chat.slug / "store.json"
    return load_store(path, chat.platform, chat.name, chat.slug)


def _fake_fetchers(monkeypatch, signal=_signal, telegram=_telegram):
    closed = []

    class Fetcher:
        def __init__(self, session, archive_dir):
            pass

        def __call__(self, chat, since):
            return telegram(chat, since)

        def close(self):
            closed.append(True)

    monkeypatch.setattr(cli, "fetch_signal", signal)
    monkeypatch.setattr(cli, "TelegramFetcher", Fetcher)
    return closed


# ─── Runner ──────────────────────────────────────────────────────────────────

def test_first_run_writes_markdown_and_store(tmp_path):
    cfg = _config(tmp_path)
    windows = []

    def signal(chats, since):
        windows.append(since)
        return _signal(chats, since)

    def telegram(chat, since):
        windows.append(since)
        return _telegram(chat, since)

    results = runner.run_sync(cfg, DAY0, signal, telegram)

    assert windows == [None, None]
    assert [(r.slug, r.added, r.error) for r in results] == [
        ("alice", 1, None), ("bob", 1, None)]
    alice = (cfg.output_dir / "alice.md").read_text(encoding="utf-8")
    assert alice.startswith("# Alice (Signal)")
    assert "Hello" in alice
    assert str(tmp_path / "archive" / "signal" / "output" / "alice") in alice
    assert "Hi" in (cfg.output_dir / "bob.md").read_text(encoding="utf-8")
    for chat in (ALICE, BOB):
        assert _store(tmp_path, chat).last_sync == DAY0


def test_signal_is_fetched_one_chat_at_a_time(tmp_path):
    carol = ChatConfig("signal", "Carol", "carol")
    calls = []

    def signal(chats, since):
        calls.append([c.slug for c in chats])
        if chats[0].slug == "alice":
            raise ChatNotFound("Alice")
        return _signal(chats, since)

    results = runner.run_sync(_config(tmp_path, ALICE, carol), DAY0, signal,
                              _telegram)

    assert calls == [["alice"], ["carol"]]
    assert [r.error for r in results] == ["chat not found: Alice", None]


def test_failure_in_one_chat_does_not_stop_others(
        tmp_path, monkeypatch, sandbox):
    closed = _fake_fetchers(monkeypatch, telegram=_raise(ChatNotFound("Bob")))
    cfg = _config(tmp_path)

    results = runner.run_sync(cfg, DAY0, _signal,
                              _raise(ChatNotFound("Bob")))

    assert results[0].error is None
    assert results[1].error == "chat not found: Bob"
    assert (cfg.output_dir / "alice.md").exists()
    assert not (cfg.output_dir / "bob.md").exists()

    assert cli.main(["--config", str(_config_file(tmp_path))]) == 1
    assert sandbox == ["1 chat(s) failed"]
    assert closed == [True]


def test_signal_export_error_marks_nothing_deleted(tmp_path):
    cfg = _config(tmp_path, ALICE)
    runner.run_sync(cfg, DAY0, _signal, _telegram)
    markdown = cfg.output_dir / "alice.md"
    store = tmp_path / "archive" / "signal" / "output" / "alice" / "store.json"
    before = (markdown.read_bytes(), markdown.stat().st_mtime_ns,
              store.read_bytes())

    result, = runner.run_sync(
        cfg, DAY0 + timedelta(hours=1),
        _raise(SignalExportError("sigexport failed\n(exit 1)")), _telegram)

    assert result.error == "SignalExportError: sigexport failed (exit 1)"
    assert (result.added, result.deleted) == (0, 0)
    assert (markdown.read_bytes(), markdown.stat().st_mtime_ns,
            store.read_bytes()) == before


def test_second_run_uses_window(tmp_path):
    cfg = _config(tmp_path, BOB)
    windows = []

    def telegram(chat, since):
        windows.append(since)
        return _telegram(chat, since)

    runner.run_sync(cfg, DAY0, _signal, telegram)
    runner.run_sync(cfg, DAY0 + timedelta(days=1), _signal, telegram)

    assert windows == [None, DAY0 - timedelta(days=7)]


def test_clock_set_back_does_not_shrink_window(tmp_path):
    cfg = _config(tmp_path, BOB)
    windows = []

    def telegram(chat, since):
        windows.append(since)
        return _telegram(chat, since)

    runner.run_sync(cfg, DAY0, _signal, telegram)
    runner.run_sync(cfg, DAY0 - timedelta(days=1), _signal, telegram)

    assert windows[1] == DAY0 - timedelta(days=8)


def test_missing_message_is_marked_deleted_inside_window(tmp_path):
    cfg = _config(tmp_path, BOB)
    old = _msg("tg:1", date=DAY0 - timedelta(days=30))
    recent = _msg("tg:2")
    runner.run_sync(cfg, DAY0, _signal, lambda c, s: [old, recent])

    result, = runner.run_sync(cfg, DAY0 + timedelta(hours=1), _signal,
                              lambda c, s: [_msg("tg:3")])

    assert (result.added, result.deleted) == (1, 1)
    statuses = {m.key: m.status for m in _store(tmp_path, BOB).messages}
    assert statuses == {"tg:1": "active", "tg:2": "deleted", "tg:3": "active"}


def test_other_chats_take_in_remote_transcripts_during_the_media_work(
        tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB, ALICE)
    order = []

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        order.append(("work", Path(chat_dir).name))
        before_chunk()

    def apply(messages, chat_dir):
        order.append(("refresh", Path(chat_dir).name))
        return 1 if Path(chat_dir).name == "alice" else 0

    saved = []
    monkeypatch.setattr(runner, "process_media", process)
    monkeypatch.setattr(runner, "apply_cached", apply)
    real_write = runner.write_chat
    monkeypatch.setattr(runner, "write_chat",
                        lambda store, *a: (saved.append(store.slug),
                                           real_write(store, *a)))

    runner.run_sync(cfg, DAY0, _signal, _telegram)

    assert order == [("work", "bob"), ("refresh", "alice"),
                     ("work", "alice"), ("refresh", "bob")]
    # alice had a new transcript: written again between bob's chunks.
    assert saved.count("alice") == 3 and saved.count("bob") == 2


def test_finished_chat_is_not_marked_pending_again(tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB, ALICE)
    pending_saves = []

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        before_chunk()

    monkeypatch.setattr(runner, "process_media", process)
    monkeypatch.setattr(runner, "apply_cached", lambda messages, chat_dir: 1)
    real_write = runner.write_chat
    monkeypatch.setattr(
        runner, "write_chat",
        lambda store, title, now, d, out, pending=False: (
            pending_saves.append((store.slug, pending)),
            real_write(store, title, now, d, out, pending)))

    runner.run_sync(cfg, DAY0, _signal, _telegram)

    # bob's media work is over when alice's refresh writes bob again.
    assert pending_saves[-2:] == [("bob", False), ("alice", False)]


def test_media_failure_still_keeps_messages(tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB)
    monkeypatch.setattr(runner, "process_media",
                        _raise(ValueError("no model")))

    result, = runner.run_sync(cfg, DAY0, _signal, _telegram)

    assert (result.added, result.error) == (1, "ValueError: no model")
    assert _store(tmp_path, BOB).last_sync == DAY0
    assert (cfg.output_dir / "bob.md").exists()


def test_transcribed_count_and_arguments(tmp_path, monkeypatch):
    calls = []

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        calls.append((len(messages), chat_dir, transcription, describe))
        return 2

    monkeypatch.setattr(runner, "process_media", process)

    result, = runner.run_sync(_config(tmp_path, BOB), DAY0, _signal, _telegram)

    assert result.transcribed == 2
    assert calls == [(1, tmp_path / "archive" / "telegram" / "output" / "bob",
                      "large-v3-turbo", False)]


def test_markdown_and_store_are_written_before_media_processing(tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB)
    out = cfg.output_dir / "bob.md"
    seen = []

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        # The text messages are readable before any transcription starts.
        seen.append(("before", out.read_text(encoding="utf-8"),
                     _store(tmp_path, BOB).last_sync))
        messages[0].media = {"type": "voice", "path": "/x/a.ogg",
                             "filename": "a.ogg"}
        on_progress()
        seen.append(("progress", out.read_text(encoding="utf-8")))
        messages[0].media["transcription"] = "hallo"
        return 1

    monkeypatch.setattr(runner, "process_media", process)

    result, = runner.run_sync(cfg, DAY0, _signal, _telegram)

    assert result.transcribed == 1
    before, progress = seen
    assert "Hi" in before[1] and before[2] == DAY0
    assert "Transcript: pending" in progress[1]
    final = out.read_text(encoding="utf-8")
    assert '"hallo"' in final and "pending" not in final
    assert _store(tmp_path, BOB).messages[0].media["transcription"] == "hallo"



def test_every_chat_has_its_text_before_any_media_work(tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB, ALICE)
    started = []

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        started.append({p.name for p in cfg.output_dir.glob("*.md")})
        return 0

    monkeypatch.setattr(runner, "process_media", process)

    runner.run_sync(cfg, DAY0, _signal, _telegram)

    assert started[0] == {"bob.md", "alice.md"}



def test_signal_and_telegram_are_fetched_at_the_same_time(tmp_path):
    import threading

    both = threading.Barrier(2, timeout=5)

    def signal(chats, since, archive_dir=None):
        both.wait()  # would time out if Telegram were fetched afterwards
        return _signal(chats, since)

    def telegram(chat, since):
        both.wait()
        return _telegram(chat, since)

    results = runner.run_sync(_config(tmp_path, ALICE, BOB), DAY0, signal, telegram)
    assert [r.slug for r in results] == ["alice", "bob"]
    assert all(r.error is None for r in results)



def test_telegram_media_is_downloaded_after_every_text(tmp_path, monkeypatch):
    cfg = _config(tmp_path, BOB, ALICE)
    order = []

    def telegram(chat, since):
        return _telegram(chat, since)

    def download(chat):
        order.append(("download", sorted(p.name for p in cfg.output_dir.glob("*.md"))))
        return 2

    def process(messages, chat_dir, transcription, describe, on_progress=None,
                before_chunk=None):
        order.append(("media", chat_dir.name))
        return 0

    telegram.download = download
    monkeypatch.setattr(runner, "process_media", process)

    bob, alice = runner.run_sync(cfg, DAY0, _signal, telegram)

    assert order[0] == ("download", ["alice.md", "bob.md"])
    assert [o[0] for o in order] == ["download", "media", "media"]
    assert bob.error == "media download failed: 2" and alice.error is None


# ─── CLI ─────────────────────────────────────────────────────────────────────

def test_lock_held_exits_zero(tmp_path, monkeypatch, capsys):
    _fake_fetchers(monkeypatch, signal=_raise(AssertionError("fetched")))
    lock = tmp_path / "archive" / ".sync.lock"
    lock.parent.mkdir()
    with open(lock, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

        assert cli.main(["--config", str(_config_file(tmp_path))]) == 0

    assert "another sync is running" in capsys.readouterr().out
    assert not (tmp_path / "private").exists()


def test_report_appended(tmp_path, monkeypatch, sandbox):
    _fake_fetchers(monkeypatch)
    config = str(_config_file(tmp_path))

    assert cli.main(["--config", config]) == 0
    _fake_fetchers(monkeypatch, telegram=_raise(ChatNotFound("Bob")))
    assert cli.main(["--config", config]) == 1

    log = (tmp_path / "private" / "sync-log.md").read_text(encoding="utf-8")
    stamp = r"## \d{4}-\d\d-\d\d \d\d:\d\d\n"
    assert re.fullmatch(
        stamp
        + r"- alice: \+1 messages, 0 edited, 0 deleted, 0 transcribed\n"
        + r"- bob: \+1 messages, 0 edited, 0 deleted, 0 transcribed\n\n"
        + stamp
        + r"- alice: \+0 messages, 0 edited, 0 deleted, 0 transcribed\n"
        + r"- bob: ERROR chat not found: Bob\n\n", log), log
    assert sandbox == ["1 chat(s) failed"]


def test_archive_dir_from_config(tmp_path, monkeypatch):
    seen = []

    def signal(chats, since, archive_dir):
        seen.append(archive_dir)
        return _signal(chats, since)

    _fake_fetchers(monkeypatch, signal=signal)
    elsewhere = tmp_path / "elsewhere"
    path = _config_file(tmp_path)
    path.write_text(f'archive_dir = "{elsewhere}"\n'
                    + path.read_text(encoding="utf-8"), encoding="utf-8")

    assert cli.main(["--config", str(path)]) == 0

    assert seen == [elsewhere]
    assert (elsewhere / ".sync.lock").exists()
    assert (elsewhere / "signal" / "output" / "alice" / "store.json").exists()
    assert (elsewhere / "telegram" / "output" / "bob" / "store.json").exists()
    assert not (tmp_path / "archive").exists()


def test_config_path_from_environment(tmp_path, monkeypatch):
    _fake_fetchers(monkeypatch)
    monkeypatch.setenv("CHAT_ARCHIVE_SYNC_CONFIG", str(_config_file(tmp_path)))

    assert cli.main([]) == 0
    assert (tmp_path / "private" / "chats" / "alice.md").exists()


def test_config_missing_or_invalid(tmp_path, capsys):
    with pytest.raises(SystemExit) as exit_info:
        cli.main([])
    assert exit_info.value.code == 2

    assert cli.main(["--config", str(tmp_path / "nope.toml")]) == 1
    assert "cannot read config" in capsys.readouterr().err


def test_config_error_notifies_without_details(tmp_path, sandbox):
    assert cli.main(["--config", str(tmp_path / "nope.toml")]) == 1
    assert sandbox == ["config error"]


@pytest.mark.parametrize("broken", ["lock", "report"])
def test_unexpected_error_notifies_without_details(
        tmp_path, monkeypatch, sandbox, broken):
    _fake_fetchers(monkeypatch)
    config = str(_config_file(tmp_path))
    if broken == "lock":
        (tmp_path / "archive").write_text("not a folder")
    else:
        (tmp_path / "private" / "sync-log.md").mkdir(parents=True)

    with pytest.raises(OSError):
        cli.main(["--config", config])

    assert sandbox == ["sync failed"]


def test_notify_tolerates_missing_notify_send(monkeypatch):
    monkeypatch.setattr(cli, "notify", NOTIFY)
    monkeypatch.setattr(subprocess, "run", _raise(FileNotFoundError()))

    cli.notify("1 chat(s) failed")


def test_sync_subcommand_help_stays_light():
    result = subprocess.run(
        [sys.executable, "-X", "importtime", str(REPO_ROOT / "social-archive.py"),
         "sync", "--help"], capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert "--config" in result.stdout
    imported = {line.rsplit("|", 1)[-1].strip()
                for line in result.stderr.splitlines()}
    assert not imported & {"common", "torch", "whisper"}


# ─── Real Signal fetcher ─────────────────────────────────────────────────────

def _fake_export(monkeypatch, folders, calls=None):
    """folders maps a folder name to the lines of its data.json."""
    def export(chats, dest, start, source, include_empty=False,
               include_disappearing=False):
        if calls is not None:
            calls.append((chats, dest, start, source, include_empty,
                          include_disappearing))
        assert not dest.exists()
        for folder, lines in folders.items():
            media = dest / folder / "media"
            media.mkdir(parents=True)
            (media / "note.m4a").write_bytes(b"audio")
            (dest / folder / "data.json").write_text(
                "".join(json.dumps(line) + "\n" for line in lines),
                encoding="utf-8")

    monkeypatch.setattr(cli, "run_sigexport_for", export)


VOICE = {"date": "2026-12-23T10:00:00", "sender": "Alice", "body": "",
         "attachments": [{"path": "media/note.m4a"}]}


def test_fetch_signal_moves_media_out_of_temp_export(tmp_path, monkeypatch):
    calls = []
    _fake_export(monkeypatch, {"Alice": [VOICE]}, calls)

    message, = cli.fetch_signal([ALICE], DAY0, tmp_path / "archive")["alice"]

    kept = tmp_path / "archive" / "signal" / "output" / "alice" / "media" / "note.m4a"
    assert message.media["path"] == str(kept)
    assert kept.read_bytes() == b"audio"
    (chats, dest, start, source, include_empty, include_disappearing), = calls
    assert (chats, start, source) == (["Alice"], DAY0, None)
    assert include_empty and include_disappearing
    assert not dest.exists()


def test_fetch_signal_keeps_media_already_stored(tmp_path, monkeypatch):
    _fake_export(monkeypatch, {"Alice": [VOICE]})
    kept = tmp_path / "archive" / "signal" / "output" / "alice" / "media" / "note.m4a"
    kept.parent.mkdir(parents=True)
    kept.write_bytes(b"earlier")

    message, = cli.fetch_signal([ALICE], None, tmp_path / "archive")["alice"]

    assert message.media["path"] == str(kept)
    assert kept.read_bytes() == b"earlier"


def test_fetch_signal_no_folder_is_chat_not_found(tmp_path, monkeypatch):
    _fake_export(monkeypatch, {})

    with pytest.raises(ChatNotFound):
        cli.fetch_signal([ALICE], None, tmp_path / "archive")


def test_fetch_signal_quiet_chat_is_empty(tmp_path, monkeypatch):
    _fake_export(monkeypatch, {"Alice": []})

    assert cli.fetch_signal([ALICE], DAY0, tmp_path / "archive") == {"alice": []}


@pytest.mark.parametrize("folders", [
    {"Alice": [VOICE], "Alice2": [VOICE]},
    # The intended chat may be the quiet one: the other must not be merged.
    {"Alice": [], "Alice2": [VOICE]},
    {"Alice": [], "Alice2": []},
])
def test_fetch_signal_refuses_namesakes(tmp_path, monkeypatch, folders):
    _fake_export(monkeypatch, folders)

    def fetch(chats, since):
        return cli.fetch_signal(chats, since, tmp_path / "archive")

    result, = runner.run_sync(_config(tmp_path, ALICE), DAY0, fetch, _telegram)

    assert result.error == "SignalExportError: ambiguous chat name: Alice"
    assert not (tmp_path / "archive" / "signal").exists()
    assert not (tmp_path / "private").exists()


# ─── Real Telegram fetcher ───────────────────────────────────────────────────

def _fake_telethon(monkeypatch, tmp_path, authorized=True):
    clients = []

    class Client:
        def __init__(self, session, api_id, api_hash):
            self.args = (session, api_id, api_hash)
            self.connected = False
            clients.append(self)

        async def connect(self):
            self.connected = True

        async def is_user_authorized(self):
            return authorized

        async def disconnect(self):
            self.connected = False

    async def fetch(client, chat, media_dir, since, downloads=None, missing=()):
        assert client.connected
        return [(chat, media_dir, since)]

    monkeypatch.setattr(telethon, "TelegramClient", Client)
    monkeypatch.setattr(cli, "fetch_telegram", fetch)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions" / "test.json").write_text(
        '{"api_id": 1, "api_hash": "x"}', encoding="utf-8")
    return clients


def test_telegram_fetcher_uses_one_client(tmp_path, monkeypatch):
    clients = _fake_telethon(monkeypatch, tmp_path)
    fetcher = cli.TelegramFetcher("test", tmp_path / "archive")

    first = fetcher(BOB, None)
    fetcher(BOB, DAY0)
    fetcher.close()

    media = tmp_path / "archive" / "telegram" / "output" / "bob" / "media"
    assert first == [("Bob", media, None)]
    client, = clients
    assert client.args == (str(tmp_path / "sessions" / "test"), 1, "x")
    assert not client.connected


def test_telegram_unauthorized_session_fails_every_chat(tmp_path, monkeypatch):
    clients = _fake_telethon(monkeypatch, tmp_path, authorized=False)
    monkeypatch.setattr("builtins.input", _raise(AssertionError("prompted")))
    fetcher = cli.TelegramFetcher("test", tmp_path / "archive")

    for _ in range(2):
        with pytest.raises(cli.TelegramSessionError, match="not authorized"):
            fetcher(BOB, None)
    fetcher.close()

    assert len(clients) == 1
    assert not clients[0].connected


def test_telegram_disconnect_failure_is_swallowed(tmp_path, monkeypatch, capsys):
    _fake_telethon(monkeypatch, tmp_path)

    async def disconnect(self):
        raise ConnectionError("SECRET detail")

    monkeypatch.setattr(telethon.TelegramClient, "disconnect", disconnect)
    fetcher = cli.TelegramFetcher("test", tmp_path / "archive")
    fetcher(BOB, None)

    fetcher.close()

    err = capsys.readouterr().err
    assert "ConnectionError" in err and "SECRET" not in err


def test_telegram_disconnect_is_awaited_inside_the_loop(tmp_path, monkeypatch):
    """Telethon's disconnect() is no coroutine function: without a running loop
    it does the work itself and returns None."""
    clients = _fake_telethon(monkeypatch, tmp_path)
    awaited = []

    def disconnect(self):
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        future = loop.create_future()
        future.set_result(None)
        awaited.append(True)
        return future

    monkeypatch.setattr(telethon.TelegramClient, "disconnect", disconnect)
    fetcher = cli.TelegramFetcher("test", tmp_path / "archive")
    fetcher(BOB, None)

    fetcher.close()

    assert (len(clients), awaited) == (1, [True])


def test_report_survives_disconnect_failure(tmp_path, monkeypatch, sandbox):
    _fake_telethon(monkeypatch, tmp_path)

    async def disconnect(self):
        raise ConnectionError("gone")

    monkeypatch.setattr(telethon.TelegramClient, "disconnect", disconnect)
    monkeypatch.setattr(cli, "fetch_signal", _signal)

    async def fetch(client, chat, media_dir, since, downloads=None, missing=()):
        return [_msg("tg:1", sender="Bob")]

    monkeypatch.setattr(cli, "fetch_telegram", fetch)

    assert cli.main(["--config", str(_config_file(tmp_path))]) == 0

    log = (tmp_path / "private" / "sync-log.md").read_text(encoding="utf-8")
    assert "- bob: +1 messages" in log


def test_failed_downloads_are_a_chat_error_and_messages_are_kept(tmp_path):
    cfg = _config(tmp_path, BOB)

    def telegram(chat, since):
        return [_msg("tg:1", text="look\n[media download failed]"),
                _msg("tg:2", text="[media download failed]"),
                _msg("tg:3")]

    result, = runner.run_sync(cfg, DAY0, _signal, telegram)

    assert (result.added, result.error) == (3, "media download failed: 2")
    assert len(_store(tmp_path, BOB).messages) == 3
    assert "look" in (cfg.output_dir / "bob.md").read_text(encoding="utf-8")


def test_telegram_fetcher_asks_for_media_missing_on_disk(tmp_path, monkeypatch):
    _fake_telethon(monkeypatch, tmp_path)
    seen = []

    async def fetch(client, chat, media_dir, since, downloads=None, missing=()):
        seen.append(missing)
        return []

    monkeypatch.setattr(cli, "fetch_telegram", fetch)
    cfg = _config(tmp_path, BOB)
    here = tmp_path / "here.ogg"
    here.write_bytes(b"x")
    store = _store(tmp_path, BOB)
    store.messages = [
        _msg("tg:1", media={"type": "voice", "path": str(here), "filename": "here.ogg"}),
        _msg("tg:2", media={"type": "voice", "path": str(tmp_path / "gone.ogg"),
                            "filename": "gone.ogg"}),
        _msg("tg:3")]
    save_store(store, runner.chat_dir(cfg.archive_dir, BOB) / "store.json")
    fetcher = cli.TelegramFetcher("test", cfg.archive_dir)

    fetcher(BOB, None)
    fetcher.close()

    assert seen == [("tg:2",)]


def test_telegram_missing_credentials(tmp_path):
    fetcher = cli.TelegramFetcher("test", tmp_path / "archive")

    with pytest.raises(cli.TelegramSessionError, match="credentials"):
        fetcher(BOB, None)
    fetcher.close()
