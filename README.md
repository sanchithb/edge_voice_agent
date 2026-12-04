# edgecall

A small edge voice agent for a debt-collection contact center, sized for a
Raspberry Pi 5 (8 GB, 64-bit Raspberry Pi OS). It answers routine consumer
questions locally, hands sensitive situations to a person with a reason code,
and leaves structured telemetry you can trace from intake to disposition.

> **Independent demo.** This is not affiliated with or endorsed by Vaspian or any company named in
> `docs/agency-notes.md`. The agency in every call, prompt and fixture
> ("Larkspur Recovery Services") is fictional. All contacts are synthetic. Nothing
> here dials a phone. Vaspian's public call-analytics and outbound contact-center
> products are context for *where* this could plug in; that integration is a proposal
> (`docs/pbx-integration.md`).

The question this repo tries to let you judge: **can this little box handle the
routine turn, give a person a clean handoff when needed, and leave enough evidence
to explain both?**

## Status

| | Status |
|---|---|
| Text pipeline: safety screen → rules intent → policy → versioned templates | **implemented** |
| Inbound state machine: FAQ, clarify once, handoff, suppress, end | **implemented** |
| Opt-out and wrong-party suppression, persisted and enforced on the next attempt | **implemented** (SQLite) |
| Outbound policy (consent, suppression, recipient tz, hours, holiday hold, frequency, recent conversation, duplicate, kill switch), rechecked at dispatch, idempotent | **implemented** |
| Dialer | **simulated** (in-process fake: answered, voicemail, no answer, timeout) |
| Human agents / transfer | **simulated** queue (agents, waiting slots, handle time, overflow) |
| Telemetry: one emitter and allowlist for logs, fixtures and the demo; Prometheus metrics with bounded labels | **implemented** |
| WAV in → energy VAD → streaming Vosk ASR → same dialog → cached prompt WAV out | **implemented**, measured on a laptop host |
| whisper.cpp ASR backend | implemented as a subprocess adapter; **not run** (not built on this host) |
| Piper / espeak-ng TTS | implemented adapters; **not run here** (the host used Windows SAPI to build the cache) |
| Raspberry Pi measurements | **planned**: see [What still needs a Pi](#what-still-needs-a-pi-or-a-telephony-lab) |
| Live SIP media, origination, transfer | **planned**: interface and sequence only |

## Quick start: text demo, no downloads

Python 3.11+ and nothing else (Windows also pulls in `tzdata` for time zones).

```bash
python -m venv .venv && . .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -e .
python -m edgecall demo
```

That starts the real HTTP server on `127.0.0.1` (ephemeral port) with a fresh
database and log, then plays five scenes over HTTP:

1. **FAQ:** "why are there two company names on my notice?" → `faq.owner_vs_servicer@2`, then goodbye → `resolved_faq`
2. **Clarify → handoff:** "I'm calling about a settlement" → clarify which meaning → "settle my account with you" → `SETTLEMENT_REQUEST`, connected to a (simulated) person
3. **Opt-out:** "I got your letter, but honestly I don't want you to call me anymore, ok?" → suppressed; the very next outbound preview for that contact → `SUPPRESSED_OPT_OUT`
4. **Allowed outbound call:** `fx_approved_lab` passes policy at queue and dispatch, the fake dialer answers, right party → transfer. A replay with the same idempotency key returns the same job, and still only one fake call is placed.
5. **Thanksgiving hold:** preview and simulate on 2026-11-26 → `HOLIDAY_HOLD`, with no dial event

It finishes by tracing scene 2 in the JSONL log and printing the metric lines it
moved. `--pace 3` slows it down for a live walkthrough.

Other ways in:

```bash
python -m edgecall serve                  # API on http://127.0.0.1:8088, logs to var/logs/edgecall.jsonl
python -m edgecall chat                   # type to it (in-process; --url http://127.0.0.1:8088 for the server)
python -m edgecall outbound preview ct_pacific_06 --at 2026-11-23T10:00:00-05:00   # OUTSIDE_CONTACT_HOURS (07:00 PT)
python -m edgecall outbound simulate fx_wrong_party --key try-0001                  # suppress, then next attempt denied
python -m edgecall outbound kill-switch on
```

## Follow one call by ID

Every API response carries `X-Request-Id`, and every event carries the request,
session or job ID it belongs to. From the November fixture, the approved outbound
call on Monday 11/23:

```text
$ python -m edgecall logs trace fixtures/logs/api-2026-11-20_to_2026-11-27.synthetic.jsonl job_77f947e1a213
trace job_77f947e1a213: 18 records
  10:30:00.001 #789  decision req_7879fe240b73 job_77f947e1a213  decision=allow check_point=queue reason_code=ALLOWED policy_version=policy-2026.11.2
  10:30:00.001 #791  decision req_7879fe240b73 job_77f947e1a213  decision=allow check_point=dispatch reason_code=ALLOWED
  10:30:01.990 #792  stage    req_7879fe240b73 job_77f947e1a213  stage=dial backend=fake_dialer latency_ms=1988.059
  10:30:01.990 #793  dial     req_7879fe240b73 job_77f947e1a213  backend=fake_dialer outcome=answered
  10:30:01.990 #794  decision req_7879fe240b73 job_77f947e1a213  decision=greet template_id=greeting.outbound template_version=2
  10:30:01.991 #797  decision req_7879fe240b73 job_77f947e1a213  decision=answer intent=affirm template_id=outbound.offer_person
  10:30:01.992 #800  stage    req_7879fe240b73 job_77f947e1a213  stage=handoff_queue backend=sim_queue outcome=connected queue_depth=0
  10:30:01.992 #801  decision req_7879fe240b73 job_77f947e1a213  decision=handoff reason_code=RIGHT_PARTY_TRANSFER template_id=handoff.general
  10:30:01.992 #802  decision req_7879fe240b73 job_77f947e1a213  decision=disposition disposition=handoff_connected
  10:30:01.992 #803  api      req_7879fe240b73 job_77f947e1a213  route=/v1/outbound/simulate status=200 outcome=completed
  10:33:00.000 #805  decision req_46b36da76911 job_77f947e1a213  decision=replay reason_code=IDEMPOTENT_REPLAY
```
(abridged; latencies in the fixture are simulated)

The same request shows up in `/metrics` as
`edgecall_outbound_decisions_total{decision="allow",reason_code="ALLOWED",check_point="dispatch"}`,
`edgecall_fake_dials_total{outcome="answered"}` and
`edgecall_handoffs_total{reason_code="RIGHT_PARTY_TRANSFER",queue_result="connected"}`.
Metric labels are closed sets, so IDs and timestamps live only in logs.

## API

| Route | Behavior |
|---|---|
| `POST /v1/sessions` | Start a synthetic inbound session (`{"channel":"text","contact_ref":"ct_demo_16"}`). The greeting discloses the automated assistant. |
| `POST /v1/sessions/{id}/turns` | `{"text": "..."}` through the same screen/intent/policy path the audio adapter uses |
| `POST /v1/sessions/{id}/turns/audio` | `audio/wav` body (16 kHz PCM or 8 kHz μ-law) → `audio/wav` reply. `503 busy` when the single audio slot is taken. `501` in text mode. |
| `GET /v1/sessions/{id}` | State, disposition, handoff packet (reason code and counts, never the transcript) |
| `POST /v1/outbound/preview` | `{"contact_ref", "at"?}` → allowed plus every reason code and the recipient's local time |
| `POST /v1/outbound/simulate` | `{"fixture_id", "idempotency_key"}` → policy at queue, policy at dispatch, fake dialer, dialog |
| `POST /v1/admin/kill-switch` | `{"engaged": true}`. Stops all outbound at the next check, including jobs between queue and dispatch. |
| `GET /healthz` / `GET /readyz` | Process alive vs. backends ready (store, templates, speech model, queue, kill switch) |
| `GET /metrics` | Prometheus text: request and stage latency histograms, ASR/TTS latency, cache hits, queue saturation, fallbacks, handoffs, timeouts, outbound denials |

The server binds loopback only unless you pass `--allow-non-loopback`.

## Speech path (offline WAV in → WAV out)

```
PCM 16 kHz mono ─► 20 ms frames ─► bounded queue ─► energy VAD (240 ms pre-roll, 640 ms endpoint, 8 s cap)
   ▲ 8 kHz μ-law decoded + resampled here           │ frames streamed into Vosk while the caller talks
   │ (audio/pcm.py: decode_telephony)               ▼
                                        final decode at endpoint ─► screen ─► intent ─► policy ─► cached prompt WAV
```

```bash
pip install -e ".[speech,bench]"
python tools/fetch_models.py vosk-small                         # 40 MB into models/ (git-ignored)
python tools/make_test_audio.py --engine sapi                   # Windows; use --engine espeak-ng on the Pi
python -m edgecall prompts build --engine sapi --voice "Microsoft David Desktop"   # or espeak-ng / piper
python -m edgecall wav var/audio/clean/turn_owner_b_0.wav var/audio/telephony/turn_optout_c_0.wav
python -m edgecall bench --asr vosk --variant all               # writes bench/results/<host|pi>-vosk-*.json
python -m edgecall eval --audio var/audio/transcripts-vosk-telephony.json
```

Text mode needs none of this. `/healthz` reports `speech_mode=text_only`, and the
`edgecall_speech_backend_info` metric shows `asr="none"`. There is no mock
recognizer: the audio route returns `501` without a real model.

## Results so far (laptop host, not a Pi)

From `docs/benchmarks.md`, measured on an x86-64 Windows laptop with Vosk small
and 54 synthetic test utterances:

* End of speech → first response audio: **p50 39 ms, p95 99 ms** (clean); p95 123 ms on 8 kHz telephony audio. Streaming is what makes this possible: the earlier batch-after-endpoint version took about 1.7 s.
* ASR real-time factor 0.31 (clean) to 0.43 (telephony); cold start 1.3 s; peak RSS 184 MB.
* Intent on held-out text: accuracy 0.889, macro-F1 0.928. On telephony ASR transcripts: 0.741 / 0.835.
* **Open safety finding:** on telephony audio, 2 of the held-out opt-outs were missed because ASR garbled the phrase ("no more called", "the hell communication"). Rules were not tuned on the test split to hide this. Fuzzy opt-out matching is the first thing to build before any pilot.

These are host numbers and a 136-turn synthetic set: a regression check, not an
accuracy claim.

## Evaluation, fixtures, tests

```bash
python -m edgecall eval                         # test split: accuracy, macro-F1, abstention, per-scenario safety misses
python -m edgecall train-ngram && python -m edgecall eval --ngram artifacts/intent-ngram.json   # optional comparison
python -m edgecall fixtures generate            # regenerate the November log fixture (deterministic)
python -m edgecall fixtures verify              # dates, Thanksgiving volume, schema, routes/statuses, correlation, denied-never-dial
python -m edgecall fixtures summarize
pip install -e ".[dev]" && python -m pytest -q  # 65 tests
```

## Raspberry Pi OS setup

```bash
# Raspberry Pi OS Bookworm 64-bit (Python 3.11), Pi 5 8 GB, active cooler recommended
sudo apt update && sudo apt install -y python3-venv git espeak-ng
git clone https://github.com/sanchithb/edge_voice_agent.git && cd edge_voice_agent
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[speech,bench,dev]"         # vosk publishes aarch64 wheels
python -m edgecall demo                      # text demo first
python tools/fetch_models.py vosk-small
python -m edgecall prompts build --engine espeak-ng
python -m edgecall serve --asr vosk --tts cache
```

Copy `config/demo.toml` to `config/local.toml` to change thresholds, contact
hours, holidays or queue sizes, then pass `--config config/local.toml`.

## What still needs a Pi or a telephony lab

* **Pi run of `edgecall bench`**: cold start, ASR p50/p95, end of speech → audio, RTF, RSS, CPU, plus SoC temperature and `vcgencmd get_throttled`. The code captures these when `/proc/device-tree/model` says Raspberry Pi. Targets are in `docs/benchmarks.md`.
* **whisper.cpp tiny.en / base.en comparison**: build on the Pi, then `bench --asr whispercpp`.
* **Piper voice**: pick one whose dataset license fits, record it in `docs/benchmarks.md`, rebuild the prompt cache.
* **A 10-minute soak** with concurrent audio requests, to watch busy outcomes and throttling.
* **SIP media, origination and transfer** against a lab PBX (`docs/pbx-integration.md`). Answering-machine detection, recording and per-state rules are all open (`docs/telephony.md`).

## Repo map

```
edgecall/    policy.py (safety screen, inbound table, outbound checks) · intents.py (rules) · dialog.py (state machine)
             outbound.py + dialer.py (simulator, fake dialer) · telemetry.py + metrics.py · api.py + server.py
             audio/ (pcm, vad, asr, tts, pipeline) · logfixtures.py + logtools.py · evaluate.py + ngram.py · bench.py
data/        templates.json (versioned, sourced) · contacts.json · outbound_fixtures.json · dialogue/turns.jsonl
docs/        agency-notes.md · telephony.md · data.md · pbx-integration.md · benchmarks.md
fixtures/    logs/api-2026-11-20_to_2026-11-27.synthetic.jsonl (generated demo traffic)
tools/       author_turns.py · make_test_audio.py · fetch_models.py
scratch/     bench_scratch.py (throwaway)
```

MIT licensed.
