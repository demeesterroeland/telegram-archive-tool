#!/usr/bin/env python3
"""
Chat Archive Tool
Archive Telegram, Signal, and WhatsApp chats with voice transcription and image descriptions.

Usage:
  python social-archive.py --platform signal    [--chat NAME] [--export-dir DIR] [--skip-export]
  python social-archive.py --platform telegram  [--chat NAME] [--session NAME] [--start-date DATE] [--end-date DATE] [--limit N]
  python social-archive.py --platform whatsapp  [--chat NAME] [--export-dir DIR]
  python social-archive.py           # fully interactive
"""

import argparse
import asyncio
import json
import mimetypes
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from common import (
    MEDIA_DIR,
    OUTPUT_FILE,
    SESSIONS_DIR,
    add_transcription_arg,
    describe_images,
    generate_html,
    load_config,
    resolve_transcription,
    transcribe_media,
)

# ─── Signal constants ────────────────────────────────────────────────────────

SIGNAL_OUTPUT_FILE = "signal_archive.html"
ME_SENDER_ID = 1
OTHER_SENDER_ID_START = 1_000_000_001

# ─── WhatsApp constants ───────────────────────────────────────────────────────

WHATSAPP_OUTPUT_FILE = "whatsapp_archive.html"
WA_ME_SENDER_ID = 1
WA_OTHER_SENDER_ID_START = 1_000_000_001


# ─── Shared helpers ───────────────────────────────────────────────────────────

