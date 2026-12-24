import json
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from chatsync import signal_source
from chatsync.signal_source import (
    SignalExportError,
    parse_signal_chat,
    run_sigexport_for,
)
from chatsync.store import _without_notes

CHAT_DIR = Path(__file__).parent / "fixtures" / "signal" / "Alice"


def _chat(tmp_path, *lines):
    text = "".join(json.dumps(line) + "\n" for line in lines)
    (tmp_path / "data.json").write_text(text, encoding="utf-8")
    return tmp_path


def _fake_run(monkeypatch, returncode=0):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, returncode)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_parse_builds_keys_and_text():
    messages = parse_signal_chat(CHAT_DIR)

    assert [m.key for m in messages] == [
        "sig:2026-12-23T00:30:00.000000|Alice|0",
        "sig:2026-12-23T00:30:00.000000|Alice|1",
        "sig:2026-12-23T09:15:00.000000|Me|0",
    ]
    assert [m.sender for m in messages] == ["Alice", "Alice", "Me"]
    # The quote keeps sigexport's own "> " and gets a second one, as today.
    assert [m.text for m in messages] == [
        "Hello\n(Me: 👍)",
        "> > Hi there\nListen\n[attachment could not be exported]",
        "[Sticker: 🎉]",
    ]
    assert all(m.status == "active" for m in messages)


def test_parse_takes_first_existing_attachment():
    messages = parse_signal_chat(CHAT_DIR)

    assert messages[0].media is None
    assert messages[1].media == {
        "type": "voice",
        "path": str(CHAT_DIR / "media" / "voice note.m4a"),
        "filename": "voice note.m4a",
    }


def test_parse_marks_deleted_flag(tmp_path):
    chat = _chat(tmp_path, {"date": "2026-12-23T10:00:00", "sender": "Alice",
                            "body": "", "deleted": True})

    assert parse_signal_chat(chat)[0].status == "deleted"


def test_parse_dates_are_local_aware():
    first = parse_signal_chat(CHAT_DIR)[0]

    assert first.date.utcoffset() is not None
    assert first.date.date() == date(2026, 12, 23)
    assert (first.date.hour, first.date.minute) == (0, 30)


def test_sigexport_command_line(monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch)
    dest = tmp_path / "export"
    start = datetime(2026, 12, 17, 10, tzinfo=timezone(timedelta(hours=1)))

    run_sigexport_for(["Alice", "Bob"], dest, start, tmp_path / "Signal")
    run_sigexport_for(["Alice"], dest, None, tmp_path / "Signal")

    base = [sys.executable, "-m", "sigexport", str(dest), "--chats"]
    flags = ["--no-html", "--no-stickers"]
    source = ["--source", str(tmp_path / "Signal")]
    assert calls == [
        base + ["Alice,Bob"] + flags
        + ["--start", "2026-12-17T10:00:00+01:00"] + source,
        base + ["Alice"] + flags + source,
    ]


@pytest.mark.parametrize("detected", [Path("/fake/Signal"), None])
def test_sigexport_detects_source(monkeypatch, tmp_path, detected):
    calls = _fake_run(monkeypatch)
    monkeypatch.setattr(signal_source, "detect_signal_source", lambda: detected)

    run_sigexport_for(["Alice"], tmp_path / "export", None, None)

    expected = ["--source", str(detected)] if detected else []
    assert calls[0][calls[0].index("--no-stickers") + 1:] == expected


def test_sigexport_failure_raises(monkeypatch, tmp_path):
    _fake_run(monkeypatch, returncode=1)

    with pytest.raises(SignalExportError):
        run_sigexport_for(["Alice"], tmp_path / "export", None, tmp_path)


def test_sigexport_refuses_existing_dest(monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch)

    with pytest.raises(SignalExportError):
        run_sigexport_for(["Alice"], tmp_path, None, tmp_path)
    assert calls == []


def test_sigexport_include_empty(monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch)

    run_sigexport_for(["Alice"], tmp_path / "export", None, tmp_path,
                      include_empty=True)

    assert "--include-empty" in calls[0]


def test_sigexport_include_disappearing(monkeypatch, tmp_path):
    calls = _fake_run(monkeypatch)

    run_sigexport_for(["Alice"], tmp_path / "export", None, tmp_path,
                      include_disappearing=True)

    assert "--include-disappearing" in calls[0]


def test_sigexport_cannot_wait_for_input_or_hang(monkeypatch, tmp_path):
    seen = {}

    def run(cmd, **kwargs):
        seen.update(kwargs)
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(SignalExportError, match="timed out"):
        run_sigexport_for(["Alice"], tmp_path / "export", None, tmp_path)
    assert seen["stdin"] is subprocess.DEVNULL
    assert seen["timeout"] == 900


@pytest.mark.parametrize("attachments, note", [
    (["a.jpg"], None),
    (["a.jpg", "b.jpg"], "[+1 more attachment not archived]"),
    (["a.jpg", "b.jpg", "c.jpg"], "[+2 more attachments not archived]"),
    ([""], "[attachment could not be exported]"),
    (["missing.jpg", ""], "[2 attachments could not be exported]"),
    (["a.jpg", "b.jpg", ""], "[+1 more attachment not archived]\n"
                             "[attachment could not be exported]"),
])
def test_parse_notes_attachments_that_are_not_archived(tmp_path, attachments,
                                                       note):
    (tmp_path / "media").mkdir()
    for name in ("a.jpg", "b.jpg", "c.jpg"):
        (tmp_path / "media" / name).write_bytes(b"x")
    chat = _chat(tmp_path, {
        "date": "2026-12-23T10:00:00", "sender": "Alice", "body": "see",
        "attachments": [{"path": f"media/{a}" if a else ""}
                        for a in attachments]})

    message, = parse_signal_chat(chat)

    assert message.text == ("see" if note is None else f"see\n{note}")
    # The notes are recognised as such by the merge.
    assert _without_notes(message.text) == "see"


def test_parse_note_alone_when_there_is_no_text(tmp_path):
    chat = _chat(tmp_path, {"date": "2026-12-23T10:00:00", "sender": "Alice",
                            "body": "", "attachments": [{"path": ""}]})

    assert parse_signal_chat(chat)[0].text == "[attachment could not be exported]"
