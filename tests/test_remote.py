import io
import json
import os
import time

import pytest

from chatsync import remote


def make_chat(archive, platform="telegram", slug="alice", notes=(), done=()):
    chat = archive / platform / "output" / slug
    (chat / "media").mkdir(parents=True)
    messages = []
    for date, name, kind in notes:
        (chat / "media" / name).write_bytes(b"audio:" + name.encode())
        messages.append({"key": name, "date": date, "sender": "A", "text": "",
                         "media": {"type": kind, "filename": name,
                                   "path": str(chat / "media" / name)}})
    (chat / "store.json").write_text(json.dumps({"version": 1, "messages": messages}))
    (chat / "transcriptions.json").write_text(json.dumps({n: "x" for n in done}))
    return chat


def call(archive, command, data=b""):
    out = io.BytesIO()
    code = remote.run(archive, command, io.BytesIO(data), out)
    return code, out.getvalue()


@pytest.fixture
def archive(tmp_path):
    make_chat(tmp_path, notes=[("2026-01-01T10:00:00", "old.ogg", "voice"),
                               ("2026-03-01T10:00:00", "new.mp4", "video"),
                               ("2026-04-01T10:00:00", "pic.jpg", "photo"),
                               ("2026-02-01T10:00:00", "done.ogg", "voice")],
              done=["done.ogg"])
    return tmp_path


def test_next_gives_newest_pending_note_and_claims_it(archive):
    assert call(archive, "next") == (0, b"telegram/alice/new.mp4\n")
    assert call(archive, "next") == (0, b"telegram/alice/old.ogg\n")
    assert call(archive, "next") == (0, b"\n")


def test_next_looks_across_chats(archive):
    make_chat(archive, "signal", "bob", notes=[("2026-05-01T10:00:00", "b.m4a", "voice")])
    assert call(archive, "next") == (0, b"signal/bob/b.m4a\n")


def test_stale_claim_is_given_out_again(archive):
    call(archive, "next")
    claim = remote._claim_path(archive, "telegram/alice/new.mp4")
    old = time.time() - remote.CLAIM_SECONDS - 1
    os.utime(claim, (old, old))
    assert call(archive, "next") == (0, b"telegram/alice/new.mp4\n")


def test_release_gives_note_back(archive):
    call(archive, "next")
    assert call(archive, "release telegram/alice/new.mp4")[0] == 0
    assert call(archive, "next") == (0, b"telegram/alice/new.mp4\n")


def test_get_streams_the_file(archive):
    assert call(archive, "get telegram/alice/old.ogg") == (0, b"audio:old.ogg")


@pytest.mark.parametrize("note_id", [
    "telegram/alice/../store.json",
    "telegram/alice/pic.jpg",          # a photo, not a note
    "telegram/alice/missing.ogg",
    "telegram/../alice/old.ogg",
    "other/alice/old.ogg",
    "telegram/Alice/old.ogg",
    "telegram/alice/sub/old.ogg",
    "/etc/passwd",
])
def test_get_refuses_anything_but_listed_notes(archive, note_id, capsys):
    code, out = call(archive, f"get {note_id}")
    assert code == 1 and out == b""


def test_put_writes_inbox_and_next_skips_it(archive):
    code, _ = call(archive, "put telegram/alice/new.mp4 large-v3-turbo", "Hallo dàár".encode())
    assert code == 0
    entry = archive / "telegram/output/alice" / remote.INBOX / "new.mp4.json"
    assert json.loads(entry.read_text()) == {
        "filename": "new.mp4", "transcription": "Hallo dàár", "model": "large-v3-turbo"}
    assert call(archive, "next") == (0, b"telegram/alice/old.ogg\n")


def test_put_refuses_bad_model_and_bad_utf8(archive):
    assert call(archive, "put telegram/alice/new.mp4 a;rm", b"x")[0] == 1
    assert call(archive, "put telegram/alice/new.mp4 turbo", b"\xff\xfe")[0] == 1
    assert not (archive / "telegram/output/alice" / remote.INBOX / "new.mp4.json").exists()


def test_unknown_command_is_refused(archive):
    assert call(archive, "sh -c id")[0] == 1
    assert call(archive, "")[0] == 1


def test_merge_inbox_moves_entries_and_keeps_existing(archive):
    chat = archive / "telegram/output/alice"
    call(archive, "put telegram/alice/new.mp4 large-v3-turbo", b"remote")
    (chat / remote.INBOX / "done.ogg.json").write_text(json.dumps(
        {"filename": "done.ogg", "transcription": "other", "model": "m"}))

    remote.merge_inbox(chat)

    cache = json.loads((chat / "transcriptions.json").read_text())
    assert cache == {"done.ogg": "x", "new.mp4": "remote"}
    assert remote.recorded_models(chat) == {"new.mp4": "large-v3-turbo"}
    assert not list((chat / remote.INBOX).iterdir())


def test_main_reads_ssh_original_command(archive, monkeypatch, capsysbinary):
    monkeypatch.setenv("SSH_ORIGINAL_COMMAND", "next")
    assert remote.main(["--archive-dir", str(archive)]) == 0
    assert capsysbinary.readouterr().out == b"telegram/alice/new.mp4\n"
