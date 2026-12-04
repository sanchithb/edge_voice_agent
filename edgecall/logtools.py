"""Read telemetry JSONL: verify fixtures, summarize them, trace one ID."""
from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from edgecall.metrics import ROUTES
from edgecall.reasons import ALL_REASONS
from edgecall.telemetry import (ALLOWED_FIELDS, BASE_FIELDS, EVENT_TYPES, REDACTED, REQUIRED_FIELDS, SCHEMA_VERSION,
                                read_jsonl)

NY = ZoneInfo("America/New_York")

ROUTE_STATUSES = {
    "/v1/sessions": {201, 400, 413, 501, 503},
    "/v1/sessions/{id}": {200, 404},
    "/v1/sessions/{id}/turns": {200, 400, 404, 409, 413},
    "/v1/sessions/{id}/turns/audio": {200, 400, 404, 409, 413, 415, 501, 503},
    "/v1/outbound/preview": {200, 400, 404, 413},
    "/v1/outbound/simulate": {200, 400, 404, 409, 413},
    "/v1/admin/kill-switch": {200, 400, 413},
    "/healthz": {200}, "/readyz": {200, 503}, "/metrics": {200},
    "unmatched": {404, 405},
}
API_ERROR_CODES = {"INVALID_JSON", "UNKNOWN_SESSION", "SESSION_ENDED", "NOT_FOUND", "METHOD_NOT_ALLOWED",
                   "BODY_TOO_LARGE", "SPEECH_DISABLED", "UNKNOWN_FIXTURE", "INVALID_IDEMPOTENCY_KEY",
                   "IDEMPOTENCY_KEY_REUSED_FOR_OTHER_FIXTURE", "INVALID_TEXT", "INVALID_CHANNEL",
                   "INVALID_CONTACT_REF", "SESSION_TABLE_FULL", "CONTACT_REF_REQUIRED", "INVALID_AT",
                   "AT_NEEDS_TIMEZONE", "FIXTURE_ID_AND_IDEMPOTENCY_KEY_REQUIRED", "ENGAGED_BOOLEAN_REQUIRED",
                   "EXPECTED_AUDIO_WAV", "BUSY"}


def local_day(record: dict) -> date:
    return datetime.fromisoformat(record["ts"]).astimezone(NY).date()


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100.0 * (len(ordered) - 1))))
    return ordered[index]


