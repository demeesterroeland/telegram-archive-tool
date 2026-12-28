"""Load and validate the sync config (a TOML file kept outside the repo)."""

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

PLATFORMS = ("signal", "telegram")
SLUG_RE = re.compile(r"[a-z0-9-]+")
# The keys and names of common.TRANSCRIPTION_METHODS. Listed here because
# importing common loads torch; a test keeps the two in step.
TRANSCRIPTION_VALUES = {str(n) for n in range(1, 12)} | {
    "tiny", "base", "small", "medium", "large", "large-v3-turbo", "large-v3",
    "gemini-flash", "gemini-pro", "claude-sonnet", "claude-opus",
}


# Default home of the stores, media and caches. The stores are the only copy
# of deleted and edited messages, and `git clean -fdx` removes ignored files,
# so a location outside the repo (archive_dir) is safer.
DEFAULT_ARCHIVE_DIR = Path(__file__).resolve().parent.parent / "archive"


class ConfigError(Exception):
    pass


@dataclass
class ChatConfig:
    platform: Literal["signal", "telegram"]
    name: str
    slug: str


@dataclass
class SyncConfig:
    output_dir: Path
    transcription: str
    describe_images: bool
    telegram_session: Optional[str]
    window_days: int
    chats: list[ChatConfig]
    archive_dir: Path


def _value(table: dict, key: str, kind: type, default=None):
    """Return table[key] of the given type. Without a default the key is required."""
    if key not in table:
        if default is None:
            raise ConfigError(f"missing key: {key}")
        return default
    value = table[key]
    # type() instead of isinstance(): a TOML boolean must not pass as an int.
    if type(value) is not kind:
        raise ConfigError(f"{key} must be of type {kind.__name__}")
    return value


def _load_chat(table: dict) -> ChatConfig:
    if type(table) is not dict:
        raise ConfigError("chat must be written as [[chat]] tables")
    platform = _value(table, "platform", str)
    if platform not in PLATFORMS:
        raise ConfigError(f"unknown platform: {platform!r}")
    slug = _value(table, "slug", str)
    if not SLUG_RE.fullmatch(slug):
        raise ConfigError(f"invalid slug {slug!r}: only a-z, 0-9 and - are allowed")
    return ChatConfig(platform, _value(table, "name", str), slug)


def load_sync_config(path: Path) -> SyncConfig:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise ConfigError(f"cannot read config {path}: {e}") from e

    chats = [_load_chat(t) for t in _value(data, "chat", list, [])]
    if not chats:
        raise ConfigError("at least one [[chat]] is required")
    slugs = [c.slug for c in chats]
    duplicates = sorted({s for s in slugs if slugs.count(s) > 1})
    if duplicates:
        raise ConfigError(f"duplicate slug: {', '.join(duplicates)}")

    telegram_session = None
    if "telegram_session" in data:
        telegram_session = _value(data, "telegram_session", str)
    if not telegram_session and any(c.platform == "telegram" for c in chats):
        raise ConfigError("telegram_session is required for telegram chats")

    # Never resolved against the cwd or the repo: private output must not land there.
    output_dir = Path(_value(data, "output_dir", str)).expanduser()
    if not output_dir.is_absolute():
        raise ConfigError(f"output_dir must be an absolute path: {output_dir}")

    archive_dir = DEFAULT_ARCHIVE_DIR
    if "archive_dir" in data:
        archive_dir = Path(_value(data, "archive_dir", str)).expanduser()
        if not archive_dir.is_absolute():
            raise ConfigError(f"archive_dir must be an absolute path: {archive_dir}")

    window_days = _value(data, "window_days", int, 7)
    if window_days < 1:
        raise ConfigError("window_days must be at least 1")

    transcription = _value(data, "transcription", str, "large-v3-turbo")
    if transcription not in TRANSCRIPTION_VALUES:
        raise ConfigError(f"unknown transcription method: {transcription!r}")

    return SyncConfig(
        output_dir=output_dir,
        transcription=transcription,
        describe_images=_value(data, "describe_images", bool, True),
        telegram_session=telegram_session,
        window_days=window_days,
        chats=chats,
        archive_dir=archive_dir,
    )
