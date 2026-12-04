"""Prometheus-style text metrics with bounded labels.

Every label has a closed set of allowed values. Anything else is folded into
"other", so a bug can never turn a session ID or timestamp into a label.
"""
from __future__ import annotations

import threading
from bisect import bisect_left

from edgecall.reasons import FALLBACK_REASONS, HANDOFF_REASONS, OUTBOUND_REASONS, SUPPRESS_REASONS

OTHER = "other"

ROUTES = (
    "/v1/sessions", "/v1/sessions/{id}", "/v1/sessions/{id}/turns", "/v1/sessions/{id}/turns/audio",
    "/v1/outbound/preview", "/v1/outbound/simulate", "/v1/admin/kill-switch",
    "/healthz", "/readyz", "/metrics", "unmatched",
)
METHODS = ("GET", "POST")
STATUSES = ("200", "201", "400", "404", "405", "409", "413", "415", "501", "503")
OUTCOMES = ("answer", "clarify", "reprompt", "handoff", "suppress", "end", "busy", "fallback")
STAGES = ("vad", "asr", "intent", "policy", "tts", "response_audio", "handoff_queue", "dial", "store")
BACKENDS = ("rules", "ngram", "rules+ngram", "policy", "vosk", "whispercpp", "none", "cache",
            "piper", "espeak-ng", "sapi", "fake_dialer", "sim_queue", "sqlite", "energy_vad")


class _Metric:
    kind = "untyped"

    def __init__(self, name: str, help_text: str, labels: dict[str, tuple[str, ...]]):
        self.name = name
        self.help = help_text
        self.labels = labels
        self._lock = threading.Lock()

    def _key(self, values: dict) -> tuple:
        key = []
        for label, allowed in self.labels.items():
            value = str(values.get(label, OTHER))
            key.append(value if value in allowed else OTHER)
        return tuple(key)

    def _fmt_labels(self, key: tuple, extra: str = "") -> str:
        parts = [f'{name}="{value}"' for name, value in zip(self.labels, key)]
        if extra:
            parts.append(extra)
        return "{" + ",".join(parts) + "}" if parts else ""


class Counter(_Metric):
    kind = "counter"

    def __init__(self, *args):
        super().__init__(*args)
        self.values: dict[tuple, float] = {}

    def inc(self, amount: float = 1.0, **labels) -> None:
        key = self._key(labels)
        with self._lock:
            self.values[key] = self.values.get(key, 0.0) + amount

    def get(self, **labels) -> float:
        return self.values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        return [f"{self.name}{self._fmt_labels(k)} {v:g}" for k, v in sorted(self.values.items())]


class Gauge(Counter):
    kind = "gauge"

    def set(self, value: float, **labels) -> None:
        key = self._key(labels)
        with self._lock:
            self.values[key] = value


class Histogram(_Metric):
    kind = "histogram"

    def __init__(self, name, help_text, labels, buckets):
        super().__init__(name, help_text, labels)
        self.buckets = tuple(sorted(buckets))
        self.series: dict[tuple, list] = {}  # key -> [bucket_counts, sum, count]

    def observe(self, value: float, **labels) -> None:
        key = self._key(labels)
        with self._lock:
            series = self.series.setdefault(key, [[0] * len(self.buckets), 0.0, 0])
            index = bisect_left(self.buckets, value)
            if index < len(self.buckets):
                series[0][index] += 1
            series[1] += value
            series[2] += 1

    def count(self, **labels) -> int:
        series = self.series.get(self._key(labels))
        return series[2] if series else 0

    def render(self) -> list[str]:
        lines = []
        for key, (counts, total, count) in sorted(self.series.items()):
            running = 0
            for bound, bucket_count in zip(self.buckets, counts):
                running += bucket_count
                lines.append(f"{self.name}_bucket{self._fmt_labels(key, f'le=\"{bound:g}\"')} {running}")
            lines.append(f"{self.name}_bucket{self._fmt_labels(key, 'le=\"+Inf\"')} {count}")
            lines.append(f"{self.name}_sum{self._fmt_labels(key)} {total:.6f}")
            lines.append(f"{self.name}_count{self._fmt_labels(key)} {count}")
        return lines


