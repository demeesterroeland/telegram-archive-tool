"""Transcribe with faster-whisper large-v3, the language detected per file.

Chats mix languages: one note is English, the next Italian or Dutch. So the
language is never fixed for a batch; Whisper detects it for every file. The
settings below came out of a manual re-transcription of notes that the
default settings got wrong (loops, the wrong language, made-up text on
silence). scripts/remote_transcribe_worker.py uses the same settings; a test
keeps the two in step.
"""

import subprocess
from pathlib import Path

MODEL = "large-v3"
COMPUTE_TYPE = "int8"
LABEL = f"faster-whisper {MODEL} {COMPUTE_TYPE} (language per file)"
SAMPLE_RATE = 16000
# Some recordings are very quiet; without this the VAD hears nothing.
AUDIO_FILTER = "loudnorm=I=-20"
# Less speech than this after the VAD counts as no speech: on near-silence
# Whisper makes up text ("Thank you for watching").
MIN_SPEECH_SECONDS = 1.0
OPTIONS = {
    "beam_size": 5,
    "vad_filter": True,
    "vad_parameters": {"threshold": 0.35, "min_silence_duration_ms": 1000},
    # Off: a mistake in one segment otherwise repeats in the next ones.
    "condition_on_previous_text": False,
    # Mixed-language text nudges Whisper to write each language as spoken
    # instead of translating it.
    "initial_prompt": ("Hey, goeiemorgen. Ik wou even checken. "
                       "Anyway, enjoy your day. Ciao, a dopo!"),
    "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
}

_model = None


def load_audio(path: Path):
    """Decode to 16 kHz mono float32; empty for a file without sound."""
    import numpy as np

    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-i", str(path),
         "-af", AUDIO_FILTER, "-f", "s16le", "-ac", "1",
         "-ar", str(SAMPLE_RATE), "-"],
        capture_output=True)
    if result.returncode != 0:
        if b"does not contain any stream" in result.stderr:
            return np.zeros(0, np.float32)
        raise RuntimeError(f"ffmpeg exit {result.returncode}")
    return np.frombuffer(result.stdout, np.int16).astype(np.float32) / 32768.0


def _get_model():
    global _model
    if _model is None:
        from faster_whisper import WhisperModel

        _model = WhisperModel(MODEL, device="cpu", compute_type=COMPUTE_TYPE)
    return _model


def transcribe_audio(model, audio) -> str:
    """Transcript of decoded audio; "" when there is no speech."""
    if len(audio) < SAMPLE_RATE // 10:
        return ""
    segments, info = model.transcribe(audio, language=None, **OPTIONS)
    segments = list(segments)  # a generator: the work happens here
    if info.duration_after_vad < MIN_SPEECH_SECONDS:
        return ""
    return " ".join(s.text.strip() for s in segments).strip()


def transcribe(path: Path) -> str:
    return transcribe_audio(_get_model(), load_audio(path))
