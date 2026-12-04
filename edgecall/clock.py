"""Clocks and ID factories.

Real durations come from a monotonic clock; wall time is only for correlation.
The fixture generator swaps in SimulatedClock so a week of traffic can run in a
second with seeded, reproducible stage timings. Every event records which kind
of clock produced its numbers (timing="measured" or timing="simulated").
"""
from __future__ import annotations

import random
import re
import secrets
import time
from datetime import datetime, timedelta, timezone


class SystemClock:
    timing = "measured"

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def charge(self, stage: str) -> None:
        """Real work already took real time; nothing to add."""

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


# Simulated per-stage costs in milliseconds (low, high). These are not
# measurements; they keep fixture latencies plausible and deterministic.
DEFAULT_STAGE_COSTS_MS = {
    "http": (0.4, 1.6),
    "intent": (0.2, 0.9),
    "policy": (0.1, 0.5),
    "store": (0.3, 1.4),
    "handoff_queue": (0.2, 0.8),
    "dial": (300.0, 1800.0),
}


class SimulatedClock:
    timing = "simulated"

    def __init__(self, start: datetime, seed: int = 0, stage_costs_ms: dict | None = None):
        if start.tzinfo is None:
            raise ValueError("SimulatedClock needs a timezone-aware start")
        self._wall = start.astimezone(timezone.utc)
        self._mono = 10_000.0
        self._rng = random.Random(seed)
        self.stage_costs_ms = dict(DEFAULT_STAGE_COSTS_MS, **(stage_costs_ms or {}))
        self.load_factor = 1.0  # >1 during a simulated load spike

    def monotonic(self) -> float:
        return self._mono

    def now(self) -> datetime:
        return self._wall

    def advance(self, seconds: float) -> None:
        if seconds < 0:
            raise ValueError("clocks only move forward")
        self._mono += seconds
        self._wall += timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def advance_to(self, when: datetime) -> None:
        delta = (when.astimezone(timezone.utc) - self._wall).total_seconds()
        if delta > 0:
            self.advance(delta)

    def charge(self, stage: str) -> None:
        low, high = self.stage_costs_ms.get(stage, (0.0, 0.0))
        self.advance(self._rng.uniform(low, high) * self.load_factor / 1000.0)


_DIGIT_RUN = re.compile(r"\d{7,}")


class IdFactory:
    """Synthetic IDs like ses_3f9a0c1d2e4b. Seeded for fixtures, random otherwise."""

    def __init__(self, seed: int | None = None):
        self._rng = random.Random(seed) if seed is not None else None

    def new(self, prefix: str) -> str:
        # Reject IDs with 7+ consecutive digits so the telemetry redactor (which
        # treats long digit runs as possible phone/account numbers) never eats one.
        while True:
            token = secrets.token_hex(6) if self._rng is None else f"{self._rng.getrandbits(48):012x}"
            if not _DIGIT_RUN.search(token):
                return f"{prefix}_{token}"