# ------------------------------------------------------------------ verify --
def verify(path: Path, first: date | None = date(2026, 11, 20), last: date | None = date(2026, 11, 27),
           busiest: date | None = date(2026, 11, 26), busiest_factor: float = 3.0) -> list[str]:
    """Return a list of failures; empty means the fixture is valid."""
    records = read_jsonl(path)
    failures: list[str] = []

    def fail(message: str) -> None:
        if len(failures) < 50:
            failures.append(message)

    if not records:
        return ["file is empty"]
    seen_requests, previous_ts, previous_seq = set(), None, 0
    for index, record in enumerate(records, 1):
        where = f"line {index}"
        extra = set(record) - ALLOWED_FIELDS
        if extra:
            fail(f"{where}: fields outside the allowlist {sorted(extra)}")
        for name in BASE_FIELDS:
            if name not in record:
                fail(f"{where}: missing base field {name}")
        if record.get("schema") != SCHEMA_VERSION:
            fail(f"{where}: schema {record.get('schema')!r}")
        if record.get("synthetic") is not True:
            fail(f"{where}: synthetic is not true")
        if record.get("event") not in EVENT_TYPES:
            fail(f"{where}: unknown event {record.get('event')!r}")
            continue
        for name in REQUIRED_FIELDS[record["event"]]:
            if name not in record:
                fail(f"{where}: {record['event']} event missing {name}")
        try:
            ts = datetime.fromisoformat(record["ts"])
        except (KeyError, ValueError):
            fail(f"{where}: bad ts")
            continue
        if ts.tzinfo is None:
            fail(f"{where}: ts is not timezone-aware")
        if previous_ts and ts < previous_ts:
            fail(f"{where}: ts goes backwards")
        if record.get("seq", 0) <= previous_seq:
            fail(f"{where}: seq not increasing")
        previous_ts, previous_seq = ts, record.get("seq", 0)
        if record["event"] == "api":
            route = record.get("route")
            if route not in ROUTES:
                fail(f"{where}: unknown route {route!r}")
            elif record.get("status") not in ROUTE_STATUSES[route]:
                fail(f"{where}: status {record.get('status')} not valid for {route}")
            seen_requests.add(record.get("request_id"))
        reason = record.get("reason_code")
        if reason and reason not in ALL_REASONS and reason not in API_ERROR_CODES:
            fail(f"{where}: unknown reason_code {reason!r}")
        if REDACTED in record.values():
            # Generated traffic contains nothing sensitive, so any redaction is a serializer bug.
            fail(f"{where}: unexpected redaction in {[k for k, v in record.items() if v == REDACTED]}")
        if record.get("sim_fault") and record.get("simulated") is not True:
            fail(f"{where}: sim_fault without simulated=true")
        if record.get("sim_load") and record.get("simulated") is not True:
            fail(f"{where}: sim_load without simulated=true")
        if record.get("timing") == "simulated" and "latency_ms" in record and record["latency_ms"] < 0:
            fail(f"{where}: negative latency")
        if record["event"] == "decision" and record.get("template_id") and not record.get("template_version"):
            fail(f"{where}: decision with template_id but no template_version")

    # correlation: every event tied to a request has that request's api event
    for index, record in enumerate(records, 1):
        if record.get("request_id") and record["request_id"] not in seen_requests:
            fail(f"line {index}: request_id {record['request_id']} has no api event")
    greeted = {r["session_id"] for r in records if r.get("decision") == "greet"}
    for index, record in enumerate(records, 1):
        if record["event"] == "decision" and record.get("session_id") and record["session_id"] not in greeted:
            fail(f"line {index}: session {record['session_id']} has no greeting decision")

    # the outbound invariant: a denied job never reaches the (fake) dialer
    denied_jobs = {r["job_id"] for r in records if r.get("job_id") and r.get("decision") == "deny"}
    dispatch_allowed = {r["job_id"] for r in records
                        if r.get("job_id") and r.get("decision") == "allow" and r.get("check_point") == "dispatch"}
    dial_counts = Counter(r["job_id"] for r in records if r["event"] == "dial")
    for job_id, count in dial_counts.items():
        if job_id in denied_jobs:
            fail(f"job {job_id}: denied but emitted a dial event")
        if job_id not in dispatch_allowed:
            fail(f"job {job_id}: dial event without an allow decision at dispatch")
        if count > 1:
            fail(f"job {job_id}: {count} dial events (idempotency broken)")

    # date coverage and the Thanksgiving volume rule
    per_day = Counter(local_day(r) for r in records)
    if first and last:
        day = first
        while day <= last:
            if per_day.get(day, 0) == 0:
                fail(f"no records on {day}")
            day += timedelta(days=1)
        outside = [d for d in per_day if d < first or d > last]
        if outside:
            fail(f"records outside the range: {sorted(outside)}")
    if busiest:
        others = [count for day, count in per_day.items() if day != busiest]
        top = per_day.get(busiest, 0)
        if others and top <= max(others):
            fail(f"{busiest} is not the busiest day ({top} vs {max(others)})")
        if others and top < busiest_factor * statistics.median(others):
            fail(f"{busiest} has {top} records, below {busiest_factor}x the median {statistics.median(others)}")
    if not any(r["event"] == "dial" and r.get("outcome") == "answered" for r in records):
        fail("no simulated outbound success (answered dial) in the fixture")
    if not any(r.get("reason_code") == "HOLIDAY_HOLD" and local_day(r) == busiest for r in records if busiest):
        fail("no holiday-held outbound preview on the holiday")
    return failures


