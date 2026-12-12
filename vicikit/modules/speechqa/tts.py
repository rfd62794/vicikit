"""Local text-to-speech (Piper ONNX voices) and call rendering: script -> stereo + mono recordings.

Output per call (VICIdial-style names):
  <call_id>-stereo.wav   8 kHz, agent on the left, customer on the right (dual-channel recording)
  <call_id>-all.mp3      8 kHz mono mix (what VICIdial's ``-all`` recording sounds like)
  <call_id>.json         the script with exact turn timings (ground truth)
"""
from __future__ import annotations

import json
import zlib
import os
import random
import tempfile
from collections import OrderedDict
from pathlib import Path
from typing import Dict, List, Optional

import numpy as np

from . import audio
from .scripts import CallScript

VOICES_DIR = os.environ.get("VICI_PIPER_VOICES", "/workspace/models-speechqa/piper")


class ToneTTS:
    """Dependency-free stand-in for tests: a voiced buzz per word with a speaker-specific pitch."""
    sample_rate = 22050

    def synth(self, text: str, voice: str, length_scale: float = 1.0) -> np.ndarray:
        sr = self.sample_rate
        f0 = 110 + (sum(map(ord, voice)) % 9) * 22
        out = []
        for _ in text.split():
            n = int(sr * 0.28 * length_scale)
            t = np.arange(n) / sr
            w = sum(np.sin(2 * np.pi * f0 * h * t) / h for h in range(1, 6))
            out += [0.25 * w * np.hanning(n), np.zeros(int(sr * 0.06), np.float32)]
        return np.concatenate(out).astype(np.float32) if out else np.zeros(1, np.float32)


class PiperTTS:
    def __init__(self, voices_dir: str = VOICES_DIR, max_loaded: int = 4):
        from piper import PiperVoice, SynthesisConfig  # noqa: F401  (import check)
        self.dir = Path(voices_dir)
        self.max_loaded = max_loaded
        self._voices: "OrderedDict[str, object]" = OrderedDict()
        self.sample_rate = 22050

    @staticmethod
    def available(voices_dir: str = VOICES_DIR) -> bool:
        try:
            import piper  # noqa: F401
        except ImportError:
            return False
        return any(Path(voices_dir).glob("*.onnx"))

    def voices(self) -> List[str]:
        return sorted(p.stem for p in self.dir.glob("*.onnx"))

    def _voice(self, name: str):
        from piper import PiperVoice
        if name in self._voices:
            self._voices.move_to_end(name)
            return self._voices[name]
        path = self.dir / f"{name}.onnx"
        if not path.exists():
            raise FileNotFoundError(f"Piper voice {name} not found in {self.dir}")
        v = PiperVoice.load(str(path))
        self._voices[name] = v
        while len(self._voices) > self.max_loaded:
            self._voices.popitem(last=False)
        return v

    def synth(self, text: str, voice: str, length_scale: float = 1.0) -> np.ndarray:
        from piper import SynthesisConfig
        v = self._voice(voice)
        cfg = SynthesisConfig(length_scale=length_scale, noise_scale=0.667, noise_w_scale=0.8)
        chunks = list(v.synthesize(text, syn_config=cfg))
        if not chunks:
            return np.zeros(1, np.float32)
        sr = chunks[0].sample_rate
        a = np.concatenate([c.audio_float_array for c in chunks]).astype(np.float32)
        return audio.resample(a, sr, self.sample_rate)


def default_tts():
    return PiperTTS() if PiperTTS.available() else ToneTTS()


def _level(a: np.ndarray, rms: float) -> np.ndarray:
    r = float(np.sqrt((a ** 2).mean() + 1e-12))
    return a * (rms / r) if r > 1e-6 else a


def render(script: CallScript, out_dir: str, tts=None, *, noise: float = 0.003) -> Dict[str, str]:
    """Synthesize every turn, lay them on a timeline (gaps, talk-over), write stereo/mono/ground truth."""
    tts = tts or default_tts()
    sr = tts.sample_rate
    rng = random.Random(script.call_id)
    cust_rate = rng.uniform(0.95, 1.1)
    pieces, t, prev_end = [], 0.35, 0.0
    timings = []
    for turn in script.turns:
        voice = script.agent_voice if turn.speaker == "agent" else script.customer_voice
        rate = script.rate if turn.speaker == "agent" else cust_rate
        a = _level(tts.synth(turn.text, voice, rate), 0.08 if turn.speaker == "agent" else 0.07)
        start = max(0.0, prev_end - turn.overlap) if turn.overlap else prev_end + turn.gap
        if not pieces:
            start = t
        end = start + len(a) / sr
        pieces.append((turn.speaker, start, a))
        timings.append({"speaker": turn.speaker, "start": round(start, 3), "end": round(end, 3), "text": turn.text,
                        "tags": turn.tags})
        prev_end = max(prev_end, end)
    total = int((prev_end + 0.6) * sr)
    st = np.zeros((total, 2), np.float32)
    nrng = np.random.default_rng(zlib.crc32(script.call_id.encode()))
    st += nrng.normal(0, noise, st.shape).astype(np.float32)
    for spk, start, a in pieces:
        i = int(start * sr)
        ch = 0 if spk == "agent" else 1
        st[i:i + len(a), ch] += a[: max(0, total - i)]
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    base = out / script.call_id
    with tempfile.TemporaryDirectory() as td:
        hi = audio.write_wav(os.path.join(td, "hi.wav"), st, sr)
        stereo = audio.telephony(hi, f"{base}-stereo.wav")
        mono = audio.telephony(hi, f"{base}-all.mp3", mono=True, mp3=True)
    gt = script.to_dict()
    gt["timings"] = timings
    gt["duration"] = round(prev_end + 0.6, 2)
    with open(f"{base}.json", "w") as fh:
        json.dump(gt, fh, indent=1)
    return {"stereo": stereo, "mono": mono, "truth": f"{base}.json", "duration": gt["duration"]}
