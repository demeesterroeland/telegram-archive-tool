"""Transcribe voice and video notes and describe photos of synced messages.

common loads Whisper and torch, so it is imported only when there is work for
it: a sync of text messages stays light.
"""

import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path
from typing import Callable, Optional

from .remote import _read_json, _write_json, merge_inbox, recorded_models
from .store import Message

# Files per model call: after each chunk the caller can show the results so
# far. Small enough that a long first sync fills in step by step.
CHUNK = 5
# Relative media paths (legacy archives) are relative to the repo.
_REPO_ROOT = Path(__file__).resolve().parent.parent


def method_key_for(value: str) -> str:
    """Return the TRANSCRIPTION_METHODS key for a key or a model name."""
    from common import TRANSCRIPTION_METHODS

    if value in TRANSCRIPTION_METHODS:
        return value
    for key, method in TRANSCRIPTION_METHODS.items():
        if method["name"] == value:
            return key
    raise ValueError(f"unknown transcription method: {value!r}")


def _cached_filenames(chat_dir: Path) -> set[str]:
    """Filenames that common.transcribe_media will answer from its cache."""
    try:
        with open(chat_dir / "transcriptions.json", encoding="utf-8") as f:
            return set(json.load(f))
    except (OSError, ValueError):  # common ignores an unreadable cache too
        return set()


def _transcribe_faster(pending: list[dict], chat_dir: Path) -> int:
    """Transcribe with faster-whisper, the language detected per file."""
    import common

    from . import fasterwhisper

    merge_inbox(chat_dir)
    models = recorded_models(chat_dir)
    cache_path = chat_dir / "transcriptions.json"
    new = 0
    for media in pending:
        cache = _read_json(cache_path, {})
        if media["filename"] in cache:
            media["transcription"] = cache[media["filename"]]
            media.setdefault("transcription_model",
                             models.get(media["filename"], "unknown"))
        else:
            try:
                text = fasterwhisper.transcribe(_REPO_ROOT / media["path"])
            except Exception as e:
                # Left without a transcript: the next run tries again.
                print(f"  transcription failed: {type(e).__name__}")
                continue
            media["transcription"] = text
            media["transcription_model"] = fasterwhisper.LABEL
            cache[media["filename"]] = text
            _write_json(cache_path, cache)
            new += 1
        duration = common.get_audio_duration(media["path"])
        if duration:
            media["duration"] = duration
    return new


def _transcribe(pending: list[dict], chat_dir: Path, transcription: str) -> int:
    import common

    key = method_key_for(transcription)
    method = common.TRANSCRIPTION_METHODS[key]
    if method["type"] == "faster":
        return _transcribe_faster(pending, chat_dir)
    if method["type"] == "api":
        # common would prompt for a missing key, and a sync runs unattended.
        variable = f"{method['provider'].upper()}_API_KEY"
        if not os.environ.get(variable):
            raise ValueError(f"{variable} must be set to use {method['name']}")

    # Transcripts made on another machine join the cache first, so common
    # skips those files. Only this process writes the cache, and only while
    # common runs, so merging here cannot lose an entry.
    merge_inbox(chat_dir)
    models = recorded_models(chat_dir)
    cached = _cached_filenames(chat_dir)
    common.transcribe_media([{"media": m} for m in pending], str(chat_dir),
                            {"transcription_method": key})

    new = 0
    for media in pending:
        duration = common.get_audio_duration(media["path"])
        if duration:  # 0.0 means ffprobe could not tell
            media["duration"] = duration
        # "" is a result too: a recording without speech.
        if media.get("transcription") is None:
            continue
        if media["filename"] in cached:
            # Older cache entries do not record which model made them.
            media.setdefault("transcription_model",
                             models.get(media["filename"], "unknown"))
        else:
            media["transcription_model"] = method["name"]
            new += 1
    return new


def _fill_from_cache(audio: list[dict], chat_dir: Path) -> tuple[list[dict], int]:
    """Take transcripts that are already cached; return what is left and the count.

    Reads the cache without loading a model, so it is cheap to call before
    every chunk.
    """
    merge_inbox(chat_dir)
    try:
        with open(chat_dir / "transcriptions.json", encoding="utf-8") as f:
            cache = json.load(f)
    except (OSError, ValueError):
        return audio, 0
    if not any(m["filename"] in cache for m in audio):
        return audio, 0
    import common

    models = recorded_models(chat_dir)
    left = []
    for media in audio:
        text = cache.get(media["filename"])
        if text is None:
            left.append(media)
            continue
        media["transcription"] = text
        media.setdefault("transcription_model",
                         models.get(media["filename"], "unknown"))
        duration = common.get_audio_duration(media["path"])
        if duration:
            media["duration"] = duration
    return left, len(audio) - len(left)


