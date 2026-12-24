"""Append-only message store per chat, with edit and deletion tracking."""

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

MEDIA_FAILED_NOTE = "[media download failed]"
# Lines the adapters append to a text to say what is not in the archive.
_ARCHIVE_NOTE = re.compile(
    r"\[(?:media download failed|(?:\d+ )?attachments? could not be exported"
    r"|\+\d+ more attachments? not archived)\]")


@dataclass
class Message:
    key: str
    date: datetime  # timezone-aware, local time
    sender: str
    text: str
    media: Optional[dict] = None
    status: Literal["active", "deleted"] = "active"
    status_noticed: Optional[datetime] = None
    edits: list[dict] = field(default_factory=list)  # oldest first


@dataclass
class ChatStore:
    platform: str
    name: str
    slug: str
    last_sync: Optional[datetime]
    last_message_id: Optional[int]
    messages: list[Message]


@dataclass
class MergeResult:
    added: int
    edited: int
    deleted: int
    skipped_deletion_check: bool


def to_local(dt: datetime) -> datetime:
    """Return dt as aware local time. A naive dt is already local time."""
    return dt.astimezone()


def _parse(value: Optional[str]) -> Optional[datetime]:
    return to_local(datetime.fromisoformat(value)) if value else None


def load_store(path: Path, platform: str, name: str, slug: str) -> ChatStore:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ChatStore(platform, name, slug, None, None, [])
    messages = [
        Message(**{**m, "date": _parse(m["date"]),
                   "status_noticed": _parse(m["status_noticed"])})
        for m in data["messages"]
    ]
    return ChatStore(platform, name, slug, _parse(data["last_sync"]),
                     data["last_message_id"], messages)


def save_store(store: ChatStore, path: Path) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        # Datetimes are the only values json cannot encode itself.
        json.dump({"version": 1, **asdict(store)}, f, ensure_ascii=False,
                  indent=2, default=datetime.isoformat)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _without_notes(text: str) -> str:
    """Return text without the archive notes at its end."""
    lines = text.split("\n")
    while lines and _ARCHIVE_NOTE.fullmatch(lines[-1]):
        lines.pop()
    return "\n".join(lines)


def _mark_deleted(message: Message, now: datetime) -> None:
    message.status = "deleted"
    message.status_noticed = now


def merge(store: ChatStore, fetched: list[Message], window_start: datetime,
          now: datetime) -> MergeResult:
    """Merge fetched messages into the store. Nothing is ever removed.

    A stored message inside the window that was not fetched is marked deleted,
    unless nothing at all was fetched: that points to a failed fetch.
    """
    result = MergeResult(0, 0, 0, skipped_deletion_check=not fetched)
    stored = {m.key: m for m in store.messages}

    for new in fetched:
        old = stored.get(new.key)
        if old is None:
            if new.status == "deleted":
                _mark_deleted(new, now)
            store.messages.append(new)
            stored[new.key] = new
            result.added += 1
        elif new.status == "deleted":
            # A tombstone carries no text: keep what was stored.
            if old.status != "deleted":
                _mark_deleted(old, now)
                result.deleted += 1
        else:
            # Present at the source: an earlier absence-based deletion was wrong.
            old.status, old.status_noticed = "active", None
            replaced = bool(old.media and new.media and
                            old.media["filename"] != new.media["filename"])
            if replaced or _without_notes(new.text) != _without_notes(old.text):
                edit = {"text": old.text, "noticed": now.isoformat()}
                if replaced:
                    edit["media"] = old.media
                old.edits.append(edit)
                old.text = new.text
                result.edited += 1
            elif new.media or not old.media:
                # Only a note differs, which is no edit. A failure to fetch
                # media that is already stored is not worth a note.
                old.text = new.text
            if replaced:
                # Its transcript and description belong to the earlier file.
                old.media = new.media
            elif new.media:
                # Update, not replace: a fetch has no transcription or
                # description.
                old.media = {**(old.media or {}), **new.media}

    if fetched:
        keys = {m.key for m in fetched}
        for message in store.messages:
            if (message.key not in keys and message.status != "deleted"
                    and message.date >= window_start):
                _mark_deleted(message, now)
                result.deleted += 1

    store.messages.sort(key=lambda m: (m.date, m.key))
    return result
