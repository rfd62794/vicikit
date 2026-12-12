"""Simple diarization.

* Dual-channel (stereo) recordings: the channel *is* the speaker (agent left, customer right). Per-channel
  energy VAD also gives exact talk time, overlaps (talk-over) and silences.
* Mono recordings (VICIdial's ``-all`` mix): split the ASR words into utterances at pauses, embed each
  utterance with a log-mel + pitch summary, k-means into two voices, then name the voices: the one using
  more agent language ("my name is", "calling from", "recorded") is the agent.
"""
from __future__ import annotations

from typing import Any, Dict, List, Sequence, Tuple

import numpy as np

from . import audio
from .textutil import phrase_score

AGENT_CUES = ["my name is", "calling from", "this call may be recorded", "recorded for quality",
              "i understand", "have a great day", "thank you for your time", "attempt to collect a debt",
              "do not call list", "appointment", "technician", "assessment", "payment plan", "offer"]
CUSTOMER_CUES = ["hello", "who is this", "not interested", "call me back", "how did you get my number",
                 "take me off your list", "i'll think about it", "you too bye", "sounds good thank you"]


def _mel_filters(sr: int, n_fft: int, n_mels: int = 32) -> np.ndarray:
    def hz2mel(h):
        return 2595 * np.log10(1 + h / 700)

    def mel2hz(m):
        return 700 * (10 ** (m / 2595) - 1)
    pts = mel2hz(np.linspace(hz2mel(80), hz2mel(min(sr / 2, 3800)), n_mels + 2))
    bins = np.floor((n_fft + 1) * pts / sr).astype(int)
    fb = np.zeros((n_mels, n_fft // 2 + 1))
    for i in range(1, n_mels + 1):
        l, c, r = bins[i - 1], bins[i], bins[i + 1]
        for k in range(l, c):
            fb[i - 1, k] = (k - l) / max(1, c - l)
        for k in range(c, r):
            fb[i - 1, k] = (r - k) / max(1, r - c)
    return fb


def _pitch(frame: np.ndarray, sr: int) -> float:
    f = frame - frame.mean()
    if np.abs(f).max() < 1e-3:
        return 0.0
    ac = np.correlate(f, f, "full")[len(f) - 1:]
    lo, hi = int(sr / 400), int(sr / 70)
    if hi >= len(ac):
        return 0.0
    k = lo + int(np.argmax(ac[lo:hi]))
    return sr / k if ac[k] > 0.3 * ac[0] else 0.0


def embed(a: np.ndarray, sr: int = audio.SR) -> np.ndarray:
    """Utterance embedding: mean cepstra (DCT of 32 log-mels, c1-c14) + median pitch (weighted x6).

    Evaluated on rendered mono mixes (8 kHz mp3): clusters two TTS voices ~80% of utterances correctly, versus
    ~67% for mean/std log-mel; the pitch terms carry most of the separation between male/female voices."""
    n_fft, hop = 512, 160
    if len(a) < n_fft:
        a = np.pad(a, (0, n_fft - len(a)))
    frames = np.lib.stride_tricks.sliding_window_view(a, n_fft)[::hop] * np.hanning(n_fft)
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    mel = np.log(spec @ _mel_filters(sr, n_fft).T + 1e-8)
    e = mel.mean(axis=1)
    voiced = e > np.percentile(e, 50)
    mv = mel[voiced] if voiced.sum() > 3 else mel
    k = np.arange(mel.shape[1])
    dct = np.cos(np.pi / mel.shape[1] * (k[:, None] + 0.5) * np.arange(1, 15)[None, :])
    cep = (mv @ dct).mean(axis=0)
    p = [_pitch(fr, sr) for fr in frames[voiced][::2]]
    p = [x for x in p if x > 0]
    f0 = float(np.median(p)) if p else 0.0
    return np.concatenate([cep, [f0 / 10.0] * 6])


def kmeans2(x: np.ndarray, iters: int = 30, seeds: int = 8) -> np.ndarray:
    if len(x) < 2:
        return np.zeros(len(x), int)
    mu, sd = x.mean(axis=0), x.std(axis=0) + 1e-6
    z = (x - mu) / sd
    best, best_cost = np.zeros(len(x), int), np.inf
    rng = np.random.default_rng(0)
    for _ in range(seeds):
        c = z[rng.choice(len(z), 2, replace=False)]
        for _ in range(iters):
            lab = np.argmin(((z[:, None, :] - c[None]) ** 2).sum(-1), axis=1)
            new = np.array([z[lab == k].mean(axis=0) if (lab == k).any() else c[k] for k in range(2)])
            if np.allclose(new, c):
                break
            c = new
        cost = ((z - c[lab]) ** 2).sum()
        if cost < best_cost and len(set(lab)) == 2:
            best, best_cost = lab, cost
    return best


def utterances(segments: Sequence[Dict[str, Any]], gap: float = 0.35) -> List[Dict[str, Any]]:
    """Re-split ASR segments into utterances at word gaps >= ``gap`` seconds."""
    out: List[Dict[str, Any]] = []
    for s in segments:
        ws = s.get("words") or []
        if not ws:
            out.append({"start": s["start"], "end": s["end"], "text": s["text"]})
            continue
        cur = [ws[0]]
        for w in ws[1:]:
            if w["start"] - cur[-1]["end"] >= gap:
                out.append({"start": cur[0]["start"], "end": cur[-1]["end"], "text": "".join(x["word"] for x in cur).strip()})
                cur = [w]
            else:
                cur.append(w)
        out.append({"start": cur[0]["start"], "end": cur[-1]["end"], "text": "".join(x["word"] for x in cur).strip()})
    return [u for u in out if u["text"]]


def cue_score(text: str) -> float:
    a = sum(1 for c in AGENT_CUES if phrase_score(text, c) >= 0.85)
    c = sum(1 for c in CUSTOMER_CUES if phrase_score(text, c) >= 0.85)
    return a - c


def diarize_mono(a: np.ndarray, segments: Sequence[Dict[str, Any]], sr: int = audio.SR) -> List[Dict[str, Any]]:
    utts = utterances(segments)
    if not utts:
        return []
    feats = np.array([embed(a[int(u["start"] * sr): max(int(u["end"] * sr), int(u["start"] * sr) + 400)], sr)
                      for u in utts])
    cues = np.sign([cue_score(u["text"]) for u in utts]).astype(float)[:, None]    # agent-ish language nudges the clustering
    lab = kmeans2(np.concatenate([feats, cues], axis=1)) if len(utts) >= 3 else np.zeros(len(utts), int)
    # name the voices: agent-style language first, then who talks more (agents carry the script), then "customer picks up first"
    score = {k: sum(cue_score(u["text"]) for u, l in zip(utts, lab) if l == k) for k in (0, 1)}
    words_k = {k: sum(len(u["text"].split()) for u, l in zip(utts, lab) if l == k) for k in (0, 1)}
    tot_w = max(1, words_k[0] + words_k[1])
    diff = (score[0] - score[1]) + 3.0 * (words_k[0] - words_k[1]) / tot_w
    if abs(diff) < 1e-9:
        agent_k = 1 - int(lab[0])
    else:
        agent_k = 0 if diff > 0 else 1
    return [{**u, "speaker": "agent" if l == agent_k else "customer"} for u, l in zip(utts, lab)]


def channel_activity(st: np.ndarray, sr: int = audio.SR) -> Dict[str, List[Tuple[float, float]]]:
    """Per-channel VAD spans for a stereo (agent L, customer R) recording."""
    # a shared absolute floor stops one silent channel's noise being treated as speech
    floor = 0.02 * float(np.percentile(np.abs(st), 99.5))
    return {"agent": audio.vad(st[:, 0], sr, floor=max(0.004, floor)),
            "customer": audio.vad(st[:, 1], sr, floor=max(0.004, floor))}


def overlaps(spans: Dict[str, List[Tuple[float, float]]], min_overlap: float = 0.5) -> List[Dict[str, Any]]:
    """Talk-over events: a speaker starts while the other is mid-utterance for >= min_overlap seconds."""
    ev = []
    for who, other in (("agent", "customer"), ("customer", "agent")):
        for s, e in spans.get(who, []):
            for os_, oe in spans.get(other, []):
                if os_ < s < oe and min(e, oe) - s >= min_overlap:
                    ev.append({"by": who, "at": round(s, 2), "seconds": round(min(e, oe) - s, 2)})
                    break
    return sorted(ev, key=lambda x: x["at"])


def silences(spans: Sequence[Tuple[float, float]], min_gap: float) -> List[Dict[str, float]]:
    """Gaps >= min_gap between consecutive speech spans (union of speakers)."""
    if not spans:
        return []
    merged: List[List[float]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [{"at": round(merged[i][1], 2), "seconds": round(merged[i + 1][0] - merged[i][1], 2)}
            for i in range(len(merged) - 1) if merged[i + 1][0] - merged[i][1] >= min_gap]
