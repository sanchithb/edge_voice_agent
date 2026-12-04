"""Render the dialogue set to WAV for ASR spot checks and the benchmark.

Output (git-ignored, regenerate any time):
  var/audio/clean/<turn id>.wav       16 kHz mono PCM, synthetic voice
  var/audio/noisy/<turn id>.wav       same + seeded noise at 10 dB SNR
  var/audio/telephony/<turn id>.wav   8 kHz G.711 mu-law (decoded by the pipeline)
  var/audio/manifest.json             ids, text, voice, engine, variants

Engines: sapi (Windows host), espeak-ng or piper (Pi). This is synthetic
speech; it is a clean proxy for callers and says nothing about accents,
crosstalk or real phone lines. Usage:
  python tools/make_test_audio.py --engine sapi --split test
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
from array import array
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from edgecall.audio.pcm import resample, silence, write_mulaw_wav, write_wav  # noqa: E402
from edgecall.audio.tts import EspeakTts, PiperTts, SapiTts  # noqa: E402
from edgecall.config import load_config  # noqa: E402
from edgecall.evaluate import load_turns  # noqa: E402

SAPI_VOICES = {"david": "Microsoft David Desktop", "zira": "Microsoft Zira Desktop"}


def add_noise(samples: array, snr_db: float, rng: random.Random) -> array:
    signal_power = sum(s * s for s in samples) / max(1, len(samples))
    noise_power = signal_power / (10 ** (snr_db / 10.0)) if signal_power else 30.0 ** 2
    scale = math.sqrt(noise_power)
    out, brown = array("h"), 0.0
    for sample in samples:
        # Mix of white and brown noise: hiss plus a low rumble, like a room on speaker.
        brown = 0.97 * brown + rng.gauss(0.0, 1.0)
        noise = 0.6 * rng.gauss(0.0, 1.0) + 0.4 * brown / 6.0
        out.append(max(-32768, min(32767, int(sample + noise * scale))))
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--engine", default="sapi", choices=["sapi", "espeak-ng", "piper"])
    parser.add_argument("--split", default="test", choices=["train", "test", "all"])
    parser.add_argument("--out", default=str(ROOT / "var" / "audio"))
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    out = Path(args.out)
    for variant in ("clean", "noisy", "telephony"):
        (out / variant).mkdir(parents=True, exist_ok=True)
    engines = {}
    items = []
    for row in load_turns():
        if args.split != "all" and row["split"] != args.split:
            continue
        lead, tail = silence(400), silence(900)
        if row["text"].strip():
            if args.engine == "sapi":
                engine = engines.setdefault(row["voice"], SapiTts(SAPI_VOICES[row["voice"]]))
            elif args.engine == "piper":
                config = load_config()
                engine = engines.setdefault("piper", PiperTts(config.speech.piper_bin, config.resolve(config.speech.piper_voice)))
            else:
                engine = engines.setdefault("espeak", EspeakTts())
            speech = engine.render(row["text"].replace("[noise]", "").replace("[crosstalk]", ""))
        else:
            speech = silence(1500)
        clean = array("h", lead)
        clean.extend(speech)
        clean.extend(tail)
        (out / "clean" / f"{row['id']}.wav").write_bytes(write_wav(clean))
        (out / "noisy" / f"{row['id']}.wav").write_bytes(write_wav(add_noise(clean, 10.0, rng)))
        (out / "telephony" / f"{row['id']}.wav").write_bytes(write_mulaw_wav(resample(clean, 16000, 8000), 8000))
        items.append({"id": row["id"], "text": row["text"], "voice": row["voice"] if args.engine == "sapi" else args.engine,
                      "split": row["split"], "audio_ms": round(1000 * len(clean) / 16000)})
        print(f"{row['id']}: {len(clean) / 16000:.1f}s")
    manifest = {"engine": args.engine, "seed": args.seed, "noise_snr_db": 10.0, "synthetic": True,
                "variants": ["clean", "noisy", "telephony"], "items": items}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"wrote {len(items)} items x 3 variants to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
