"""The interactive WhatsApp archive: export parsing and system messages."""

import importlib.util
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "social-archive.py"


def load_script():
    spec = importlib.util.spec_from_file_location("social_archive", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_chat(tmp_path, lines):
    (tmp_path / "WhatsApp Chat with Group.txt").write_text(
        "\n".join(lines) + "\n", encoding="utf-8"
    )


def test_system_lines_become_their_own_messages(tmp_path):
    write_chat(tmp_path, [
        "10/25/24, 11:44 - Messages and calls are end-to-end encrypted. Only people in this chat can read them.",
        "10/25/24, 11:45 - Wim: Hello",
        "second line",
        "10/25/24, 11:46 - Your security code with Wim changed. Tap to learn more.",
        "10/25/24, 11:47 - Wim added Ann, Bob, and Cas.",
        "10/25/24, 11:48 - Ann: Hi",
    ])
    sa = load_script()
    messages, participants = sa.load_whatsapp_export(tmp_path)

    assert [m.get("system", False) for m in messages] == [True, False, True, True, False]
    assert messages[1]["text"] == "Hello\nsecond line"
    assert messages[2]["text"] == "Your security code with Wim changed. Tap to learn more."
    assert messages[3]["text"] == "Wim added Ann, Bob, and Cas."
    assert sorted(participants.values()) == ["Ann", "Wim"]


def test_system_line_with_a_colon_is_not_read_as_a_sender(tmp_path):
    write_chat(tmp_path, [
        '1/2/25, 09:00 - Wim changed the group description: "Pasta: fresh"',
        "1/2/25, 09:01 - Wim: ok",
    ])
    sa = load_script()
    messages, participants = sa.load_whatsapp_export(tmp_path)

    assert messages[0]["system"] is True
    assert messages[0]["text"] == 'Wim changed the group description: "Pasta: fresh"'
    assert list(participants.values()) == ["Wim"]


def test_month_first_dates_are_detected_from_the_file(tmp_path):
    write_chat(tmp_path, [
        "12/5/24, 09:03 - Wim: early",
        "10/25/24, 11:45 - Wim: later day number",
    ])
    sa = load_script()
    messages, _ = sa.load_whatsapp_export(tmp_path)

    assert messages[0]["date"].startswith("2024-12-05")
    assert messages[1]["date"].startswith("2024-10-25")


def test_day_first_dates_are_detected_from_the_file(tmp_path):
    write_chat(tmp_path, [
        "5/12/24, 09:03 - Wim: early",
        "25/10/24, 11:45 - Wim: later",
    ])
    sa = load_script()
    messages, _ = sa.load_whatsapp_export(tmp_path)

    assert messages[0]["date"].startswith("2024-12-05")
    assert messages[1]["date"].startswith("2024-10-25")


def test_html_shows_system_messages_apart(tmp_path):
    import common

    messages = [
        {"id": 0, "date": "2024-10-25T11:44:00+00:00", "text": "Wim added Ann.",
         "sender_id": 0, "media": None, "system": True},
        {"id": 1, "date": "2024-10-25T11:45:00+00:00", "text": "Hello",
         "sender_id": 2_000_000_000, "media": None},
    ]
    out = tmp_path / "a.html"
    common.generate_html(messages, {2_000_000_000: "Wim"}, str(out), "Group", "WhatsApp")
    html = out.read_text(encoding="utf-8")

    assert '<div class="system-message"><span>Wim added Ann.</span>' in html
    assert html.count('class="message ') == 1


def test_attachment_whose_name_starts_with_a_space_is_found(tmp_path):
    (tmp_path / " Order & co.pdf").write_bytes(b"%PDF")
    write_chat(tmp_path, [
        "10/14/26, 22:51 - Ann:  Order & co.pdf (file attached)",
    ])
    sa = load_script()
    messages, _ = sa.load_whatsapp_export(tmp_path)

    assert messages[0]["media"]["type"] == "document"
    assert messages[0]["media"]["filename"] == " Order & co.pdf"
    assert messages[0]["text"] == ""


def test_image_captions_block_repeated_phrases(tmp_path, monkeypatch):
    import common
    from PIL import Image

    calls = {}

    class FakeProcessor:
        def __call__(self, image, return_tensors):
            return {"pixel_values": "x"}

        def decode(self, ids, skip_special_tokens):
            return "a plate of pasta"

    class FakeModel:
        def generate(self, **kwargs):
            calls.update(kwargs)
            return [[1, 2, 3]]

    monkeypatch.setattr(common, "load_blip_model", lambda: (FakeProcessor(), FakeModel()))
    img = tmp_path / "a.jpg"
    Image.new("RGB", (4, 4)).save(img)

    assert common.describe_image(str(img)) == "a plate of pasta"
    assert calls["no_repeat_ngram_size"] >= 2
    assert calls["num_beams"] > 1
