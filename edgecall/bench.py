"""Benchmark the audio path on the rendered dialogue WAVs.

Reports only what it measures:
  cold start      ASR model load (seconds)
  ASR latency     after end of speech, per turn, p50/p95 (streaming: final decode only)
  ASR compute     total decode work per turn, most of it overlapped with speech
  EOS -> audio    end of speech (VAD endpoint) to first response audio ready, p50/p95.
                  Offline, recognition starts at the endpoint, so this is
                  last-utterance ASR + intent + policy + response audio lookup.
  RTF             ASR processing time / audio duration, from real durations
  peak RSS, CPU   process-wide (psutil if installed; resource on Linux)
  thermal         Pi only: SoC temperature and `vcgencmd get_throttled`

Every result file records device, backend, model, fixture and whether the
host is a Raspberry Pi, so host numbers and Pi numbers never mix.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from edgecall.config import load_config
from edgecall.logtools import percentile


def device_info() -> dict:
    model = None
    for path in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            model = Path(path).read_bytes().rstrip(b"\x00").decode()
            break
        except OSError:
            continue
    info = {"platform": platform.platform(), "machine": platform.machine(), "python": platform.python_version(),
            "cpu_count": os.cpu_count(), "device_model": model or platform.processor() or "unknown"}
    info["is_raspberry_pi"] = bool(model and "Raspberry Pi" in model)
    info["measurement_kind"] = "pi" if info["is_raspberry_pi"] else "host"
    return info


def pi_thermal() -> dict:
    out = {}
    try:
        out["soc_temp_c"] = int(Path("/sys/class/thermal/thermal_zone0/temp").read_text()) / 1000.0
    except (OSError, ValueError):
        pass
    if shutil.which("vcgencmd"):
        proc = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True, text=True, check=False)
        out["throttled"] = proc.stdout.strip()   # 0x0 means no throttling/under-voltage ever
    return out


class ResourceSampler:
    def __init__(self):
        try:
            import psutil
            self.proc = psutil.Process()
        except ImportError:
            self.proc = None
        self.peak_rss = 0
        self.cpu_start = time.process_time()
        self.wall_start = time.perf_counter()

    def sample(self) -> None:
        if self.proc is not None:
            self.peak_rss = max(self.peak_rss, self.proc.memory_info().rss)
        else:
            try:
                import resource
                self.peak_rss = max(self.peak_rss, resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024)
            except ImportError:
                pass

    def summary(self) -> dict:
        wall = time.perf_counter() - self.wall_start
        cpu = time.process_time() - self.cpu_start
        return {"peak_rss_mb": round(self.peak_rss / 2**20, 1) if self.peak_rss else None,
                "cpu_seconds": round(cpu, 2), "wall_seconds": round(wall, 2),
                "avg_cpu_cores_busy": round(cpu / wall, 2) if wall else None,
                "rss_source": "psutil" if self.proc is not None else "resource"}


def _stats(values: list[float]) -> dict:
    return {"n": len(values), "p50": round(percentile(values, 50), 1), "p95": round(percentile(values, 95), 1),
            "max": round(max(values), 1) if values else None}


def run_bench(args) -> int:
    from edgecall.runtime import Runtime
    from edgecall.telemetry import MemorySink

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(f"no manifest at {manifest_path}; run tools/make_test_audio.py first")
        return 2
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    audio_root = manifest_path.parent
    variants = manifest["variants"] if args.variant == "all" else [args.variant]
    items = manifest["items"][: args.limit] if args.limit else manifest["items"]

    sampler = ResourceSampler()
    start = time.perf_counter()
    config = load_config(args.config, {"speech": {"asr_backend": args.asr, "tts_backend": "cache"},
                                        "service": {"db_path": ":memory:"}})
    runtime = Runtime(config, sinks=[MemorySink()], db_path=":memory:")
    cold_start = time.perf_counter() - start
    sampler.sample()
    if not (runtime.speech and runtime.speech.asr_ready):
        print(f"ASR unavailable: {runtime.speech.load_error if runtime.speech else 'speech off'}")
        return 2

    results = {"benchmark": "edgecall.bench.v1", "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "device": device_info(), "backend": runtime.speech.mode,
               "asr_model": getattr(runtime.speech.asr, "model_name", None),
               "asr_threads": config.speech.asr_threads, "fixture": {
                   "manifest": manifest_path.as_posix(), "engine": manifest["engine"], "items": len(items),
                   "variants": variants, "synthetic_speech": True},
               "cold_start_s": {"runtime_total": round(cold_start, 3),
                                "asr_model_load": round(runtime.speech.asr_load_seconds, 3)},
               "thermal_before": pi_thermal(), "variants": {}}
    transcripts = {}
    for variant in variants:
        asr_ms, asr_compute_ms, eos_ms, rtfs, audio_s, proc_s = [], [], [], [], 0.0, 0.0
        cache_results = []
        variant_transcripts = []
        for item in items:
            wav = (audio_root / variant / f"{item['id']}.wav").read_bytes()
            session, _ = runtime.dialog.start("audio")
            outcome = runtime.speech.handle_wav_turn(session, wav)
            sampler.sample()
            t = outcome.timings
            if t.get("utterances"):
                asr_ms.append(t["last_asr_s"] * 1000.0)
                asr_compute_ms.append(t["asr_s"] * 1000.0)
                eos_ms.append((t["last_asr_s"] + t["post_asr_to_audio_s"]) * 1000.0)
            audio_s += t["audio_ms"] / 1000.0
            proc_s += t["asr_s"]
            if t["asr_s"]:
                rtfs.append(t["asr_s"] / (t["audio_ms"] / 1000.0))
            cache_results.extend(t["cache"])
            variant_transcripts.append({"id": item["id"], "asr_text": outcome.transcript,
                                        "asr_confidence": outcome.asr_confidence})
        transcripts[variant] = variant_transcripts
        results["variants"][variant] = {
            # asr_latency_ms: recognition time the caller waits for after the endpoint
            # (streaming final decode; equals full decode for batch backends).
            "asr_latency_ms": _stats(asr_ms), "asr_compute_per_turn_ms": _stats(asr_compute_ms),
            "eos_to_first_audio_ms": _stats(eos_ms), "streaming": runtime.speech.asr.streaming,
            "rtf": {"aggregate": round(proc_s / audio_s, 3) if audio_s else None,
                    "p95_per_file": round(percentile(rtfs, 95), 3)},
            "audio_seconds": round(audio_s, 1),
            "response_cache_hits": f"{cache_results.count('hit')}/{len(cache_results)}"}
    results["resources"] = sampler.summary()
    results["thermal_after"] = pi_thermal()
    runtime.close()

    kind = results["device"]["measurement_kind"]
    out = Path(args.out) if args.out else Path("bench/results") / (
        f"{kind}-{args.asr}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(results, indent=2), encoding="utf-8")
    # Transcripts stay out of results/ (which is committed) and next to the audio.
    for variant, rows in transcripts.items():
        (audio_root / f"transcripts-{args.asr}-{variant}.json").write_text(
            json.dumps({"asr": args.asr, "variant": variant, "items": rows}, indent=2), encoding="utf-8")
    print(json.dumps({k: results[k] for k in ("device", "backend", "asr_model", "cold_start_s", "variants",
                                               "resources", "thermal_after")}, indent=2))
    print(f"\nwrote {out}  ({kind} measurement)\ntranscripts for `edgecall eval --audio`: "
          f"{audio_root}/transcripts-{args.asr}-<variant>.json")
    return 0
