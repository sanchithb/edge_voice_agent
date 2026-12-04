"""Log redaction, allowlist, bounded metric labels, fixture verification."""
import json

from edgecall.logtools import verify
from edgecall.metrics import Metrics
from edgecall.telemetry import REDACTED, sanitize


def test_disallowed_fields_are_dropped():
    clean, stats = sanitize({"event": "api", "text": "my ssn is 123-45-6789", "transcript": "hello",
                             "body": "{}", "name": "Jane", "phone": "7165550100", "route": "/healthz"})
    assert set(clean) == {"event", "route"}
    assert stats["dropped"] == 5


def test_number_like_values_are_redacted_even_in_allowed_fields():
    clean, stats = sanitize({"detail": "call 716-555-0100", "outcome": "card 4111 1111 1111 1111",
                             "reason_code": "x@example.com"})
    assert clean == {"detail": REDACTED, "outcome": REDACTED, "reason_code": REDACTED}
    assert stats["redacted"] == 3


def test_versions_and_timestamps_survive_but_are_shape_checked():
    clean, _ = sanitize({"policy_version": "policy-2026.11.2", "template_version": "2",
                         "policy_time": "2026-11-26T11:00:00-05:00", "ts": "2026-11-26T11:00:00.000-05:00"})
    assert clean["policy_version"] == "policy-2026.11.2" and clean["template_version"] == "2"
    assert clean["policy_time"].startswith("2026-11-26")
    bad, _ = sanitize({"template_version": "7165550100", "policy_time": "call me at 7165550100"})
    assert bad == {"template_version": REDACTED, "policy_time": REDACTED}


def test_caller_words_never_reach_the_log(h):
    secret = "my account number is 99887766 and my name is Pat Example"
    session = h.start()
    h.say(session, secret)
    blob = "\n".join(h.sink.lines)
    assert "99887766" not in blob and "Pat Example" not in blob and "account number" not in blob


def test_metric_labels_are_bounded():
    metrics = Metrics()
    metrics.http_requests.inc(route="/v1/sessions/ses_abc123def456", method="POST", status="200")
    metrics.handoffs.inc(reason_code="SOMETHING_NEW", queue_result="connected")
    text = metrics.render()
    assert "ses_abc123def456" not in text
    assert 'route="other"' in text and 'reason_code="other"' in text


def test_metrics_endpoint_and_health(h):
    status, body = h.call("GET", "/metrics")
    assert status == 200 and b"edgecall_http_requests_total" in body
    assert h.call("GET", "/healthz")[1]["speech_mode"] == "text_only"
    status, ready = h.call("GET", "/readyz")
    assert status == 200 and ready["ready"] is True


def test_every_event_is_from_the_runtime_schema(h):
    session = h.start()
    h.say(session, "why are two company names on my notice")
    h.simulate("fx_approved_lab", "schema-key-01")
    path = h.sink  # records already sanitized; write them out and run the verifier without date rules
    import tempfile, pathlib
    with tempfile.TemporaryDirectory() as tmp:
        out = pathlib.Path(tmp) / "x.jsonl"
        out.write_text("\n".join(path.lines) + "\n", encoding="utf-8")
        failures = verify(out, None, None, None)
    # the only acceptable failure here is the holiday/outbound coverage rules, which need a full week
    assert [f for f in failures if "holiday" not in f] == []


def test_verifier_catches_a_denied_job_that_dialed(tmp_path):
    lines = [
        {"ts": "2026-11-23T10:00:00.000-05:00", "seq": 1, "schema": "edgecall.event.v1", "event": "decision",
         "service": "edgecall", "synthetic": True, "timing": "simulated", "job_id": "job_aaaaaaaaaaaa",
         "decision": "deny", "reason_code": "HOLIDAY_HOLD", "policy_version": "p1", "request_id": "req_a"},
        {"ts": "2026-11-23T10:00:01.000-05:00", "seq": 2, "schema": "edgecall.event.v1", "event": "dial",
         "service": "edgecall", "synthetic": True, "timing": "simulated", "job_id": "job_aaaaaaaaaaaa",
         "outcome": "answered", "backend": "fake_dialer", "simulated": True, "request_id": "req_a"},
        {"ts": "2026-11-23T10:00:02.000-05:00", "seq": 3, "schema": "edgecall.event.v1", "event": "api",
         "service": "edgecall", "synthetic": True, "timing": "simulated", "request_id": "req_a",
         "route": "/v1/outbound/simulate", "method": "POST", "status": 200, "latency_ms": 1.0},
    ]
    path = tmp_path / "bad.jsonl"
    path.write_text("\n".join(json.dumps(l) for l in lines) + "\n")
    failures = verify(path, None, None, None)
    assert any("denied but emitted a dial event" in f for f in failures)
