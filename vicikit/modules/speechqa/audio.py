"""Audio I/O via ffmpeg (no PyAV): decode anything to float32 PCM, write WAV/MP3, simple VAD."""
from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path
from typing import List, Tuple

import numpy as np

SR = 16000


def have_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def load(path: str, sr: int = SR, channels: int = 1) -> np.ndarray:
    """Decode ``path`` to float32 at ``sr``. channels=2 returns shape (n, 2) (mono files are duplicated)."""
    p = str(path)
    if p.endswith(".wav") and not have_ffmpeg():  # pragma: no cover - fallback
        with wave.open(p) as w:
            a = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
            a = a.reshape(-1, w.getnchannels())
            return a if channels == 2 else a.mean(axis=1)
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", p, "-f", "f32le", "-ac", str(channels),
                          "-ar", str(sr), "-"], capture_output=True, check=True).stdout
    a = np.frombuffer(raw, np.float32).copy()
    return a.reshape(-1, 2) if channels == 2 else a


def channels_of(path: str) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=channels",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True).stdout.strip()
    try:
        return int(out.splitlines()[0])
    except (ValueError, IndexError):
        return 1


def duration(path: str) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True).stdout.strip()
    try:
        return float(out)
    except ValueError:
        return 0.0


def write_wav(path: str, audio: np.ndarray, sr: int) -> str:
    a = np.clip(audio, -1, 1)
    a = (a * 32767).astype(np.int16)
    ch = 1 if a.ndim == 1 else a.shape[1]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(a.tobytes())
    return str(path)


def telephony(src: str, dst: str, *, mono: bool = False, mp3: bool = False) -> str:
    """Band-limit to 300-3400 Hz at 8 kHz (what a VICIdial/Asterisk recording sounds like)."""
    args = ["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", src, "-af", "highpass=f=300,lowpass=f=3400", "-ar", "8000"]
    if mono:
        args += ["-ac", "1"]
    if mp3:
        args += ["-codec:a", "libmp3lame", "-b:a", "16k"]
    subprocess.run(args + [dst], check=True, capture_output=True)
    return dst


def resample(a: np.ndarray, src: int, dst: int) -> np.ndarray:
    if src == dst or len(a) == 0:
        return a
    n = int(round(len(a) * dst / src))
    return np.interp(np.linspace(0, len(a) - 1, n), np.arange(len(a)), a).astype(np.float32)


def frame_energy(a: np.ndarray, sr: int = SR, frame: float = 0.02) -> np.ndarray:
    n = int(sr * frame)
    if len(a) < n:
        return np.zeros(0, np.float32)
    m = len(a) // n
    f = a[: m * n].reshape(m, n)
    return np.sqrt((f ** 2).mean(axis=1) + 1e-12)


def vad(a: np.ndarray, sr: int = SR, frame: float = 0.02, min_speech: float = 0.25, min_gap: float = 0.35,
        rel: float = 0.12, floor: float = 0.004) -> List[Tuple[float, float]]:
    """Energy VAD: speech spans [(start, end)] in seconds. Threshold adapts to the file's loudness."""
    e = frame_energy(a, sr, frame)
    if not len(e):
        return []
    thr = max(floor, rel * float(np.percentile(e, 95)))
    on = e > thr
    spans, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            spans.append([start, i])
            start = None
    if start is not None:
        spans.append([start, len(on)])
    merged: List[List[int]] = []
    for s in spans:
        if merged and (s[0] - merged[-1][1]) * frame < min_gap:
            merged[-1][1] = s[1]
        else:
            merged.append(s)
    return [(s * frame, e_ * frame) for s, e_ in merged if (e_ - s) * frame >= min_speech]
