import time
from datetime import datetime, timezone

import pytest

from chatsync.markdown import render_chat, write_chat
from chatsync.store import ChatStore, Message


@pytest.fixture(autouse=True)
def brussels(monkeypatch):
    monkeypatch.setenv("TZ", "Europe/Brussels")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def msg(text="hi", hour=10, minute=0, **kwargs):
    date = datetime(2026, 12, 20, hour, minute).astimezone()
    return Message(key=f"{hour}:{minute}", date=date, sender="Alice",
                   text=text, **kwargs)


def render(tmp_path, *messages, platform="signal"):
    store = ChatStore(platform, "Alice", "alice", None, None, list(messages))
    return render_chat(store, "Alice", datetime(2026, 12, 24, 9, 5).astimezone(),
                       tmp_path)


def body(tmp_path, *messages):
    """Everything below the day heading."""
    return render(tmp_path, *messages).split("## 2026-12-20\n\n", 1)[1]


def test_render_header(tmp_path):
    out = render(tmp_path, msg(), platform="telegram")
    assert out.startswith(
        "# Alice (Telegram)\n\n"
        f"_Last synced: 2026-12-24 09:05. Messages: 1. Source: {tmp_path}_\n")


def test_render_day_headings_local_time(tmp_path):
    message = msg()
    message.date = datetime(2026, 12, 23, 23, 30, tzinfo=timezone.utc)
    out = render(tmp_path, message)
    assert "## 2026-12-24\n\n**[00:30] Alice:** hi\n" in out


def test_render_sorts_by_date_one_heading_per_day(tmp_path):
    out = render(tmp_path, msg("late", 12), msg("early", 11))
    assert out.count("## ") == 1
    assert out.endswith("**[11:00] Alice:** early\n\n**[12:00] Alice:** late\n")


def test_render_deleted_and_edited(tmp_path):
    noticed = datetime(2026, 12, 21, 8, 15).astimezone()
    out = body(
        tmp_path,
        msg("gone", 10, status="deleted", status_noticed=noticed),
        msg("third", 11, edits=[{"text": "first", "noticed": "x"},
                                {"text": "second", "noticed": "y"}]),
    )
    assert out == (
        "**[10:00] Alice:** ~~gone~~ "
        "_(deleted at source, noticed 2026-12-21 08:15)_\n\n"
        '**[11:00] Alice:** third _(edited; earlier: "first"; "second")_\n')


def test_render_deleted_without_text(tmp_path):
    noticed = datetime(2026, 12, 21, 8, 15).astimezone()
    out = body(tmp_path, msg("", status="deleted", status_noticed=noticed))
    assert out == ("**[10:00] Alice:** "
                   "_(deleted at source, noticed 2026-12-21 08:15)_\n")


def test_render_voice_with_and_without_transcript(tmp_path):
    audio = tmp_path / "a.ogg"
    with_t = msg("", 10, media={
        "type": "voice", "path": str(audio), "filename": "a.ogg",
        "duration": 65.4, "transcription": "hallo daar",
        "transcription_model": "large-v3-turbo"})
    without = msg("", 11, media={
        "type": "video", "path": str(audio), "filename": "a.ogg"})
    assert body(tmp_path, with_t, without) == (
        f"**[10:00] Alice:** 🎤 voice note 1:05 ([audio]({audio.as_uri()}))\n"
        "> Transcript (automatic, Whisper large-v3-turbo; the audio is the "
        'source): "hallo daar"\n\n'
        f"**[11:00] Alice:** 🎤 voice note ([audio]({audio.as_uri()}))\n"
        "> Transcript: not available\n")


def test_render_photo_and_other_files(tmp_path):
    path = tmp_path / "my file.bin"
    media = {"path": str(path), "filename": path.name}
    url = path.as_uri()
    assert " " not in url
    out = body(
        tmp_path,
        msg("", 10, media={**media, "type": "photo", "description": "a cat"}),
        msg("", 11, media={**media, "type": "photo"}),
        msg("", 12, media={**media, "type": "sticker"}),
    )
    assert out == (
        f"**[10:00] Alice:** 📷 photo ([file]({url})): "
        "_image description (BLIP): a cat_\n\n"
        f"**[11:00] Alice:** 📷 photo ([file]({url}))\n\n"
        f"**[12:00] Alice:** 📎 file ([file]({url}))\n")


def test_render_media_with_text(tmp_path):
    path = tmp_path / "a.pdf"
    out = body(tmp_path, msg("see this\nplease", media={
        "type": "document", "path": str(path), "filename": "a.pdf"}))
    assert out == (f"**[10:00] Alice:** 📎 file ([file]({path.as_uri()})) "
                   "see this\n  please\n")


def test_render_escapes_heading_and_multiline(tmp_path):
    out = body(tmp_path, msg("# not a heading\nsecond"))
    assert out == "**[10:00] Alice:** \\# not a heading\n  second\n"


