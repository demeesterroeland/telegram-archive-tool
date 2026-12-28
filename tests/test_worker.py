import importlib.util
from pathlib import Path

import numpy as np
import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "remote_transcribe_worker.py"
spec = importlib.util.spec_from_file_location("worker", SCRIPT)
worker = importlib.util.module_from_spec(spec)
spec.loader.exec_module(worker)


class FakeGateway:
    def __init__(self, ids):
        self.ids = list(ids)
        self.calls = []

    def run(self, *words, data=b"", out=None):
        self.calls.append((words, data))
        if words[0] == "next":
            return (self.ids.pop(0) if self.ids else "").encode()
        if words[0] == "get":
            out.write(b"bytes")
        return b""


class FakeEngine:
    label = "fake"

    def __init__(self, fail=False):
        self.fail = fail

    def transcribe(self, audio):
        if self.fail:
            raise RuntimeError("model broke")
        return "" if len(audio) < worker.MIN_SAMPLES else "words"


def test_video_without_sound_is_sent_as_no_speech(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "load_audio", lambda path, *_: np.zeros(0, np.float32))
    gateway = FakeGateway(["telegram/a/v.mp4"])
    assert worker.work_one(gateway, FakeEngine(), tmp_path)
    assert (("put", "telegram/a/v.mp4", "fake"), b"") in gateway.calls
    assert not list(tmp_path.iterdir())


def test_failing_note_is_skipped_and_kept_claimed(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "load_audio", lambda path, *_: np.ones(16000, np.float32))
    gateway = FakeGateway(["telegram/a/bad.ogg"])
    assert worker.work_one(gateway, FakeEngine(fail=True), tmp_path)
    assert [c[0][0] for c in gateway.calls] == ["next", "get"]
    assert not list(tmp_path.iterdir())


def test_gateway_failure_releases_the_note(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "load_audio", lambda path, *_: np.ones(16000, np.float32))
    gateway = FakeGateway(["telegram/a/n.ogg"])
    original = gateway.run

    def run(*words, **kw):
        if words[0] == "put":
            raise worker.GatewayError("put failed")
        return original(*words, **kw)

    gateway.run = run
    with pytest.raises(worker.GatewayError):
        worker.work_one(gateway, FakeEngine(), tmp_path)
    assert gateway.calls[-1][0] == ("release", "telegram/a/n.ogg")


def test_load_audio_without_sound_track(tmp_path):
    import shutil, subprocess
    if not shutil.which("ffmpeg"):
        pytest.skip("no ffmpeg")
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=c=black:s=64x64:d=1", "-an", str(video)], check=True)
    assert len(worker.load_audio(video)) == 0


def test_faster_settings_match_the_sync():
    from chatsync import fasterwhisper

    assert worker.FASTER_OPTIONS == fasterwhisper.OPTIONS
    assert worker.AUDIO_FILTER == fasterwhisper.AUDIO_FILTER
    assert worker.MIN_SPEECH_SECONDS == fasterwhisper.MIN_SPEECH_SECONDS


def test_engine_audio_filter_reaches_ffmpeg(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(worker, "load_audio",
                        lambda path, audio_filter="": seen.append(audio_filter) or np.zeros(0, np.float32))
    engine = FakeEngine()
    engine.audio_filter = "loudnorm=I=-20"
    worker.work_one(FakeGateway(["telegram/a/n.ogg"]), engine, tmp_path)
    assert seen == ["loudnorm=I=-20"]
