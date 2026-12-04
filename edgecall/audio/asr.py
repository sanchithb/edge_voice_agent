"""ASR backends. Models load once; each utterance gets a fresh recognizer.

vosk        implemented  streaming Kaldi recognizer, per-word confidences
whispercpp  implemented  subprocess to whisper.cpp's CLI; benchmark backend.
                         The CLI reloads the model per call, so its latency
                         includes model load; a resident whisper-server would
                         be the production shape.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from array import array
from dataclasses import dataclass, field
from pathlib import Path

from edgecall.audio.pcm import INTERNAL_RATE, duration_ms, write_wav


@dataclass
class AsrResult:
    text: str
    confidence: float | None
    audio_ms: float
    latency_s: float
    words: list[dict] = field(default_factory=list)
    final_seconds: float | None = None   # streaming only: decode time after the endpoint

    @property
    def rtf(self) -> float:
        return self.latency_s / (self.audio_ms / 1000.0) if self.audio_ms else 0.0


class AsrUnavailable(RuntimeError):
    pass


class VoskAsr:
    backend = "vosk"

    def __init__(self, model_path: Path, threads: int = 1):
        try:
            import vosk
        except ImportError as exc:
            raise AsrUnavailable("pip install vosk (see README)") from exc
        if not Path(model_path).is_dir():
            raise AsrUnavailable(f"Vosk model not found at {model_path}; run tools/fetch_models.py")
        vosk.SetLogLevel(-1)
        # Kaldi decoding in a recognizer is single-threaded; cap BLAS threads too.
        os.environ.setdefault("OMP_NUM_THREADS", str(threads))
        self._vosk = vosk
        start = time.perf_counter()
        self.model = vosk.Model(str(model_path))
        self.load_seconds = time.perf_counter() - start
        self.model_name = Path(model_path).name

    streaming = True

    def stream(self) -> "VoskStream":
        return VoskStream(self)

    def transcribe(self, samples: array) -> AsrResult:
        start = time.perf_counter()
        recognizer = self._vosk.KaldiRecognizer(self.model, INTERNAL_RATE)
        recognizer.SetWords(True)
        payload = samples.tobytes()
        chunk = 3200  # 100 ms: feed as a stream would
        for offset in range(0, len(payload), chunk):
            recognizer.AcceptWaveform(payload[offset:offset + chunk])
        result = json.loads(recognizer.FinalResult())
        words = result.get("result", [])
        confidence = sum(w.get("conf", 0.0) for w in words) / len(words) if words else 0.0
        return AsrResult(result.get("text", ""), round(confidence, 3), duration_ms(samples),
                         time.perf_counter() - start, words)


class VoskStream:
    """Fed frame by frame while the caller is still talking; finish() at the endpoint.

    Only finish() happens after end of speech, which is what a caller waits for.
    feed_seconds is decode work done during speech; it stays hidden only while
    the real-time factor is below 1, so the benchmark reports both.
    """

    def __init__(self, asr: VoskAsr):
        self.recognizer = asr._vosk.KaldiRecognizer(asr.model, INTERNAL_RATE)
        self.recognizer.SetWords(True)
        self.samples = 0
        self.feed_seconds = 0.0

    def feed(self, frame: array) -> None:
        start = time.perf_counter()
        self.recognizer.AcceptWaveform(frame.tobytes())
        self.feed_seconds += time.perf_counter() - start
        self.samples += len(frame)

    def finish(self) -> AsrResult:
        start = time.perf_counter()
        result = json.loads(self.recognizer.FinalResult())
        final_seconds = time.perf_counter() - start
        words = result.get("result", [])
        confidence = sum(w.get("conf", 0.0) for w in words) / len(words) if words else 0.0
        audio_ms = 1000.0 * self.samples / INTERNAL_RATE
        return AsrResult(result.get("text", ""), round(confidence, 3), audio_ms, self.feed_seconds + final_seconds,
                         words, final_seconds)


class WhisperCppAsr:
    backend = "whispercpp"
    streaming = False

    def __init__(self, cli: str, model_path: Path, threads: int = 2):
        self.cli = shutil.which(cli) or (cli if Path(cli).exists() else None)
        if not self.cli:
            raise AsrUnavailable(f"whisper.cpp CLI '{cli}' not on PATH; see docs/benchmarks.md")
        if not Path(model_path).exists():
            raise AsrUnavailable(f"whisper.cpp model not found at {model_path}")
        self.model_path = str(model_path)
        self.threads = threads
        self.load_seconds = 0.0  # paid on every call by the CLI
        self.model_name = Path(model_path).name

    def transcribe(self, samples: array) -> AsrResult:
        start = time.perf_counter()
        with tempfile.TemporaryDirectory() as tmp:
            wav = Path(tmp) / "utt.wav"
            wav.write_bytes(write_wav(samples))
            proc = subprocess.run(
                [self.cli, "-m", self.model_path, "-f", str(wav), "-t", str(self.threads), "-l", "en", "-nt", "-np"],
                capture_output=True, text=True, timeout=60, check=False)
        text = " ".join(line.strip() for line in proc.stdout.splitlines() if line.strip())
        # whisper-cli prints no per-word confidence in this mode; intent-level abstain still applies.
        return AsrResult(text, None, duration_ms(samples), time.perf_counter() - start)


def build_asr(config):
    speech = config.speech
    if speech.asr_backend == "vosk":
        return VoskAsr(config.resolve(speech.vosk_model), speech.asr_threads)
    if speech.asr_backend == "whispercpp":
        return WhisperCppAsr(speech.whisper_cli, config.resolve(speech.whisper_model), speech.asr_threads)
    return None