LATENCY_BUCKETS = (0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)


class Metrics:
    """All service metrics in one place, so the label sets are reviewable."""

    def __init__(self):
        self._all: list[_Metric] = []
        c, h, g = self._counter, self._histogram, self._gauge
        self.http_requests = c("edgecall_http_requests_total", "HTTP requests by route template and status",
                               {"route": ROUTES, "method": METHODS, "status": STATUSES})
        self.http_latency = h("edgecall_http_request_duration_seconds", "HTTP handler latency",
                              {"route": ROUTES}, LATENCY_BUCKETS)
        self.stage_latency = h("edgecall_stage_duration_seconds", "Pipeline stage latency (ASR, TTS, intent, ...)",
                               {"stage": STAGES, "backend": BACKENDS}, LATENCY_BUCKETS)
        self.turn_outcomes = c("edgecall_turn_outcomes_total", "Inbound turn outcomes", {"outcome": OUTCOMES})
        self.handoffs = c("edgecall_handoffs_total", "Handoffs by reason and queue result",
                          {"reason_code": HANDOFF_REASONS, "queue_result": ("connected", "queued", "overflow")})
        self.fallbacks = c("edgecall_fallbacks_total", "Clarify, abstain and safe-fallback paths",
                           {"reason_code": FALLBACK_REASONS})
        self.suppressions = c("edgecall_suppressions_total", "Suppressions recorded", {"reason_code": SUPPRESS_REASONS})
        self.response_cache = c("edgecall_response_cache_total", "Response audio cache lookups",
                                {"result": ("hit", "miss", "rendered", "unavailable")})
        self.queue_saturation = c("edgecall_queue_saturation_total", "Requests refused because a bounded queue was full",
                                  {"queue": ("audio_sessions", "audio_frames", "handoff")})
        self.queue_depth = g("edgecall_queue_depth", "Current depth of bounded queues",
                             {"queue": ("audio_sessions", "handoff_waiting", "handoff_agents_busy")})
        self.timeouts = c("edgecall_timeouts_total", "Timeouts by component", {"component": ("dialer", "asr", "tts")})
        self.outbound_decisions = c("edgecall_outbound_decisions_total", "Outbound policy decisions",
                                    {"decision": ("allow", "deny"), "reason_code": OUTBOUND_REASONS,
                                     "check_point": ("preview", "queue", "dispatch")})
        self.fake_dials = c("edgecall_fake_dials_total", "Calls placed on the in-process fake dialer",
                            {"outcome": ("answered", "voicemail", "no_answer", "timeout")})
        self.telemetry_scrubbed = c("edgecall_telemetry_scrubbed_total", "Telemetry fields dropped or redacted",
                                    {"action": ("dropped", "redacted", "truncated")})
        self.speech_backend = g("edgecall_speech_backend_info", "Configured speech backends (1 = active)",
                                {"kind": ("asr", "tts"), "backend": BACKENDS})

    def _counter(self, name, help_text, labels):
        metric = Counter(name, help_text, labels)
        self._all.append(metric)
        return metric

    def _gauge(self, name, help_text, labels):
        metric = Gauge(name, help_text, labels)
        self._all.append(metric)
        return metric

    def _histogram(self, name, help_text, labels, buckets):
        metric = Histogram(name, help_text, labels, buckets)
        self._all.append(metric)
        return metric

    def on_sanitize(self, stats: dict) -> None:
        for action, count in stats.items():
            if count:
                self.telemetry_scrubbed.inc(count, action=action)

    def render(self) -> str:
        lines = []
        for metric in self._all:
            lines.append(f"# HELP {metric.name} {metric.help}")
            lines.append(f"# TYPE {metric.name} {metric.kind}")
            lines.extend(metric.render())
        return "\n".join(lines) + "\n"

