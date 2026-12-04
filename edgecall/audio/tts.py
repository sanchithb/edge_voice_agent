"""Response audio: a prompt cache first, local TTS only on a miss.

Every caller-facing sentence is a versioned template, so in normal operation
response audio is a file read. Cache keys include the template version, so an
edited template can never play stale audio.

Engines (all optional, all local):
  piper      Piper CLI + an .onnx voice (Pi target). Voice licenses vary per
             voice; read its MODEL_CARD before shipping audio. See docs/tts.md.
  espeak-ng  apt install espeak-ng. Robotic, GPL-3.0 binary, zero downloads.
  sapi       Windows System.Speech; a host-side convenience for building the
             cache and test audio on a dev laptop. Not available on the Pi.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from array import array
from pathlib import Path

from edgecall.audio.pcm import INTERNAL_RATE, read_wav, silence, to_internal, write_wav


class TtsUnavailable(RuntimeError):
    pass


class PiperTts:
    backend = "piper"

    def __init__(self, binary: str, voice: Path):
        self.binary = shutil.which(binary)
        if not self.binary:
            raise TtsUnavailable("piper not on PATH (pip install piper-tts on the Pi)")
        if not Path(voice).exists():
            raise TtsUnavailable(f"Piper voice not found at {voice}")
        self.voice = str(voice)

    def render(self, text: str) -> array:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.wav"
            subprocess.run([self.binary, "--model", self.voice, "--output_file", str(out)], input=text,
                           text=True, capture_output=True, timeout=60, check=True)
            samples, rate = read_wav(out)
        return to_internal(samples, rate)


class EspeakTts:
    backend = "espeak-ng"

    def __init__(self):
        self.binary = shutil.which("espeak-ng")
        if not self.binary:
            raise TtsUnavailable("espeak-ng not installed (sudo apt install espeak-ng)")

    def render(self, text: str, voice: str = "en-us", words_per_minute: int = 165) -> array:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out.wav"
            subprocess.run([self.binary, "-v", voice, "-s", str(words_per_minute), "-w", str(out), text],
                           capture_output=True, timeout=60, check=True)
            samples, rate = read_wav(out)
        return to_internal(samples, rate)


_SAPI_SCRIPT = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
if ($env:EDGECALL_SAPI_VOICE) { $s.SelectVoice($env:EDGECALL_SAPI_VOICE) }
$s.Rate = [int]$env:EDGECALL_SAPI_RATE
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile($env:EDGECALL_SAPI_OUT, $fmt)
$s.Speak([IO.File]::ReadAllText($env:EDGECALL_SAPI_TEXT))
$s.Dispose()
"""


class SapiTts:
    backend = "sapi"

    def __init__(self, voice: str | None = None, rate: int = 0):
        if sys.platform != "win32":
            raise TtsUnavailable("sapi is Windows-only; use piper or espeak-ng on the Pi")
        self.voice = voice
        self.rate = rate

    @staticmethod
    def voices() -> list[str]:
        proc = subprocess.run(["powershell", "-NoProfile", "-Command",
                               "Add-Type -AssemblyName System.Speech; (New-Object System.Speech.Synthesis.SpeechSynthesizer)"
                               ".GetInstalledVoices() | ForEach-Object { $_.VoiceInfo.Name }"],
                              capture_output=True, text=True, timeout=60, check=True)
        return [line.strip() for line in proc.stdout.splitlines() if line.strip()]

    def render(self, text: str) -> array:
        import os
        with tempfile.TemporaryDirectory() as tmp:
            out, text_file = Path(tmp) / "out.wav", Path(tmp) / "text.txt"
            text_file.write_text(text, encoding="utf-8")
            env = dict(os.environ, EDGECALL_SAPI_OUT=str(out), EDGECALL_SAPI_TEXT=str(text_file),
                       EDGECALL_SAPI_RATE=str(self.rate), EDGECALL_SAPI_VOICE=self.voice or "")
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _SAPI_SCRIPT],
                           env=env, capture_output=True, timeout=120, check=True)
            samples, rate = read_wav(out)
        return to_internal(samples, rate)


def build_tts(config):
    speech = config.speech
    if speech.tts_backend == "piper":
        return PiperTts(speech.piper_bin, config.resolve(speech.piper_voice))
    if speech.tts_backend == "espeak-ng":
        return EspeakTts()
    if speech.tts_backend == "sapi":
        return SapiTts()
    return None   # "none" and "cache" never render on a miss


class PromptCache:
    def __init__(self, directory: Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def path(self, template_ref: str) -> Path:
        return self.directory / (template_ref.replace("@", "@v") + ".wav")

    def get(self, template_ref: str) -> array | None:
        path = self.path(template_ref)
        if not path.exists():
            return None
        samples, rate = read_wav(path)
        return samples if rate == INTERNAL_RATE else to_internal(samples, rate)

    def put(self, template_ref: str, samples: array) -> Path:
        path = self.path(template_ref)
        path.write_bytes(write_wav(samples))
        return path

    def coverage(self, refs: list[str]) -> tuple[int, int]:
        return sum(1 for r in refs if self.path(r).exists()), len(refs)


class ResponseAudio:
    GAP_MS = 250

    def __init__(self, cache: PromptCache, engine, templates, metrics):
        self.cache = cache
        self.engine = engine
        self.templates = templates
        self.metrics = metrics
        self.backend = engine.backend if engine else ("cache" if cache else "none")

    def render(self, template_refs: list[str]) -> tuple[array | None, list[str]]:
        """Concatenate prompts. Returns (samples or None, per-prompt cache results)."""
        pieces: list[array] = []
        results = []
        for ref in template_refs:
            samples = self.cache.get(ref)
            if samples is not None:
                results.append("hit")
            elif self.engine is not None:
                template_id = ref.split("@", 1)[0]
                samples = self.engine.render(self.templates.get(template_id).text)
                self.cache.put(ref, samples)
                results.append("rendered")
            else:
                results.append("unavailable")
            self.metrics.response_cache.inc(result=results[-1] if results[-1] != "hit" else "hit")
            if samples is not None:
                if pieces:
                    pieces.append(silence(self.GAP_MS))
                pieces.append(samples)
        if not pieces:
            return None, results
        joined = array("h")
        for piece in pieces:
            joined.extend(piece)
        return joined, results
