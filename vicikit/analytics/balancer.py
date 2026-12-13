"""Balancer v2: per campaign, per hour - which lists to run (and their
relative weights) and what dial level, each with a plain-English reason.

Lists are ranked by the model's *conservative* (lower-confidence-bound)
expected value per dial for this hour, weekday and day of month. The best
``max_active_lists`` lists whose score is at least ``min_share_of_best`` of
the leader, and that still have ``min_dialable`` leads, are recommended
active; the rest inactive (never leaving zero). Weights are the scores
normalised - advisory, for VICIdial's List Mix if you use it.

Objectives (``objective``): ``appointment`` (default), ``sale``, ``transfer``,
``transfer_sale`` (contact -> transfer -> closer sale funnel), ``contact``, or
``value`` (weighted mix). Every score is "expected conversions per dial" =
contact rate x conversion rate per contact, and the explanation shows both.

Dial level comes from ``pacing.decide``: the 3% drop ceiling (with a buffer)
always wins, then the agents' wait time is steered toward ~10 s, then the
list-mix answer rate scales it. See vicikit/analytics/pacing.py.

Nothing here changes the dialer: ``to_changes`` produces core Changes that go
through the AdminService plan -> guardrails -> confirm -> audit path (web,
CLI, MCP), or the ``balancer_v2`` job (dry-run unless ``apply: true``).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from .model import DOW_NAMES, DOM_BUCKETS, BalancerModel, dom_bucket

OBJECTIVES = {"appointment": "appt", "sale": "sale", "transfer": "xfer", "transfer_sale": "xfer_sale",
              "contact": "contact"}
UNITS = {"appt": "appts", "sale": "sales", "xfer": "transfers", "xfer_sale": "closed transfers", "contact": "contacts"}

DEFAULTS = {
    "objective": "appointment",             # appointment | sale | transfer | transfer_sale | contact | value
    "value": {"appt": 1.0, "sale": 0.0, "contact": 0.0},  # objective=value: weight per outcome
    "max_active_lists": 3,
    "min_active_lists": 2,                  # keep at least this many running (hopper volume) when eligible
    "min_share_of_best": 0.6,
    "min_dialable": 200,
    "dial_level": {"enabled": True, "min": 1.0, "max": 4.0, "step": 0.25, "max_change": 0.5,
                   "drop_buffer_pct": 0.5, "target_wait_sec": 10.0, "wait_tolerance_sec": 3.0},
}


def _merge(base: Dict, over: Optional[Dict]) -> Dict:
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in base.items()}
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


@dataclass
class ListScore:
    list_id: str
    name: str
    active_now: bool
    dialable: Optional[int]
    score: float               # expected objective per 100 dials (point estimate)
    lcb: float                 # conservative score used for ranking
    contact_pct: float
    sale_pct: float
    answer_pct: float
    conv_per_contact_pct: float = 0.0     # objective conversions per contact
    appt_pct: float = 0.0
    xfer_pct: float = 0.0
    weight: float = 0.0
    recommend_active: bool = False
    action: str = ""
    reason: str = ""
    # the model's own decomposition of the estimate (rates per 100 dials); empty for a list with no history
    factors: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Recommendation:
    campaign_id: str
    when: str
    hour: int
    weekday: str
    objective: str
    target: str = ""           # the one outcome the estimate breakdown is for (largest weight when objective=value)
    lists: List[ListScore] = field(default_factory=list)
    dial_level_now: Optional[float] = None
    dial_level_new: Optional[float] = None
    dial_reason: str = ""
    drop_pct: Optional[float] = None
    model_version: str = ""
    notes: List[str] = field(default_factory=list)
    adaptive: Dict[str, Any] = field(default_factory=dict)
    adaptive_now: Dict[str, Any] = field(default_factory=dict)
    wait_per_call: Optional[float] = None

    def explanations(self) -> List[str]:
        out = [f"{self.campaign_id} {self.weekday} {self.hour:02d}:00 (objective: {self.objective}, "
               f"model {self.model_version or 'unsaved'})"]
        out += [f"list {l.list_id}: {l.action} - {l.reason}" for l in self.lists]
        if self.dial_reason:
            out.append(f"dial level: {self.dial_reason}")
        return out + self.notes

    def to_dict(self) -> Dict[str, Any]:
        return {"campaign_id": self.campaign_id, "when": self.when, "hour": self.hour, "weekday": self.weekday,
                "objective": self.objective, "target": self.target, "model_version": self.model_version, "drop_pct": self.drop_pct,
                "dial_level_now": self.dial_level_now, "dial_level_new": self.dial_level_new,
                "dial_reason": self.dial_reason, "notes": self.notes, "adaptive": self.adaptive,
                "wait_per_call": self.wait_per_call,
                "lists": [l.__dict__ for l in self.lists], "explanations": self.explanations()}

    def to_changes(self):
        from ..core.service import Change
        out = []
        for l in self.lists:
            if l.recommend_active != l.active_now:
                out.append(Change("list", l.list_id, "active", "Y" if l.active_now else "N",
                                  "Y" if l.recommend_active else "N",
                                  label=f"list {l.list_id} ({l.name}) · active · balancer: {l.reason}"))
        if self.dial_level_new is not None and self.dial_level_now is not None \
                and abs(self.dial_level_new - self.dial_level_now) > 1e-9:
            out.append(Change("campaign", self.campaign_id, "auto_dial_level", float(self.dial_level_now),
                              float(self.dial_level_new),
                              label=f"{self.campaign_id} · auto dial level · balancer: {self.dial_reason}"))
        for k, v in self.adaptive.items():
            out.append(Change("campaign", self.campaign_id, k, self.adaptive_now.get(k), v,
                              label=f"{self.campaign_id} · {k} · pacing: {self.dial_reason}"))
        return out


def _round_step(x: float, step: float) -> float:
    return round(round(x / step) * step, 2)


class Balancer:
    def __init__(self, model: BalancerModel, config: Optional[Dict] = None, guardrails: Optional[Dict] = None):
        self.model = model
        self.cfg = _merge(DEFAULTS, config)
        self.g = guardrails or {}

    def target(self) -> str:
        obj = self.cfg["objective"]
        if obj == "value":
            w = self.cfg["value"]
            return max(w, key=lambda k: w[k])
        if obj not in OBJECTIVES:
            raise ValueError(f"unknown balancer objective {obj!r} (one of {', '.join(OBJECTIVES)}, value)")
        return OBJECTIVES[obj]

    def _value(self, c, l, h, d, dom, key="rate") -> Dict[str, float]:
        have = set(self.model.targets)
        ex = {t: self.model.explain(t, c, l, h, d, dom) for t in ("contact", "sale", "answer", "appt", "xfer",
                                                                    "xfer_sale") if t in have}
        obj = self.cfg["objective"]
        if obj == "value":
            w = self.cfg["value"]
            v = sum(wt * ex[t]["rate"] for t, wt in w.items() if t in ex)
            lcb = sum(wt * ex[t]["lcb"] for t, wt in w.items() if t in ex)
            main = ex[self.target()]
        else:
            t = self.target()
            if t not in ex:
                raise ValueError(f"the active model has no {t!r} target - retrain (vici analytics train)")
            main = ex[t]
            v, lcb = main["rate"], main["lcb"]
        return {"v": v, "lcb": lcb, "ex": ex, "main": main}

    def recommend(self, campaign, lists: List, when: datetime, drop_pct: Optional[float] = None,
                  stats: Optional[Dict[str, Any]] = None) -> Recommendation:
        """``campaign``: models.Campaign; ``lists``: ListInfo for that campaign (with counts)."""
        cfg = self.cfg
        c = campaign.campaign_id
        h, d, dom = when.hour, when.weekday(), when.day
        rec = Recommendation(campaign_id=c, when=when.strftime("%Y-%m-%d %H:00"), hour=h, weekday=DOW_NAMES[d],
                             objective=cfg["objective"], target=self.target(), dial_level_now=campaign.dial_level, drop_pct=drop_pct,
                             model_version=self.model.meta.get("version", ""))
        protected = set(self.g.get("protected_lists") or [])
        known = set(self.model.meta.get("lists") or [])
        unit = UNITS.get(self.target(), "conversions")
        self._stats = stats or {}
        scores: List[ListScore] = []
        for li in lists:
            v = self._value(c, li.list_id, h, d, dom)
            ex, m = v["ex"], v["main"]
            s = ListScore(list_id=li.list_id, name=li.list_name, active_now=li.active == "Y",
                          dialable=li.dialable_count, score=round(100 * v["v"], 3), lcb=round(100 * v["lcb"], 3),
                          contact_pct=round(100 * ex["contact"]["rate"], 2), sale_pct=round(100 * ex["sale"]["rate"], 3),
                          answer_pct=round(100 * ex["answer"]["rate"], 2),
                          appt_pct=round(100 * ex["appt"]["rate"], 3) if "appt" in ex else 0.0,
                          xfer_pct=round(100 * ex["xfer"]["rate"], 3) if "xfer" in ex else 0.0)
            cr = ex["contact"]["rate"]
            s.conv_per_contact_pct = round(100 * v["v"] / cr, 2) if cr > 0 else 0.0
            bucket = DOM_BUCKETS[dom_bucket(dom)][2]
            funnel = f"contact {s.contact_pct:.1f}% x {s.conv_per_contact_pct:.1f}% {unit}/contact"
            if self.target() == "xfer_sale" and "xfer" in ex and ex["xfer"]["rate"] > 0:
                close = v["v"] / ex["xfer"]["rate"]
                funnel = (f"contact {s.contact_pct:.1f}% x transfer {100 * ex['xfer']['rate'] / cr if cr else 0:.1f}%"
                          f"/contact x close {100 * close:.0f}%")
            basis = (f"{s.score:.2f} {unit}/100 dials expected ({funnel}) = list avg {100 * (m['list_rate'] or 0):.2f} "
                     f"x{m['hour_lift']:.2f} at {h:02d}:00 x{m['dow_lift']:.2f} on {DOW_NAMES[d]} "
                     f"x{m['dom_lift']:.2f} in the {bucket} ({m['evidence_dials']:,} recency-weighted dials in this "
                     f"list/hour/weekday slot, {m['list_dials']:,} on the list)")
            if cfg["objective"] == "value":        # the factors below multiply to one target, not to the score
                basis = (f"weighted value {s.score:.2f}/100 dials; {unit} alone: {100 * m['rate']:.2f}/100 dials = "
                         f"list avg {100 * (m['list_rate'] or 0):.2f} x{m['hour_lift']:.2f} at {h:02d}:00 "
                         f"x{m['dow_lift']:.2f} on {DOW_NAMES[d]} x{m['dom_lift']:.2f} in the {bucket} "
                         f"({m['evidence_dials']:,} recency-weighted dials in this list/hour/weekday slot, "
                         f"{m['list_dials']:,} on the list)")
            if f"{c}|{li.list_id}" in known:
                s.factors = {"list_avg": round(100 * (m["list_rate"] or 0), 3), "hour": round(m["hour_lift"], 2),
                             "weekday": round(m["dow_lift"], 2), "day_of_month": round(m["dom_lift"], 2),
                             "estimate": round(100 * m["rate"], 3),
                             "low": round(100 * max(0.0, m["rate"] - 1.28 * m["sd"]), 3),
                             "high": round(100 * (m["rate"] + 1.28 * m["sd"]), 3),
                             "slot_dials": m["evidence_dials"], "list_dials": m["list_dials"], "level": m["level"]}
            if f"{c}|{li.list_id}" not in known:
                basis = f"no history for this list yet - using the campaign average ({s.score:.2f} {unit}/100 dials)"
            s.reason = basis
            scores.append(s)
        if not scores:
            rec.notes.append("no lists known for this campaign")
            return rec
        eligible = [s for s in scores if s.dialable is None or s.dialable >= cfg["min_dialable"]]
        for s in scores:
            if s not in eligible:
                s.reason = f"only {s.dialable} dialable leads left (< {cfg['min_dialable']}); " + s.reason
        ranked = sorted(eligible, key=lambda s: -s.lcb)
        best = ranked[0].lcb if ranked else 0
        chosen = [s for s in ranked if s.lcb >= cfg["min_share_of_best"] * best][:cfg["max_active_lists"]]
        topped = []
        for s in ranked:            # keep a minimum number of lists running for hopper volume
            if len(chosen) >= min(cfg["min_active_lists"], cfg["max_active_lists"]):
                break
            if s not in chosen:
                chosen.append(s)
                topped.append(s.list_id)
        if not chosen:          # keep one list running rather than none
            fallback = sorted(scores, key=lambda s: (-(s.dialable or 0), -s.lcb))[0]
            chosen = [fallback]
            rec.notes.append(f"no list has {cfg['min_dialable']}+ dialable leads; keeping {fallback.list_id} running")
        total = sum(s.lcb for s in chosen) or 1
        for rank, s in enumerate(sorted(scores, key=lambda s: -s.lcb), 1):
            s.recommend_active = s in chosen
            s.weight = round(s.lcb / total, 3) if s.recommend_active else 0.0
            if s.list_id in protected and s.recommend_active != s.active_now:
                s.recommend_active = s.active_now
                s.action = "unchanged (protected)"
            elif s.recommend_active:
                s.action = "keep active" if s.active_now else "activate"
            else:
                s.action = "deactivate" if s.active_now else "keep inactive"
            if s.recommend_active:
                extra = (f" (kept to run at least {cfg['min_active_lists']} lists)" if s.list_id in topped else "")
                s.reason = f"rank {rank}/{len(scores)}, weight {s.weight:.0%}{extra}: " + s.reason
            elif s in eligible:
                s.reason = (f"rank {rank}/{len(scores)}, below {cfg['min_share_of_best']:.0%} of the best list's "
                            f"conservative score ({s.lcb:.2f} vs {best:.2f}): " + s.reason)
        rec.lists = sorted(scores, key=lambda s: -s.lcb)
        self._dial_level(rec, campaign)
        return rec

    def _dial_level(self, rec: Recommendation, campaign):
        from .pacing import decide
        dl = self.cfg["dial_level"]
        cur = campaign.dial_level
        if not dl.get("enabled"):
            return
        active = [l for l in rec.lists if l.recommend_active]
        w = sum(l.weight for l in active) or 1
        mix_answer = sum(l.answer_pct * l.weight for l in active) / w
        running = [l for l in rec.lists if l.active_now]
        # compare with what is running now (the measured wait/drop already reflect that mix)
        norm = (sum(l.answer_pct for l in running) / len(running) if running else
                100 * self.model.targets["answer"].camp.get(rec.campaign_id, 0)) or mix_answer
        ratio = min(1.33, max(0.75, (norm / mix_answer) if mix_answer else 1.0))
        st = getattr(self, "_stats", {}) or {}
        rec.wait_per_call = st.get("wait_per_call")
        rec.adaptive_now = {k: campaign.extra.get(k) for k in ("adaptive_dropped_percentage", "adaptive_maximum_level")
                            if getattr(campaign, "extra", None) and campaign.extra.get(k) is not None}
        d = decide(cur, campaign.dial_method or "", dl, self.g, drop_30d=rec.drop_pct,
                   drop_recent=st.get("drop_pct_recent"), answered_recent=int(st.get("answered_recent") or 0),
                   wait_per_call=st.get("wait_per_call"), answer_ratio=ratio, adaptive_now=rec.adaptive_now)
        if d.new is None and (campaign.dial_method or "").upper() in ("MANUAL", "INBOUND_MAN"):
            rec.dial_level_new = None
            rec.dial_reason = d.reason
            return
        rec.adaptive = d.adaptive
        if cur is None:
            rec.dial_reason = d.reason
            return
        rec.dial_level_new = d.new
        why = (f"{d.reason}; expected human-answer rate of the recommended lists {mix_answer:.1f}% vs "
               f"{norm:.1f}% for the lists running now")
        rec.dial_reason = f"{cur:g} -> {d.new:g}: {why}" if d.new != cur else f"keep {cur:g}: {why}"
