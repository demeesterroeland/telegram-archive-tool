"""Let a second machine transcribe voice and video notes over SSH.

The sync works through each chat from the oldest note to the newest. A helper
machine asks this gateway for the newest note nobody has done yet, fetches
that one file, transcribes it and sends the text back. The text lands in the
chat's inbox; the sync moves it into transcriptions.json before each chunk,
so a note done remotely is skipped locally.

The gateway is meant as the forced command of one SSH key:

    command="<python> -m chatsync.remote --archive-dir <dir>",restrict ssh-ed25519 ...

The key can then only run these commands (given in SSH_ORIGINAL_COMMAND):

    next                 print the id of the next note, or nothing
    get <id>             write the note's bytes to stdout
    put <id> <model>     store stdin (UTF-8) as the transcript of <id>
    release <id>         give a claimed note back

An id is <platform>/<slug>/<filename>. Only notes that the stores list as
voice or video can be read, so the key cannot reach any other file.
"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Optional

from chatsync.config import DEFAULT_ARCHIVE_DIR, PLATFORMS, SLUG_RE

INBOX = "remote-inbox"
MODELS_FILE = "transcription-models.json"
CLAIMS = ".remote-claims"
# A claim older than this is given out again: the helper probably stopped.
CLAIM_SECONDS = 2 * 3600
MAX_TRANSCRIPT_BYTES = 1_000_000
_FILENAME_RE = re.compile(r"[^/\\\x00]+")
_MODEL_RE = re.compile(r"[A-Za-z0-9._ ()-]{1,64}")


class GatewayError(Exception):
    pass


def _read_json(path: Path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


# ─── Sync side ───────────────────────────────────────────────────────────────

def merge_inbox(chat_dir: Path) -> None:
    """Move remote transcripts into transcriptions.json and record their model.

    Called by the sync between chunks, when it is the only writer of
    transcriptions.json.
    """
    inbox = Path(chat_dir) / INBOX
    if not inbox.is_dir():
        return
    entries = sorted(inbox.glob("*.json"))
    if not entries:
        return
    cache_path = Path(chat_dir) / "transcriptions.json"
    models_path = Path(chat_dir) / MODELS_FILE
    cache = _read_json(cache_path, {})
    models = _read_json(models_path, {})
    done = []
    for entry in entries:
        data = _read_json(entry, None)
        if not isinstance(data, dict) or not isinstance(data.get("filename"), str):
            continue
        name = data["filename"]
        if name not in cache and isinstance(data.get("transcription"), str):
            cache[name] = data["transcription"]
            models[name] = data.get("model") or "unknown"
        done.append(entry)
    _write_json(cache_path, cache)
    _write_json(models_path, models)
    for entry in done:
        entry.unlink(missing_ok=True)


def recorded_models(chat_dir: Path) -> dict:
    """Filename -> model for transcripts whose model is known."""
    return _read_json(Path(chat_dir) / MODELS_FILE, {})


# ─── Gateway side ────────────────────────────────────────────────────────────

def _chat_dirs(archive_dir: Path):
    for platform in PLATFORMS:
        output = archive_dir / platform / "output"
        if not output.is_dir():
            continue
        for chat_dir in sorted(output.iterdir()):
            if SLUG_RE.fullmatch(chat_dir.name) and (chat_dir / "store.json").exists():
                yield platform, chat_dir


def _notes(chat_dir: Path) -> list[tuple[str, str]]:
    """(date, filename) of every voice and video note in the chat's store."""
    store = _read_json(chat_dir / "store.json", {})
    notes = []
    for message in store.get("messages", []):
        media = message.get("media") or {}
        if media.get("type") in ("voice", "video") and media.get("filename"):
            notes.append((message.get("date", ""), media["filename"]))
    return notes


def _claim_path(archive_dir: Path, note_id: str) -> Path:
    return archive_dir / CLAIMS / note_id.replace("/", "__")


