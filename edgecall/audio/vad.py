"""Energy VAD with pre-roll, silence endpointing and an utterance cap.

Deliberately simple: a fixed dBFS floor plus an adaptive noise estimate. It is
cheap enough for a Pi core and its failure modes (loud steady noise, very soft
talkers) are easy to explain. A model VAD (e.g. Silero) could replace
`is_speech` without changing the segmenter.
"""
from __future__ import annotations

from array import array
from collections import deque
from dataclasses import dataclass

from edgecall.audio.pcm import dbfs


@dataclass
class Utterance:
    samples: array
    start_ms: float
    end_ms: float          # where speech ended (before trailing silence)
    endpoint_ms: float     # stream time at which the endpoint was declared
    reason: str            # endpoint | max_length | end_of_stream


class Segmenter:
    def __init__(self, sample_rate=16000, frame_ms=20, preroll_ms=240, endpoint_silence_ms=640,
                 min_utterance_ms=200, max_utterance_ms=8000, threshold_dbfs=-38.0, start_frames=3):
        self.rate = sample_rate
        self.frame_ms = frame_ms
        self.endpoint_frames = endpoint_silence_ms // frame_ms
        self.min_voiced_frames = max(1, min_utterance_ms // frame_ms)
        self.max_frames = max_utterance_ms // frame_ms
        self.threshold = threshold_dbfs
        self.start_frames = start_frames
        self._preroll: deque[array] = deque(maxlen=max(1, preroll_ms // frame_ms))
        self.noise_floor = -70.0
        self.reset()

    def reset(self) -> None:
        self._active = False
        self._buffer: list[array] = []
        self._voiced = 0
        self._trailing_silence = 0
        self._onset = 0
        self._frame_index = 0
        self._start_index = 0
        self._preroll.clear()

    @property
    def active(self) -> bool:
        return self._active

    @property
    def buffered(self) -> list[array]:
        return self._buffer

    def is_speech(self, level: float) -> bool:
        return level > max(self.threshold, self.noise_floor + 12.0)

    def push(self, frame: array) -> Utterance | None:
        level = dbfs(frame)
        speech = self.is_speech(level)
        if not speech:
            # Slow-moving noise estimate, only updated on non-speech frames.
            self.noise_floor = 0.95 * self.noise_floor + 0.05 * level
        self._frame_index += 1
        if not self._active:
            self._preroll.append(frame)
            self._onset = self._onset + 1 if speech else 0
            if self._onset >= self.start_frames:
                self._active = True
                self._buffer = list(self._preroll)
                self._start_index = self._frame_index - len(self._buffer)
                self._voiced = self._onset
                self._trailing_silence = 0
                self._preroll.clear()
            return None
        self._buffer.append(frame)
        if speech:
            self._voiced += 1
            self._trailing_silence = 0
        else:
            self._trailing_silence += 1
        if self._trailing_silence >= self.endpoint_frames:
            return self._emit("endpoint")
        if len(self._buffer) >= self.max_frames:
            return self._emit("max_length")
        return None

    def flush(self) -> Utterance | None:
        return self._emit("end_of_stream") if self._active else None

    def _emit(self, reason: str) -> Utterance | None:
        keep = len(self._buffer) - (self._trailing_silence if reason == "endpoint" else 0)
        keep = min(len(self._buffer), keep + 4)  # leave ~80 ms of tail for the recognizer
        voiced = self._voiced
        frames = self._buffer[:keep]
        start_ms = self._start_index * self.frame_ms
        utterance = Utterance(
            array("h", b"".join(f.tobytes() for f in frames)), start_ms,
            start_ms + (len(self._buffer) - self._trailing_silence) * self.frame_ms,
            self._frame_index * self.frame_ms, reason)
        self._active = False
        self._buffer = []
        self._voiced = 0
        self._trailing_silence = 0
        self._onset = 0
        return utterance if voiced >= self.min_voiced_frames else None


class BoundedAudioQueue:
    """Caps buffered audio. Frames beyond the cap are dropped and counted."""

    def __init__(self, max_ms: int, frame_ms: int):
        self.max_frames = max(1, max_ms // frame_ms)
        self.frames: deque[array] = deque()
        self.dropped = 0

    def put(self, frame: array) -> bool:
        if len(self.frames) >= self.max_frames:
            self.dropped += 1
            return False
        self.frames.append(frame)
        return True

    def get(self) -> array | None:
        return self.frames.popleft() if self.frames else None
