"""Telegram adapter: fetch recent messages of one chat with a Telethon user client."""

import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Optional

from chatsync.store import Message, to_local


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
    from telethon.tl.types import MessageMediaDocument, MessageMediaPhoto
    try:
        os.makedirs(media_dir, exist_ok=True)
        media = message.media
        sender_id = message.sender_id or 0

        if isinstance(media, MessageMediaPhoto):
            photo = media.photo
            if not photo:
                return None
            date_str = datetime.fromtimestamp(photo.date.timestamp()).strftime("%Y%m%d")
            filename = f"{date_str}_{photo.id}_{sender_id}_photo.jpg"
            filepath = os.path.join(media_dir, filename)
            if os.path.exists(filepath):
                print(f"  Skipped (exists): {filename}")
            else:
                await client.download_media(message, filepath)
                print(f"  Downloaded: {filename}")
            return {"type": "photo", "path": filepath, "filename": filename}

        elif isinstance(media, MessageMediaDocument):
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
            if os.path.exists(filepath):
                print(f"  Skipped (exists): {filename}")
            else:
                await client.download_media(message, filepath)
                print(f"  Downloaded: {filename}")
            return {
                "type": "voice" if is_voice else ("video" if is_video else "document"),
                "path": filepath,
                "filename": filename,
            }

        return None
    except Exception as e:
        print(f"  Error downloading media: {e}")
        return None


async def fetch_telegram(client, chat: str, media_dir: Path,
                         since: Optional[datetime]) -> list[Message]:
    """Return the messages of chat from since onwards, newest first.

    since is timezone-aware; None means the full history.
    """
    try:
        entity = await client.get_entity(chat)
    except Exception as e:
        raise ChatNotFound(f"Telegram chat not found: {chat}: {e}") from e

    messages = []
    async for message in client.iter_messages(entity):
        if since and message.date < since:
            break
        if message.out:
            sender_name = "Me"
        else:
            sender = await message.get_sender()
            sender_name = get_sender_name(sender) if sender else str(message.sender_id)
        media = None
        if message.media:
            media = await download_media_tg(client, message, str(media_dir))
        messages.append(Message(
            key=f"tg:{message.id}",
            date=to_local(message.date),
            sender=sender_name,
            text=message.text or "",
            media=media,
        ))
    return messages
