"""The unattended `sync` command: real fetchers, lock, run report."""

import argparse
import asyncio
import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Optional

from chatsync import runner
from chatsync.config import (ChatConfig, ConfigError, SyncConfig,
                             load_sync_config)
from chatsync.signal_source import (
    SignalExportError,
    parse_signal_chat,
    run_sigexport_for,
)
from chatsync.store import Message, load_store, to_local
from chatsync.telegram_source import ChatNotFound, download_all, fetch_telegram

CONFIG_ENV = "CHAT_ARCHIVE_SYNC_CONFIG"
SESSIONS_DIR = runner.REPO_ROOT / "sessions"


class TelegramSessionError(Exception):
    pass


# ─── Fetchers ────────────────────────────────────────────────────────────────

def _keep_media(messages: list[Message], media_dir: Path) -> None:
    """Move attachments out of the temporary export and point to the new place."""
    for message in messages:
        if not message.media:
            continue
        target = media_dir / message.media["filename"]
        if not target.exists():
            media_dir.mkdir(parents=True, exist_ok=True)
            # Via a .part file: a half-copied file would be kept for ever.
            part = target.with_name(target.name + ".part")
            shutil.move(message.media["path"], part)
            os.replace(part, target)
        message.media["path"] = str(target)


def fetch_signal(chats: list[ChatConfig], since: Optional[datetime],
                 archive_dir: Path) -> dict[str, list[Message]]:
    result = {}
    with tempfile.TemporaryDirectory() as tmp:
        for chat in chats:
            # One export per chat: sigexport renames the folders, so the folder
            # name does not tell which chat it belongs to.
            dest = Path(tmp) / f"export-{chat.slug}"
            # include_empty: a chat that was quiet since `since` must not look
            # like a chat that does not exist.
            run_sigexport_for([chat.name], dest, since, None, include_empty=True,
                              include_disappearing=True)
            folders = ([d for d in dest.iterdir() if d.is_dir()]
                       if dest.exists() else [])
            if not folders:
                raise ChatNotFound(chat.name)
            # Also when only one has messages: the wanted chat may be the quiet
            # one, and a merged message cannot be taken out again.
            if len(folders) > 1:
                raise SignalExportError(f"ambiguous chat name: {chat.name}")
            messages = parse_signal_chat(folders[0])
            _keep_media(messages, runner.chat_dir(archive_dir, chat) / "media")
            result[chat.slug] = messages
    return result


class TelegramFetcher:
    """Fetch Telegram chats with one client, connected on first use."""

    def __init__(self, session: Optional[str], archive_dir: Path):
        self.session = session
        self.archive_dir = archive_dir
        self.client = None
        self.error: Optional[Exception] = None
        self.loop = asyncio.Runner()
        self.pending: dict[str, list] = {}  # slug -> media still to download

    async def _connect(self) -> None:
        from telethon import TelegramClient

        path = SESSIONS_DIR / self.session
        try:
            creds = json.loads(
                path.with_suffix(".json").read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise TelegramSessionError(
                f"credentials not found for session {self.session}") from None
        client = TelegramClient(str(path.with_suffix("")), creds["api_id"],
                                creds["api_hash"])
        self.client = client
        # connect(), not start(): start() prompts for a login.
        await client.connect()
        if not await client.is_user_authorized():
            raise TelegramSessionError(
                f"session {self.session} is not authorized; log in once with "
                "social-archive.py --platform telegram")

    def __call__(self, chat: ChatConfig,
                 since: Optional[datetime]) -> list[Message]:
        if self.error:
            raise self.error
        if self.client is None:
            try:
                self.loop.run(self._connect())
            except Exception as e:
                self.error = e
                raise
        downloads: list = []
        directory = runner.chat_dir(self.archive_dir, chat)
        stored = load_store(directory / "store.json", chat.platform,
                            chat.name, chat.slug)
        # Media a stopped sync never downloaded: fetch it again.
        missing = tuple(m.key for m in stored.messages
                        if m.media and not Path(m.media["path"]).exists())
        messages = self.loop.run(fetch_telegram(
            self.client, chat.name, directory / "media", since,
            downloads, missing))
        self.pending[chat.slug] = downloads
        return messages

    def download(self, chat: ChatConfig) -> int:
        """Download the media the fetch of chat left out; return the failures."""
        downloads = self.pending.pop(chat.slug, [])
        if not downloads:
            return 0
        return self.loop.run(download_all(self.client, downloads))

    async def _disconnect(self) -> None:
        # Awaited here: without a running loop Telethon's disconnect() does not
        # return a coroutine.
        await self.client.disconnect()

    def close(self) -> None:
        """Never raises: the report still has to be written."""
        try:
            if self.client is not None:
                self.loop.run(self._disconnect())
        except Exception as e:
            print(f"Telegram disconnect failed: {type(e).__name__}",
                  file=sys.stderr)
        finally:
            self.loop.close()


# ─── Report ──────────────────────────────────────────────────────────────────

def _report(results: list[runner.ChatResult], now: datetime) -> str:
    lines = [f"## {now:%Y-%m-%d %H:%M}"]
    for r in results:
        if r.error:
            lines.append(f"- {r.slug}: ERROR {r.error}")
        else:
            lines.append(f"- {r.slug}: +{r.added} messages, {r.edited} edited, "
                         f"{r.deleted} deleted, {r.transcribed} transcribed")
    return "\n".join(lines) + "\n\n"


def notify(text: str) -> None:
    try:
        subprocess.run(["notify-send", "Chat sync", text], check=False,
                       stdin=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass  # no desktop to tell; the report and the exit code remain


# ─── Command ─────────────────────────────────────────────────────────────────

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="social-archive.py sync",
        description="Sync the configured chats without asking anything.")
    parser.add_argument(
        "--config", default=os.environ.get(CONFIG_ENV),
        help=f"path to the sync config (TOML); default: ${CONFIG_ENV}")
    args = parser.parse_args(argv)
    if not args.config:
        parser.error(f"--config or ${CONFIG_ENV} is required")
    try:
        cfg = load_sync_config(Path(args.config).expanduser())
    except ConfigError as e:
        print(f"Error: {e}", file=sys.stderr)
        notify("config error")
        return 1

    try:
        return _sync(cfg)
    except Exception:
        # Without the details: a notification can show on a locked screen.
        notify("sync failed")
        raise


def _sync(cfg: SyncConfig) -> int:
    """Sync under the lock and append the run report."""
    cfg.archive_dir.mkdir(parents=True, exist_ok=True)
    with open(cfg.archive_dir / ".sync.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another sync is running")
            return 0

        now = to_local(datetime.now())
        telegram = TelegramFetcher(cfg.telegram_session, cfg.archive_dir)

        def signal(chats, since):
            return fetch_signal(chats, since, cfg.archive_dir)

        try:
            results = runner.run_sync(cfg, now, signal, telegram)
        finally:
            telegram.close()

        failed = sum(1 for r in results if r.error)
        if failed:
            notify(f"{failed} chat(s) failed")
        report = _report(results, now)
        print(report, end="")
        log = cfg.output_dir.parent / "sync-log.md"
        log.parent.mkdir(parents=True, exist_ok=True)
        with open(log, "a", encoding="utf-8") as f:
            f.write(report)
    return 1 if failed else 0
