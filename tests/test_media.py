import argparse
import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from chatsync.media import apply_cached, method_key_for, process_media
from chatsync.store import Message


def msg(key, media=None, text=""):
    return Message(key, datetime(2026, 1, 5, 12, 0).astimezone(), "Alice", text, media)


def media(filename, kind="voice", **extra):
    return {"type": kind, "path": f"/invented/{filename}", "filename": filename,
            **extra}


@pytest.fixture(autouse=True)
def files_on_disk(monkeypatch):
    """The media in these tests is invented; pretend it was downloaded."""
    import chatsync.media

    monkeypatch.setattr(chatsync.media, "_on_disk", lambda media: True)


@pytest.fixture
def calls(monkeypatch):
    """Replace everything in common that runs a model or ffprobe."""
    import common

    calls = {"transcribe": [], "describe": [], "config": None}

    def transcribe(messages, output_dir, config):
        calls["config"] = config
        for m in (x["media"] for x in messages):
            calls["transcribe"].append(m["filename"])
            m["transcription"] = None if "broken" in m["filename"] else "hello"

    def describe(messages, output_dir, language=None):
        for m in (x["media"] for x in messages):
            calls["describe"].append(m["filename"])
            m["description"] = "a cat"

    monkeypatch.setattr(common, "transcribe_media", transcribe)
    monkeypatch.setattr(common, "describe_images", describe)
    monkeypatch.setattr(common, "get_audio_duration", lambda path: 12.5)
    return calls


def test_method_key_for_name_and_key():
    assert method_key_for("large-v3-turbo") == "10"
    assert method_key_for("10") == "10"
    with pytest.raises(ValueError):
        method_key_for("foo")


def test_cli_accepts_the_turbo_key():
    import common

    parser = argparse.ArgumentParser()
    common.add_transcription_arg(parser)
    assert parser.parse_args(["-t", "10"]).transcription == "10"


def test_menu_offers_the_turbo_option(monkeypatch, capsys):
    import common

    monkeypatch.setattr("builtins.input", lambda prompt: "10")
    monkeypatch.setattr(common, "save_config", lambda config: None)
    assert common.select_transcription_method({}) == "10"
    assert "large-v3-turbo" in capsys.readouterr().out


def test_process_media_sets_model_on_new_only(tmp_path, calls):
    (tmp_path / "transcriptions.json").write_text(json.dumps({"old.ogg": "hello"}))
    messages = [msg("k1", media("old.ogg")), msg("k2", media("new.ogg"))]

    assert process_media(messages, tmp_path, "large-v3-turbo", False) == 1

    assert [m.media["transcription_model"] for m in messages] == [
        "unknown", "large-v3-turbo"]
    assert [m.media["duration"] for m in messages] == [12.5, 12.5]
    assert calls["config"] == {"transcription_method": "10"}


def test_process_media_keeps_stored_results(tmp_path, calls):
    stored = media("done.ogg", transcription="words", transcription_model="small",
                   duration=3.0)
    photo = media("done.jpg", "photo", description="a dog")
    messages = [msg("k1", dict(stored)), msg("k2", dict(photo))]

    assert process_media(messages, tmp_path, "10", True) == 0

    assert [m.media for m in messages] == [stored, photo]
    assert calls["transcribe"] == calls["describe"] == []


def test_process_media_failed_transcription_has_no_model(tmp_path, calls):
    messages = [msg("k1", media("broken.mp4", "video"))]

    assert process_media(messages, tmp_path, "10", False) == 0

    assert "transcription_model" not in messages[0].media


def test_process_media_unknown_duration_is_left_out(tmp_path, calls, monkeypatch):
    import common

    monkeypatch.setattr(common, "get_audio_duration", lambda path: 0.0)
    messages = [msg("k1", media("new.ogg"))]

    process_media(messages, tmp_path, "10", False)

    assert "duration" not in messages[0].media


