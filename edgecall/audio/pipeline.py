"""WAV in -> VAD -> ASR -> the same dialog/policy as text -> cached audio out.

One active audio session by default (config.speech.max_active_audio_sessions).
A second concurrent request gets an explicit busy outcome instead of queuing
unbounded work on a 4-core board.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from edgecall.audio.asr import AsrUnavailable, build_asr
from edgecall.audio.pcm import WavError, duration_ms, frames, read_wav, to_internal, write_wav
from edgecall.audio.tts import PromptCache, ResponseAudio, TtsUnavailable, build_tts
from edgecall.audio.vad import BoundedAudioQueue, Segmenter


@dataclass
class AudioTurnOutcome:
    busy: bool = False
    error: str | None = None
    reply: dict | None = None
    wav_bytes: bytes = b""
    templates: list[str] = field(default_factory=list)
    text: str = ""
    timings: dict = field(default_factory=dict)
    # In-memory only, for the local benchmark/eval. Never logged or returned by the API.
    transcript: str = ""
    asr_confidence: float | None = None


class SpeechPipeline:
    def __init__(self, runtime):
        self.rt = runtime
        cfg = runtime.config
        self.load_error = None
        self.asr = None
        self.asr_load_seconds = 0.0
        try:
            self.asr = build_asr(cfg)
            if self.asr:
                self.asr_load_seconds = self.asr.load_seconds
                runtime.emitter.emit("ops", component="asr", outcome="model_loaded", backend=self.asr.backend,
                                     latency_ms=self.asr_load_seconds * 1000.0)
        except AsrUnavailable as exc:
            self.load_error = str(exc)
            runtime.emitter.emit("ops", component="asr", outcome="unavailable", backend=cfg.speech.asr_backend,
                                 level="error")
        try:
            engine = build_tts(cfg)
        except TtsUnavailable as exc:
            engine = None
            self.load_error = self.load_error or str(exc)
        self.cache = PromptCache(cfg.resolve(cfg.speech.prompt_cache_dir))
        self.tts = ResponseAudio(self.cache, engine, runtime.templates, runtime.metrics)
        self._slots = threading.BoundedSemaphore(cfg.speech.max_active_audio_sessions)
        self._active = 0
        self._active_lock = threading.Lock()

    # ------------------------------------------------------------- status --
    @property
    def asr_ready(self) -> bool:
        return self.asr is not None

    @property
    def ready(self) -> bool:
        wanted_asr = self.rt.config.speech.asr_backend != "none"
        return (self.asr is not None) or not wanted_asr

    @property
    def mode(self) -> str:
        return f"asr={self.asr.backend if self.asr else 'none'},tts={self.tts.backend}"

    def describe(self) -> dict:
        refs = [t.ref for t in self.rt.templates.all()]
        cached, total = self.cache.coverage(refs)
        return {"asr": self.asr.backend if self.asr else "none",
                "asr_model": getattr(self.asr, "model_name", None), "asr_load_s": round(self.asr_load_seconds, 3),
                "tts": self.tts.backend, "prompt_cache": f"{cached}/{total}", "error": self.load_error,
                "max_active_audio_sessions": self.rt.config.speech.max_active_audio_sessions}

    # --------------------------------------------------------------- turn --
    def handle_wav_turn(self, session, wav_bytes: bytes) -> AudioTurnOutcome:
        rt = self.rt
        if not self._slots.acquire(blocking=False):
            rt.metrics.queue_saturation.inc(queue="audio_sessions")
            rt.metrics.fallbacks.inc(reason_code="AUDIO_BUSY")
            rt.metrics.turn_outcomes.inc(outcome="busy")
            busy = rt.templates.get("busy.audio")
            rt.emitter.emit("decision", decision="busy", outcome="busy", reason_code="AUDIO_BUSY",
                            template_id=busy.template_id, template_version=busy.version,
                            policy_version=rt.policy_version)
            return AudioTurnOutcome(busy=True, text=busy.text, templates=[busy.ref])
        with self._active_lock:
            self._active += 1
            rt.metrics.queue_depth.set(self._active, queue="audio_sessions")
        try:
            return self._turn(session, wav_bytes)
        finally:
            with self._active_lock:
                self._active -= 1
                rt.metrics.queue_depth.set(self._active, queue="audio_sessions")
            self._slots.release()

    def _turn(self, session, wav_bytes: bytes) -> AudioTurnOutcome:
        rt = self.rt
        acfg = rt.config.audio
        try:
            decode_start = time.perf_counter()
            samples, rate = read_wav(wav_bytes)
            samples = to_internal(samples, rate)   # 8 kHz mu-law telephony is upsampled here
            decode_s = time.perf_counter() - decode_start
        except WavError as exc:
            return AudioTurnOutcome(error=str(exc))
        segmenter = Segmenter(acfg.sample_rate, acfg.frame_ms, acfg.preroll_ms, acfg.endpoint_silence_ms,
                              acfg.min_utterance_ms, acfg.max_utterance_ms, acfg.energy_threshold_dbfs)
        queue = BoundedAudioQueue(acfg.max_queued_ms, acfg.frame_ms)
        for frame in frames(samples, acfg.sample_rate, acfg.frame_ms):
            queue.put(frame)
        if queue.dropped:
            rt.metrics.queue_saturation.inc(queue="audio_frames")

        streaming = getattr(self.asr, "streaming", False)
        results, stream, vad_s = [], None, 0.0
        while (frame := queue.get()) is not None:
            tick = time.perf_counter()
            was_active = segmenter.active
            utterance = segmenter.push(frame)
            vad_s += time.perf_counter() - tick
            if streaming:
                if not was_active and segmenter.active:
                    stream = self.asr.stream()          # speech onset: start decoding with the pre-roll
                    for buffered in segmenter.buffered:
                        stream.feed(buffered)
                elif segmenter.active and stream is not None:
                    stream.feed(frame)                  # decode while the caller is still talking
            if utterance is not None:
                results.append(self._recognize(utterance, stream))
                stream = None
            elif was_active and not segmenter.active:
                stream = None                           # too short to be speech; drop it
        tail = segmenter.flush()
        if tail is not None:
            results.append(self._recognize(tail, stream))
        rt.record_stage("vad", "energy_vad", decode_s + vad_s, audio_ms=duration_ms(samples),
                        outcome=f"utterances_{min(len(results), 9)}",
                        detail="frames_dropped" if queue.dropped else None)

        transcripts = [r.text for r in results if r.text]
        confidences = [r.confidence for r in results if r.text and r.confidence is not None]
        text = " ".join(transcripts)
        confidence = min(confidences) if confidences else None
        last = results[-1] if results else None
        # What the caller waits for after they stop talking: the final decode...
        last_asr_s = (last.final_seconds if last.final_seconds is not None else last.latency_s) if last else 0.0

        end_of_speech = time.perf_counter()
        reply = rt.dialog.turn(session, text, asr_confidence=confidence)
        with rt.stage("response_audio", self.tts.backend) as tts_fields:
            audio, cache_results = self.tts.render(reply["templates"])
            tts_fields.update(cache=cache_results[0] if len(set(cache_results)) == 1 else "mixed")
        # ...plus intent, policy and fetching the response audio.
        post_asr_s = time.perf_counter() - end_of_speech
        wav = write_wav(audio) if audio is not None else b""
        return AudioTurnOutcome(reply=reply, wav_bytes=wav, templates=reply["templates"], text=reply["text"],
                                transcript=text, asr_confidence=confidence,
                                timings={"audio_ms": duration_ms(samples), "utterances": len(results),
                                         "asr_s": sum(r.latency_s for r in results), "last_asr_s": last_asr_s,
                                         "post_asr_to_audio_s": post_asr_s, "vad_s": decode_s + vad_s,
                                         "streaming": streaming, "cache": cache_results})

    def _recognize(self, utterance, stream):
        # works until here in text mode; below needs a loaded ASR model
        with self.rt.stage("asr", self.asr.backend) as fields:
            result = stream.finish() if stream is not None else self.asr.transcribe(utterance.samples)
            fields.update(audio_ms=result.audio_ms, rtf=result.rtf, confidence=result.confidence,
                          detail="streaming_final" if stream is not None else "batch")
        return result
