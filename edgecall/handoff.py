"""Simulated human-agent queue.

No real agents exist; this models a small team so saturation and recovery are
visible in logs and metrics. Agents become free after a simulated handle time
measured on the injected clock.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass


@dataclass
class QueueResult:
    result: str        # connected | queued | overflow
    position: int      # 0 when connected or overflowing
    waiting: int
    agents_busy: int
    capacity: int


class HandoffQueue:
    def __init__(self, clock, agents: int, max_waiting: int, handle_seconds: float, metrics=None):
        self.clock = clock
        self.agents = agents
        self.max_waiting = max_waiting
        self.handle_seconds = handle_seconds
        self.metrics = metrics
        self._busy_until: list[float] = []
        self._waiting: deque[str] = deque()
        self.saturated = False

    def _release(self) -> None:
        now = self.clock.monotonic()
        self._busy_until = [t for t in self._busy_until if t > now]
        while self._waiting and len(self._busy_until) < self.agents:
            self._waiting.popleft()
            self._busy_until.append(now + self.handle_seconds)

    def request(self, session_id: str) -> QueueResult:
        self._release()
        now = self.clock.monotonic()
        if len(self._busy_until) < self.agents:
            self._busy_until.append(now + self.handle_seconds)
            outcome = QueueResult("connected", 0, len(self._waiting), len(self._busy_until), self.max_waiting)
        elif len(self._waiting) < self.max_waiting:
            self._waiting.append(session_id)
            outcome = QueueResult("queued", len(self._waiting), len(self._waiting), len(self._busy_until), self.max_waiting)
        else:
            outcome = QueueResult("overflow", 0, len(self._waiting), len(self._busy_until), self.max_waiting)
        self._publish()
        return outcome

    def snapshot(self) -> dict:
        self._release()
        self._publish()
        return {"agents": self.agents, "agents_busy": len(self._busy_until), "waiting": len(self._waiting),
                "max_waiting": self.max_waiting}

    def _publish(self) -> None:
        if self.metrics:
            self.metrics.queue_depth.set(len(self._waiting), queue="handoff_waiting")
            self.metrics.queue_depth.set(len(self._busy_until), queue="handoff_agents_busy")
