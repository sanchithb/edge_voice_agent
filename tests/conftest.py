import json
from datetime import datetime

import pytest

from edgecall.api import App
from edgecall.clock import IdFactory, SimulatedClock
from edgecall.config import load_config
from edgecall.runtime import Runtime
from edgecall.telemetry import MemorySink


class Harness:
    def __init__(self, start="2026-11-23T10:00:00-05:00", **overrides):
        self.sink = MemorySink()
        self.clock = SimulatedClock(datetime.fromisoformat(start), seed=1)
        self.rt = Runtime(load_config(overrides=overrides or None), clock=self.clock, ids=IdFactory(1),
                          sinks=[self.sink], synthetic=True, db_path=":memory:", speech=False)
        self.app = App(self.rt)

    def call(self, method, path, payload=None):
        body = json.dumps(payload).encode() if payload is not None else b""
        response = self.app.handle(method, path, {"Content-Type": "application/json"}, body)
        data = json.loads(response.body) if response.content_type == "application/json" else response.body
        return response.status, data

    def start(self, contact_ref=None):
        status, body = self.call("POST", "/v1/sessions", {"contact_ref": contact_ref} if contact_ref else {})
        assert status == 201
        return body["session_id"]

    def say(self, session_id, text):
        status, body = self.call("POST", f"/v1/sessions/{session_id}/turns", {"text": text})
        assert status == 200, body
        return body

    def simulate(self, fixture_id, key):
        return self.call("POST", "/v1/outbound/simulate", {"fixture_id": fixture_id, "idempotency_key": key})

    def preview(self, contact_ref, at=None):
        payload = {"contact_ref": contact_ref, **({"at": at} if at else {})}
        return self.call("POST", "/v1/outbound/preview", payload)[1]


@pytest.fixture
def h():
    harness = Harness()
    yield harness
    harness.rt.close()
