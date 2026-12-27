"""Calling-window evaluation across every time zone and state that may apply.

State hours, no-call days and holidays are decided by the ``tcpa-hours`` library. The federal window, client
overrides and company policy in the rule pack apply on top, so they can only make the answer stricter.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence

import tcpa_hours

from .npa import states_for, zones_for
from .rules import RulePack, hours_text, minutes


@lru_cache(maxsize=64)
def _zone(name: str):
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def _library(rules: RulePack, state: str, zone: str, at: datetime, autodialed: bool, find_next: bool = False):
    return tcpa_hours.can_call(at, state=state, timezone=zone, autodialed=autodialed, find_next=find_next,
                               emergency_states=set(rules.internal["emergency_states"]))


def _has_rule(state: Optional[str], autodialed: bool) -> bool:
    rule = tcpa_hours.state_rules().get(state) if state else None
    return rule is not None and (autodialed or not rule.autodialer_only)


def evaluate(rules: RulePack, phone: str, at: datetime, lead_state: Optional[str] = None, *,
             autodialed: bool = True) -> Dict[str, Any]:
    """Is ``at`` inside every applicable window? Returns ok, the binding rule and per-zone detail."""
    z = zones_for(phone, lead_state)
    states = states_for(phone, lead_state)
    detail: List[Dict[str, Any]] = []
    blocking = None

    def add(zone, local, rule, inside, why, source):
        nonlocal blocking
        if not inside and blocking is None:
            blocking = {"rule": rule, "zone": zone, "local": local.strftime("%a %H:%M %Z"), "why": why, "source": source}
        detail.append({"zone": zone, "local": local.strftime("%a %Y-%m-%d %H:%M %Z"), "rule": rule, "ok": inside,
                       "why": why})

    for zn in z["zones"]:
        local = at.astimezone(_zone(zn))
        lm = local.hour * 60 + local.minute
        done = set()
        for st in states or [None]:
            for w in rules.own_windows(st, local.date()):
                if w["rule"] in done:
                    continue
                done.add(w["rule"])
                if w["window"] is None:
                    add(zn, local, w["rule"], False, w.get("why", "no calls today"), w["source"])
                else:
                    a, b = w["window"]
                    add(zn, local, w["rule"], minutes(a) <= lm < minutes(b), f"{a}-{b} local", w["source"])
        for st in states:
            if _has_rule(st, autodialed):
                broken = [v for v in _library(rules, st, zn, at, autodialed).violations if v.rule.jurisdiction != "US"]
                add(zn, local, f"state:{st}", not broken, broken[0].reason if broken else hours_text(st, autodialed),
                    tcpa_hours.state_rules()[st].citation)
    return {"ok": blocking is None, "blocking": blocking, "zones": z["zones"], "basis": z["basis"], "states": states,
            "detail": detail}


def next_open(rules: RulePack, phone: str, at: datetime, lead_state: Optional[str] = None, *, autodialed: bool = True,
              step_min: int = 5, horizon_days: int = 8) -> Optional[datetime]:
    """Earliest time >= ``at`` (rounded up to ``step_min``) when every window is open (for callback rescheduling)."""
    def round_up(t: datetime) -> datetime:
        t = t.astimezone(timezone.utc)
        t += timedelta(seconds=-(t.second + t.microsecond / 1e6) % 60)
        return t + timedelta(minutes=(-t.minute) % step_min)

    t, end = round_up(at), at + timedelta(days=horizon_days)
    while t <= end:
        r = evaluate(rules, phone, t, lead_state, autodialed=autodialed)
        if r["ok"]:
            return t
        later = t + timedelta(minutes=step_min)
        for d in r["detail"]:       # a closed state window says when it opens; the rest is found step by step
            if not d["ok"] and d["rule"].startswith("state:"):
                opens = _library(rules, d["rule"][6:], d["zone"], t, autodialed, find_next=True).next_allowed
                if opens is None:
                    return None
                later = max(later, round_up(opens))
        t = later
    return None


def window_summary(rules: RulePack, phones: Sequence[str], at: datetime) -> Dict[str, int]:
    ok = sum(1 for p in phones if evaluate(rules, p, at)["ok"])
    return {"callable_now": ok, "outside_window": len(phones) - ok}
