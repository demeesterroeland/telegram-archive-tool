"""Signal adapter: run signal-export for selected chats and parse its data.json."""

import json
import subprocess
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Optional

from chatsync.store import Message, to_local

SIGNAL_SOURCE_CANDIDATES = [
    Path.home() / ".config" / "Signal",                                               # standard deb/apt
    Path.home() / ".var" / "app" / "org.signal.Signal" / "config" / "Signal",        # flatpak
    Path.home() / "snap" / "signal-desktop" / "current" / ".config" / "Signal",      # snap
    Path.home() / "Library" / "Application Support" / "Signal",                       # macOS
]


EXPORT_TIMEOUT = 900  # seconds


class SignalExportError(Exception):
    pass


def detect_signal_source() -> Optional[Path]:
    for candidate in SIGNAL_SOURCE_CANDIDATES:
        if (candidate / "config.json").exists():
            return candidate
    return None


def detect_media_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in ("png", "jpg", "jpeg", "gif", "tif", "tiff", "webp"):
        return "photo"
    elif ext in ("m4a", "aac", "ogg", "oga", "mp3", "wav"):
        return "voice"
    elif ext in ("mp4", "mov", "avi", "mkv"):
        return "video"
    return "document"


def run_sigexport_for(chats: list[str], dest: Path, start: Optional[datetime],
                      source: Optional[Path], include_empty: bool = False,
                      include_disappearing: bool = False) -> None:
    """Export the named chats into dest, which must not exist yet.

    chats are contact or group names as `sigexport --list-chats` prints them.
    With include_empty a chat without messages still gets a folder.
    include_disappearing adds the messages with a disappearing timer, which
    sigexport leaves out by default.
    """
    # Without --overwrite sigexport leaves an existing folder alone and exits 0,
    # which would look like a successful export.
    if dest.exists():
        raise SignalExportError(f"export folder already exists: {dest}")
    cmd = [sys.executable, "-m", "sigexport", str(dest),
           "--chats", ",".join(chats), "--no-html", "--no-stickers"]
    if include_empty:
        cmd.append("--include-empty")
    if include_disappearing:
        cmd.append("--include-disappearing")
    if start:
        cmd += ["--start", start.isoformat()]
    source = source or detect_signal_source()
    if source:
        cmd += ["--source", str(source)]
    # Unattended: it must neither wait for input nor hang while holding the lock.
    try:
        returncode = subprocess.run(cmd, check=False, stdin=subprocess.DEVNULL,
                                    timeout=EXPORT_TIMEOUT).returncode
    except subprocess.TimeoutExpired:
        raise SignalExportError(
            f"sigexport timed out after {EXPORT_TIMEOUT} s") from None
    if returncode != 0:
        raise SignalExportError(f"sigexport failed (exit {returncode})")


def _build_text(raw: dict) -> str:
    text_parts = []
    quote = (raw.get("quote") or "").strip()
    if quote:
        text_parts.append(f"> {quote}")
    body = (raw.get("body") or "").strip()
    if body:
        text_parts.append(body)
    sticker = raw.get("sticker")
    if isinstance(sticker, dict):  # what sigexport writes to data.json
        sticker = sticker.get("emoji") or "sticker"
    sticker = (sticker or "").strip()
    if sticker:
        text_parts.append(f"[Sticker: {sticker}]")
    parts = []
    for r in raw.get("reactions") or []:
        if isinstance(r, list) and len(r) >= 2:
            parts.append(f"{r[0]}: {r[1]}")
        elif isinstance(r, dict) and r.get("name") and r.get("emoji"):
            parts.append(f'{r["name"]}: {r["emoji"]}')
    if parts:
        text_parts.append("(" + ", ".join(parts) + ")")
    return "\n".join(text_parts)


def _exported_path(att: dict, chat_dir: Path) -> Optional[Path]:
    """The file of an attachment, or None if sigexport did not export it."""
    relative = (att.get("path") or "").replace("%20", " ")
    if not relative:
        return None
    path = chat_dir / relative
    return path if path.exists() else None


def _first_media(raw: dict, chat_dir: Path) -> Optional[dict]:
    for att in raw.get("attachments") or []:
        path = _exported_path(att, chat_dir)
        if path:
            return {
                "type": detect_media_type(path.name),
                "path": str(path),
                "filename": path.name,
            }
    return None


def _missing_notes(raw: dict, chat_dir: Path) -> list[str]:
    """Say which attachments are not archived: a message keeps only one."""
    attachments = raw.get("attachments") or []
    exported = sum(1 for a in attachments if _exported_path(a, chat_dir))
    notes = []
    extra, failed = exported - 1, len(attachments) - exported
    if extra > 0:
        plural = "s" if extra > 1 else ""
        notes.append(f"[+{extra} more attachment{plural} not archived]")
    if failed:
        count = f"{failed} attachments" if failed > 1 else "attachment"
        notes.append(f"[{count} could not be exported]")
    return notes


def parse_signal_chat(chat_dir: Path) -> list[Message]:
    """Parse the data.json (one JSON object per line) of one exported chat."""
    messages = []
    seen: Counter = Counter()
    with open(chat_dir / "data.json", "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            raw = json.loads(line)
            sender = raw.get("sender") or "Unknown"
            # Signal has no message id here: tell apart messages that share a
            # timestamp and sender by their order.
            n = seen[raw["date"], sender]
            seen[raw["date"], sender] += 1
            messages.append(Message(
                key=f"sig:{raw['date']}|{sender}|{n}",
                date=to_local(datetime.fromisoformat(raw["date"])),
                sender=sender,
                text="\n".join(filter(None, [_build_text(raw),
                                             *_missing_notes(raw, chat_dir)])),
                media=_first_media(raw, chat_dir),
                status="deleted" if raw.get("deleted") else "active",
            ))
    return messages