def parse_date_args(start_str: Optional[str], end_str: Optional[str]) -> Tuple[Optional[datetime], Optional[datetime]]:
    """Parse YYYY-MM-DD strings into UTC-aware datetimes. end_dt set to 23:59:59."""
    start_dt = None
    end_dt = None
    if start_str:
        try:
            start_dt = datetime.strptime(start_str, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        except ValueError:
            print(f"Invalid start date '{start_str}', ignoring.")
    if end_str:
        try:
            end_dt = datetime.strptime(end_str, "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, tzinfo=timezone.utc
            )
        except ValueError:
            print(f"Invalid end date '{end_str}', using today.")
            end_dt = datetime.now(timezone.utc)
    return start_dt, end_dt


def filter_messages(
    messages: List[Dict[str, Any]],
    start_dt: Optional[datetime],
    end_dt: Optional[datetime],
    limit: Optional[int],
) -> List[Dict[str, Any]]:
    if start_dt or end_dt:
        filtered = []
        for msg in messages:
            try:
                d = datetime.fromisoformat(str(msg["date"]).replace("Z", "+00:00"))
                if not d.tzinfo:
                    d = d.replace(tzinfo=timezone.utc)
                if start_dt and d < start_dt:
                    continue
                if end_dt and d > end_dt:
                    continue
            except Exception:
                pass
            filtered.append(msg)
        print(f"  After date filter: {len(filtered)} messages")
        messages = filtered
    if limit:
        messages = messages[-limit:]
        print(f"  After limit: {len(messages)} messages")
    return messages


def run_pipeline(
    messages: List[Dict[str, Any]],
    participants: Dict[int, str],
    output_dir: Path,
    output_file: Path,
    chat_name: str,
    app_name: str,
    config: Dict[str, Any],
) -> None:
    transcribe_media(messages, str(output_dir), config)
    describe_images(messages, str(output_dir))
    generate_html(messages, participants, str(output_file), chat_name, app_name=app_name)
    print(f"\n{'='*60}")
    print("EXPORT COMPLETE!")
    print(f"{'='*60}")
    print(f"\nOpen {output_file} in your browser.")


# ─── WhatsApp helpers ────────────────────────────────────────────────────────

import re as _re

# Matches both Android and iOS timestamp formats:
#   Android: [DD/MM/YYYY, HH:MM:SS]
#   iOS:     [DD/MM/YYYY HH:MM:SS]
#   Also handles 12-hour format with AM/PM
_WA_LINE_RE = _re.compile(
    r"^\[?"
    r"(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})[,\s]+"
    r"(\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AP]M)?)"
    r"\]?\s*[-–]\s*"
    r"([^:]+?):\s*"
    r"(.*)",
    _re.IGNORECASE,
)

# System messages (no sender): join/left/missed call/etc.
_WA_SYSTEM_RE = _re.compile(
    r"^\[?"
    r"(\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4})[,\s]"
    r"(\d{1,2}:\d{2}(?::\d{2})?(?:\s?[AP]M)?)"
    r"\]?\s[-–]\s"
    r"(?!.+?:\s)",  # no 'Sender: ' after dash
    _re.IGNORECASE,
)

# Attachment filename as exported: '<attached: filename>'
_WA_ATTACH_RE = _re.compile(r"<attached:\s*(.+?)\s*>", _re.IGNORECASE)
# Older Android format: 'filename (file attached)'
_WA_ATTACH_OLD_RE = _re.compile(r"^(.+?)\s+\(file attached\)$", _re.IGNORECASE)


def _parse_wa_datetime(date_str: str, time_str: str) -> Optional[datetime]:
    """Parse WhatsApp date/time strings into a UTC-aware datetime."""
    date_str = date_str.strip()
    time_str = time_str.strip()

    # Normalise separator: replace dots/dashes with /
    date_str = _re.sub(r"[.-]", "/", date_str)

    # Try a set of common format combinations
    for dfmt in ("%d/%m/%Y", "%m/%d/%Y", "%d/%m/%y", "%m/%d/%y"):
        for tfmt in ("%H:%M:%S", "%H:%M", "%I:%M:%S %p", "%I:%M %p",
                     "%I:%M:%S%p", "%I:%M%p"):
            try:
                dt = datetime.strptime(f"{date_str} {time_str}", f"{dfmt} {tfmt}")
                return dt.replace(tzinfo=timezone.utc)
            except ValueError:
                continue
    return None


def _wa_media_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in ("jpg", "jpeg", "png", "gif", "webp", "heic", "tif", "tiff", "bmp"):
        return "photo"
    if ext in ("mp4", "mov", "avi", "mkv", "3gp", "ts"):
        return "video"
    if ext in ("opus", "ogg", "oga", "m4a", "aac", "mp3", "wav", "amr"):
        return "voice"
    return "document"


def load_whatsapp_export(
    export_dir: Path, owner_name: Optional[str] = None
) -> Tuple[List[Dict[str, Any]], Dict[int, str]]:
    """Parse a WhatsApp chat export folder into messages + participants.

    The export folder should contain:
      - A *_chat.txt  (or _chat.txt) file
      - Any media files referenced in the chat
    """
    # Locate the chat text file
    txt_files = sorted(export_dir.glob("*_chat.txt")) or sorted(export_dir.glob("_chat.txt"))
    if not txt_files:
        # Fallback: any .txt file in the folder
        txt_files = [f for f in export_dir.iterdir() if f.suffix == ".txt" and f.is_file()]
    if not txt_files:
        print(f"Error: no chat .txt file found in {export_dir}")
        sys.exit(1)
    chat_txt = txt_files[0]
    print(f"  Parsing: {chat_txt.name}")

    sender_name_to_id: Dict[str, int] = {}
    next_other_id = WA_OTHER_SENDER_ID_START
    messages: List[Dict[str, Any]] = []

    # The 'Me' / owner name in WhatsApp exports is whichever name appears
    # as the sender. We can let the user specify it; otherwise we treat
    # whoever sent the first message as "others" and flag the owner later.
    # Without knowing the owner we mark everyone as "other".
    owner = owner_name  # may be None

    current_msg: Optional[Dict[str, Any]] = None

    with open(chat_txt, "r", encoding="utf-8") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\n").rstrip("\r")

            m = _WA_LINE_RE.match(line)
            if m:
                # Save previous message
                if current_msg is not None:
                    messages.append(current_msg)

                date_s, time_s, sender, text = m.group(1), m.group(2), m.group(3).strip(), m.group(4).strip()
                dt = _parse_wa_datetime(date_s, time_s)
                date_iso = dt.isoformat() if dt else f"{date_s} {time_s}"

                # Assign sender IDs
                if owner and sender == owner:
                    sid = WA_ME_SENDER_ID
                else:
                    if sender not in sender_name_to_id:
                        sender_name_to_id[sender] = next_other_id
                        next_other_id += 1
                    sid = sender_name_to_id[sender]

                # Detect attachment
                media: Optional[Dict[str, Any]] = None
                attach_m = _WA_ATTACH_RE.search(text)
                if not attach_m:
                    attach_m = _WA_ATTACH_OLD_RE.match(text)
                if attach_m:
                    fname = attach_m.group(1).strip()
                    media_path = export_dir / fname
                    if media_path.exists():
                        media = {
                            "type": _wa_media_type(fname),
                            "path": str(media_path),
                            "filename": fname,
                        }
                    # Strip attachment marker from text
                    text = _WA_ATTACH_RE.sub("", text).strip()
                    text = _WA_ATTACH_OLD_RE.sub("", text).strip()

                current_msg = {
                    "id": len(messages),
                    "date": date_iso,
                    "text": text,
                    "sender_id": sid,
                    "media": media,
                    "_sender_name": sender,
                }
            else:
                # Continuation line (multi-line message)
                if current_msg is not None:
                    current_msg["text"] += "\n" + line

    # Flush the last buffered message
    if current_msg is not None:
        messages.append(current_msg)

    # Build participants map
    participants: Dict[int, str] = {}
    if owner:
        participants[WA_ME_SENDER_ID] = "Me"
    for name, sid in sender_name_to_id.items():
        participants[sid] = name

    # If owner was not set, treat all senders as "others" (no outgoing styling)
    if not owner:
        for name, sid in sender_name_to_id.items():
            participants[sid] = name

    return messages, participants


def _is_wa_chat_txt(path: Path) -> bool:
    """Check if a file is a WhatsApp chat export text file."""
    if not path.is_file() or path.suffix.lower() != ".txt":
        return False
    name = path.name.lower()
    return "chat" in name or name.startswith("whatsapp")


def list_whatsapp_exports(export_dir: Path) -> List[Path]:
    """Return subdirs (or the dir itself) that contain a WhatsApp chat .txt file."""
    candidates = []
    # Each subdir could be one export
    for sub in sorted(export_dir.iterdir()):
        if sub.is_dir():
            if any(_is_wa_chat_txt(f) for f in sub.iterdir()):
                candidates.append(sub)
    # Also consider the root itself
    if not candidates:
        if any(_is_wa_chat_txt(f) for f in export_dir.iterdir()):
            candidates.append(export_dir)
    return candidates


# ─── WhatsApp main ────────────────────────────────────────────────────────────

def run_whatsapp(args) -> None:
    print("=" * 60)
    print("  WhatsApp Chat Archive Tool")
    print("=" * 60)

    config = load_config()

    # Determine export directory
    if args.export_dir:
        export_dir = Path(args.export_dir).expanduser()
    else:
        default_export = Path(__file__).parent / "archive" / "whatsapp" / "source"
        print("\n" + "─" * 60)
        print("  HOW TO EXPORT WHATSAPP CHAT DATA:")
        print("  1. In WhatsApp (phone): Open chat → ⋮ / ⓘ → More → Export Chat")
        print("  2. Choose 'Attach Media' (recommended)")
        print("  3. Transfer the exported .zip file to your computer")
        print("  4. Unzip it into: archive/whatsapp/source/<Chat-Name>/")
        print("     (Folder should contain '_chat.txt' and media files)")
        print("─" * 60)
        if args.chat:  # non-interactive mode
            export_dir = default_export
        else:
            raw = input(f"\nPath to WhatsApp export folder [{default_export}]: ").strip()
            export_dir = Path(raw).expanduser() if raw else default_export

    if not export_dir.exists():
        print(f"\nError: Directory not found: {export_dir}")
        print("\nPlease create the folder and unzip your WhatsApp export there:")
        print(f"  mkdir -p {default_export}/MyChat")
        print(f"  unzip WhatsApp_Export.zip -d {default_export}/MyChat/")
        sys.exit(1)

    # Discover chats (sub-folders or the folder itself)
    chats = list_whatsapp_exports(export_dir)

    if not chats:
        # Maybe export_dir IS a chat folder directly
        if any(_is_wa_chat_txt(f) for f in export_dir.iterdir()):
            chats = [export_dir]
        else:
            print(f"No WhatsApp chat export found in {export_dir}")
            print("Make sure the folder contains a WhatsApp export .txt file (e.g. 'WhatsApp Chat with ...txt').")
            sys.exit(1)

    if args.chat:
        matches = [d for d in chats if d.name == args.chat]
        if not matches:
            print(f"Error: chat '{args.chat}' not found in {export_dir}")
            print("Available:", ", ".join(d.name for d in chats))
            sys.exit(1)
        chat_dir = matches[0]
    elif len(chats) == 1:
        chat_dir = chats[0]
        print(f"\nUsing: {chat_dir.name}")
    else:
        print("\nAvailable WhatsApp exports:")
        for i, d in enumerate(chats, 1):
            txt_files = list(d.glob("*_chat.txt")) or list(d.glob("_chat.txt")) or \
                [f for f in d.iterdir() if f.suffix == ".txt"]
            print(f"  {i:3}. {d.name}")
        choice = input("\nSelect chat number: ").strip()
        if not choice.isdigit() or not (1 <= int(choice) <= len(chats)):
            print("Invalid choice.")
            sys.exit(1)
        chat_dir = chats[int(choice) - 1]

    chat_name = chat_dir.name
    print(f"\nProcessing: {chat_name}")

    # Ask for owner name (optional — enables outgoing styling)
    owner_name: Optional[str] = None
    if args.wa_owner:
        owner_name = args.wa_owner
    elif not args.chat:  # skip interactive prompt only when --chat is given without --wa-owner
        raw_owner = input(
            "\nEnter YOUR name exactly as it appears in the export\n"
            "(press Enter to skip — all messages will appear as incoming): "
        ).strip()
        if raw_owner:
            owner_name = raw_owner

    project_root = Path(__file__).parent
    output_dir = project_root / "archive" / "whatsapp" / "output" / chat_name
    output_dir.mkdir(parents=True, exist_ok=True)

    # Symlink media directory
    media_link = output_dir / "media"
    if not media_link.exists() and not media_link.is_symlink():
        os.symlink(chat_dir.resolve(), media_link)

    resolve_transcription(config, args.transcription)

    print(f"\n{'='*60}")
    print("PHASE 1: Parsing WhatsApp export")
    print(f"{'='*60}")
    messages, participants = load_whatsapp_export(chat_dir, owner_name=owner_name)
    print(f"  Loaded {len(messages)} messages")

    start_dt, end_dt = parse_date_args(args.start_date, args.end_date)
    messages = filter_messages(messages, start_dt, end_dt, args.limit)

    run_pipeline(
        messages, participants,
        output_dir, output_dir / WHATSAPP_OUTPUT_FILE,
        chat_name, "WhatsApp", config,
    )


# ─── Signal helpers ──────────────────────────────────────────────────────────

def detect_media_type(filename: str) -> str:
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if ext in ("png", "jpg", "jpeg", "gif", "tif", "tiff", "webp"):
        return "photo"
    elif ext in ("m4a", "aac", "ogg", "oga", "mp3", "wav"):
        return "voice"
    elif ext in ("mp4", "mov", "avi", "mkv"):
        return "video"
    return "document"


def load_signal_export(chat_dir: Path) -> Tuple[List[Dict[str, Any]], Dict[int, str]]:
    data_json = chat_dir / "data.json"
    if not data_json.exists():
        print(f"Error: {data_json} not found.")
        sys.exit(1)

    sender_name_to_id: Dict[str, int] = {}
    next_other_id = OTHER_SENDER_ID_START
    messages = []

    with open(data_json, "r", encoding="utf-8") as f:
        for i, line in enumerate(f):
            line = line.strip()
            if not line:
                continue

            raw = json.loads(line)
            sender: str = raw.get("sender") or "Unknown"

            if sender == "Me":
                sid = ME_SENDER_ID
            else:
                if sender not in sender_name_to_id:
                    sender_name_to_id[sender] = next_other_id
                    next_other_id += 1
                sid = sender_name_to_id[sender]

            text_parts = []
            quote = (raw.get("quote") or "").strip()
            if quote:
                text_parts.append(f"> {quote}")
            body = (raw.get("body") or "").strip()
            if body:
                text_parts.append(body)
            sticker = (raw.get("sticker") or "").strip()
            if sticker:
                text_parts.append(f"[Sticker: {sticker}]")
            reactions = raw.get("reactions") or []
            if reactions:
                parts = []
                for r in reactions:
                    if isinstance(r, list) and len(r) >= 2:
                        parts.append(f"{r[0]}: {r[1]}")
                    elif isinstance(r, dict) and r.get("name") and r.get("emoji"):
                        parts.append(f'{r["name"]}: {r["emoji"]}')
                if parts:
                    text_parts.append("(" + ", ".join(parts) + ")")
            text = "\n".join(text_parts)

            media: Optional[Dict[str, Any]] = None
            for att in raw.get("attachments") or []:
                att_path_str = (att.get("path") or "").replace("%20", " ")
                if not att_path_str:
                    continue
                abs_path = chat_dir / att_path_str
                if not abs_path.exists():
                    continue
                filename = abs_path.name
                media = {
                    "type": detect_media_type(filename),
                    "path": str(abs_path),
                    "filename": filename,
                }
                break

            messages.append({
                "id": i,
                "date": raw.get("date", ""),
                "text": text,
                "sender_id": sid,
                "media": media,
            })

    participants: Dict[int, str] = {ME_SENDER_ID: "Me"}
    for name, sid in sender_name_to_id.items():
        participants[sid] = name

    return messages, participants


SIGNAL_SOURCE_CANDIDATES = [
    Path.home() / ".config" / "Signal",                                               # standard deb/apt
    Path.home() / ".var" / "app" / "org.signal.Signal" / "config" / "Signal",        # flatpak
    Path.home() / "snap" / "signal-desktop" / "current" / ".config" / "Signal",      # snap
    Path.home() / "Library" / "Application Support" / "Signal",                       # macOS
]


def detect_signal_source() -> Optional[Path]:
    for candidate in SIGNAL_SOURCE_CANDIDATES:
        if (candidate / "config.json").exists():
            return candidate
    return None


def run_sigexport(export_dir: Path, source: Optional[str] = None) -> None:
    import importlib.util
    if importlib.util.find_spec("sigexport") is None:
        print("Error: sigexport not found. Run:  pip install signal-export")
        sys.exit(1)
    export_dir.mkdir(parents=True, exist_ok=True)

    if not source:
        detected = detect_signal_source()
        if detected:
            print(f"  Detected Signal config: {detected}")
            source = str(detected)
        else:
            print("  Warning: could not auto-detect Signal config dir. Use --signal-source if export fails.")

    print(f"\nRunning sigexport → {export_dir}")
    cmd = [sys.executable, "-m", "sigexport", "--overwrite", str(export_dir)]
    if source:
        cmd += ["--source", source]
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        print(f"Error: sigexport failed (exit {result.returncode}).")
        sys.exit(1)


def list_signal_chats(export_dir: Path) -> List[Path]:
    return sorted(d for d in export_dir.iterdir() if d.is_dir() and (d / "data.json").exists())


def count_lines(path: Path) -> int:
    with open(path, "r", encoding="utf-8") as f:
        return sum(1 for line in f if line.strip())


# ─── Signal main ─────────────────────────────────────────────────────────────

def run_signal(args) -> None:
    print("=" * 60)
    print("  Signal Chat Archive Tool")
    print("=" * 60)

    config = load_config()

    if args.export_dir:
        export_dir = Path(args.export_dir).expanduser()
    else:
        default_export = Path(__file__).parent / "archive" / "signal" / "source"
        print("\n" + "─" * 60)
        print("  HOW SIGNAL EXPORT WORKS:")
        print("  • Automatic: This tool runs 'sigexport' to decrypt & dump your")
        print("    Signal Desktop app database directly into:")
        print(f"    {default_export}/")
        print("  • Signal Desktop must be installed and logged in on this machine.")
        print("─" * 60)
        raw = input(f"\nPath to signal-export output folder [{default_export}]: ").strip()
        export_dir = Path(raw).expanduser() if raw else default_export

    if args.skip_export:
        if not export_dir.exists():
            print(f"\nError: Directory not found: {export_dir}")
            sys.exit(1)
    else:
        run_sigexport(export_dir, source=args.signal_source)

    chats = list_signal_chats(export_dir)
    if not chats:
        print(f"No signal-export chat directories found in {export_dir}")
        sys.exit(1)

    if args.chat:
        matches = [d for d in chats if d.name == args.chat]
        if not matches:
            print(f"Error: chat '{args.chat}' not found in {export_dir}")
            print("Available:", ", ".join(d.name for d in chats))
            sys.exit(1)
        chat_dir = matches[0]
    else:
        print("\nAvailable chats:")
        for i, d in enumerate(chats, 1):
            count = count_lines(d / "data.json")
            print(f"  {i:3}. {d.name}  ({count} messages)")
        choice = input("\nSelect chat number: ").strip()
        if not choice.isdigit() or not (1 <= int(choice) <= len(chats)):
            print("Invalid choice.")
            sys.exit(1)
        chat_dir = chats[int(choice) - 1]

    chat_name = chat_dir.name
    print(f"\nProcessing: {chat_name}")

    project_root = Path(__file__).parent
    output_dir = project_root / "archive" / "signal" / "output" / chat_name
    output_dir.mkdir(parents=True, exist_ok=True)

    media_link = output_dir / "media"
    media_source = chat_dir / "media"
    if media_source.exists() and not media_link.exists() and not media_link.is_symlink():
        os.symlink(media_source.resolve(), media_link)

    resolve_transcription(config, args.transcription)

    print(f"\n{'='*60}")
    print("PHASE 1: Loading messages from signal-export")
    print(f"{'='*60}")
    messages, participants = load_signal_export(chat_dir)
    print(f"  Loaded {len(messages)} messages")

    start_dt, end_dt = parse_date_args(args.start_date, args.end_date)
    messages = filter_messages(messages, start_dt, end_dt, args.limit)

    run_pipeline(messages, participants, output_dir, output_dir / SIGNAL_OUTPUT_FILE, chat_name, "Signal", config)


# ─── Telegram helpers ─────────────────────────────────────────────────────────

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


async def download_messages_tg(client, entity, output_dir: str, limit=None, start_date=None, end_date=None):
    messages_data = []
    media_dir = os.path.join(output_dir, MEDIA_DIR)
    os.makedirs(media_dir, exist_ok=True)

    print(f"\n{'='*60}")
    print("PHASE 1: Downloading messages and media")
    print(f"{'='*60}")
    if start_date:
        print(f"  From: {start_date.strftime('%Y-%m-%d')}")
    if end_date:
        print(f"  Until: {end_date.strftime('%Y-%m-%d')}")
    print()

    async for message in client.iter_messages(entity, limit=limit):
        if start_date and message.date and message.date < start_date:
            continue
        if end_date and message.date and message.date > end_date:
            continue

        msg_data = {
            "id": message.id,
            "date": message.date.isoformat() if message.date else None,
            "text": message.text or "",
            "sender_id": message.sender_id,
            "media": None,
        }

        if message.media:
            media_info = await download_media_tg(client, message, media_dir)
            if media_info:
                msg_data["media"] = media_info

        messages_data.append(msg_data)

        if len(messages_data) % 50 == 0:
            print(f"  Progress: {len(messages_data)} messages processed")

    print(f"\n  Total messages: {len(messages_data)}")

    messages_file = os.path.join(output_dir, "messages.json")
    with open(messages_file, "w", encoding="utf-8") as f:
        json.dump(messages_data, f, ensure_ascii=False, indent=2)
    print(f"  Saved: {messages_file}")

    return messages_data


async def list_telegram_chats(client):
    print("\nFetching your chats...")
    print("-" * 50)
    dialogs = await client.get_dialogs(limit=50)
    for i, dialog in enumerate(dialogs, 1):
        entity = dialog.entity
        name = (
            getattr(entity, "title", None)
            or getattr(entity, "first_name", None)
            or getattr(entity, "username", "Unknown")
        )
        if hasattr(entity, "last_name") and entity.last_name:
            name += f" {entity.last_name}"
        chat_type = (
            "Group" if hasattr(entity, "participants_count")
            else "Channel" if hasattr(entity, "broadcast")
            else "User"
        )
        print(f"{i:3}. [{chat_type:7}] {name}")
    return dialogs


async def select_telegram_chat(client):
    dialogs = await list_telegram_chats(client)
    print("\n" + "-" * 50)
    choice = input("Enter chat number (or paste username/phone/ID): ").strip()
    if choice.isdigit():
        idx = int(choice) - 1
        if 0 <= idx < len(dialogs):
            return dialogs[idx].entity
        print("Invalid number.")
        return None
    try:
        return await client.get_entity(choice)
    except Exception as e:
        print(f"Error: {e}")
        return None


# ─── Telegram main ────────────────────────────────────────────────────────────

async def run_telegram(args) -> None:
    from telethon import TelegramClient

    print("=" * 60)
    print("  Telegram Chat Archive Tool")
    print("=" * 60)

    sessions_dir = Path(SESSIONS_DIR)
    sessions_dir.mkdir(exist_ok=True)

    config = load_config()
    session_name = args.session

    if not session_name:
        session_files = list(sessions_dir.glob("*.session"))
        if session_files:
            print("\nFound existing sessions:")
            for i, sf in enumerate(session_files, 1):
                print(f"  {i}. {sf.stem}")
            print(f"  {len(session_files) + 1}. Create new session")
            choice = input("\nSelect session: ").strip()
            if choice.isdigit():
                idx = int(choice) - 1
                session_name = session_files[idx].stem if 0 <= idx < len(session_files) else None

    if not session_name:
        print("\n--- Create New Session ---")
        print("Get API credentials from: https://my.telegram.org/apps")
        api_id = input("API ID: ").strip()
        api_hash = input("API Hash: ").strip()
        phone = input("Phone number (with country code): ").strip()
        session_name = input("Session name (e.g. 'my_account'): ").strip()

        session_path = sessions_dir / session_name
        client = TelegramClient(str(session_path), int(api_id), api_hash)
        await client.start(phone)

        creds_file = session_path.with_suffix(".json")
        with open(creds_file, "w") as f:
            json.dump({"api_id": int(api_id), "api_hash": api_hash}, f)
        print("Session created.")
    else:
        session_path = sessions_dir / session_name
        creds_file = session_path.with_suffix(".json")
        if not creds_file.exists():
            print(f"Error: credentials not found for session '{session_name}'")
            return
        with open(creds_file, "r") as f:
            creds = json.load(f)
        client = TelegramClient(str(session_path.with_suffix("")), creds["api_id"], creds["api_hash"])
        await client.start()

    try:
        resolve_transcription(config, args.transcription)

        if args.chat:
            try:
                entity = await client.get_entity(args.chat)
            except Exception as e:
                print(f"Error finding chat '{args.chat}': {e}")
                return
        else:
            entity = await select_telegram_chat(client)

        if not entity:
            print("No chat selected.")
            return

        chat_name = getattr(entity, "title", None) or getattr(entity, "first_name", "Unknown")
        if hasattr(entity, "last_name") and entity.last_name:
            chat_name += f" {entity.last_name}"

        output_dir = Path("archive") / "telegram" / "output" / chat_name.replace("/", "_").replace("\\", "_")
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / MEDIA_DIR).mkdir(exist_ok=True)

        print(f"\nExporting: {chat_name}")
        print(f"Output: {output_dir}")

        limit = args.limit
        start_dt, end_dt = parse_date_args(args.start_date, args.end_date)

        if not args.start_date and not args.end_date and not args.limit and not args.chat:
            print("\nFilter messages?")
            print("  1. Export all")
            print("  2. Message limit")
            print("  3. Date range")
            filter_choice = input("Select (1-3): ").strip()
            if filter_choice == "2":
                raw = input("Limit: ").strip()
                limit = int(raw) if raw.isdigit() else None
            elif filter_choice == "3":
                start_input = input("Start date (YYYY-MM-DD, or Enter to skip): ").strip()
                end_input = input("End date (YYYY-MM-DD, default today): ").strip()
                start_dt, end_dt = parse_date_args(start_input or None, end_input or None)
                if not end_dt:
                    end_dt = datetime.now(timezone.utc)

        messages = await download_messages_tg(
            client, entity, str(output_dir),
            limit=limit, start_date=start_dt, end_date=end_dt,
        )

        participants = {}
        async for msg in client.iter_messages(entity, limit=min(len(messages), 100)):
            try:
                sender = await msg.get_sender()
                if sender:
                    participants[msg.sender_id] = get_sender_name(sender)
            except Exception:
                pass

        run_pipeline(messages, participants, output_dir, output_dir / OUTPUT_FILE, chat_name, "Telegram", config)

    finally:
        await client.disconnect()