def _pending(archive_dir: Path, chat_dir: Path, platform: str):
    done = set(_read_json(chat_dir / "transcriptions.json", {}))
    inbox = chat_dir / INBOX
    now = time.time()
    for date, name in _notes(chat_dir):
        note_id = f"{platform}/{chat_dir.name}/{name}"
        if name in done or (inbox / f"{name}.json").exists():
            continue
        if not (chat_dir / "media" / name).is_file():
            continue
        claim = _claim_path(archive_dir, note_id)
        if claim.exists() and now - claim.stat().st_mtime < CLAIM_SECONDS:
            continue
        yield date, note_id


def next_note(archive_dir: Path) -> Optional[str]:
    """Claim and return the newest note that is not transcribed yet."""
    candidates = [c for platform, chat_dir in _chat_dirs(archive_dir)
                  for c in _pending(archive_dir, chat_dir, platform)]
    if not candidates:
        return None
    _, note_id = max(candidates)
    claim = _claim_path(archive_dir, note_id)
    claim.parent.mkdir(parents=True, exist_ok=True)
    claim.write_text(str(time.time()), encoding="utf-8")
    return note_id


def _resolve(archive_dir: Path, note_id: str) -> tuple[Path, str]:
    """Return (chat_dir, filename) for a valid id of a listed note."""
    parts = note_id.split("/")
    if len(parts) != 3:
        raise GatewayError("bad id")
    platform, slug, name = parts
    if (platform not in PLATFORMS or not SLUG_RE.fullmatch(slug)
            or not _FILENAME_RE.fullmatch(name) or name in (".", "..")):
        raise GatewayError("bad id")
    chat_dir = archive_dir / platform / "output" / slug
    if name not in {n for _, n in _notes(chat_dir)}:
        raise GatewayError("unknown note")
    return chat_dir, name


def get_note(archive_dir: Path, note_id: str, out) -> None:
    chat_dir, name = _resolve(archive_dir, note_id)
    with open(chat_dir / "media" / name, "rb") as f:
        while chunk := f.read(1 << 16):
            out.write(chunk)
    out.flush()


def put_transcript(archive_dir: Path, note_id: str, model: str, data: bytes) -> None:
    chat_dir, name = _resolve(archive_dir, note_id)
    if not _MODEL_RE.fullmatch(model):
        raise GatewayError("bad model name")
    if len(data) > MAX_TRANSCRIPT_BYTES:
        raise GatewayError("transcript too long")
    text = data.decode("utf-8").strip()
    inbox = chat_dir / INBOX
    inbox.mkdir(exist_ok=True)
    _write_json(inbox / f"{name}.json",
                {"filename": name, "transcription": text, "model": model})
    _claim_path(archive_dir, note_id).unlink(missing_ok=True)


def release_note(archive_dir: Path, note_id: str) -> None:
    _resolve(archive_dir, note_id)
    _claim_path(archive_dir, note_id).unlink(missing_ok=True)


def run(archive_dir: Path, command: str, stdin, stdout) -> int:
    words = command.split()
    try:
        if words == ["next"]:
            note_id = next_note(archive_dir)
            stdout.write(f"{note_id or ''}\n".encode())
        elif len(words) == 2 and words[0] == "get":
            get_note(archive_dir, words[1], stdout)
        elif len(words) >= 3 and words[0] == "put":
            put_transcript(archive_dir, words[1], " ".join(words[2:]),
                           stdin.read(MAX_TRANSCRIPT_BYTES + 1))
        elif len(words) == 2 and words[0] == "release":
            release_note(archive_dir, words[1])
        else:
            raise GatewayError("unknown command")
    except (GatewayError, UnicodeDecodeError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    stdout.flush()
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m chatsync.remote")
    parser.add_argument("--archive-dir", default=str(DEFAULT_ARCHIVE_DIR))
    args = parser.parse_args(argv)
    command = os.environ.get("SSH_ORIGINAL_COMMAND", "")
    return run(Path(args.archive_dir).expanduser(), command,
               sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    sys.exit(main())
