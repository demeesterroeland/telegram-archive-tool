from types import SimpleNamespace

import numpy as np

from chatsync import fasterwhisper


class FakeModel:
    def __init__(self, texts, speech):
        self.texts, self.speech, self.calls = texts, speech, []

    def transcribe(self, audio, **kw):
        self.calls.append(kw)
        segments = (SimpleNamespace(text=f" {t} ") for t in self.texts)
        return segments, SimpleNamespace(duration_after_vad=self.speech)


def test_language_is_detected_per_file():
    model = FakeModel(["Ciao", "a dopo"], speech=3.0)
    assert fasterwhisper.transcribe_audio(model, np.ones(16000, np.float32)) == "Ciao a dopo"
    assert model.calls[0]["language"] is None
    assert model.calls[0]["vad_filter"] is True
    assert model.calls[0]["condition_on_previous_text"] is False


def test_near_silence_gives_no_text():
    model = FakeModel(["Thank you for watching"], speech=0.4)
    assert fasterwhisper.transcribe_audio(model, np.ones(16000, np.float32)) == ""


def test_too_short_audio_skips_the_model():
    model = FakeModel(["x"], speech=3.0)
    assert fasterwhisper.transcribe_audio(model, np.zeros(10, np.float32)) == ""
    assert model.calls == []


def test_label_passes_the_gateway_check():
    from chatsync.remote import _MODEL_RE

    assert _MODEL_RE.fullmatch(fasterwhisper.LABEL)
