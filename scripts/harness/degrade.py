from __future__ import annotations

from array import array
import math
import random

SAMPLE_LIMIT = 32767


def _samples(pcm: bytes) -> array:
    data = array("h")
    data.frombytes(pcm[: len(pcm) // 2 * 2])
    return data


def add_noise(pcm: bytes, snr_db: float = 15.0, seed: int = 7) -> bytes:
    data = _samples(pcm)
    if not data:
        return pcm
    rms = math.sqrt(sum(s * s for s in data) / len(data)) or 1.0
    noise_rms = rms / (10 ** (snr_db / 20))
    rng = random.Random(seed)
    noisy = array("h", (max(-SAMPLE_LIMIT, min(SAMPLE_LIMIT, int(s + rng.gauss(0, noise_rms)))) for s in data))
    return noisy.tobytes()


def telephone(pcm: bytes) -> bytes:
    data = _samples(pcm)
    narrow = [sum(data[i:i + 3]) // 3 for i in range(0, len(data) - 2, 3)]
    coarse = [int(math.copysign(math.log1p(abs(s) / 256) / math.log1p(SAMPLE_LIMIT / 256), s) * 127) for s in narrow]
    restored = [int(math.copysign(math.expm1(abs(c) / 127 * math.log1p(SAMPLE_LIMIT / 256)) * 256, c)) for c in coarse]
    return array("h", (v for s in restored for v in (s, s, s))).tobytes()


def apply_degradation(name: str, pcm: bytes) -> bytes:
    if name == "none":
        return pcm
    if name == "noise":
        return add_noise(pcm)
    if name == "phone":
        return telephone(add_noise(pcm, snr_db=25.0))
    raise ValueError(f"Unknown degradation: {name}")
