"""Verbatim Markdown rendering of one chat store.

Message text is never changed, apart from what keeps it from turning into
document structure: a backslash before a heading or quote marker, and an
indent on continuation lines.
"""

import os
import re
from datetime import datetime
from pathlib import Path

from .store import ChatStore, Message, to_local

_REPO_ROOT = Path(__file__).resolve().parent.parent
# '#' or '>' opening a line, or a line that would underline the one above it
# into a heading ('---', '===').
_STRUCTURE = re.compile(r"^(\s*)(?=[#>]|(?:-+|=+)\s*$)")


def _escape(text: str) -> str:
    """Escape each line, splitting on Markdown line breaks only."""
    return "\n".join(_STRUCTURE.sub(r"\1\\", line)
                     for line in re.split(r"\r\n|\r|\n", text))


def _stamp(when: datetime) -> str:
    return to_local(when).strftime("%Y-%m-%d %H:%M")


def _media(media: dict) -> tuple[str, str]:
    """Return the part on the message line and the quote below it, if any."""
    # An absolute path replaces the root; as_uri percent-encodes spaces.
    url = (_REPO_ROOT / media["path"]).resolve().as_uri()
    kind = media["type"]
    if kind in ("voice", "video"):
        length = ""
        if media.get("duration") is not None:
            minutes, seconds = divmod(int(media["duration"]), 60)
            length = f" {minutes}:{seconds:02d}"
        transcript = "Transcript: not available"
        if media.get("transcription"):
            transcript = (
                "Transcript (automatic, Whisper "
                f"{media.get('transcription_model', 'unknown')}; the audio is "
                f'the source): "{_escape(media["transcription"])}"')
        return (f"🎤 voice note{length} ([audio]({url}))",
                "> " + transcript.replace("\n", "\n> "))
    if kind == "photo":
        part = f"📷 photo ([file]({url}))"
        if media.get("description"):
            part += (": _image description (BLIP): "
                     f"{_escape(media['description'])}_")
        return part, ""
    return f"📎 file ([file]({url}))", ""


def _message(message: Message) -> list[str]:
    part, quote = _media(message.media) if message.media else ("", "")
    text = _escape(message.text) if message.text else ""
    body = " ".join(filter(None, (part, text)))
    if message.status == "deleted":
        noticed = f"_(deleted at source, noticed {_stamp(message.status_noticed)})_"
        body = " ".join(filter(None, (body and f"~~{body}~~", noticed)))
    if message.edits:
        earlier = "; ".join(f'"{_escape(e["text"])}"' for e in message.edits)
        body += f" _(edited; earlier: {earlier})_"
    head = f"**[{to_local(message.date):%H:%M}] {message.sender}:** "
    lines = [head + body.replace("\n", "\n  ")]
    if quote:
        # The blank line ends the quote; the next message would join it.
        lines += [quote, ""]
    return lines


def render_chat(store: ChatStore, title: str, synced_at: datetime,
                source_dir: Path) -> str:
    lines = [
        f"# {title} ({store.platform.capitalize()})",
        "",
        f"_Last synced: {_stamp(synced_at)}. Messages: {len(store.messages)}. "
        f"Source: {source_dir}_",
    ]
    day = None
    for message in sorted(store.messages, key=lambda m: m.date):
        date = to_local(message.date).date()
        if date != day:
            day = date
            if lines[-1]:
                lines.append("")
            lines += [f"## {day.isoformat()}", ""]
        lines += _message(message)
    return "\n".join(lines) + "\n"


def write_chat(store: ChatStore, title: str, synced_at: datetime,
               source_dir: Path, out_path: Path) -> None:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".tmp")
    # newline="\n": the same bytes on every platform.
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(render_chat(store, title, synced_at, source_dir))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, out_path)
