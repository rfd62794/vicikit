"""Configurable QA scorecards applied to a diarized transcript."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from . import textutil as tu
from .diarize import overlaps, silences

FORMS_DIR = os.path.join(os.path.dirname(__file__), "forms")


@dataclass
class Transcript:
    utterances: List[Dict[str, Any]]                     # {start, end, text, speaker: agent|customer}
    duration: float
    stereo: bool = False
    spans: Optional[Dict[str, List[Tuple[float, float]]]] = None   # per-speaker VAD spans (stereo)
    engine: str = ""

    def text(self, speaker: Optional[str] = None) -> str:
        return " ".join(u["text"] for u in self.utterances if speaker in (None, u["speaker"]))

    def speech_spans(self, speaker: str) -> List[Tuple[float, float]]:
        if self.spans and self.spans.get(speaker) is not None:
            return list(self.spans[speaker])
        return [(u["start"], u["end"]) for u in self.utterances if u["speaker"] == speaker]


@dataclass
class Result:
    id: str
    label: str
    applicable: bool
    score: Optional[float]           # 0..1 or None when not applicable
    passed: Optional[bool]
    critical: bool = False
    auto_fail: bool = False
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    detail: str = ""


@dataclass
class Scorecard:
    form: str
    score: float                     # 0..100 after auto-fail
    raw_score: float                 # 0..100 before auto-fail
    passed: bool
    auto_failed: bool
    results: List[Result]
    metrics: Dict[str, Any]

    def result(self, cid: str) -> Optional[Result]:
        return next((r for r in self.results if r.id == cid), None)

    def to_dict(self) -> Dict[str, Any]:
        return {"form": self.form, "score": self.score, "raw_score": self.raw_score, "passed": self.passed,
                "auto_failed": self.auto_failed, "metrics": self.metrics,
                "results": [r.__dict__ for r in self.results]}


class Form:
    def __init__(self, spec: Dict[str, Any]):
        self.spec = spec
        self.name = spec.get("name", "QA form")
        self.pass_mark = float(spec.get("pass_mark", 80))
        self.threshold = float(spec.get("threshold", 0.8))
        self.companies = [c for c in spec.get("companies", [])]
        self.criteria = list(spec.get("criteria", []))

    @classmethod
    def load(cls, path: Optional[str] = None) -> "Form":
        with open(path or os.path.join(FORMS_DIR, "default.yaml")) as fh:
            return cls(yaml.safe_load(fh))

    def ids(self) -> List[str]:
        return [c["id"] for c in self.criteria]

    def labels(self) -> Dict[str, str]:
        return {c["id"]: c.get("label", c["id"]) for c in self.criteria}

    # ------------------------------------------------------------------ helpers
    def _hit(self, text: str, phrases: Sequence[str], thr: Optional[float] = None):
        return tu.find_phrase(text, phrases, thr or self.threshold)

    def score(self, tr: Transcript, *, list_type: str = "", companies: Optional[List[str]] = None) -> Scorecard:
        utts = sorted(tr.utterances, key=lambda u: u["start"])
        agent = [u for u in utts if u["speaker"] == "agent"]
        cust = [u for u in utts if u["speaker"] == "customer"]
        a_secs = sum(e - s for s, e in tr.speech_spans("agent"))
        c_secs = sum(e - s for s, e in tr.speech_spans("customer"))
        all_spans = tr.speech_spans("agent") + tr.speech_spans("customer")
        metrics: Dict[str, Any] = {"duration": round(tr.duration, 1), "agent_talk_sec": round(a_secs, 1),
                                   "customer_talk_sec": round(c_secs, 1),
                                   "talk_ratio": round(a_secs / (a_secs + c_secs), 3) if a_secs + c_secs else None,
                                   "stereo": tr.stereo, "engine": tr.engine, "agent_words": len(tu.words(tr.text("agent"))),
                                   "customer_words": len(tu.words(tr.text("customer")))}
        results: List[Result] = []
        for c in self.criteria:
            r = self._criterion(c, tr, utts, agent, cust, all_spans, metrics, list_type, companies or self.companies)
            results.append(r)
        app = [(r, c) for r, c in zip(results, self.criteria) if r.applicable and r.score is not None]
        wsum = sum(float(c.get("weight", 1)) for _, c in app)
        raw = 100.0 * sum(r.score * float(c.get("weight", 1)) for r, c in app) / wsum if wsum else 0.0
        af = any(r.auto_fail and r.passed is False for r in results)
        final = 0.0 if af else raw
        return Scorecard(form=self.name, score=round(final, 1), raw_score=round(raw, 1),
                         passed=(final >= self.pass_mark and not af), auto_failed=af, results=results, metrics=metrics)

    def _criterion(self, c, tr, utts, agent, cust, all_spans, metrics, list_type, companies) -> Result:
        kind, cid = c["kind"], c["id"]
        base = dict(id=cid, label=c.get("label", cid), critical=bool(c.get("critical")), auto_fail=bool(c.get("auto_fail")))
        lts = c.get("applies_to_list_types")
        if lts and list_type not in lts:
            return Result(**base, applicable=False, score=None, passed=None, detail=f"n/a for list type {list_type or '?'}")
        t0 = agent[0]["start"] if agent else 0.0

        if kind == "greeting":
            # agent speech in the opening window, before the customer's 2nd turn ("sorry, who is this with?")
            cut = cust[1]["start"] if len(cust) > 1 else 1e9
            win = [u for u in agent if u["start"] <= min(cut, t0 + float(c.get("window_seconds", 14))) ]
            text = " ".join(u["text"] for u in win)
            sid = self._hit(text, c.get("self_id", []))
            co = self._hit(text, companies, max(0.75, self.threshold - 0.05))
            ok = bool(sid and co)
            ev = [{"t": win[0]["start"], "text": text[:160]}] if win else []
            miss = [n for n, h in (("self-introduction", sid), ("company name", co)) if not h]
            return Result(**base, applicable=True, score=1.0 if ok else (0.5 if (sid or co) else 0.0), passed=ok,
                          evidence=ev, detail="ok" if ok else "missing " + " and ".join(miss))

        if kind in ("phrase", "phrase_all"):
            lim = t0 + float(c.get("within_seconds", 1e9))
            win = [u for u in agent if u["start"] <= lim]
            text = " ".join(u["text"] for u in win)
            phrases = c.get("phrases", [])
            if kind == "phrase":
                h = self._hit(text, phrases)
                ok = bool(h)
                ev = [{"t": u["start"], "text": u["text"]} for u in win if self._hit(u["text"], phrases)][:1]
                return Result(**base, applicable=True, score=1.0 if ok else 0.0, passed=ok, evidence=ev,
                              detail=f"heard '{h[0]}' ({h[1]:.2f})" if ok else "not heard")
            hits = [(p, tu.phrase_score(text, p)) for p in phrases]
            got = [p for p, s in hits if s >= self.threshold]
            ok = len(got) == len(phrases)
            return Result(**base, applicable=True, score=len(got) / max(1, len(phrases)), passed=ok,
                          evidence=[{"phrase": p, "match": round(s, 2)} for p, s in hits],
                          detail="complete" if ok else "missing: " + "; ".join(p for p in phrases if p not in got))

        if kind == "objections":
            found, handled = [], 0
            for i, u in enumerate(utts):
                if u["speaker"] != "customer":
                    continue
                h = self._hit(u["text"], c.get("objection_cues", []))
                if not h:
                    continue
                reply = []
                for v in utts[i + 1:]:
                    if v["speaker"] == "customer" and reply:
                        break
                    if v["speaker"] == "agent":
                        reply.append(v["text"])
                rtext = " ".join(reply)
                ack = self._hit(rtext, c.get("ack", []))
                resp = self._hit(rtext, c.get("respond", [])) or ("?" in rtext and len(tu.words(rtext)) > 6)
                ok = bool(ack and resp)
                handled += ok
                found.append({"t": u["start"], "objection": u["text"], "reply": rtext[:200], "handled": ok})
            if not found:
                return Result(**base, applicable=False, score=None, passed=None, detail="no objections raised")
            sc = handled / len(found)
            return Result(**base, applicable=True, score=sc, passed=sc >= 0.999, evidence=found,
                          detail=f"{handled}/{len(found)} handled")

        if kind == "prohibited":
            ev = []
            for u in agent:
                h = self._hit(u["text"], c.get("phrases", []), max(self.threshold, 0.86))
                if h:
                    ev.append({"t": u["start"], "phrase": h[0], "text": u["text"]})
            ok = not ev
            return Result(**base, applicable=True, score=1.0 if ok else 0.0, passed=ok, evidence=ev,
                          detail="clean" if ok else f"{len(ev)} hit(s): " + ", ".join(sorted({e['phrase'] for e in ev})))

        if kind == "dnc":
            for i, u in enumerate(utts):
                if u["speaker"] == "customer" and self._hit(u["text"], c.get("request_cues", [])):
                    reply = [v["text"] for v in utts[i + 1:i + 4] if v["speaker"] == "agent"]
                    ok = bool(self._hit(" ".join(reply), c.get("confirm", [])))
                    return Result(**base, applicable=True, score=1.0 if ok else 0.0, passed=ok,
                                  evidence=[{"t": u["start"], "request": u["text"], "reply": " ".join(reply)[:200]}],
                                  detail="request confirmed" if ok else "DNC request not confirmed")
            return Result(**base, applicable=False, score=None, passed=None, detail="no DNC request")

        if kind == "closing":
            tail = " ".join(u["text"] for u in agent[-2:])
            h = self._hit(tail, c.get("phrases", []))
            return Result(**base, applicable=bool(agent), score=1.0 if h else 0.0, passed=bool(h),
                          evidence=[{"text": tail[:160]}], detail="ok" if h else "no professional close")

        if kind == "sentiment":
            end = tr.duration * 0.6
            c_end = tu.sentiment(" ".join(u["text"] for u in cust if u["start"] >= end))
            c_all = tu.sentiment(tr.text("customer"))
            a_tone = tu.sentiment(tr.text("agent"))
            metrics.update(customer_sentiment=round(c_all, 2), customer_end_sentiment=round(c_end, 2), agent_tone=round(a_tone, 2))
            sc = max(0.0, min(1.0, 0.5 + 0.35 * c_end + 0.15 * c_all + 0.25 * a_tone))
            return Result(**base, applicable=True, score=round(sc, 2), passed=sc >= 0.6,
                          detail=f"customer end {c_end:+.2f}, agent tone {a_tone:+.2f}")

        if kind == "talk_listen":
            r = metrics.get("talk_ratio")
            if r is None:
                return Result(**base, applicable=False, score=None, passed=None, detail="no speech")
            lo, hi = c.get("ideal", [0.35, 0.7])
            sc = 1.0 if lo <= r <= hi else max(0.0, 1 - (lo - r) / 0.2) if r < lo else max(0.0, 1 - (r - hi) / 0.15)
            return Result(**base, applicable=True, score=round(sc, 2), passed=sc >= 0.999,
                          detail=f"agent talks {r:.0%} of the time (ideal {lo:.0%}-{hi:.0%})")

        if kind == "dead_air":
            gaps = silences(all_spans, float(c.get("min_gap_seconds", 4.0)))
            metrics["dead_air_sec"] = round(sum(g["seconds"] for g in gaps), 1)
            metrics["dead_air_events"] = len(gaps)
            sc = max(0.0, 1 - 0.5 * len(gaps))
            return Result(**base, applicable=True, score=sc, passed=not gaps, evidence=gaps,
                          detail="none" if not gaps else f"{len(gaps)} gap(s), {metrics['dead_air_sec']} s")

        if kind == "interruptions":
            if not tr.stereo or not tr.spans:
                return Result(**base, applicable=False, score=None, passed=None, detail="needs a dual-channel recording")
            ev = [e for e in overlaps(tr.spans, float(c.get("min_overlap_seconds", 0.5))) if e["by"] == "agent"]
            metrics["agent_talkovers"] = len(ev)
            sc = max(0.0, 1 - 0.34 * len(ev))
            return Result(**base, applicable=True, score=round(sc, 2), passed=not ev, evidence=ev,
                          detail="none" if not ev else f"agent talked over the customer {len(ev)}x")

        return Result(**base, applicable=False, score=None, passed=None, detail=f"unknown kind {kind}")


def truth_pass(cid: str, labels: Dict[str, Any]) -> Optional[bool]:
    """Ground-truth pass/fail for a criterion from a synthetic script's labels (None = not applicable)."""
    if cid == "greeting":
        return labels.get("greeting")
    if cid == "recording_notice":
        return labels.get("recording_notice")
    if cid == "mini_miranda":
        return labels.get("mini_miranda")
    if cid == "objection_handling":
        ob = labels.get("objections") or []
        return None if not ob else all(o["handled"] for o in ob)
    if cid == "prohibited_language":
        return not labels.get("prohibited")
    if cid == "dnc_handling":
        return labels.get("dnc_ack") if labels.get("dnc_request") else None
    if cid == "closing":
        return labels.get("closing")
    if cid == "dead_air":
        return labels.get("dead_air", 0) == 0
    if cid == "interruptions":
        return labels.get("interruptions", 0) == 0
    return None
