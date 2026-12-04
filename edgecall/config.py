"""Configuration loading. One TOML file, typed sections, no magic."""
from __future__ import annotations

import tomllib
from dataclasses import dataclass, field, fields
from datetime import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config" / "demo.toml"


@dataclass
class ServiceConfig:
    host: str = "127.0.0.1"
    port: int = 8088
    db_path: str = "var/edgecall.sqlite3"
    log_path: str = "var/logs/edgecall.jsonl"
    timezone: str = "America/New_York"
    policy_version: str = "policy-2026.11.2"
    agency_name: str = "Larkspur Recovery Services"
    neutral_caller_name: str = "Larkspur"


@dataclass
class SpeechConfig:
    asr_backend: str = "none"
    vosk_model: str = "models/vosk-model-small-en-us-0.15"
    whisper_cli: str = "whisper-cli"
    whisper_model: str = "models/ggml-tiny.en-q5_1.bin"
    asr_threads: int = 2
    max_active_audio_sessions: int = 1
    min_asr_confidence: float = 0.55
    tts_backend: str = "none"
    piper_bin: str = "piper"
    piper_voice: str = "models/piper/en_US-ryan-medium.onnx"
    prompt_cache_dir: str = "var/prompts"


@dataclass
class AudioConfig:
    sample_rate: int = 16000
    frame_ms: int = 20
    preroll_ms: int = 240
    endpoint_silence_ms: int = 640
    min_utterance_ms: int = 200
    max_utterance_ms: int = 8000
    max_queued_ms: int = 16000
    energy_threshold_dbfs: float = -38.0


@dataclass
class IntentConfig:
    min_score: float = 0.6
    min_confidence: float = 0.55
    ngram_model: str = ""


@dataclass
class HandoffConfig:
    agents_available: int = 2
    max_waiting: int = 3
    simulated_handle_seconds: int = 420


@dataclass
class OutboundConfig:
    contact_window_start: str = "09:00"
    contact_window_end: str = "20:00"
    max_attempts_per_7_days: int = 3
    recent_conversation_days: int = 7
    duplicate_window_minutes: int = 120
    holiday_holds: list[str] = field(default_factory=lambda: ["2026-11-26"])
    dispatch_delay_seconds: int = 45
    dial_timeout_seconds: int = 20
    voicemail_enabled: bool = False

    def window(self) -> tuple[time, time]:
        return time.fromisoformat(self.contact_window_start), time.fromisoformat(self.contact_window_end)


@dataclass
class Config:
    service: ServiceConfig = field(default_factory=ServiceConfig)
    speech: SpeechConfig = field(default_factory=SpeechConfig)
    audio: AudioConfig = field(default_factory=AudioConfig)
    intent: IntentConfig = field(default_factory=IntentConfig)
    handoff: HandoffConfig = field(default_factory=HandoffConfig)
    outbound: OutboundConfig = field(default_factory=OutboundConfig)

    def resolve(self, relative: str) -> Path:
        """Paths in the config are relative to the project root."""
        path = Path(relative)
        return path if path.is_absolute() else PROJECT_ROOT / path


def _fill(section_cls, values: dict):
    known = {f.name for f in fields(section_cls)}
    unknown = set(values) - known
    if unknown:
        raise ValueError(f"unknown keys in [{section_cls.__name__}]: {sorted(unknown)}")
    return section_cls(**values)


def load_config(path: str | Path | None = None, overrides: dict | None = None) -> Config:
    raw: dict = {}
    config_path = Path(path) if path else DEFAULT_CONFIG
    if config_path.exists():
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    for section, values in (overrides or {}).items():
        raw.setdefault(section, {}).update(values)
    return Config(
        service=_fill(ServiceConfig, raw.get("service", {})),
        speech=_fill(SpeechConfig, raw.get("speech", {})),
        audio=_fill(AudioConfig, raw.get("audio", {})),
        intent=_fill(IntentConfig, raw.get("intent", {})),
        handoff=_fill(HandoffConfig, raw.get("handoff", {})),
        outbound=_fill(OutboundConfig, raw.get("outbound", {})),
    )
