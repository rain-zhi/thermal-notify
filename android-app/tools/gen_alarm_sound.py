#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 Python 标准库本地生成循环警报音 res/raw/alarm_sound.wav（不下载外部音频）。"""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

SAMPLE_RATE = 44100
DURATION_SEC = 2.0
OUT_PATH = Path(__file__).resolve().parent.parent / "res" / "raw" / "alarm_sound.wav"


def envelope(t: float, length: float, ramp: float = 0.008) -> float:
    if t < ramp:
        return t / ramp
    if t > length - ramp:
        return max(0.0, (length - t) / ramp)
    return 1.0


def main() -> int:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    frames = bytearray()
    n = int(SAMPLE_RATE * DURATION_SEC)
    # 每 0.25 秒交替 980Hz / 1300Hz 双音，带 8ms 起落包络避免爆音，整段首尾归零可无缝循环。
    segment = 0.25
    for i in range(n):
        t = i / SAMPLE_RATE
        seg_idx = int(t / segment)
        seg_t = t - seg_idx * segment
        freq = 980.0 if seg_idx % 2 == 0 else 1300.0
        env = envelope(seg_t, segment)
        # 基频 + 少量三次谐波，提高穿透力
        sample = math.sin(2.0 * math.pi * freq * seg_t) + 0.35 * math.sin(2.0 * math.pi * 3.0 * freq * seg_t)
        sample *= env * 0.78
        sample = max(-1.0, min(1.0, sample))
        frames += struct.pack("<h", int(sample * 32767))
    with wave.open(str(OUT_PATH), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(frames))
    print("generated %s bytes=%d duration=%.1fs" % (OUT_PATH, len(frames), DURATION_SEC))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