# --------------------------------------------------------------- summarize --
def summarize(path: Path) -> str:
    records = read_jsonl(path)
    lines = [f"{path.name}: {len(records)} records "
             f"(synthetic={all(r.get('synthetic') for r in records)}, "
             f"timing={sorted({r.get('timing') for r in records})})", ""]
    per_day = Counter(local_day(r) for r in records)
    peak = max(per_day.values())
    lines.append("records per day (America/New_York)")
    for day in sorted(per_day):
        bar = "#" * max(1, round(40 * per_day[day] / peak))
        lines.append(f"  {day} {day.strftime('%a')} {per_day[day]:5d} {bar}")
    lines.append("")
    lines.append("events: " + ", ".join(f"{k}={v}" for k, v in sorted(Counter(r['event'] for r in records).items())))
    api = [r for r in records if r["event"] == "api"]
    lines.append("")
    lines.append("api routes                         count  p50 ms  p95 ms  statuses")
    by_route = defaultdict(list)
    for record in api:
        by_route[record["route"]].append(record)
    for route in sorted(by_route):
        rows = by_route[route]
        latencies = [r["latency_ms"] for r in rows]
        statuses = Counter(r["status"] for r in rows)
        lines.append(f"  {route:32s} {len(rows):5d} {percentile(latencies, 50):7.2f} {percentile(latencies, 95):7.2f}  "
                     + " ".join(f"{s}:{c}" for s, c in sorted(statuses.items())))
    decisions = [r for r in records if r["event"] == "decision" and r.get("decision") not in ("greet", "disposition")]
    lines.append("")
    lines.append("decisions (reason codes)")
    for (decision, reason), count in Counter((r["decision"], r["reason_code"]) for r in decisions).most_common():
        lines.append(f"  {decision:9s} {reason:28s} {count}")
    dispositions = Counter(r["disposition"] for r in records if r.get("decision") == "disposition")
    lines.append("")
    lines.append("session dispositions: " + ", ".join(f"{k}={v}" for k, v in dispositions.most_common()))
    lines.append("dial events: " + ", ".join(f"{k}={v}" for k, v in
                                             Counter(r["outcome"] for r in records if r["event"] == "dial").items()))
    ops = [f"{r['ts'][:16]} {r['component']}:{r['outcome']}" for r in records if r["event"] == "ops"]
    lines.append("ops events: " + "; ".join(ops[:12]) + (" ..." if len(ops) > 12 else ""))
    marked = Counter(r.get("sim_load") or r.get("sim_fault") or f"{r.get('backend', 'simulated')}:{r['event']}"
                     for r in records if r.get("simulated"))
    lines.append("simulation markers: " + ", ".join(f"{k}={v}" for k, v in marked.items()))
    return "\n".join(lines)


# ------------------------------------------------------------------- trace --
def trace(path: Path, target: str) -> str:
    records = read_jsonl(path)
    keys = ("request_id", "session_id", "job_id")
    related = {target}
    # A session or job pulls in the requests that touched it, and vice versa.
    for _ in range(2):
        for record in records:
            ids = {record.get(k) for k in keys} - {None}
            if ids & related:
                related |= ids
    hits = [r for r in records if ({r.get(k) for k in keys} - {None}) & related]
    if not hits:
        return f"no records for {target}"
    out = [f"trace {target}: {len(hits)} records"]
    shown = ("route", "status", "stage", "backend", "decision", "check_point", "policy_time", "intent", "confidence", "outcome",
             "reason_code", "template_id", "template_version", "policy_version", "disposition", "queue_depth",
             "latency_ms", "sim_fault", "sim_load")
    for record in hits:
        ident = record.get("job_id") or record.get("session_id") or ""
        details = " ".join(f"{k}={record[k]}" for k in shown if k in record)
        out.append(f"  {record['ts'][11:23]} #{record['seq']:<5d} {record['event']:8s} "
                   f"{record.get('request_id', '-'):16s} {ident:17s} {details}")
    return "\n".join(out)