@pytest.mark.parametrize("describe", [True, False])
def test_process_media_describes_photos_on_request(tmp_path, calls, describe):
    messages = [msg("k1", media("cat.jpg", "photo"))]

    assert process_media(messages, tmp_path, "10", describe) == 0

    assert messages[0].media.get("description") == ("a cat" if describe else None)
    assert calls["transcribe"] == []


def test_process_media_api_without_key_does_not_prompt(tmp_path, calls, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        process_media([msg("k1", media("new.ogg"))], tmp_path, "gemini-flash", False)

    assert calls["transcribe"] == []


def test_process_media_text_only_does_not_import_common(tmp_path):
    code = """
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from pathlib import Path
from types import SimpleNamespace
from chatsync.media import process_media
from chatsync.store import Message
now = datetime.now().astimezone()
document = {"type": "document", "path": "/invented/a.pdf", "filename": "a.pdf"}
messages = [Message("k1", now, "Alice", "hi"), Message("k2", now, "Bob", "", document)]
assert process_media(messages, Path(sys.argv[1]), "large-v3-turbo", True) == 0
assert "common" not in sys.modules
"""
    subprocess.run([sys.executable, "-c", code, str(tmp_path)], cwd=Path(__file__).parents[1],
                   check=True)


def test_detect_language_uses_the_model_mel_count(monkeypatch):
    import common

    seen = {}

    class Mel:
        def to(self, device):
            return self

    def log_mel_spectrogram(audio, n_mels):
        seen["n_mels"] = n_mels
        return Mel()

    model = SimpleNamespace(dims=SimpleNamespace(n_mels=128), device="cpu",
                            detect_language=lambda mel: (None, {"nl": 0.9}))
    monkeypatch.setattr(common, "whisper", SimpleNamespace(
        load_audio=lambda path: "audio", pad_or_trim=lambda audio: audio,
        log_mel_spectrogram=log_mel_spectrogram))
    monkeypatch.setattr(common, "load_whisper_model", lambda size: model)

    assert common.detect_language("/invented/a.ogg", "large-v3-turbo") == "nl"
    assert seen["n_mels"] == 128


def test_process_media_prints_no_content(tmp_path, capsys, monkeypatch):
    """The real common functions, with only the models faked."""
    import common

    monkeypatch.setattr(common, "detect_language", lambda path, size: "nl")
    monkeypatch.setattr(common, "transcribe_audio",
                        lambda path, size, language=None: "SECRET words")

    def describe(path, language=None):
        print(f"  Describing: {path}")
        return "SECRET picture"

    monkeypatch.setattr(common, "describe_image", describe)
    monkeypatch.setattr(common, "get_audio_duration", lambda path: 1.0)
    messages = [msg("k1", media("SECRET-name.ogg")),
                msg("k2", media("SECRET-name.jpg", "photo"))]

    assert process_media(messages, tmp_path, "10", True) == 1

    out, err = capsys.readouterr()
    assert "SECRET" not in out + err
    assert "1 transcribed" in out and "1 described" in out
    assert messages[0].media["transcription"] == "SECRET words"
    assert messages[1].media["description"] == "SECRET picture"


def test_silent_recording_is_transcribed_only_once(tmp_path, monkeypatch):
    """The real common cache, with only the models faked."""
    import common

    runs = []
    monkeypatch.setattr(common, "detect_language", lambda path, size: "nl")
    monkeypatch.setattr(common, "transcribe_audio",
                        lambda path, size, language=None: runs.append(path) or "")
    monkeypatch.setattr(common, "get_audio_duration", lambda path: 1.0)
    messages = [msg("k1", media("silent.ogg"))]

    assert process_media(messages, tmp_path, "10", False) == 1
    assert process_media(messages, tmp_path, "10", False) == 0
    # A new message with the same file is answered from the cache.
    again = [msg("k2", media("silent.ogg"))]
    assert process_media(again, tmp_path, "10", False) == 0

    assert len(runs) == 1
    assert messages[0].media["transcription"] == ""
    assert messages[0].media["transcription_model"] == "large-v3-turbo"
    assert again[0].media["transcription"] == ""
    cache = json.loads((tmp_path / "transcriptions.json").read_text())
    assert cache == {"silent.ogg": ""}


def test_process_media_reports_progress_per_chunk(tmp_path, calls):
    messages = [msg(f"v{i}", media(f"v{i}.ogg")) for i in range(5)]
    messages += [msg(f"p{i}", media(f"p{i}.jpg", kind="photo")) for i in range(3)]
    seen = []

    def progress():
        seen.append((sum(1 for m in messages if m.media.get("transcription")),
                     sum(1 for m in messages if m.media.get("description"))))

    assert process_media(messages, tmp_path, "large-v3-turbo", True,
                         on_progress=progress, chunk=2) == 5

    # Audio in chunks of 2 (2, 4, 5), then photos in chunks of 2 (2, 3).
    assert seen == [(2, 0), (4, 0), (5, 0), (5, 2), (5, 3)]
    assert calls["transcribe"] == [f"v{i}.ogg" for i in range(5)]


def test_process_media_progress_failure_does_not_stop_work(tmp_path, calls):
    messages = [msg(f"v{i}", media(f"v{i}.ogg")) for i in range(3)]

    def progress():
        raise OSError("disk full")

    assert process_media(messages, tmp_path, "large-v3-turbo", False,
                         on_progress=progress, chunk=1) == 3


def test_remote_transcripts_are_merged_before_transcribing(tmp_path, monkeypatch):
    import common

    from chatsync import remote

    inbox = tmp_path / remote.INBOX
    inbox.mkdir()
    (inbox / "far.ogg.json").write_text(json.dumps(
        {"filename": "far.ogg", "transcription": "from afar", "model": "large-v3-turbo"}))
    seen = []

    def transcribe(messages, output_dir, config):
        cache = json.loads((Path(output_dir) / "transcriptions.json").read_text())
        for m in (x["media"] for x in messages):
            seen.append(m["filename"])
            m["transcription"] = cache.get(m["filename"], "local")

    monkeypatch.setattr(common, "transcribe_media", transcribe)
    monkeypatch.setattr(common, "get_audio_duration", lambda path: 1.0)
    messages = [msg("k1", media("far.ogg")), msg("k2", media("near.ogg"))]

    assert process_media(messages, tmp_path, "large-v3-turbo", False) == 1

    assert [m.media["transcription"] for m in messages] == ["from afar", "local"]
    assert messages[0].media["transcription_model"] == "large-v3-turbo"
    assert not list(inbox.iterdir())


def test_remote_transcript_far_ahead_shows_before_its_turn(tmp_path, calls):
    from chatsync import remote

    inbox = tmp_path / remote.INBOX
    inbox.mkdir()
    (inbox / "a6.ogg.json").write_text(json.dumps(
        {"filename": "a6.ogg", "transcription": "far", "model": "remote-model"}))
    messages = [msg(f"k{i}", media(f"a{i}.ogg")) for i in range(1, 7)]
    seen = []

    def progress():
        seen.append(messages[5].media.get("transcription"))

    process_media(messages, tmp_path, "large-v3-turbo", False,
                  on_progress=progress, chunk=2)

    assert seen[0] == "far"  # shown before the first chunk is transcribed
    assert "a6.ogg" not in calls["transcribe"]
    assert messages[5].media["transcription_model"] == "remote-model"
    assert messages[5].media["duration"] == 12.5



def test_media_not_downloaded_yet_is_left_for_later(tmp_path, monkeypatch):
    monkeypatch.undo()  # the real check, not the autouse stand-in
    from chatsync.media import _on_disk
    here = tmp_path / "here.ogg"
    here.write_bytes(b"x")
    assert _on_disk({"path": str(here)})
    assert not _on_disk({"path": str(tmp_path / "later.ogg")})


def test_apply_cached_takes_remote_transcripts_without_a_model(tmp_path, calls):
    from chatsync import remote

    inbox = tmp_path / remote.INBOX
    inbox.mkdir()
    (inbox / "a2.ogg.json").write_text(json.dumps(
        {"filename": "a2.ogg", "transcription": "far", "model": "remote-model"}))
    messages = [msg("k1", media("a1.ogg")), msg("k2", media("a2.ogg")),
                msg("k3", media("p.jpg", kind="photo"))]

    assert apply_cached(messages, tmp_path) == 1
    assert apply_cached(messages, tmp_path) == 0

    assert messages[1].media["transcription"] == "far"
    assert messages[1].media["transcription_model"] == "remote-model"
    assert "transcription" not in messages[0].media
    assert calls["transcribe"] == []


def test_before_chunk_runs_before_every_chunk(tmp_path, calls):
    messages = [msg(f"v{i}", media(f"v{i}.ogg")) for i in range(5)]
    seen = []

    process_media(messages, tmp_path, "large-v3-turbo", False, chunk=2,
                  before_chunk=lambda: seen.append(len(calls["transcribe"])))

    assert seen == [0, 2, 4]


def test_video_without_sound_is_settled_without_whisper(tmp_path, calls, monkeypatch):
    import chatsync.media

    monkeypatch.setattr(chatsync.media, "_has_sound",
                        lambda media: media["filename"] != "gif.mp4")
    messages = [msg("k1", media("gif.mp4", kind="video")),
                msg("k2", media("v.ogg"))]

    assert process_media(messages, tmp_path, "large-v3-turbo", False) == 1

    assert calls["transcribe"] == ["v.ogg"]
    assert messages[0].media["transcription"] == ""
    assert messages[0].media["no_sound"] is True
    cache = json.loads((tmp_path / "transcriptions.json").read_text())
    assert cache["gif.mp4"] == ""  # so a helper machine skips it too


def test_has_sound_is_assumed_when_ffprobe_cannot_tell(tmp_path):
    from chatsync.media import _has_sound

    assert _has_sound({"path": str(tmp_path / "missing.mp4")}) is True


def test_large_v3_uses_faster_whisper_per_file(tmp_path, calls, monkeypatch):
    from chatsync import fasterwhisper

    done = []

    def transcribe(path):
        done.append(path.name)
        if "broken" in path.name:
            raise RuntimeError("ffmpeg exit 1")
        return f"text of {path.name}"

    monkeypatch.setattr(fasterwhisper, "transcribe", transcribe)
    messages = [msg("k1", media("a.ogg")), msg("k2", media("broken.ogg")),
                msg("k3", media("b.ogg"))]

    assert process_media(messages, tmp_path, "large-v3", False) == 2

    assert done == ["a.ogg", "broken.ogg", "b.ogg"]
    assert calls["transcribe"] == []  # common's batch path is not used
    assert [m.media.get("transcription") for m in messages] == [
        "text of a.ogg", None, "text of b.ogg"]
    assert messages[0].media["transcription_model"] == fasterwhisper.LABEL
    assert "transcription_model" not in messages[1].media
    cache = json.loads((tmp_path / "transcriptions.json").read_text())
    assert cache == {"a.ogg": "text of a.ogg", "b.ogg": "text of b.ogg"}


def test_large_v3_takes_a_helper_result_without_running(tmp_path, calls, monkeypatch):
    from chatsync import fasterwhisper

    monkeypatch.setattr(fasterwhisper, "transcribe",
                        lambda path: pytest.fail("should not run"))
    (tmp_path / "transcriptions.json").write_text(json.dumps({"a.ogg": "hi"}))
    messages = [msg("k1", media("a.ogg"))]

    assert process_media(messages, tmp_path, "large-v3", False) == 0
    assert messages[0].media["transcription"] == "hi"
