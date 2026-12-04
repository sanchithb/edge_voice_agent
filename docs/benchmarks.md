# Benchmarks, targets, and what still needs a Pi

Three kinds of number appear in this repo. They are never mixed:

| Kind | Where | Meaning |
|---|---|---|
| **Host measurement** | `bench/results/host-*.json` | Measured on a dev laptop. Says nothing about a Pi. |
| **Pi measurement** | `bench/results/pi-*.json` | **None yet.** Needs the run below. |
| **Target** | this page | A goal for the Pi run, not a result. |
| **Simulated timing** | the November log fixture (`timing: "simulated"`) | Seeded, made-up stage costs for demo traffic. Not a measurement of anything. |

## Host measurement (2026-12-04)

`bench/results/host-vosk-20261204-173421.json`, from
`python -m edgecall bench --asr vosk --variant all`

* Device: Windows 11 x86-64, AMD Family 23 Model 24 (8 logical CPUs), Python 3.14
* ASR: Vosk `vosk-model-small-en-us-0.15`, streaming, one active session. Response audio comes from the prompt cache (SAPI voice).
* Fixture: 54 test-split turns rendered with Windows SAPI (Zira voice), 231 s of audio per variant

| Variant | ASR after end of speech p50 / p95 | ASR compute per turn p50 / p95 | End of speech → first response audio p50 / p95 | RTF (aggregate) |
|---|---|---|---|---|
| clean | 36 / 90 ms | 1320 / 1705 ms | 39 / 99 ms | 0.31 |
| noisy (10 dB SNR) | 32 / 82 ms | 1378 / 1773 ms | 35 / 88 ms | 0.33 |
| telephony (8 kHz μ-law → 16 kHz) | 30 / 120 ms | 1517 / 3336 ms | 32 / 123 ms | 0.43 |

Cold start: 1.26 s total, of which 0.94 s is ASR model load. Peak RSS: 184 MB.
Average CPU: 0.94 cores busy over the run (one recognizer at a time). Response
cache: 100% hits. Thermal and throttle data: n/a on this host.

**How to read it.** Vosk is fed 20 ms frames *while the caller is talking*, so
after the endpoint only the final decode remains. That is the 30–40 ms median.
The per-turn compute (about 1.3 s) is hidden only while RTF stays below 1. On a
Pi the RTF will be higher, and if it passes 1 the decode falls behind speech
and the post-endpoint latency grows by the backlog. That is exactly what the
Pi run has to show.

An earlier version of the pipeline ran ASR *after* the endpoint (batch). On the
same host, end of speech → audio was about 1.7 s. Switching to streaming is the
single biggest latency change in this project.

**Accuracy on the same audio** (`edgecall eval --audio var/audio/transcripts-vosk-<variant>.json`, rules backend):

