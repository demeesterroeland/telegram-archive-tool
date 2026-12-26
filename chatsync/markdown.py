"""Verbatim Markdown rendering of one chat store.

Message text is never changed, apart from what keeps it from turning into
document structure: a backslash before a heading, quote or code fence marker, and an
indent on continuation lines.
"""

import os
import re
from datetime import datetime
from pathlib import Path

from .store import ChatStore, Message, to_local

_REPO_ROOT = Path(__file__).resolve().parent.parent
# '#', '>' or a code fence opening a line, or a line that would underline the
# one above it into a heading ('---', '===').
_STRUCTURE = re.compile(r"^(\s*)(?=[#>]|```|~~~|(?:-+|=+)\s*$)")


def _escape(text: str) -> str:
    """Escape each line, splitting on Markdown line breaks only."""
    return "\n".join(_STRUCTURE.sub(r"\1\\", line)
                     for line in re.split(r"\r\n|\r|\n", text))


def _stamp(when: datetime) -> str:
    return to_local(when).strftime("%Y-%m-%d %H:%M")


def _url(media: dict) -> str:
    # An absolute path replaces the root; as_uri percent-encodes spaces.
    return (_REPO_ROOT / media["path"]).resolve().as_uri()


def _media(media: dict, pending: bool) -> tuple[str, str]:
    """Return the part on the message line and the quote below it, if any.

    pending: transcription and description have not run yet, so a missing
    result is marked as still to come rather than as not available.
    """
    url = _url(media)
    kind = media["type"]
    if kind in ("voice", "video"):
        length = ""
        if media.get("duration") is not None:
            minutes, seconds = divmod(int(media["duration"]), 60)
            length = f" {minutes}:{seconds:02d}"
        transcript = ("Transcript: pending (not transcribed yet)" if pending
                      else "Transcript: not available")
        words = media.get("transcription")
        if media.get("no_sound"):
            transcript = "Transcript: none (the video has no sound)"
        elif words is not None:
            said = f'"{_escape(words)}"' if words else "(no speech detected)"
            transcript = (
                "Transcript (automatic, Whisper "
                f"{media.get('transcription_model', 'unknown')}; the audio is "
                f"the source): {said}")
        return (f"🎤 voice note{length} ([audio]({url}))",
                "> " + transcript.replace("\n", "\n> "))
    if kind == "photo":
        part = f"📷 photo ([file]({url}))"
        if media.get("description"):
            part += (": _image description (BLIP): "
                     f"{_escape(media['description'])}_")
        elif pending:
            part += ": _image description pending_"
        return part, ""
    return f"📎 file ([file]({url}))", ""


def _earlier(message: Message) -> str:
    """Return the earlier texts and media of an edited message."""
    texts, files = [], []
    following = [e["text"] for e in message.edits[1:]] + [message.text]
    for edit, next_text in zip(message.edits, following):
        media = edit.get("media")
        if media:
            files.append(f"{media['filename']} ([file]({_url(media)}))")
        # An edit that only replaced the media has no earlier text to show.
        if not media or edit["text"] != next_text:
            texts.append(f'"{_escape(edit["text"])}"')
    parts = []
    if texts:
        parts.append("earlier: " + "; ".join(texts))
    if files:
        parts.append("earlier media: " + ", ".join(files))
    return "; ".join(parts)


def _message(message: Message, pending: bool) -> list[str]:
    part, quote = _media(message.media, pending) if message.media else ("", "")
    text = _escape(message.text) if message.text else ""
    body = " ".join(filter(None, (part, text)))
    if message.status == "deleted":
        noticed = f"_(deleted at source, noticed {_stamp(message.status_noticed)})_"
        body = " ".join(filter(None, (body and f"~~{body}~~", noticed)))
    if message.edits:
        body += f" _(edited; {_earlier(message)})_"
    head = f"**[{to_local(message.date):%H:%M}] {message.sender}:** "
    line = head + body.replace("\n", "\n  ")
    return [line, quote] if quote else [line]


def render_chat(store: ChatStore, title: str, synced_at: datetime,
                source_dir: Path, pending: bool = False) -> str:
    lines = [
        f"# {title} ({store.platform.capitalize()})",
        "",
        f"_Last synced: {_stamp(synced_at)}. Messages: {len(store.messages)}. "
        f"Source: {source_dir}_",
        "",
    ]
    day = None
    for message in sorted(store.messages, key=lambda m: m.date):
        date = to_local(message.date).date()
        if date != day:
            day = date
            lines += [f"## {day.isoformat()}", ""]
        # The blank line keeps entries apart when the Markdown is rendered.
        lines += [*_message(message, pending), ""]
    return "\n".join(lines)


def write_chat(store: ChatStore, title: str, synced_at: datetime,
               source_dir: Path, out_path: Path, pending: bool = False) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    # newline="\n": the same bytes on every platform.
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_chat(store, title, synced_at, source_dir, pending))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out_path)