def _pending_audio(messages: list[Message]) -> list[dict]:
    """Voice and video notes on disk that have no transcript yet."""
    # A file whose download failed or is still to come is left for later.
    return [m.media for m in messages
            if m.media and m.media["type"] in ("voice", "video")
            and m.media.get("transcription") is None and _on_disk(m.media)]


def apply_cached(messages: list[Message], chat_dir: Path) -> int:
    """Fill in transcripts another machine already made; return the count.

    Loads no model: the sync calls this for the chats it is not working on,
    so their Markdown shows the helper's results as they come in.
    """
    audio = _pending_audio(messages)
    if not audio:
        return 0
    return _fill_from_cache(audio, Path(chat_dir))[1]


def _has_sound(media: dict) -> bool:
    """False only when ffprobe finds no audio stream in a video.

    Telegram keeps GIF-like animations as silent videos; Whisper cannot
    read those, and trying again on every run would never succeed.
    """
    import subprocess

    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a",
             "-show_entries", "stream=codec_type", "-of", "csv=p=0",
             str(_REPO_ROOT / media["path"])],
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return True  # cannot tell: let Whisper try
    return result.returncode != 0 or bool(result.stdout.strip())


def _mark_silent(audio: list[dict], chat_dir: Path) -> list[dict]:
    """Settle videos without sound; return the media that still need Whisper.

    The empty transcript also goes into the cache, so a helper machine
    does not pick these files either.
    """
    silent = [m for m in audio if m["type"] == "video" and not _has_sound(m)]
    if not silent:
        return audio
    cache_path = chat_dir / "transcriptions.json"
    cache = _read_json(cache_path, {})
    for media in silent:
        media["transcription"] = ""
        media["no_sound"] = True
        cache.setdefault(media["filename"], "")
    _write_json(cache_path, cache)
    return [m for m in audio if not m.get("no_sound")]


def _on_disk(media: dict) -> bool:
    return (_REPO_ROOT / media["path"]).exists()


def _chunks(items: list, size: int):
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _report(on_progress: Optional[Callable[[], None]]) -> None:
    if on_progress is None:
        return
    try:
        on_progress()
    except Exception as e:
        # Showing progress is a convenience; the work itself goes on.
        print(f"  progress update failed: {type(e).__name__}")


def process_media(messages: list[Message], chat_dir: Path, transcription: str,
                  describe: bool,
                  on_progress: Optional[Callable[[], None]] = None,
                  chunk: int = CHUNK,
                  before_chunk: Optional[Callable[[], None]] = None) -> int:
    """Fill in missing transcripts and descriptions in the messages' media.

    Media that already has a result is left alone: common would overwrite it,
    with None if a new attempt failed. chat_dir holds the caches. Return the
    number of new transcriptions. on_progress is called after every chunk of
    `chunk` files, so the caller can save the results so far. before_chunk
    is called before every chunk, e.g. to show results of other chats.

    Only counts are printed: what common prints quotes transcripts and
    descriptions, and the output of an unattended run lands in the journal.
    """
    # A file whose download failed or is still to come is left for later.
    media = [m.media for m in messages if m.media and _on_disk(m.media)]
    audio = _pending_audio(messages)
    photos = [m for m in media
              if describe and m["type"] == "photo" and not m.get("description")]
    if not audio and not photos:
        return 0

    chat_dir = Path(chat_dir)
    chat_dir.mkdir(parents=True, exist_ok=True)
    new = 0
    remaining = _mark_silent(audio, chat_dir)
    while True:
        # Another machine may have done notes far ahead in the list: show
        # those now rather than when this loop reaches them.
        remaining, filled = _fill_from_cache(remaining, chat_dir)
        if filled:
            _report(on_progress)
        if not remaining:
            break
        _report(before_chunk)
        part, remaining = remaining[:chunk], remaining[chunk:]
        with redirect_stdout(io.StringIO()):
            new += _transcribe(part, chat_dir, transcription)
        _report(on_progress)
    for part in _chunks(photos, chunk):
        with redirect_stdout(io.StringIO()):
            import common

            common.describe_images([{"media": m} for m in part],
                                   str(chat_dir))
        _report(on_progress)
    described = sum(1 for m in photos if m.get("description"))
    failed = (sum(1 for m in audio if m.get("transcription") is None)
              + len(photos) - described)
    print(f"  media: {new} transcribed, {described} described, {failed} failed")
    return new
