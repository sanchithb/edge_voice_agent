"""Structured events: one emitter, one serializer, one field allowlist.

The running service, the demo, and the fixture generator all write JSONL through
this module, so the November fixture has exactly the shape production would.

Privacy rule: telemetry describes *what the system did*, never *what the caller
said*. Request bodies, transcripts, audio, names, phone numbers, account data
and secrets have no field to live in. Unknown fields are dropped (and counted),
and any string that still looks like a phone/account/card number is redacted.
"""
from __future__ import annotations

import contextvars
import json
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCHEMA_VERSION = "edgecall.event.v1"

# field -> accepted python types
FIELD_TYPES: dict[str, tuple[type, ...]] = {
    "ts": (str,), "seq": (int,), "schema": (str,), "event": (str,), "service": (str,),
    "synthetic": (bool,), "timing": (str,), "level": (str,),
    # correlation
    "request_id": (str,), "session_id": (str,), "job_id": (str,), "fixture_id": (str,),
    "contact_ref": (str,), "channel_ref": (str,), "idempotency_ref": (str,),
    # api
    "route": (str,), "method": (str,), "status": (int,), "latency_ms": (float, int),
    # pipeline
    "stage": (str,), "backend": (str,), "speech_mode": (str,), "cache": (str,),
    "audio_ms": (float, int), "rtf": (float, int), "queue_depth": (int,), "queue_capacity": (int,),
    "turn_index": (int,), "channel": (str,),
    # decisions
    "decision": (str,), "outcome": (str,), "reason_code": (str,), "reason_codes": (list,),
    "intent": (str,), "confidence": (float, int), "template_id": (str,), "template_version": (str,),
    "policy_version": (str,), "state": (str,), "disposition": (str,), "check_point": (str,),
    "policy_time": (str,), "replayed": (bool,), "attempt": (int,),
    # operational / simulation markers
    "simulated": (bool,), "sim_fault": (str,), "sim_load": (str,), "component": (str,),
    "detail": (str,),
}
ALLOWED_FIELDS = frozenset(FIELD_TYPES)
EVENT_TYPES = ("api", "decision", "stage", "ops", "dial")
REQUIRED_FIELDS = {
    "api": ("request_id", "route", "method", "status", "latency_ms"),
    "decision": ("decision", "reason_code", "policy_version"),
    "stage": ("stage", "latency_ms", "backend"),
    "ops": ("component", "outcome"),
    "dial": ("job_id", "outcome", "backend"),
}
BASE_FIELDS = ("ts", "seq", "schema", "event", "service", "synthetic", "timing")

_MAX_STRING = 96
# Version/schema strings like "policy-2026.11.2" are code, not data: they are
# matched against a strict shape instead of the digit-run rule.
_CODE_FIELDS = {"policy_version", "template_version", "schema"}
_TIMESTAMP_FIELDS = {"ts", "policy_time"}   # must parse as ISO-8601, else redacted
_CODE_SHAPE = re.compile(r"^(?!.*\d{7})[a-z0-9][a-z0-9_.\-]{0,40}$")
# 7+ digits possibly separated by spaces/dashes/dots: phone, account, card, SSN-ish.
_DIGIT_RUN = re.compile(r"(?:\d[\s\-.()]*){7,}")
_EMAIL = re.compile(r"[^\s@]+@[^\s@]+\.[a-z]{2,}", re.I)
REDACTED = "[redacted]"

_context: contextvars.ContextVar[dict] = contextvars.ContextVar("edgecall_telemetry_ctx", default={})


@contextmanager
def bind(**fields):
    """Attach correlation fields (request_id, session_id, ...) to nested events."""
    token = _context.set({**_context.get(), **{k: v for k, v in fields.items() if v is not None}})
    try:
        yield
    finally:
        _context.reset(token)


def _clean_string(value: str, stats: dict) -> str:
    if _DIGIT_RUN.search(value) or _EMAIL.search(value):
        stats["redacted"] += 1
        return REDACTED
    if len(value) > _MAX_STRING:
        stats["truncated"] += 1
        return value[:_MAX_STRING]
    return value


def sanitize(record: dict) -> tuple[dict, dict]:
    """Apply the allowlist and type checks. Returns (clean_record, stats)."""
    stats = {"dropped": 0, "redacted": 0, "truncated": 0}
    clean: dict = {}
    for key, value in record.items():
        if value is None:
            continue
        expected = FIELD_TYPES.get(key)
        if expected is None:
            stats["dropped"] += 1
            continue
        if isinstance(value, bool) and bool not in expected:
            stats["dropped"] += 1
            continue
        if not isinstance(value, expected):
            stats["dropped"] += 1
            continue
        if isinstance(value, str) and key in _CODE_FIELDS:
            if not _CODE_SHAPE.match(value):
                stats["redacted"] += 1
                value = REDACTED
        elif isinstance(value, str) and key in _TIMESTAMP_FIELDS:
            try:
                datetime.fromisoformat(value)
            except ValueError:
                stats["redacted"] += 1
                value = REDACTED
        elif isinstance(value, str):
            value = _clean_string(value, stats)
        elif isinstance(value, float):
            value = round(value, 3)
        elif isinstance(value, list):
            value = [_clean_string(str(v), stats) for v in value][:16]
        clean[key] = value
    return clean, stats


def serialize(record: dict) -> str:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


class JsonlSink:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        # Opened once, line-buffered: reopening per event cost ~10 ms on Windows.
        self._handle = self.path.open("a", encoding="utf-8", newline="\n", buffering=1)

    def write(self, line: str, record: dict) -> None:
        with self._lock:
            self._handle.write(line + "\n")

    def close(self) -> None:
        with self._lock:
            self._handle.close()


class MemorySink:
    def __init__(self):
        self.records: list[dict] = []
        self.lines: list[str] = []

    def write(self, line: str, record: dict) -> None:
        self.lines.append(line)
        self.records.append(record)


class EventEmitter:
    def __init__(self, clock, sinks, *, tz: str = "America/New_York", synthetic: bool = False,
                 service: str = "edgecall", on_sanitize=None):
        self.clock = clock
        self.sinks = list(sinks)
        self.tz = ZoneInfo(tz)
        self.synthetic = synthetic
        self.service = service
        self._seq = 0
        self._lock = threading.Lock()
        self._on_sanitize = on_sanitize  # metrics hook: (stats) -> None

    def timestamp(self, when: datetime | None = None) -> str:
        when = when or self.clock.now()
        return when.astimezone(self.tz).isoformat(timespec="milliseconds")

    def emit(self, event: str, **fields) -> dict:
        if event not in EVENT_TYPES:
            raise ValueError(f"unknown event type {event!r}")
        with self._lock:
            self._seq += 1
            record = {
                "ts": self.timestamp(), "seq": self._seq, "schema": SCHEMA_VERSION, "event": event,
                "service": self.service, "synthetic": self.synthetic, "timing": self.clock.timing,
            }
            record.update(_context.get())
            record.update(fields)
            clean, stats = sanitize(record)
            if self._on_sanitize and any(stats.values()):
                self._on_sanitize(stats)
            line = serialize(clean)
            for sink in self.sinks:
                sink.write(line, clean)
        return clean


def read_jsonl(path: str | Path) -> list[dict]:
    with Path(path).open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]
