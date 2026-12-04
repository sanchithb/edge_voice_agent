"""Throwaway: how much does Vosk chunk size matter? (answer on my laptop: not much)

Kept because it's how I found that batch decode after the endpoint was the real
problem, not the feed size. Not part of the package; not tested.
    python scratch/bench_scratch.py var/audio/clean/turn_owner_b_0.wav
"""
import json
import sys
import time

import vosk

from edgecall.audio.pcm import read_wav

vosk.SetLogLevel(-1)
m = vosk.Model("models/vosk-model-small-en-us-0.15")
s, _ = read_wav(sys.argv[1])
b = s.tobytes()
for var1 in (640, 3200, 32000, len(b)):   # bytes per AcceptWaveform call
    t = time.perf_counter()
    r = vosk.KaldiRecognizer(m, 16000)
    for o in range(0, len(b), var1):
        r.AcceptWaveform(b[o:o + var1])
    t_feed = time.perf_counter() - t
    t2 = time.perf_counter()
    txt = json.loads(r.FinalResult())["text"]
    print(f"{var1:6d}B feed={t_feed * 1000:7.1f}ms final={(time.perf_counter() - t2) * 1000:6.1f}ms  {txt!r}")
# my laptop: feed ~1.2-1.5s whatever the chunk size, final 15-55ms -> stream it while they talk.
