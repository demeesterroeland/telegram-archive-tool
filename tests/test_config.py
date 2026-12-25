from pathlib import Path

import pytest

from chatsync import config
from chatsync.config import (TRANSCRIPTION_VALUES, ChatConfig, ConfigError,
                             load_sync_config)

HEAD = 'output_dir = "~/x/chats"\n'


def chat(platform="signal", name="Alice", slug="alice"):
    return f'[[chat]]\nplatform = "{platform}"\nname = "{name}"\nslug = "{slug}"\n'


def load(tmp_path, text):
    path = tmp_path / "sync.toml"
    path.write_text(text, encoding="utf-8")
    return load_sync_config(path)


def test_loads_minimal_config(tmp_path):
    cfg = load(tmp_path, HEAD + chat())

    assert cfg.output_dir == Path.home() / "x/chats"
    assert cfg.transcription == "large-v3-turbo"
    assert cfg.describe_images is True
    assert cfg.window_days == 7
    assert cfg.telegram_session is None
    assert cfg.archive_dir == config.DEFAULT_ARCHIVE_DIR
    assert cfg.chats == [ChatConfig("signal", "Alice", "alice")]


def test_loads_all_keys(tmp_path):
    head = HEAD + (
        'transcription = "small"\n'
        "describe_images = false\n"
        'telegram_session = "main"\n'
        "window_days = 3\n"
        'archive_dir = "~/data/chat-archive"\n'
    )
    cfg = load(tmp_path, head + chat() + chat("telegram", "Bob", "bob-2"))

    assert cfg.transcription == "small"
    assert cfg.describe_images is False
    assert cfg.telegram_session == "main"
    assert cfg.window_days == 3
    assert cfg.archive_dir == Path.home() / "data/chat-archive"
    assert [c.slug for c in cfg.chats] == ["alice", "bob-2"]


def test_rejects_relative_archive_dir(tmp_path):
    with pytest.raises(ConfigError, match="archive_dir must be an absolute"):
        load(tmp_path, HEAD + 'archive_dir = "archive"\n' + chat())


def test_rejects_relative_output_dir(tmp_path):
    with pytest.raises(ConfigError, match="absolute"):
        load(tmp_path, 'output_dir = "out/chats"\n' + chat())


@pytest.mark.parametrize("text", [HEAD, HEAD + "chat = []\n"])
def test_rejects_empty_chats(tmp_path, text):
    with pytest.raises(ConfigError, match="at least one"):
        load(tmp_path, text)


@pytest.mark.parametrize("days", [0, -1])
def test_rejects_window_days_below_one(tmp_path, days):
    with pytest.raises(ConfigError, match="window_days"):
        load(tmp_path, HEAD + f"window_days = {days}\n" + chat())


@pytest.mark.parametrize("slug", ["../alice", "Alice", "a b", "", "alice\\n"])
def test_rejects_bad_slug(tmp_path, slug):
    with pytest.raises(ConfigError, match="slug"):
        load(tmp_path, HEAD + chat(slug=slug))


def test_rejects_duplicate_slug(tmp_path):
    with pytest.raises(ConfigError, match="duplicate"):
        load(tmp_path, HEAD + chat() + chat(name="Bob"))


def test_telegram_chat_requires_session(tmp_path):
    with pytest.raises(ConfigError, match="telegram_session"):
        load(tmp_path, HEAD + chat("telegram"))


def test_rejects_unknown_platform(tmp_path):
    with pytest.raises(ConfigError, match="platform"):
        load(tmp_path, HEAD + chat("whatsapp"))


@pytest.mark.parametrize(
    "text, match",
    [
        (chat(), "output_dir"),
        (HEAD + '[[chat]]\nplatform = "signal"\nslug = "alice"\n', "name"),
        (HEAD + 'window_days = "7"\n' + chat(), "window_days"),
        (HEAD + 'describe_images = "no"\n' + chat(), "describe_images"),
        (HEAD + 'chat = "alice"\n', "chat"),
        ("output_dir = \n", "sync.toml"),
    ],
)
def test_rejects_malformed_config(tmp_path, text, match):
    with pytest.raises(ConfigError, match=match):
        load(tmp_path, text)


def test_missing_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError, match="nope.toml"):
        load_sync_config(tmp_path / "nope.toml")


def test_rejects_unknown_transcription(tmp_path):
    with pytest.raises(ConfigError, match="transcription.*large-v3-trubo"):
        load(tmp_path, HEAD + 'transcription = "large-v3-trubo"\n' + chat())


@pytest.mark.parametrize("value", ["10", "medium", "gemini-flash"])
def test_accepts_transcription_keys_and_names(tmp_path, value):
    cfg = load(tmp_path, HEAD + f'transcription = "{value}"\n' + chat())
    assert cfg.transcription == value


def test_transcription_values_match_common():
    from common import TRANSCRIPTION_METHODS

    names = {m["name"] for m in TRANSCRIPTION_METHODS.values()}
    assert TRANSCRIPTION_VALUES == names | set(TRANSCRIPTION_METHODS)
