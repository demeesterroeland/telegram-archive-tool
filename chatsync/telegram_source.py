"""Telegram adapter: fetch recent messages of one chat with a Telethon user client."""

import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from chatsync.store import MEDIA_FAILED_NOTE, Message, to_local


class ChatNotFound(Exception):
    pass


def get_sender_name(sender) -> str:
    if hasattr(sender, "first_name"):
        parts = [sender.first_name or ""]
        if hasattr(sender, "last_name") and sender.last_name:
            parts.append(sender.last_name)
        return " ".join(parts).strip() or str(sender.id)
    return str(sender.id)


async def download_media_tg(client, message, media_dir: str) -> Optional[Dict[str, Any]]:
    """save_media_tg for the interactive archive: a failure gives None."""
    try:
        return await save_media_tg(client, message, media_dir)
    except Exception as e:
        print(f"  Error downloading media: {e}")
        return None


async def _download(client, message, filepath: str) -> None:
    """Download to a .part file first: a half file would be kept for ever."""
    if os.path.exists(filepath):
        print(f"  Skipped (exists): {os.path.basename(filepath)}")
        return
    part = filepath + ".part"
    try:
        await client.download_media(message, part)
        # Raises if nothing was written.
        os.replace(part, filepath)
    except BaseException:
        Path(part).unlink(missing_ok=True)
        raise
    print(f"  Downloaded: {os.path.basename(filepath)}")


async def save_media_tg(client, message, media_dir: str) -> Optional[Dict[str, Any]]:
    """Save the photo or document of message. None if it has neither."""
    info = media_info_tg(message, media_dir)
    if info is not None:
        os.makedirs(media_dir, exist_ok=True)
        await _download(client, message, info["path"])
    return info


def media_info_tg(message, media_dir: str) -> Optional[Dict[str, Any]]:
    """Where the photo or document of message is stored, without downloading."""
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto

    media = message.media
    sender_id = message.sender_id or 0

    if isinstance(media, MessageMediaPhoto):
        photo = media.photo
        if not photo:
            return None
        date_str = datetime.fromtimestamp(photo.date.timestamp()).strftime("%Y%m%d")
        filename = f"{date_str}_{photo.id}_{sender_id}_photo.jpg"
        filepath = os.path.join(media_dir, filename)
        return {"type": "photo", "path": filepath, "filename": filename}

    if isinstance(media, MessageMediaDocument):
        doc = media.document
        if not doc:
            return None
        mime_type = getattr(doc, "mime_type", "")
        is_voice = "audio/ogg" in mime_type or "audio/oga" in mime_type
        is_video = "video" in mime_type
        ext = mimetypes.guess_extension(mime_type) or ""
        media_type = "voice" if is_voice else ("video" if is_video else "file")
        date_str = datetime.fromtimestamp(doc.date.timestamp()).strftime("%Y%m%d")
        filename = f"{date_str}_{doc.id}_{sender_id}_{media_type}{ext}"
        filepath = os.path.join(media_dir, filename)
        return {
            "type": "voice" if is_voice else ("video" if is_video else "document"),
            "path": filepath,
            "filename": filename,
        }

    return None


def _migrated(entity) -> bool:
    """A basic group that Telegram turned into a supergroup; it is read-only."""
    return bool(getattr(entity, "deactivated", False)
                and getattr(entity, "migrated_to", None))


async def _find_chat(client, chat: str):
    """Return (entity, predecessor) of a user, group or channel by name.

    get_entity knows usernames, phone numbers and names it has seen before;
    a group title it may not know yet, so look for it among the dialogs.
    When a basic group became a supergroup, both carry the title: the live
    one is the chat, and the old one (its first messages) the predecessor.
    """
    error = None
    try:
        entity = await client.get_entity(chat)
        if not _migrated(entity):
            return entity, None
    # What get_entity raises for an unknown chat; anything else is a real error.
    except (ValueError, TypeError) as e:
        error = e
    matches = [d.entity async for d in client.iter_dialogs() if d.name == chat]
    live = [m for m in matches if not _migrated(m)]
    if len(live) > 1:
        raise ChatNotFound(f"Telegram chat name is not unique: {chat}: "
                           f"{len(live)} chats")
    if not live:
        raise ChatNotFound(f"Telegram chat not found: {chat}: {error}") from error
    entity = live[0]
    old = [m for m in matches if _migrated(m)
           and getattr(m.migrated_to, "channel_id", None) == entity.id]
    return entity, (old[0] if len(old) == 1 else None)