def test_render_escapes_every_line(tmp_path):
    out = body(tmp_path, msg("a\n> quote\r\n  # indented\r---\n===\n- item"))
    assert out == ("**[10:00] Alice:** a\n  \\> quote\n    \\# indented\n"
                   "  \\---\n  \\===\n  - item\n")


def test_render_escapes_code_fences(tmp_path):
    out = body(tmp_path, msg("```py\nx ``` y\n  ~~~\n``inline``"))
    assert out == ("**[10:00] Alice:** \\```py\n  x ``` y\n    \\~~~\n"
                   "  ``inline``\n")


def test_render_blank_line_between_days(tmp_path):
    later = msg("next")
    later.date = datetime(2026, 12, 21, 9, 0).astimezone()
    assert body(tmp_path, msg("a\nb"), later) == (
        "**[10:00] Alice:** a\n  b\n\n## 2026-12-21\n\n"
        "**[09:00] Alice:** next\n")


def test_render_has_no_message_text_changes(tmp_path):
    text = "ehm, ik ik bedoel  *zo*\u2028 ja "
    assert f"**[10:00] Alice:** {text}\n" in render(tmp_path, msg(text))


def test_write_chat_creates_dirs_and_leaves_no_tmp(tmp_path):
    out = tmp_path / "new" / "alice.md"
    store = ChatStore("signal", "Alice", "alice", None, None, [msg("é\nb")])
    now = datetime(2026, 12, 24, 9, 5).astimezone()
    write_chat(store, "Alice", now, tmp_path, out)
    assert out.read_bytes() == render_chat(
        store, "Alice", now, tmp_path).encode("utf-8")
    assert list(out.parent.iterdir()) == [out]


def test_render_earlier_media_without_repeating_the_same_text(tmp_path):
    earlier = {"type": "photo", "path": str(tmp_path / "a.jpg"),
               "filename": "a.jpg"}
    message = msg("look", edits=[{"text": "look", "noticed": "x",
                                  "media": earlier}])

    line = body(tmp_path, message)

    assert (f"_(edited; earlier media: a.jpg ([file]({(tmp_path / 'a.jpg').as_uri()})))_"
            in line)
    assert 'earlier: "look"' not in line


def test_render_earlier_text_and_media(tmp_path):
    earlier = {"type": "photo", "path": str(tmp_path / "a.jpg"),
               "filename": "a.jpg"}
    message = msg("new", edits=[
        {"text": "first", "noticed": "x"},
        {"text": "second", "noticed": "y", "media": earlier}])

    assert ('_(edited; earlier: "first"; "second"; earlier media: a.jpg'
            in body(tmp_path, message))


def test_render_silent_voice_note_says_no_speech(tmp_path):
    media = {"type": "voice", "path": str(tmp_path / "a.ogg"),
             "filename": "a.ogg", "transcription": "",
             "transcription_model": "large-v3-turbo"}

    assert ("\n> Transcript (automatic, Whisper large-v3-turbo; the audio is "
            "the source): (no speech detected)\n"
            in body(tmp_path, msg("", media=media)))


def test_pending_media_is_marked_until_processed(tmp_path):
    audio = tmp_path / "a.ogg"
    voice = msg("", 10, media={"type": "voice", "path": str(audio),
                               "filename": "a.ogg"})
    photo = msg("", 11, media={"type": "photo", "path": str(audio),
                               "filename": "a.ogg"})
    store = ChatStore("signal", "Alice", "alice", None, None, [voice, photo])
    when = datetime(2026, 12, 24, 9, 5).astimezone()

    pending = render_chat(store, "Alice", when, tmp_path, pending=True)
    done = render_chat(store, "Alice", when, tmp_path)

    assert "> Transcript: pending (not transcribed yet)\n" in pending
    assert "📷 photo ([file](" in pending
    assert ": _image description pending_" in pending
    assert "> Transcript: not available\n" in done
    assert "Transcript: pending" not in done
    assert "description pending" not in done


def test_write_chat_passes_pending(tmp_path):
    voice = msg("", 10, media={"type": "voice", "path": str(tmp_path / "a.ogg"),
                               "filename": "a.ogg"})
    store = ChatStore("signal", "Alice", "alice", None, None, [voice])
    out = tmp_path / "out" / "alice.md"

    write_chat(store, "Alice", datetime(2026, 12, 24, 9, 5).astimezone(),
               tmp_path, out, pending=True)

    assert "Transcript: pending" in out.read_text(encoding="utf-8")
    assert not out.with_name("alice.md.tmp").exists()


def test_render_video_without_sound(tmp_path):
    clip = tmp_path / "gif.mp4"
    silent = msg("", 10, media={
        "type": "video", "path": str(clip), "filename": "gif.mp4",
        "transcription": "", "no_sound": True})
    assert body(tmp_path, silent).endswith(
        "> Transcript: none (the video has no sound)\n")