# ─── CLI ──────────────────────────────────────────────────────────────────────

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Chat Archive Tool — archive Telegram and Signal chats",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python social-archive.py --platform signal --chat "Jane Doe"
  python social-archive.py --platform signal --skip-export --chat "Jane Doe"
  python social-archive.py --platform telegram --session my_account --chat "Jane Doe"
  python social-archive.py --platform telegram --session my_account --start-date 2024-01-01
  python social-archive.py          # fully interactive
        """,
    )

    # Common
    parser.add_argument("--platform", "-p", choices=["signal", "telegram", "whatsapp"], help="Platform to archive")
    parser.add_argument("--chat", "-c", help="Chat name to archive")
    parser.add_argument("--start-date", help="Start date YYYY-MM-DD (inclusive)")
    parser.add_argument("--end-date", help="End date YYYY-MM-DD (inclusive)")
    parser.add_argument("--limit", type=int, help="Max number of messages")
    add_transcription_arg(parser)

    # Signal-specific
    parser.add_argument("--export-dir", "-e",
        help="[Signal/WhatsApp] Path to export output folder "
             "(Signal default: ./archive/signal/source; "
             "WhatsApp: path to unzipped chat export folder)")
    parser.add_argument("--signal-source", help="[Signal] Path to Signal config dir (for flatpak: ~/.var/app/org.signal.Signal/config/Signal)")
    parser.add_argument("--skip-export", action="store_true", help="[Signal] Skip running sigexport")

    # WhatsApp-specific
    parser.add_argument("--wa-owner", help="[WhatsApp] Your name as it appears in the export (for outgoing message styling)")

    # Telegram-specific
    parser.add_argument("--session", "-s", help="[Telegram] Session name")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if not args.platform:
        print("Select platform:")
        print("  1. Signal")
        print("  2. Telegram")
        print("  3. WhatsApp")
        choice = input("Select (1-3): ").strip()
        if choice == "1":
            args.platform = "signal"
        elif choice == "2":
            args.platform = "telegram"
        elif choice == "3":
            args.platform = "whatsapp"
        else:
            print("Invalid choice.")
            sys.exit(1)

    # Allow --wa-owner to override even when passed via CLI
    if not hasattr(args, "wa_owner"):
        args.wa_owner = None

    if args.platform == "signal":
        run_signal(args)
    elif args.platform == "telegram":
        asyncio.run(run_telegram(args))
    elif args.platform == "whatsapp":
        run_whatsapp(args)


if __name__ == "__main__":
    main()
