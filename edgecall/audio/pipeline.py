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
            with rt.stage("vad", "energy_vad") as vad_fields:
                samples, rate = read_wav(wav_bytes)
                samples = to_internal(samples, rate)
                segmenter = Segmenter(acfg.sample_rate, acfg.frame_ms, acfg.preroll_ms, acfg.endpoint_silence_ms,
                                      acfg.min_utterance_ms, acfg.max_utterance_ms, acfg.energy_threshold_dbfs)
                queue = BoundedAudioQueue(acfg.max_queued_ms, acfg.frame_ms)
                for frame in frames(samples, acfg.sample_rate, acfg.frame_ms):
                    queue.put(frame)
                utterances = []
                while (frame := queue.get()) is not None:
                    utterance = segmenter.push(frame)
                    if utterance:
                        utterances.append(utterance)
                tail = segmenter.flush()
                if tail:
                    utterances.append(tail)
                if queue.dropped:
                    rt.metrics.queue_saturation.inc(queue="audio_frames")
                vad_fields.update(audio_ms=duration_ms(samples), outcome=f"utterances_{min(len(utterances), 9)}",
                                  detail="frames_dropped" if queue.dropped else None)
        except WavError as exc:
            return AudioTurnOutcome(error=str(exc))

        transcripts, confidences, asr_seconds = [], [], 0.0
        for utterance in utterances:
            # works until here in text mode; below needs a loaded ASR model
            with rt.stage("asr", self.asr.backend) as asr_fields:
                result = self.asr.transcribe(utterance.samples)
                asr_fields.update(audio_ms=result.audio_ms, rtf=result.rtf,
                                  confidence=result.confidence if result.confidence is not None else None)
            asr_seconds += result.latency_s
            if result.text:
                transcripts.append(result.text)
                if result.confidence is not None:
                    confidences.append(result.confidence)
        text = " ".join(transcripts)
        confidence = min(confidences) if confidences else None

        end_of_speech = time.perf_counter()
        reply = rt.dialog.turn(session, text, asr_confidence=confidence)
        with rt.stage("response_audio", self.tts.backend) as tts_fields:
            audio, cache_results = self.tts.render(reply["templates"])
            tts_fields.update(cache=cache_results[0] if len(set(cache_results)) == 1 else "mixed")
        first_audio_s = time.perf_counter() - end_of_speech
        wav = write_wav(audio) if audio is not None else b""
        return AudioTurnOutcome(reply=reply, wav_bytes=wav, templates=reply["templates"], text=reply["text"],
                                timings={"audio_ms": duration_ms(samples), "utterances": len(utterances),
                                         "asr_s": asr_seconds, "post_asr_to_audio_s": first_audio_s,
                                         "last_asr_s": result.latency_s if utterances else 0.0,
                                         "cache": cache_results, "transcript_chars": len(text)})
