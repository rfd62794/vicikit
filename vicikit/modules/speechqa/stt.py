"""Local speech-to-text. Default: faster-whisper (CTranslate2, int8 on CPU). No cloud APIs.

A transcriber takes 16 kHz float32 mono audio and returns segments:
    [{"start": s, "end": s, "text": str, "words": [{"start", "end", "word"}]}]
"""
from __future__ import annotations

import json
import os
import threading
from typing import Any, Dict, List, Optional

import numpy as np

MODELS_DIR = os.environ.get("VICI_WHISPER_MODELS", "/workspace/models-speechqa/whisper")
DEFAULT_MODEL = os.environ.get("VICI_WHISPER_MODEL", "base.en")


class WhisperTranscriber:
    name = "faster-whisper"

    def __init__(self, model: str = DEFAULT_MODEL, *, models_dir: str = MODELS_DIR, threads: int = 4,
                 beam_size: int = 5, compute_type: str = "int8"):
        from faster_whisper import WhisperModel
        self.model_name = model
        self.beam_size = beam_size
        self._lock = threading.Lock()
        self.model = WhisperModel(model, device="cpu", compute_type=compute_type, download_root=models_dir,
                                  cpu_threads=threads)

    @staticmethod
    def available() -> bool:
        try:
            import faster_whisper  # noqa: F401
            return True
        except ImportError:
            return False

    @property
    def label(self) -> str:
        return f"{self.name}:{self.model_name}"

    def transcribe(self, audio: np.ndarray, *, vad: bool = True, prompt: Optional[str] = None) -> List[Dict[str, Any]]:
        if len(audio) < 1600:
            return []
        with self._lock:                       # CTranslate2 models are not re-entrant across threads
            segs, _info = self.model.transcribe(np.ascontiguousarray(audio, dtype=np.float32), language="en", beam_size=self.beam_size,
                                                word_timestamps=True, vad_filter=vad, condition_on_previous_text=False,
                                                initial_prompt=prompt,
                                                vad_parameters={"min_silence_duration_ms": 300} if vad else None)
            out = []
            for s in segs:
                if s.no_speech_prob > 0.8 and s.avg_logprob < -1.0:
                    continue
                out.append({"start": round(s.start, 2), "end": round(s.end, 2), "text": s.text.strip(),
                            "words": [{"start": round(w.start, 2), "end": round(w.end, 2), "word": w.word}
                                      for w in (s.words or [])]})
        return out


class ScriptTranscriber:
    """Perfect transcriber for tests: replays the ground-truth timings of a rendered synthetic call.

    ``channel`` (0 agent / 1 customer / None both) mimics transcribing one side of a stereo file."""
    name = "script"
    label = "script (ground truth)"

    def __init__(self, truth_path: str):
        with open(truth_path) as fh:
            self.truth = json.load(fh)

    def segments(self, channel: Optional[int] = None) -> List[Dict[str, Any]]:
        out = []
        for t in self.truth["timings"]:
            if channel is not None and (t["speaker"] == "agent") != (channel == 0):
                continue
            ws = t["text"].split()
            dur = (t["end"] - t["start"]) / max(1, len(ws))
            out.append({"start": t["start"], "end": t["end"], "text": t["text"],
                        "words": [{"start": round(t["start"] + i * dur, 2), "end": round(t["start"] + (i + 1) * dur, 2),
                                   "word": " " + w} for i, w in enumerate(ws)],
                        "_speaker": t["speaker"]})
        return out


_SHARED: Dict[str, WhisperTranscriber] = {}


def shared_whisper(model: str = DEFAULT_MODEL, **kw) -> WhisperTranscriber:
    """One loaded model per process (the dashboard, CLI and MCP server share it)."""
    if model not in _SHARED:
        _SHARED[model] = WhisperTranscriber(model, **kw)
    return _SHARED[model]
