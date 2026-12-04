"""The November fixture regenerates identically and verifies; audio helpers behave."""
import hashlib
import json
import math
import urllib.request
from array import array
import threading

from edgecall.audio.pcm import decode_telephony, mulaw_encode, read_wav, resample, silence, write_mulaw_wav, write_wav
from edgecall.audio.vad import BoundedAudioQueue, Segmenter
from edgecall.logfixtures import DEFAULT_OUT, generate
from edgecall.logtools import verify


def test_fixture_regenerates_byte_identical_and_verifies(tmp_path):
    out = generate(tmp_path / "fx.jsonl")
    assert verify(out) == []
    committed = DEFAULT_OUT.read_bytes()
    assert hashlib.sha1(out.read_bytes()).hexdigest() == hashlib.sha1(committed).hexdigest(), \
        "committed fixture is stale: run `python -m edgecall fixtures generate`"


def _tone(ms, freq=220.0, amp=8000, rate=16000):
    return array("h", (int(amp * math.sin(2 * math.pi * freq * i / rate)) for i in range(rate * ms // 1000)))


def test_vad_preroll_endpoint_and_cap():
    seg = Segmenter(endpoint_silence_ms=400, max_utterance_ms=2000)
    signal = silence(500)
    signal.extend(_tone(800))
    signal.extend(silence(700))
    utterances = []
    for start in range(0, len(signal) - 320 + 1, 320):
        u = seg.push(signal[start:start + 320])
        if u:
            utterances.append(u)
    assert len(utterances) == 1 and utterances[0].reason == "endpoint"
    assert utterances[0].start_ms < 500      # pre-roll reaches back before the onset
    long = _tone(5000)
    seg2 = Segmenter(max_utterance_ms=2000)
    capped = [u for i in range(0, len(long) - 319, 320) if (u := seg2.push(long[i:i + 320]))]
    assert capped and capped[0].reason == "max_length"


def test_bounded_audio_queue_drops_beyond_cap():
    queue = BoundedAudioQueue(max_ms=100, frame_ms=20)
    results = [queue.put(silence(20)) for _ in range(8)]
    assert results.count(True) == 5 and queue.dropped == 3


def test_telephony_decode_and_wav_roundtrip():
    tone = resample(_tone(500), 16000, 8000)
    restored = decode_telephony(mulaw_encode(tone), 8000)
    assert abs(len(restored) - 8000) <= 2
    samples, rate = read_wav(write_mulaw_wav(tone, 8000))
    assert rate == 8000 and len(samples) == len(tone)
    samples, rate = read_wav(write_wav(_tone(100)))
    assert rate == 16000 and len(samples) == 1600


def test_http_server_binds_loopback_and_serves(h):
    from edgecall.server import make_server
    server = make_server(h.app, "127.0.0.1", 0)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        with urllib.request.urlopen(url + "/healthz", timeout=5) as resp:
            assert resp.status == 200 and resp.headers["X-Request-Id"].startswith("req_")
        request = urllib.request.Request(url + "/v1/sessions", data=b'{"channel":"text"}', method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=5) as resp:
            assert resp.status == 201 and json.loads(resp.read())["automated_assistant"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_non_loopback_bind_is_refused(h):
    import pytest
    from edgecall.server import make_server
    with pytest.raises(SystemExit):
        make_server(h.app, "0.0.0.0", 0)


def test_audio_route_without_speech_is_501(h):
    session = h.start()
    status, body = h.call("POST", f"/v1/sessions/{session}/turns/audio")
    assert status == 501
