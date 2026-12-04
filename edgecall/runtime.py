"""Wires config, clock, telemetry, store and services into one object.

The HTTP server, the CLI demo, the fixture generator and the tests all build a
Runtime the same way; only the clock, ID seed, sinks and DB path differ.
"""
from __future__ import annotations

from contextlib import contextmanager

from edgecall.clock import IdFactory, SystemClock
from edgecall.config import Config, load_config
from edgecall.dialer import FakeDialer
from edgecall.dialog import DialogManager
from edgecall.handoff import HandoffQueue
from edgecall.intents import HybridClassifier, RuleClassifier
from edgecall.metrics import Metrics
from edgecall.outbound import OutboundService
from edgecall.store import Store
from edgecall.telemetry import EventEmitter, JsonlSink
from edgecall.templates import TemplateStore


class Runtime:
    def __init__(self, config: Config | None = None, *, clock=None, ids: IdFactory | None = None, sinks=None,
                 synthetic: bool = False, db_path: str | None = None, speech: bool = True):
        self.config = config or load_config()
        self.clock = clock or SystemClock()
        self.ids = ids or IdFactory()
        self.metrics = Metrics()
        if sinks is None:
            sinks = [JsonlSink(self.config.resolve(self.config.service.log_path))]
        self.emitter = EventEmitter(self.clock, sinks, tz=self.config.service.timezone, synthetic=synthetic,
                                    on_sanitize=self.metrics.on_sanitize)
        self.policy_version = self.config.service.policy_version
        self.started_monotonic = self.clock.monotonic()
        db = db_path or str(self.config.resolve(self.config.service.db_path))
        self.store = Store(db)
        self.templates = TemplateStore()
        rules = RuleClassifier(self.config.intent.min_score, self.config.intent.min_confidence)
        ngram = None
        if self.config.intent.ngram_model:
            from edgecall.ngram import NgramModel
            ngram = NgramModel.load(self.config.resolve(self.config.intent.ngram_model))
        self.classifier = HybridClassifier(rules, ngram)
        hc = self.config.handoff
        self.handoff_queue = HandoffQueue(self.clock, hc.agents_available, hc.max_waiting,
                                          hc.simulated_handle_seconds, self.metrics)
        self.dialog = DialogManager(self)
        self.dialer = FakeDialer(self.clock, self.config.outbound.dial_timeout_seconds)
        self.outbound = OutboundService(self, self.dialer)
        self.speech = None
        if speech and (self.config.speech.asr_backend != "none" or self.config.speech.tts_backend != "none"):
            from edgecall.audio.pipeline import SpeechPipeline
            self.speech = SpeechPipeline(self)
        self._publish_backend_info()

    def _publish_backend_info(self) -> None:
        asr = self.speech.asr.backend if self.speech else "none"
        tts = self.speech.tts.backend if self.speech else "none"
        self.metrics.speech_backend.set(1, kind="asr", backend=asr)
        self.metrics.speech_backend.set(1, kind="tts", backend=tts)
        self.emitter.emit("ops", component="startup", outcome="ready" if self.ready()[0] else "not_ready",
                          backend=f"asr={asr},tts={tts}", speech_mode=self.speech_mode,
                          policy_version=self.policy_version)

    @property
    def speech_mode(self) -> str:
        if not self.speech:
            return "text_only"
        return self.speech.mode

    @contextmanager
    def stage(self, name: str, backend: str, **fields):
        """Time a pipeline stage on the injected clock, then emit and observe it."""
        start = self.clock.monotonic()
        self.clock.charge(name)
        extra: dict = {}
        yield extra
        elapsed = self.clock.monotonic() - start
        self.metrics.stage_latency.observe(elapsed, stage=name, backend=backend)
        self.emitter.emit("stage", stage=name, backend=backend, latency_ms=elapsed * 1000.0, **fields, **extra)

    def record_stage(self, name: str, backend: str, seconds: float, **fields) -> None:
        """For stages measured piecewise (e.g. VAD interleaved with streaming ASR)."""
        self.metrics.stage_latency.observe(seconds, stage=name, backend=backend)
        self.emitter.emit("stage", stage=name, backend=backend, latency_ms=seconds * 1000.0, **fields)

    # ------------------------------------------------------------- health --
    def health(self) -> dict:
        return {"status": "ok", "uptime_s": round(self.clock.monotonic() - self.started_monotonic, 3),
                "speech_mode": self.speech_mode, "synthetic_data": True}

    def ready(self) -> tuple[bool, dict]:
        checks = {"store": False, "templates": bool(self.templates.all()), "classifier": self.classifier.backend}
        try:
            checks["store"] = self.store.ping()
        except Exception:  # noqa: BLE001 - readiness reports, it doesn't raise
            checks["store"] = False
        speech_ok = True
        if self.speech:
            checks["speech"] = self.speech.describe()
            speech_ok = self.speech.ready
        checks["kill_switch"] = "engaged" if checks["store"] and self.store.kill_switch_engaged() else "released"
        checks["dialer"] = self.dialer.backend
        checks["handoff_queue"] = self.handoff_queue.snapshot()
        ok = bool(checks["store"] and checks["templates"] and speech_ok)
        return ok, checks

    def close(self) -> None:
        self.store.close()
        for sink in self.emitter.sinks:
            if hasattr(sink, "close"):
                sink.close()

