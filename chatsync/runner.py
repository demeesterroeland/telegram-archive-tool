"""Sync every configured chat: fetch, merge, transcribe, render and save."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Optional

from chatsync.config import ChatConfig, SyncConfig
from chatsync.markdown import write_chat
from chatsync.media import apply_cached, process_media
from chatsync.store import (MEDIA_FAILED_NOTE, Message, load_store, merge,
                            save_store)
from chatsync.telegram_source import ChatNotFound

REPO_ROOT = Path(__file__).resolve().parent.parent

# The deletion check needs a start; a first run fetches everything.
_BEGINNING = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass
class ChatResult:
    slug: str
    added: int = 0
    edited: int = 0
    deleted: int = 0
    transcribed: int = 0
    error: Optional[str] = None


def chat_dir(archive_dir: Path, chat: ChatConfig) -> Path:
    """Where the store, the media and the transcription caches of a chat live."""
    return archive_dir / chat.platform / "output" / chat.slug


def _describe(error: Exception, chat: ChatConfig) -> str:
    if isinstance(error, ChatNotFound):
        return f"chat not found: {chat.name}"
    # One line, because the report has one line per chat.
    return " ".join(f"{type(error).__name__}: {error}".split())


def _fetch_chat(cfg: SyncConfig, chat: ChatConfig, now: datetime,
                signal_fetch, telegram_fetch,
                result: ChatResult):
    """Fetch and merge one chat and write its Markdown, media still pending.

    Return two steps: one that transcribes and describes its media, taking
    a callback to run before every chunk, and one that only takes in the
    transcripts another machine made meanwhile.
    """
    directory = chat_dir(cfg.archive_dir, chat)
    store_path = directory / "store.json"
    store = load_store(store_path, chat.platform, chat.name, chat.slug)
    since = None
    if store.last_sync:
        since = min(store.last_sync, now) - timedelta(days=cfg.window_days)

    # A failed fetch raises here, so the store and the Markdown stay as they are.
    if chat.platform == "signal":
        fetched = signal_fetch([chat], since)[chat.slug]
    else:
        fetched = telegram_fetch(chat, since)

    failed = sum(1 for m in fetched if m.media is None
                 and m.text.split("\n")[-1] == MEDIA_FAILED_NOTE)
    if failed:
        result.error = f"media download failed: {failed}"

    merged = merge(store, fetched, since or _BEGINNING, now)
    result.added = merged.added
    result.edited = merged.edited
    result.deleted = merged.deleted

    out_path = cfg.output_dir / f"{chat.slug}.md"
    store.last_sync = now

    def save(pending: bool) -> None:
        write_chat(store, chat.name, now, directory, out_path, pending)
        save_store(store, store_path)

    # The text messages are readable at once; on a first sync of a long chat
    # the transcripts can take hours, and they fill in chunk by chunk.
    save(pending=True)

    finished = False

    def media(before_chunk: Optional[Callable[[], None]] = None) -> None:
        nonlocal finished
        try:
            result.transcribed = process_media(
                store.messages, directory, cfg.transcription,
                cfg.describe_images, on_progress=lambda: save(pending=True),
                before_chunk=before_chunk)
        except Exception as e:
            # The messages are worth keeping; media is retried on the next run.
            result.error = "; ".join(
                filter(None, (result.error, _describe(e, chat))))
        finished = True
        save(pending=False)

    def refresh() -> None:
        if apply_cached(store.messages, directory):
            # A chat whose media work is over has nothing pending any more.
            save(pending=not finished)

    return media, refresh


def run_sync(
    cfg: SyncConfig,
    now: datetime,
    signal_fetch: Callable[[list[ChatConfig], Optional[datetime]],
                           dict[str, list[Message]]],
    telegram_fetch: Callable[[ChatConfig, Optional[datetime]], list[Message]],
) -> list[ChatResult]:
    """Sync all chats. A failure is recorded and the next chat continues.

    First the messages of every chat, then their media: the text of the
    last chat should not wait hours for the transcripts of the first.
    now is timezone-aware. The fetchers get None for the full history.
    """
    def fetch(chats):
        steps = []
        for chat in chats:
            result = ChatResult(chat.slug)
            media = None
            try:
                media = _fetch_chat(cfg, chat, now, signal_fetch,
                                    telegram_fetch, result)
            except Exception as e:
                result.error = _describe(e, chat)
            steps.append((chat, result, media))
        return steps

    # Signal and Telegram are separate sources: fetch them at the same time.
    signal_chats = [c for c in cfg.chats if c.platform == "signal"]
    other_chats = [c for c in cfg.chats if c.platform != "signal"]
    with ThreadPoolExecutor(max_workers=1) as pool:
        signal_steps = pool.submit(fetch, signal_chats)
        steps = fetch(other_chats) + signal_steps.result()
    order = {chat.slug: i for i, chat in enumerate(cfg.chats)}
    steps.sort(key=lambda step: order[step[0].slug])
    results = [result for _, result, _ in steps]
    media_steps = [step for step in steps if step[2] is not None]
    # All files before any transcribing: a helper machine can only take
    # notes that are on disk.
    download = getattr(telegram_fetch, "download", None)
    for chat, result, _ in media_steps:
        if download is None or chat.platform != "telegram":
            continue
        try:
            failed = download(chat)
        except Exception as e:
            result.error = "; ".join(
                filter(None, (result.error, _describe(e, chat))))
            continue
        if failed:
            result.error = "; ".join(filter(
                None, (result.error, f"media download failed: {failed}")))
    def refresh_others(current: str) -> None:
        # A helper machine works on other chats too: show its results in
        # their Markdown now, not when this loop reaches them. Only this
        # process writes the stores, so this cannot race with the work.
        for other, _, (_, refresh) in media_steps:
            if other.slug != current:
                refresh()

    for chat, result, (media, _) in media_steps:
        try:
            media(before_chunk=lambda slug=chat.slug: refresh_others(slug))
        except Exception as e:
            result.error = "; ".join(
                filter(None, (result.error, _describe(e, chat))))
    return results
