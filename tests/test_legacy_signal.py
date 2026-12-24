"""The interactive Signal archive shares the text and media builders of sync."""

import importlib.util
import json
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "social-archive.py"


def load_script():
    spec = importlib.util.spec_from_file_location("social_archive", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_load_signal_export_reads_dict_stickers(tmp_path):
    (tmp_path / "media").mkdir()
    (tmp_path / "media" / "a b.jpg").write_bytes(b"x")
    lines = [
        {"date": "2026-12-23T10:00:00", "sender": "Alice", "body": "hi ",
         "quote": "q", "sticker": {"emoji": "🎉"}, "reactions": [["Me", "👍"]],
         "attachments": [{"path": ""}, {"path": "media/a%20b.jpg"}]},
        {"date": "2026-12-23T10:01:00", "sender": "Me", "body": "",
         "sticker": {"emoji": None}},
    ]
    (tmp_path / "data.json").write_text(
        "".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    messages, participants = load_script().load_signal_export(tmp_path)

    # No sync-only notes in the legacy output.
    assert [m["text"] for m in messages] == [
        "> q\nhi\n[Sticker: 🎉]\n(Me: 👍)", "[Sticker: sticker]"]
    assert messages[0]["media"] == {
        "type": "photo", "path": str(tmp_path / "media" / "a b.jpg"),
        "filename": "a b.jpg"}
    assert messages[1]["media"] is None
    assert list(participants.values()) == ["Me", "Alice"]
