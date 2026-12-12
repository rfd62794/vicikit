"""Recording -> diarized transcript -> scorecard."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np

from . import audio, diarize
from .scorecard import Form, Scorecard, Transcript
from .stt import ScriptTranscriber

VOCAB = "Lakeview Home Energy, Harbor Point Recovery, Lakeside Utilities, do not call list, mini-Miranda."


def transcribe(path: str, transcriber, *, prefer_stereo: bool = True, vocab: str = VOCAB) -> Transcript:
    """Transcribe + diarize one recording. Stereo files are split by channel; mono files are clustered."""
    ch = audio.channels_of(path)
    if ch >= 2 and prefer_stereo:
        st = audio.load(path, channels=2)
        spans = diarize.channel_activity(st)
        utts: List[Dict[str, Any]] = []
        for idx, spk in ((0, "agent"), (1, "customer")):
            if isinstance(transcriber, ScriptTranscriber):
                segs = transcriber.segments(channel=idx)
            else:
                segs = transcriber.transcribe(st[:, idx], prompt=vocab)
            utts += [{**u, "speaker": spk} for u in diarize.utterances(segs, gap=0.6)]
        utts.sort(key=lambda u: u["start"])
        return Transcript(utterances=utts, duration=len(st) / audio.SR, stereo=True, spans=spans,
                          engine=getattr(transcriber, "label", ""))
    a = audio.load(path)
    if isinstance(transcriber, ScriptTranscriber):
        segs = transcriber.segments()
    else:
        segs = transcriber.transcribe(a, prompt=vocab)
    utts = diarize.diarize_mono(a, segs)
    return Transcript(utterances=utts, duration=len(a) / audio.SR, stereo=False, engine=getattr(transcriber, "label", ""))


def speech_ratio(path: str) -> float:
    a = audio.load(path)
    spans = audio.vad(a)
    return sum(e - s for s, e in spans) / max(1e-6, len(a) / audio.SR)


def diarization_accuracy(tr: Transcript, truth: Dict[str, Any]) -> Optional[float]:
    """Share of transcript speech time attributed to the right speaker (vs the rendered ground truth)."""
    tim = truth.get("timings") or []
    if not tr.utterances or not tim:
        return None
    ok = tot = 0.0
    for u in tr.utterances:
        dur = max(0.01, u["end"] - u["start"])
        best, who = 0.0, None
        for t in tim:
            ov = min(u["end"], t["end"]) - max(u["start"], t["start"])
            if ov > best:
                best, who = ov, t["speaker"]
        tot += dur
        ok += dur if who == u["speaker"] else 0.0
    return ok / tot if tot else None


def analyze(path: str, transcriber, form: Form, *, list_type: str = "", prefer_stereo: bool = True,
            companies: Optional[List[str]] = None) -> Dict[str, Any]:
    t0 = time.time()
    tr = transcribe(path, transcriber, prefer_stereo=prefer_stereo)
    t1 = time.time()
    card = form.score(tr, list_type=list_type, companies=companies)
    return {"transcript": tr, "card": card, "transcribe_sec": round(t1 - t0, 2), "score_sec": round(time.time() - t1, 3)}
