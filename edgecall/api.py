"""HTTP routes, framework-free. `App.handle` is what the socket server calls, and
what the fixture generator calls directly, so both emit identical API events.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime

from edgecall.dialog import SessionLimit
from edgecall.outbound import OutboundError
from edgecall.telemetry import bind

MAX_BODY_BYTES = 2 * 1024 * 1024   # a 60 s 16 kHz mono WAV is ~1.9 MB
MAX_TEXT_CHARS = 500
REQUEST_ID = re.compile(r"^[A-Za-z0-9_\-]{6,40}$")


@dataclass
class Response:
    status: int
    body: bytes
    content_type: str = "application/json"
    headers: dict = field(default_factory=dict)
    log: dict = field(default_factory=dict)   # allowlisted fields for the api event


def json_response(status: int, payload: dict, **log) -> Response:
    return Response(status, json.dumps(payload, indent=None, sort_keys=True).encode("utf-8"), log=log)


def error(status: int, code: str) -> Response:
    return json_response(status, {"error": code}, outcome="error", reason_code=code.upper()[:40])


ROUTES = [
    ("POST", re.compile(r"^/v1/sessions$"), "/v1/sessions", "create_session"),
    ("GET", re.compile(r"^/v1/sessions/(?P<id>ses_[0-9a-f]{12})$"), "/v1/sessions/{id}", "get_session"),
    ("POST", re.compile(r"^/v1/sessions/(?P<id>ses_[0-9a-f]{12})/turns$"), "/v1/sessions/{id}/turns", "text_turn"),
    ("POST", re.compile(r"^/v1/sessions/(?P<id>ses_[0-9a-f]{12})/turns/audio$"), "/v1/sessions/{id}/turns/audio", "audio_turn"),
    ("POST", re.compile(r"^/v1/outbound/preview$"), "/v1/outbound/preview", "outbound_preview"),
    ("POST", re.compile(r"^/v1/outbound/simulate$"), "/v1/outbound/simulate", "outbound_simulate"),
    ("POST", re.compile(r"^/v1/admin/kill-switch$"), "/v1/admin/kill-switch", "kill_switch"),
    ("GET", re.compile(r"^/healthz$"), "/healthz", "healthz"),
    ("GET", re.compile(r"^/readyz$"), "/readyz", "readyz"),
    ("GET", re.compile(r"^/metrics$"), "/metrics", "metrics"),
]


class App:
    def __init__(self, runtime):
        self.rt = runtime

    def handle(self, method: str, path: str, headers: dict | None = None, body: bytes = b"",
               declared_length: int | None = None) -> Response:
        rt = self.rt
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        supplied = headers.get("x-request-id", "")
        request_id = supplied if REQUEST_ID.match(supplied) else rt.ids.new("req")
        path = path.split("?", 1)[0]
        route_template, handler, params, method_ok = "unmatched", None, {}, False
        for route_method, pattern, template, name in ROUTES:
            match = pattern.match(path)
            if match:
                route_template, params = template, match.groupdict()
                if route_method == method:
                    handler, method_ok = getattr(self, name), True
                    break
        start = rt.clock.monotonic()
        with bind(request_id=request_id):
            rt.clock.charge("http")
            if handler is None:
                response = error(405 if route_template != "unmatched" else 404,
                                 "method_not_allowed" if route_template != "unmatched" else "not_found")
            elif max(len(body), declared_length or 0) > MAX_BODY_BYTES:
                response = error(413, "body_too_large")
            else:
                try:
                    response = handler(params, headers, body)
                except _BadRequest as exc:
                    response = error(400, exc.code)
            latency = rt.clock.monotonic() - start
            rt.metrics.http_requests.inc(route=route_template, method=method, status=str(response.status))
            rt.metrics.http_latency.observe(latency, route=route_template)
            log = dict(response.log)
            rt.emitter.emit("api", route=route_template, method=method if method in ("GET", "POST") else "other",
                            status=response.status, latency_ms=latency * 1000.0, **log)
        response.headers["X-Request-Id"] = request_id
        return response

    # ----------------------------------------------------------- helpers --
    @staticmethod
    def _json(body: bytes) -> dict:
        if not body:
            return {}
        try:
            data = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise _BadRequest("invalid_json") from None
        if not isinstance(data, dict):
            raise _BadRequest("invalid_json")
        return data

    def _session(self, params):
        session = self.rt.dialog.get(params["id"])
        return session

    # ------------------------------------------------------------ routes --
    def create_session(self, params, headers, body) -> Response:
        data = self._json(body)
        channel = data.get("channel", "text")
        if channel not in ("text", "audio"):
            raise _BadRequest("invalid_channel")
        contact_id = data.get("contact_ref")
        if contact_id is not None and (not isinstance(contact_id, str) or not re.match(r"^ct_[a-z0-9_]{1,40}$", contact_id)):
            raise _BadRequest("invalid_contact_ref")
        if channel == "audio" and not (self.rt.speech and self.rt.speech.asr_ready):
            return error(501, "speech_disabled")
        try:
            session, reply = self.rt.dialog.start(channel, contact_id)
        except SessionLimit:
            self.rt.metrics.queue_saturation.inc(queue="audio_sessions")
            return error(503, "session_table_full")
        payload = {"session_id": session.session_id, "state": session.state, "speech_mode": self.rt.speech_mode,
                   "automated_assistant": True, **reply}
        return json_response(201, payload, session_id=session.session_id, outcome="greet", channel=channel)

    def get_session(self, params, headers, body) -> Response:
        session = self._session(params)
        if session is None:
            return error(404, "unknown_session")
        return json_response(200, session.public(), session_id=session.session_id, outcome=session.state)

    def text_turn(self, params, headers, body) -> Response:
        session = self._session(params)
        if session is None:
            return error(404, "unknown_session")
        if session.ended:
            return json_response(409, {"error": "session_ended", "disposition": session.disposition},
                                 session_id=session.session_id, outcome="error", reason_code="SESSION_ENDED")
        data = self._json(body)
        text = data.get("text", "")
        if not isinstance(text, str) or len(text) > MAX_TEXT_CHARS:
            raise _BadRequest("invalid_text")
        with bind(session_id=session.session_id):
            reply = self.rt.dialog.turn(session, text)
        return json_response(200, {"session_id": session.session_id, **reply}, session_id=session.session_id,
                             outcome=reply["outcome"], reason_code=reply["reason_code"])

    def audio_turn(self, params, headers, body) -> Response:
        rt = self.rt
        if not (rt.speech and rt.speech.asr_ready):
            return error(501, "speech_disabled")
        session = self._session(params)
        if session is None:
            return error(404, "unknown_session")
        if session.ended:
            return error(409, "session_ended")
        content_type = headers.get("content-type", "")
        if not content_type.startswith(("audio/wav", "audio/x-wav", "audio/wave")):
            return error(415, "expected_audio_wav")
        with bind(session_id=session.session_id):
            outcome = rt.speech.handle_wav_turn(session, body)
        if outcome.busy:
            return json_response(503, {"error": "busy", "text": outcome.text, "templates": outcome.templates},
                                 session_id=session.session_id, outcome="busy", reason_code="AUDIO_BUSY")
        if outcome.error:
            return error(400, outcome.error)
        response = Response(200, outcome.wav_bytes, "audio/wav", log={
            "session_id": session.session_id, "outcome": outcome.reply.get("outcome") if outcome.reply else "no_speech",
            "reason_code": outcome.reply.get("reason_code") if outcome.reply else "NO_INPUT_REPROMPT"})
        response.headers.update({"X-Edgecall-Outcome": response.log["outcome"],
                                 "X-Edgecall-Templates": ",".join(outcome.templates),
                                 "X-Edgecall-Speech-Mode": rt.speech_mode})
        return response

    def outbound_preview(self, params, headers, body) -> Response:
        data = self._json(body)
        contact_id = data.get("contact_ref")
        if not isinstance(contact_id, str):
            raise _BadRequest("contact_ref_required")
        at = None
        if data.get("at"):
            try:
                at = datetime.fromisoformat(data["at"])
            except (TypeError, ValueError):
                raise _BadRequest("invalid_at") from None
            if at.tzinfo is None:
                raise _BadRequest("at_needs_timezone")
        result = self.rt.outbound.preview(contact_id, data.get("debt_ref"), at)
        status = 404 if result["reason_code"] == "UNKNOWN_CONTACT" else 200
        return json_response(status, result, outcome="allow" if result["allowed"] else "deny",
                             reason_code=result["reason_code"], contact_ref=contact_id)

    def outbound_simulate(self, params, headers, body) -> Response:
        data = self._json(body)
        fixture_id = data.get("fixture_id")
        key = data.get("idempotency_key") or headers.get("idempotency-key")
        if not isinstance(fixture_id, str) or not isinstance(key, str):
            raise _BadRequest("fixture_id_and_idempotency_key_required")
        try:
            result = self.rt.outbound.simulate(fixture_id, key)
        except OutboundError as exc:
            return error(exc.status, exc.code)
        return json_response(200, result, job_id=result.get("job_id"), fixture_id=fixture_id,
                             outcome=result.get("status"), reason_code=result.get("reason_code"),
                             replayed=bool(result.get("replayed")))

    def kill_switch(self, params, headers, body) -> Response:
        data = self._json(body)
        if not isinstance(data.get("engaged"), bool):
            raise _BadRequest("engaged_boolean_required")
        result = self.rt.outbound.set_kill_switch(data["engaged"])
        return json_response(200, result, outcome=result["kill_switch"])

    def healthz(self, params, headers, body) -> Response:
        return json_response(200, self.rt.health(), outcome="ok")

    def readyz(self, params, headers, body) -> Response:
        ok, checks = self.rt.ready()
        return json_response(200 if ok else 503, {"ready": ok, "checks": checks},
                             outcome="ready" if ok else "not_ready", reason_code="OK" if ok else "NOT_READY")

    def metrics(self, params, headers, body) -> Response:
        return Response(200, self.rt.metrics.render().encode("utf-8"), "text/plain; version=0.0.4",
                        log={"outcome": "ok"})


class _BadRequest(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code