| Variant | Intent acc | Macro-F1 | Unexpected abstain | Safety misses |
|---|---|---|---|---|
| text (no ASR) | 0.889 | 0.928 | 0.111 | 1 (a wrong-party phrasing the rules don't cover) |
| clean audio | 0.852 | 0.906 | 0.148 | 1 (same) |
| noisy audio | 0.796 | 0.846 | 0.204 | 1 (same) |
| telephony audio | 0.741 | 0.835 | 0.241 | **3**: two opt-outs missed. "no more calls" came back as "no more called", and "cease all communication" as "the hell communication" |

The telephony opt-out misses are the most important finding here. Exact-phrase
safety rules are brittle under 8 kHz ASR errors. Next steps, before a pilot:
fuzzy and phonetic opt-out matching, an 8 kHz-trained or larger model, and a
policy rule that low-confidence turns mentioning "call(s)" route to a person
rather than to a clarify. These were **not** tuned in, because the misses are on
the held-out split.

## n-gram classifier vs rules (text, test split)

`python -m edgecall train-ngram && python -m edgecall eval --ngram artifacts/intent-ngram.json`

| Backend | Intent acc | Macro-F1 | Unexpected abstain | Artifact |
|---|---|---|---|---|
| rules | 0.889 | 0.928 | 0.111 | — |
| n-gram alone | 0.296 | 0.322 | 0.685 | 41 KiB JSON, 1495 features, 63 train turns |
| rules + n-gram (n-gram only when rules abstain) | 0.889 | 0.928 | 0.093 | same |

63 training sentences are far too few for the n-gram to stand alone. As a
fallback it removes one abstention but adds one wrong label
(`faq_owner_servicer → identity_theft`, a safe-direction error because it hands
off). **Left off by default** (`intent.ngram_model = ""`). Policy screening never
depends on it.

## Targets for the Pi 5 run (goals, not results)

| Metric | Target | Why |
|---|---|---|
| Cold start | < 10 s | A restart shouldn't take the box out of rotation for long |
| End of speech → first response audio, p95 | < 800 ms | Comfortable turn-taking on a phone line |
| ASR RTF (streaming) | < 0.7 sustained | Leaves headroom so the decode never falls behind speech |
| Peak RSS | < 600 MB | Room for the OS and a second model on 8 GB |
| Throttling during a 10-minute soak | `get_throttled=0x0` | Needs active cooling (the official Active Cooler) |

## Running it on a Raspberry Pi 5 (still to do)

```bash
# Raspberry Pi OS Bookworm 64-bit, Python 3.11
sudo apt install -y python3-venv espeak-ng
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[speech,bench,dev]"
python tools/fetch_models.py vosk-small            # ~40 MB, into models/
python tools/make_test_audio.py --engine espeak-ng  # (SAPI is Windows-only; voices differ from the host run)
python -m edgecall prompts build --engine espeak-ng
python -m edgecall bench --asr vosk --variant all   # writes bench/results/pi-vosk-*.json with temp + throttle flags
```

The Pi run renders test audio with a different engine (espeak-ng or Piper),
so **compare Pi and host latency on the same manifest**. Copy `var/audio`
from the host, or re-run both on Pi-rendered audio.

### Optional: whisper.cpp comparison

`--asr whispercpp` shells out to whisper.cpp's CLI (`whisper-cli`). It is a batch
backend, so its end-of-speech latency includes the whole decode **and** a model
load on every call. A resident `whisper-server` would be the fair production
comparison. It is not built here (no compiler toolchain on this host). On the Pi:

```bash
git clone https://github.com/ggml-org/whisper.cpp && cd whisper.cpp
cmake -B build && cmake --build build -j4 --config Release
./models/download-ggml-model.sh tiny.en-q5_1   # or base.en-q5_1
# then set speech.whisper_cli / whisper_model in config/local.toml
python -m edgecall --config config/local.toml bench --asr whispercpp --variant clean
```

## TTS engines and licenses (documented separately from the code)

| Engine | Code license | Voice license | Used here |
|---|---|---|---|
| **Piper** | The original `rhasspy/piper` is MIT. Development moved to `OHF-Voice/piper1-gpl`, which is GPL-3.0. Check which one you install. | **Per voice.** Each voice's `MODEL_CARD` names its training dataset and license. Some popular voices (e.g. `lessac`, trained on the Blizzard 2013 Lessac data) carry research or non-commercial dataset terms, even where re-hosts label them MIT. Pick a voice whose dataset license allows your use, and record it here before shipping audio. | Supported (`--engine piper`); **not run on this host** (the `piper-tts` wheel did not install on Python 3.14/Windows). |
| **espeak-ng** | GPL-3.0 (invoked as a separate binary) | Built-in formant voices | Supported; the zero-download Pi option |
| **Windows SAPI** (David, Zira) | OS component | Microsoft OS voices; generated audio is **not redistributed** (`var/` is git-ignored) | Used on the host to build the prompt cache and test audio |

Vosk (code Apache-2.0); `vosk-model-small-en-us-0.15` is listed under Apache-2.0
on the [official models page](https://alphacephei.com/vosk/models). Models are
downloaded by `tools/fetch_models.py` and never committed.
