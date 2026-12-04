"""The three-minute text demo.

Starts the real HTTP server on a loopback ephemeral port with a fresh demo
database and log file, then walks five scenes over HTTP:

  1. FAQ answer               "why are two company names on my notice"
  2. clarify -> handoff       "settlement" -> clarify -> "settle my account" -> person
  3. opt-out                  long sentence with "stop calling" -> suppressed,
                              and the very next outbound preview is denied
  4. allowed outbound call    fx_approved_lab through policy + fake dialer,
                              then a replay with the same idempotency key
  5. Thanksgiving hold        preview + simulate on 2026-11-26 -> HOLIDAY_HOLD

and finishes by tracing scene 2 in the JSONL log and showing its metrics.
No speech dependencies, no network beyond 127.0.0.1.
"""
from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request

from edgecall.config import load_config


def _http(base: str, method: str, path: str, payload=None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(base + path, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=10) as resp:
            body = resp.read()
            return resp.status, resp.headers.get("X-Request-Id"), body
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("X-Request-Id"), exc.read()


def run_demo(args) -> int:
    from edgecall.api import App
    from edgecall.logtools import trace
    from edgecall.runtime import Runtime
    from edgecall.server import make_server

    base_config = load_config(args.config)
    demo_dir = base_config.resolve("var/demo")
    demo_dir.mkdir(parents=True, exist_ok=True)
    db_path, log_path = demo_dir / "demo.sqlite3", demo_dir / "edgecall.jsonl"
    for path in (db_path, log_path, demo_dir / "demo.sqlite3-wal", demo_dir / "demo.sqlite3-shm"):
        path.unlink(missing_ok=True)
    config = load_config(args.config, {"service": {"db_path": str(db_path), "log_path": str(log_path)},
                                       "speech": {"asr_backend": "none", "tts_backend": "none"}})
    runtime = Runtime(config)
    server = make_server(App(runtime), "127.0.0.1", 0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    pace = args.pace

    def scene(title: str) -> None:
        if pace:
            time.sleep(pace)
        print(f"\n=== {title} " + "=" * max(0, 66 - len(title)))

    def say(session_id: str, text: str) -> dict:
        status, request_id, body = _http(base, "POST", f"/v1/sessions/{session_id}/turns", {"text": text})
        reply = json.loads(body)
        print(f'caller: "{text}"\n  bot: {reply["text"]}\n  -> {reply["outcome"]} / {reply["reason_code"]}'
              f'  intent={reply["intent"]}  templates={",".join(reply["templates"])}  request={request_id}')
        if reply["ended"]:
            print(f"  session ended: disposition={reply['disposition']}"
                  + (f"  handoff={reply['handoff']}" if reply["handoff"] else ""))
        return reply

    def start(contact_ref: str | None = None) -> str:
        payload = {"channel": "text", **({"contact_ref": contact_ref} if contact_ref else {})}
        status, request_id, body = _http(base, "POST", "/v1/sessions", payload)
        started = json.loads(body)
        print(f"[{started['session_id']}] bot: {started['text']}")
        return started["session_id"]

    try:
        print(f"edgecall demo on {base}  (speech={runtime.speech_mode}; fictional agency; synthetic contacts only)")
        status, _, body = _http(base, "GET", "/readyz")
        print(f"readyz {status}: {json.loads(body)['checks']}")

        scene("1. Routine FAQ, answered locally")
        faq_session = start()
        say(faq_session, "Hi, why are there two company names on my notice?")
        say(faq_session, "no thanks, that's all")

        scene("2. Ambiguous 'settlement': clarify once, then a clean handoff")
        handoff_session = start()
        say(handoff_session, "I'm calling about a settlement")
        say(handoff_session, "I want to settle my account with you")

        scene("3. Opt-out inside a longer sentence, then the next attempt")
        optout_session = start("ct_demo_16")
        say(optout_session, "I got your letter, but honestly I don't want you to call me anymore, ok?")
        status, _, body = _http(base, "POST", "/v1/outbound/preview",
                                {"contact_ref": "ct_demo_16", "at": "2026-11-25T10:00:00-05:00"})
        preview = json.loads(body)
        print(f"next outbound preview for ct_demo_16: allowed={preview['allowed']} reason={preview['reason_code']}")

        scene("4. Allowed simulated outbound call (fake dialer), then a replay")
        status, request_id, body = _http(base, "POST", "/v1/outbound/simulate",
                                         {"fixture_id": "fx_approved_lab", "idempotency_key": "demo-approved-0001"})
        job = json.loads(body)
        print(f"job {job['job_id']}: status={job['status']} reason={job['reason_code']} "
              f"checks={[(c['check_point'], c['allowed']) for c in job['checks']]}")
        for turn in job.get("turns", []):
            print(f"  bot templates={turn['bot']} {turn.get('outcome', '')} {turn.get('reason_code', '')}")
        status, _, body = _http(base, "POST", "/v1/outbound/simulate",
                                {"fixture_id": "fx_approved_lab", "idempotency_key": "demo-approved-0001"})
        replay = json.loads(body)
        print(f"replay with the same key: job={replay['job_id']} replayed={replay['replayed']} "
              f"fake calls placed so far={len(runtime.dialer.placed)}")

        scene("5. Thanksgiving: configured holiday hold")
        status, _, body = _http(base, "POST", "/v1/outbound/preview",
                                {"contact_ref": "ct_holiday_10", "at": "2026-11-26T11:00:00-05:00"})
        preview = json.loads(body)
        print(f"preview ct_holiday_10 @ {preview['recipient_local_time']}: allowed={preview['allowed']} "
              f"reasons={preview['reason_codes']}")
        status, _, body = _http(base, "POST", "/v1/outbound/simulate",
                                {"fixture_id": "fx_holiday_hold", "idempotency_key": "demo-holiday-0001"})
        job = json.loads(body)
        print(f"simulate fx_holiday_hold: status={job['status']} reason={job['reason_code']} "
              f"(no dial event; fake calls placed still {len(runtime.dialer.placed)})")

        scene("Trace scene 2 from intake to disposition")
        print(trace(log_path, handoff_session))

        scene("...and the metrics it moved")
        status, _, body = _http(base, "GET", "/metrics")
        wanted = ("edgecall_handoffs_total{", "edgecall_fallbacks_total{", "edgecall_suppressions_total{",
                  "edgecall_outbound_decisions_total{", "edgecall_fake_dials_total{",
                  'edgecall_http_request_duration_seconds_count{route="/v1/sessions/{id}/turns"}')
        for line in body.decode().splitlines():
            if line.startswith(wanted):
                print("  " + line)
        print(f"\nlog file: {log_path}\n  try: python -m edgecall logs trace {log_path} {optout_session}")
    finally:
        server.shutdown()
        server.server_close()
        runtime.close()
    return 0
