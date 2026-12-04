# Generated demo traffic: not production data

`api-2026-11-20_to_2026-11-27.synthetic.jsonl` is **generated demo traffic**
for a fictional agency. Every record has `"synthetic": true` and
`"timing": "simulated"`. No real calls, callers or measurements are in it.

How it was made: `edgecall/logfixtures.py` builds the normal `Runtime` with a
seeded `SimulatedClock`, seeded IDs and an in-memory database, then drives the
real `App.handle()` through a scheduled week of scenarios. Every line comes from
the same event emitter, field allowlist and serializer the running service uses.
Stage latencies are seeded draws, not measurements (see `docs/benchmarks.md`).

```bash
python -m edgecall fixtures generate    # regenerate (byte-identical for the same seed)
python -m edgecall fixtures verify      # coverage, Thanksgiving volume, schema, routes, correlation, invariants
python -m edgecall fixtures summarize   # per-day counts, routes, reason codes, dispositions
python -m edgecall logs trace fixtures/logs/api-2026-11-20_to_2026-11-27.synthetic.jsonl <request|session|job id>
```

What's in it:

* Every date from 2026-11-20 to 2026-11-27, grouped by America/New_York, with timezone-aware timestamps.
* **Thursday 2026-11-26 (Thanksgiving)** is the busiest day, about 6x the median of the other seven. The
  extra volume is simulated inbound FAQ traffic, tightened health checks, handoffs, a handoff-queue
  saturation and recovery, and outbound previews held by the configured holiday policy.
  Spike records carry `"sim_load": "thanksgiving_spike"`.
* The approved outbound suite on 11/23–11/24 (`data/outbound_fixtures.json`), including a
  **simulated outbound success** (`fx_approved_lab`, 11/23 10:30) and its idempotent replay.
  The injected dialer timeout carries `"sim_fault": "upstream_timeout"`.
* A kill-switch drill on 11/25, and an inbound opt-out followed by a denied preview.
* Event types: `api`, `decision`, `stage`, `ops`, `dial`. No request bodies, transcripts, audio,
  names, numbers or account data. The verifier fails on any field outside the allowlist and on any redaction.
