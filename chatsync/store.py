"""Append-only message store per chat, with edit and deletion tracking."""

import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Optional

MEDIA_FAILED_NOTE = "[media download failed]"
# How far apart two copies of one message may be dated. Relinking Signal
# Desktop re-dates the messages you sent by about a second.
REKEY_TOLERANCE = timedelta(seconds=5)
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


# The line the Signal adapter appends for reactions, which can come later.
_REACTIONS = re.compile(r"\([^()\n]+: [^()\n]+\)")


def _twin_text(text: str) -> str:
    """Return text without archive notes and a reactions line at its end."""
    text = _without_notes(text)
    head, _, last = text.rpartition("\n")
    return head if _REACTIONS.fullmatch(last) else text


def _mark_deleted(message: Message, now: datetime) -> None:
    message.status = "deleted"
    message.status_noticed = now


def merge(store: ChatStore, fetched: list[Message], window_start: datetime,
          now: datetime) -> MergeResult:
    """Merge fetched messages into the store.

    A stored message inside the window that was not fetched is marked deleted,
    unless nothing at all was fetched: that points to a failed fetch. Nothing
    is removed, except a deleted copy that came back under another key (see
    _drop_rekeyed): that was never deleted.
    """
    result = MergeResult(0, 0, 0, skipped_deletion_check=not fetched)
    stored = {m.key: m for m in store.messages}
    stored_before = set(stored)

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

    added = {m.key for m in fetched if m.key not in stored_before}
    for old, new in _drop_rekeyed(store):
        if old.status_noticed == now:
            result.deleted -= 1
        if new.key in added:
            result.added -= 1

    store.messages.sort(key=lambda m: (m.date, m.key))
    return result


def _drop_rekeyed(store: ChatStore) -> list[tuple[Message, Message]]:
    """Drop deleted messages that only came back under another key.

    The date is part of a Signal key, and relinking Signal Desktop re-dates
    the messages you sent: the old copy then looks deleted. A deleted message
    is such an old copy when an active twin has the same sender and text
    (apart from a reactions line that may have come since) and is dated
    apart, but within REKEY_TOLERANCE. Two keys with the same date are two
    messages, such as the attachments of one message.

    The old copy's edits and media fields move to its twin. A tombstone
    without text or media has nothing to compare: it stays. Return the
    (old, twin) pairs.
    """
    twins: dict[tuple[str, str], list[Message]] = {}
    for message in store.messages:
        if message.status == "active":
            twins.setdefault((message.sender, _twin_text(message.text)),
                             []).append(message)
    pairs, claimed = [], set()
    for old in store.messages:
        if old.status != "deleted" or not (old.text or old.media):
            continue
        for new in twins.get((old.sender, _twin_text(old.text)), []):
            if (new.key != old.key and new.key not in claimed
                    and bool(new.media) == bool(old.media)
                    and new.date != old.date
                    and abs(new.date - old.date) <= REKEY_TOLERANCE):
                claimed.add(new.key)
                new.edits = old.edits + new.edits
                if old.media:
                    new.media = {**old.media, **new.media}
                pairs.append((old, new))
                break
    if pairs:
        gone = {id(old) for old, _ in pairs}
        store.messages[:] = [m for m in store.messages if id(m) not in gone]
    return pairs
