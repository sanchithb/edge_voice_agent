"""PCM helpers: WAV I/O, G.711 mu-law, resampling, framing. Pure Python.

Internally everything is 16 kHz mono signed 16-bit. Telephony audio arrives
as 8 kHz G.711 (mu-law in North America); decode_telephony() is the single
place it becomes 16 kHz PCM, and it is where a SIP media adapter would hand
frames in (see docs/pbx-integration.md).
"""
from __future__ import annotations

import io
import math
import struct
from array import array
from pathlib import Path

INTERNAL_RATE = 16000


class WavError(ValueError):
    pass


def read_wav(source: bytes | str | Path) -> tuple[array, int]:
    """Return (mono int16 samples, sample_rate). Supports PCM16 and G.711 mu-law."""
    data = Path(source).read_bytes() if isinstance(source, (str, Path)) else source
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise WavError("not_a_wav")
    pos, fmt, payload = 12, None, None
    while pos + 8 <= len(data):
        chunk_id, size = data[pos:pos + 4], struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = data[pos + 8:pos + 8 + size]
        if chunk_id == b"fmt ":
            fmt = struct.unpack("<HHIIHH", body[:16])
            if fmt[0] == 0xFFFE and len(body) >= 26:  # WAVE_FORMAT_EXTENSIBLE: real format in SubFormat
                fmt = (struct.unpack("<H", body[24:26])[0],) + fmt[1:]
        elif chunk_id == b"data":
            payload = body
        pos += 8 + size + (size & 1)
    if fmt is None or payload is None:
        raise WavError("missing_chunks")
    format_tag, channels, rate, _, _, bits = fmt
    if format_tag == 1 and bits == 16:
        samples = array("h")
        samples.frombytes(payload[: len(payload) // 2 * 2])
    elif format_tag == 7 and bits == 8:
        samples = mulaw_decode(payload)
    else:
        raise WavError(f"unsupported_format_{format_tag}_{bits}bit")
    if channels > 1:
        samples = array("h", (int(sum(samples[i:i + channels]) / channels)
                              for i in range(0, len(samples) - channels + 1, channels)))
    return samples, rate


def write_wav(samples: array, rate: int = INTERNAL_RATE) -> bytes:
    buffer = io.BytesIO()
    payload = samples.tobytes()
    buffer.write(b"RIFF" + struct.pack("<I", 36 + len(payload)) + b"WAVE")
    buffer.write(b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate, rate * 2, 2, 16))
    buffer.write(b"data" + struct.pack("<I", len(payload)) + payload)
    return buffer.getvalue()


def write_mulaw_wav(samples: array, rate: int = 8000) -> bytes:
    payload = mulaw_encode(samples)
    header = b"RIFF" + struct.pack("<I", 4 + 26 + 8 + len(payload)) + b"WAVE"
    fmt = b"fmt " + struct.pack("<IHHIIHHH", 18, 7, 1, rate, rate, 1, 8, 0)
    return header + fmt + b"data" + struct.pack("<I", len(payload)) + payload


# --- G.711 mu-law -----------------------------------------------------------
_BIAS, _CLIP = 0x84, 32635


def _mulaw_decode_byte(byte: int) -> int:
    byte = ~byte & 0xFF
    sign, exponent, mantissa = byte & 0x80, (byte >> 4) & 0x07, byte & 0x0F
    magnitude = ((mantissa << 3) + _BIAS) << exponent
    return -(magnitude - _BIAS) if sign else magnitude - _BIAS


_MULAW_TABLE = array("h", (_mulaw_decode_byte(b) for b in range(256)))


def mulaw_decode(payload: bytes) -> array:
    return array("h", (_MULAW_TABLE[b] for b in payload))


def mulaw_encode(samples: array) -> bytes:
    out = bytearray()
    for sample in samples:
        sign = 0x80 if sample < 0 else 0
        magnitude = min(abs(sample), _CLIP) + _BIAS
        exponent = 7
        for exp in range(7, -1, -1):
            if magnitude & (0x80 << exp):
                exponent = exp
                break
        mantissa = (magnitude >> (exponent + 3)) & 0x0F
        out.append(~(sign | (exponent << 4) | mantissa) & 0xFF)
    return bytes(out)


# --- resampling -------------------------------------------------------------
def _lowpass(samples: array, cutoff_ratio: float, taps: int = 31) -> list[float]:
    """Windowed-sinc FIR; cutoff_ratio is cutoff / sample_rate."""
    half = taps // 2
    kernel = []
    for n in range(taps):
        k = n - half
        sinc = 2 * cutoff_ratio if k == 0 else math.sin(2 * math.pi * cutoff_ratio * k) / (math.pi * k)
        kernel.append(sinc * (0.54 - 0.46 * math.cos(2 * math.pi * n / (taps - 1))))
    norm = sum(kernel)
    kernel = [k / norm for k in kernel]
    count = len(samples)
    out = [0.0] * count
    for i in range(count):
        acc = 0.0
        for j, weight in enumerate(kernel):
            idx = i + j - half
            if 0 <= idx < count:
                acc += samples[idx] * weight
        out[i] = acc
    return out


def resample(samples: array, src_rate: int, dst_rate: int = INTERNAL_RATE) -> array:
    if src_rate == dst_rate or not samples:
        return array("h", samples)
    source = _lowpass(samples, 0.45 * dst_rate / src_rate) if dst_rate < src_rate else list(samples)
    ratio = src_rate / dst_rate
    length = int(len(source) / ratio)
    out = array("h", bytes(2 * length))
    last = len(source) - 1
    for i in range(length):
        pos = i * ratio
        left = int(pos)
        frac = pos - left
        right = left + 1 if left < last else last
        value = source[left] * (1.0 - frac) + source[right] * frac
        out[i] = max(-32768, min(32767, int(round(value))))
    return out


def decode_telephony(payload: bytes, rate: int = 8000) -> array:
    """8 kHz G.711 mu-law frames -> 16 kHz PCM. The SIP media seam."""
    return resample(mulaw_decode(payload), rate, INTERNAL_RATE)


def to_internal(samples: array, rate: int) -> array:
    return resample(samples, rate, INTERNAL_RATE)


# --- framing and levels -----------------------------------------------------
def frames(samples: array, rate: int = INTERNAL_RATE, frame_ms: int = 20):
    size = rate * frame_ms // 1000
    for start in range(0, len(samples) - size + 1, size):
        yield samples[start:start + size]


def dbfs(frame: array) -> float:
    if not frame:
        return -120.0
    energy = sum(s * s for s in frame) / len(frame)
    return 10 * math.log10(energy / (32768.0 ** 2)) if energy > 0 else -120.0


def duration_ms(samples: array, rate: int = INTERNAL_RATE) -> float:
    return 1000.0 * len(samples) / rate


def silence(ms: int, rate: int = INTERNAL_RATE) -> array:
    return array("h", bytes(2 * (rate * ms // 1000)))
