#!/usr/bin/env python3
"""Transcribe voice and video notes for a sync running on another machine.

Talks to `python -m chatsync.remote` on the sync machine over SSH (see that
module). Keeps one note on disk at a time, in a private temp folder, and
deletes it as soon as the transcript is sent back.

    python remote_transcribe_worker.py --host user@sync-host --key ~/.ssh/chatsync_worker

Needs openai-whisper (default) or faster-whisper, and ffmpeg on PATH or the
imageio-ffmpeg package. Prints only ids and timings, never transcripts.
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

SAMPLE_RATE = 16000
# Shortest audio worth running a model on; less counts as no speech.
MIN_SAMPLES = SAMPLE_RATE // 10
# The faster-whisper settings of chatsync/fasterwhisper.py, copied because
# this script runs alone on the helper machine; a test keeps them in step.
AUDIO_FILTER = "loudnorm=I=-20"
MIN_SPEECH_SECONDS = 1.0
FASTER_OPTIONS = {
    "beam_size": 5,
    "vad_filter": True,
    "vad_parameters": {"threshold": 0.35, "min_silence_duration_ms": 1000},
    "condition_on_previous_text": False,
    "initial_prompt": ("Hey, goeiemorgen. Ik wou even checken. "
                       "Anyway, enjoy your day. Ciao, a dopo!"),
    "temperature": [0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
}


class NoteError(Exception):
    """This note cannot be done here; other notes can."""


class GatewayError(Exception):
    """The sync machine could not be reached or refused a command."""


def ffmpeg_exe() -> str:
    found = shutil.which("ffmpeg")
    if found:
        return found
    import imageio_ffmpeg

    return imageio_ffmpeg.get_ffmpeg_exe()


def load_audio(path: Path, audio_filter: str = ""):
    """Decode to 16 kHz mono float32, as Whisper expects."""
    import numpy as np

    filters = ["-af", audio_filter] if audio_filter else []
    result = subprocess.run(
        [ffmpeg_exe(), "-nostdin", "-loglevel", "error", "-i", str(path),
         *filters, "-f", "s16le", "-ac", "1", "-ar", str(SAMPLE_RATE), "-"],
        capture_output=True)
    if result.returncode != 0:
        if b"does not contain any stream" in result.stderr:
            # A video without a sound track: nothing was said.
            return np.zeros(0, np.float32)
        raise NoteError(f"ffmpeg exit {result.returncode}")
    return np.frombuffer(result.stdout, np.int16).astype(np.float32) / 32768.0


class OpenAIWhisper:
    audio_filter = ""

    def __init__(self, model: str, threads: int):
        import torch
        import whisper

        if threads:
            torch.set_num_threads(threads)
        self.model = whisper.load_model(model)
        self.label = model

    def transcribe(self, audio) -> str:
        if len(audio) < MIN_SAMPLES:
            return ""
        return self.model.transcribe(audio, fp16=False)["text"].strip()


class FasterWhisper:
    """The language is detected per note: chats mix languages."""

    audio_filter = AUDIO_FILTER

    def __init__(self, model: str, threads: int, compute_type: str):
        from faster_whisper import WhisperModel

        self.model = WhisperModel(model, device="cpu", compute_type=compute_type,
                                  cpu_threads=threads)
        self.label = f"faster-whisper {model} {compute_type} (language per file)"

    def transcribe(self, audio) -> str:
        if len(audio) < MIN_SAMPLES:
            return ""
        segments, info = self.model.transcribe(audio, language=None,
                                               **FASTER_OPTIONS)
        segments = list(segments)
        if info.duration_after_vad < MIN_SPEECH_SECONDS:
            return ""  # near-silence: Whisper would make up text
        return " ".join(s.text.strip() for s in segments).strip()


class Gateway:
    def __init__(self, host: str, key: str):
        self.base = ["ssh", "-i", key, "-o", "BatchMode=yes",
                     "-o", "IdentitiesOnly=yes", "-o", "ServerAliveInterval=30",
                     host]

    def run(self, *words: str, data: bytes = b"", out=None) -> bytes:
        result = subprocess.run(self.base + [" ".join(words)], input=data,
                                stdout=out or subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=3600)
        if result.returncode != 0:
            raise GatewayError(f"{words[0]} failed: "
                               f"{result.stderr.decode(errors='replace').strip()}")
        return result.stdout or b""


def work_one(gateway: Gateway, engine, scratch: Path) -> bool:
    """Do one note. Return False when there is nothing left."""
    note_id = gateway.run("next").decode().strip()
    if not note_id:
        return False
    path = scratch / ("note" + Path(note_id).suffix)
    start = time.monotonic()
    try:
        with open(path, "wb") as f:
            gateway.run("get", note_id, out=f)
        try:
            text = engine.transcribe(load_audio(path, getattr(engine, "audio_filter", "")))
        except Exception as e:
            # Keep the claim: the gateway gives this note to no one for a
            # while, so the next call gets another note instead of this one.
            print(f"{time.strftime('%H:%M')} skipped {note_id}: "
                  f"{type(e).__name__}: {e}", file=sys.stderr, flush=True)
            return True
        gateway.run("put", note_id, engine.label, data=text.encode("utf-8"))
    except BaseException:
        try:
            gateway.run("release", note_id)
        except Exception:
            pass
        raise
    finally:
        path.unlink(missing_ok=True)
    print(f"{time.strftime('%H:%M')} done {note_id} "
          f"in {time.monotonic() - start:.0f}s", flush=True)
    return True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", required=True, help="user@host of the sync machine")
    parser.add_argument("--key", required=True, help="private key for the gateway")
    parser.add_argument("--engine", choices=("openai", "faster"), default="openai")
    parser.add_argument("--model", default="large-v3-turbo")
    parser.add_argument("--compute-type", default="int8", help="faster-whisper only")
    parser.add_argument("--threads", type=int, default=0, help="0: library default")
    parser.add_argument("--idle", type=int, default=600,
                        help="seconds to wait when nothing is pending; 0 stops")
    args = parser.parse_args()

    if args.engine == "openai":
        engine = OpenAIWhisper(args.model, args.threads)
    else:
        engine = FasterWhisper(args.model, args.threads, args.compute_type)
    gateway = Gateway(args.host, os.path.expanduser(args.key))
    failures = 0
    with tempfile.TemporaryDirectory(prefix="chatsync-") as scratch:
        os.chmod(scratch, 0o700)
        while True:
            try:
                if work_one(gateway, engine, Path(scratch)):
                    failures = 0
                    continue
                if not args.idle:
                    return 0
                time.sleep(args.idle)
            except KeyboardInterrupt:
                return 130
            except Exception as e:
                failures += 1
                print(f"{time.strftime('%H:%M')} error: {e}", file=sys.stderr, flush=True)
                if failures >= 5:
                    return 1
                time.sleep(60 * failures)


if __name__ == "__main__":
    sys.exit(main())
