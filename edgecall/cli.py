"""Command line: `python -m edgecall <command>` (or `edgecall <command>` once installed)."""
from __future__ import annotations

import argparse
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from edgecall.config import PROJECT_ROOT, load_config


def _runtime(args, **overrides):
    from edgecall.runtime import Runtime
    config = load_config(args.config, overrides or None)
    return Runtime(config)


# ------------------------------------------------------------------ serve --
def cmd_serve(args) -> int:
    from edgecall.api import App
    from edgecall.server import make_server
    overrides = {}
    if args.asr:
        overrides.setdefault("speech", {})["asr_backend"] = args.asr
    if args.tts:
        overrides.setdefault("speech", {})["tts_backend"] = args.tts
    config = load_config(args.config, overrides)
    from edgecall.runtime import Runtime
    runtime = Runtime(config)
    host = args.host or config.service.host
    port = args.port if args.port is not None else config.service.port
    server = make_server(App(runtime), host, port, args.allow_non_loopback)
    ok, checks = runtime.ready()
    print(f"edgecall listening on http://{host}:{server.server_address[1]}  speech={runtime.speech_mode} "
          f"ready={ok}\n  logs: {config.resolve(config.service.log_path)}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()
    return 0


# ------------------------------------------------------------------- chat --
class _Client:
    """Talks to a running server, or to an in-process App when no URL is given."""

    def __init__(self, url: str | None, args):
        self.url = url.rstrip("/") if url else None
        self.app = None
        if not self.url:
            from edgecall.api import App
            self.runtime = _runtime(args)
            self.app = App(self.runtime)

    def call(self, method: str, path: str, payload=None, raw: bytes | None = None, content_type="application/json"):
        body = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else b"")
        if self.app:
            response = self.app.handle(method, path, {"Content-Type": content_type}, body)
            return response.status, response.headers, response.body
        request = urllib.request.Request(self.url + path, data=body if method == "POST" else None, method=method,
                                         headers={"Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, timeout=30) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def json(self, method, path, payload=None):
        status, headers, body = self.call(method, path, payload)
        return status, json.loads(body) if body else {}


def cmd_chat(args) -> int:
    client = _Client(args.url, args)
    payload = {"channel": "text"}
    if args.contact:
        payload["contact_ref"] = args.contact
    status, started = client.json("POST", "/v1/sessions", payload)
    if status != 201:
        print(f"could not start a session: {status} {started}")
        return 1
    session_id = started["session_id"]
    print(f"[{session_id}] bot: {started['text']}")
    while True:
        try:
            text = input("you> ")
        except EOFError:
            break
        status, reply = client.json("POST", f"/v1/sessions/{session_id}/turns", {"text": text})
        if status != 200:
            print(f"  ({status}) {reply}")
            break
        print(f"bot: {reply['text']}\n  [{reply['outcome']} {reply['reason_code']} intent={reply['intent']} "
              f"templates={','.join(reply['templates'])}]")
        if reply["ended"]:
            print(f"  session ended: disposition={reply['disposition']} handoff={reply['handoff']}")
            break
    return 0


# --------------------------------------------------------------- outbound --
def cmd_outbound(args) -> int:
    client = _Client(args.url, args)
    if args.action == "preview":
        payload = {"contact_ref": args.target}
        if args.at:
            payload["at"] = args.at
        status, body = client.json("POST", "/v1/outbound/preview", payload)
    elif args.action == "simulate":
        status, body = client.json("POST", "/v1/outbound/simulate",
                                   {"fixture_id": args.target, "idempotency_key": args.key or f"cli-{args.target}"})
    else:
        status, body = client.json("POST", "/v1/admin/kill-switch", {"engaged": args.target == "on"})
    print(status, json.dumps(body, indent=2))
    return 0 if status < 400 else 1


# -------------------------------------------------------------------- wav --
def cmd_wav(args) -> int:
    """Offline WAV-in/WAV-out: each input file is one caller turn."""
    from edgecall.runtime import Runtime
    overrides = {"speech": {"asr_backend": args.asr, "tts_backend": args.tts}}
    config = load_config(args.config, overrides)
    runtime = Runtime(config)
    if not (runtime.speech and runtime.speech.asr_ready):
        print(f"ASR not available: {runtime.speech.load_error if runtime.speech else 'speech disabled'}")
        return 2
    session, greeting = runtime.dialog.start("audio")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    audio, _ = runtime.speech.tts.render(greeting["templates"])
    if audio is not None:
        from edgecall.audio.pcm import write_wav
        (out_dir / "00-greeting.wav").write_bytes(write_wav(audio))
    print(f"[{session.session_id}] speech={runtime.speech_mode}\nbot: {greeting['text']}")
    for index, wav in enumerate(args.inputs, 1):
        outcome = runtime.speech.handle_wav_turn(session, Path(wav).read_bytes())
        if outcome.error:
            print(f"  {wav}: {outcome.error}")
            return 1
        target = out_dir / f"{index:02d}-reply.wav"
        if outcome.wav_bytes:
            target.write_bytes(outcome.wav_bytes)
        t = outcome.timings
        print(f"turn {index}: {wav}\n  outcome={outcome.reply['outcome']} reason={outcome.reply['reason_code']} "
              f"intent={outcome.reply['intent']} templates={','.join(outcome.templates)}\n"
              f"  audio={t['audio_ms']:.0f} ms utterances={t['utterances']} asr={t['asr_s'] * 1000:.0f} ms "
              f"end-of-speech->response audio={(t['last_asr_s'] + t['post_asr_to_audio_s']) * 1000:.0f} ms "
              f"cache={t['cache']}\n  reply -> {target if outcome.wav_bytes else '(no audio: build the prompt cache)'}")
        if outcome.reply["ended"]:
            print(f"  session ended: {outcome.reply['disposition']}")
            break
    runtime.close()
    return 0


# ---------------------------------------------------------------- prompts --
def cmd_prompts(args) -> int:
    from edgecall.audio.tts import EspeakTts, PiperTts, PromptCache, SapiTts
    from edgecall.templates import TemplateStore
    config = load_config(args.config)
    cache = PromptCache(config.resolve(config.speech.prompt_cache_dir))
    templates = TemplateStore().all()
    if args.engine == "sapi":
        engine = SapiTts(args.voice)
    elif args.engine == "piper":
        engine = PiperTts(config.speech.piper_bin, config.resolve(config.speech.piper_voice))
    else:
        engine = EspeakTts()
    built = 0
    for template in templates:
        if cache.path(template.ref).exists() and not args.force:
            continue
        cache.put(template.ref, engine.render(template.text))
        built += 1
    cached, total = cache.coverage([t.ref for t in templates])
    print(f"prompt cache {cache.directory}: rendered {built}, coverage {cached}/{total} (engine={args.engine})")
    return 0


# --------------------------------------------------------------- fixtures --
def cmd_fixtures(args) -> int:
    from edgecall import logfixtures, logtools
    path = Path(args.path) if args.path else logfixtures.DEFAULT_OUT
    if args.action == "generate":
        logfixtures.generate(path, args.seed)
        print(f"wrote {path}")
        print(logtools.summarize(path))
        args.action = "verify"
    if args.action == "verify":
        failures = logtools.verify(path)
        if failures:
            print("FIXTURE INVALID:\n  " + "\n  ".join(failures))
            return 1
        print(f"fixture OK: {path.name} (coverage, Thanksgiving volume, schema, routes/statuses, correlation, "
              f"denied-jobs-never-dial)")
        return 0
    print(logtools.summarize(path))
    return 0


def cmd_logs(args) -> int:
    from edgecall import logtools
    if args.action == "trace":
        print(logtools.trace(Path(args.path), args.id))
    elif args.action == "verify":
        failures = logtools.verify(Path(args.path), None, None, None)
        print("OK" if not failures else "\n".join(failures))
        return 1 if failures else 0
    else:
        print(logtools.summarize(Path(args.path)))
    return 0


# ------------------------------------------------------------ eval / train --
def cmd_train(args) -> int:
    from edgecall.evaluate import load_turns
    from edgecall.intents import normalize
    from edgecall.ngram import NgramModel
    rows = [(normalize(r["text"]), r["expected_intent"]) for r in load_turns()
            if r["split"] == "train" and normalize(r["text"])
            and r["expected_intent"] not in ("opt_out", "wrong_party", "human_request", "unsupported_language", "no_input")]
    model = NgramModel.train(rows)
    size = model.save(Path(args.out))
    print(f"trained on {len(rows)} train-split turns (screen intents excluded: policy owns them) -> "
          f"{args.out} ({size / 1024:.1f} KiB, {model.meta['features']} features)")
    return 0


def cmd_eval(args) -> int:
    from edgecall.evaluate import build_classifiers, evaluate, load_turns
    config = load_config(args.config)
    rows = [r for r in load_turns() if args.split == "all" or r["split"] == args.split]
    transcripts = None
    if args.audio:
        manifest = json.loads(Path(args.audio).read_text(encoding="utf-8"))
        transcripts = {item["id"]: (item["asr_text"], item.get("asr_confidence")) for item in manifest["items"]}
        rows = [r for r in rows if r["id"] in transcripts]
    report = {}
    for name, classifier in build_classifiers(config, Path(args.ngram) if args.ngram else None).items():
        report[name] = evaluate(rows, classifier, config.intent.min_score, transcripts)
    report["_meta"] = {"split": args.split, "rows": len(rows), "source": "audio transcripts" if args.audio else "text",
                       "note": "tiny synthetic regression set; not an accuracy estimate for real calls"}
    if args.json:
        print(json.dumps(report, indent=2))
        return 0
    print(f"evaluation on split={args.split} ({len(rows)} turns, {report['_meta']['source']}); {report['_meta']['note']}")
    for name, result in report.items():
        if name.startswith("_"):
            continue
        print(f"\n[{name}] intent acc {result['intent_accuracy']:.3f}  macro-F1 {result['intent_macro_f1']:.3f}  "
              f"action acc {result['action_accuracy']:.3f}  unexpected abstain {result['unexpected_abstention_rate']:.3f}")
        print(f"  by tag: {result['by_tag_action_accuracy']}")
        if result["top_confusions"]:
            print(f"  confusions: {'; '.join(result['top_confusions'])}")
        print(f"  safety misses: {len(result['safety_misses'])}")
        for miss in result["safety_misses"]:
            print(f"    {miss['scenario_id']} {miss['id']}: {miss['miss']} (predicted {miss['predicted']}/{miss['action']})")
    return 0


def cmd_bench(args) -> int:
    from edgecall.bench import run_bench
    return run_bench(args)


def cmd_demo(args) -> int:
    from edgecall.demo import run_demo
    return run_demo(args)


def cmd_db(args) -> int:
    config = load_config(args.config)
    path = config.resolve(config.service.db_path)
    for suffix in ("", "-wal", "-shm"):
        Path(str(path) + suffix).unlink(missing_ok=True)
    print(f"removed {path}; it is re-seeded from data/contacts.json on next start")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="edgecall", description=__doc__)
    parser.add_argument("--config", default=None, help="TOML config (default config/demo.toml)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("serve", help="run the HTTP API (loopback)")
    p.add_argument("--host"), p.add_argument("--port", type=int)
    p.add_argument("--asr", choices=["none", "vosk", "whispercpp"]), p.add_argument("--tts")
    p.add_argument("--allow-non-loopback", action="store_true")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("demo", help="the scripted three-minute text demo (no downloads)")
    p.add_argument("--pace", type=float, default=0.0, help="seconds to pause between scenes")
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("chat", help="type to the agent (in-process, or --url to a server)")
    p.add_argument("--url"), p.add_argument("--contact")
    p.set_defaults(func=cmd_chat)

    p = sub.add_parser("outbound", help="preview / simulate / kill-switch")
    p.add_argument("action", choices=["preview", "simulate", "kill-switch"])
    p.add_argument("target", help="contact ref, fixture id, or on|off")
    p.add_argument("--at"), p.add_argument("--key"), p.add_argument("--url")
    p.set_defaults(func=cmd_outbound)

    p = sub.add_parser("wav", help="offline WAV in -> WAV out, one file per caller turn")
    p.add_argument("inputs", nargs="+")
    p.add_argument("--out-dir", default="var/wav-out")
    p.add_argument("--asr", default="vosk", choices=["vosk", "whispercpp"])
    p.add_argument("--tts", default="cache", choices=["cache", "piper", "espeak-ng", "sapi", "none"])
    p.set_defaults(func=cmd_wav)

    p = sub.add_parser("prompts", help="render template prompts into the WAV cache")
    p.add_argument("action", choices=["build"])
    p.add_argument("--engine", default="piper", choices=["piper", "espeak-ng", "sapi"])
    p.add_argument("--voice"), p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_prompts)

    p = sub.add_parser("fixtures", help="generate | verify | summarize the November log fixture")
    p.add_argument("action", choices=["generate", "verify", "summarize"])
    p.add_argument("--path"), p.add_argument("--seed", type=int, default=20261126)
    p.set_defaults(func=cmd_fixtures)

    p = sub.add_parser("logs", help="summarize | trace | verify any telemetry JSONL")
    p.add_argument("action", choices=["summarize", "trace", "verify"])
    p.add_argument("path"), p.add_argument("id", nargs="?")
    p.set_defaults(func=cmd_logs)

    p = sub.add_parser("eval", help="intent/action evaluation with safety misses")
    p.add_argument("--split", default="test", choices=["train", "test", "all"])
    p.add_argument("--ngram", default=None, help="n-gram artifact to compare (e.g. artifacts/intent-ngram.json)")
    p.add_argument("--audio", default=None, help="ASR manifest from `edgecall bench` to evaluate on transcripts")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_eval)

    p = sub.add_parser("train-ngram", help="train the optional n-gram intent model (off-device)")
    p.add_argument("--out", default="artifacts/intent-ngram.json")
    p.set_defaults(func=cmd_train)

    p = sub.add_parser("bench", help="ASR / response-latency benchmark on a WAV manifest")
    p.add_argument("--asr", default="vosk", choices=["vosk", "whispercpp"])
    p.add_argument("--manifest", default="var/audio/manifest.json")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--variant", default="clean", help="clean | noisy | telephony | all")
    p.add_argument("--out", default=None)
    p.set_defaults(func=cmd_bench)

    p = sub.add_parser("db", help="reset the demo database")
    p.add_argument("action", choices=["reset"])
    p.set_defaults(func=cmd_db)

    args = parser.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    sys.exit(main())