async def _read(client, entity, media_dir: Path, since: Optional[datetime],
                key_prefix: str, downloads: Optional[list]) -> list[Message]:
    messages = []
    async for message in client.iter_messages(entity):
        if since and message.date < since:
            break
        if message.out:
            sender_name = "Me"
        else:
            sender = await message.get_sender()
            sender_name = get_sender_name(sender) if sender else str(message.sender_id)
        # raw_text: .text would put Markdown markers around formatted parts.
        text = message.raw_text or ""
        media = None
        if message.media and downloads is not None:
            media = media_info_tg(message, str(media_dir))
            if media is not None and not os.path.exists(media["path"]):
                downloads.append((message, media["path"]))
        elif message.media:
            try:
                media = await save_media_tg(client, message, str(media_dir))
            except Exception as e:
                print(f"  Error downloading media: {type(e).__name__}")
                text = "\n".join(filter(None, (text, MEDIA_FAILED_NOTE)))
        messages.append(Message(
            key=f"{key_prefix}{message.id}",
            date=to_local(message.date),
            sender=sender_name,
            text=text,
            media=media,
        ))
    return messages


async def _queue_missing(client, entity, ids: list[int], media_dir: Path,
                         downloads: list) -> None:
    """Add the media of messages ids of entity to downloads if not on disk."""
    queued = {path for _, path in downloads}
    for start in range(0, len(ids), 100):  # Telegram's limit per request
        found = await client.get_messages(entity, ids=ids[start:start + 100])
        for message in found:
            if message is None or not message.media:
                continue  # deleted meanwhile, or no media any more
            info = media_info_tg(message, str(media_dir))
            if (info is not None and info["path"] not in queued
                    and not os.path.exists(info["path"])):
                downloads.append((message, info["path"]))
                queued.add(info["path"])


async def fetch_telegram(client, chat: str, media_dir: Path,
                         since: Optional[datetime],
                         downloads: Optional[list] = None,
                         missing: tuple = ()) -> list[Message]:
    """Return the messages of chat from since onwards, newest first.

    since is timezone-aware; None means the full history. A group that was
    once a basic group includes the messages from before the change, keyed
    by the old group's id since their ids overlap with the new ones.

    With a downloads list, media is not downloaded: (message, path) pairs of
    missing files are added to it for download_all, so the text is ready
    long before the files.

    missing holds the keys of stored messages whose media file is not on
    disk, e.g. after a sync was stopped during its downloads; with a
    downloads list their media is queued too, even outside the window.
    """
    entity, predecessor = await _find_chat(client, chat)
    messages = await _read(client, entity, media_dir, since, "tg:", downloads)
    if predecessor is not None:
        messages += await _read(client, predecessor, media_dir, since,
                                f"tg:{predecessor.id}:", downloads)
    if downloads is not None and missing:
        live, old = [], []
        for key in missing:
            parts = key.split(":")
            if len(parts) == 2 and parts[1].isdigit():
                live.append(int(parts[1]))
            elif (len(parts) == 3 and predecessor is not None
                  and parts[1] == str(predecessor.id) and parts[2].isdigit()):
                old.append(int(parts[2]))
        for source, numbers in ((entity, live), (predecessor, old)):
            if numbers:
                await _queue_missing(client, source, numbers, media_dir,
                                     downloads)
    return messages


async def download_all(client, downloads: list) -> int:
    """Download (message, path) pairs; return how many failed."""
    failed = 0
    for message, path in downloads:
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            await _download(client, message, path)
        except Exception as e:
            print(f"  Error downloading media: {type(e).__name__}")
            failed += 1
    return failed
