"""Calling-window evaluation across every time zone and state that may apply."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Dict, List, Optional, Sequence

from .npa import states_for, zones_for
from .rules import RulePack, minutes


@lru_cache(maxsize=64)
def _zone(name: str):
    from zoneinfo import ZoneInfo
    return ZoneInfo(name)


def evaluate(rules: RulePack, phone: str, at: datetime, lead_state: Optional[str] = None) -> Dict[str, Any]:
    """Is ``at`` inside every applicable window? Returns ok, the binding rule and per-zone detail."""
    z = zones_for(phone, lead_state)
    states = states_for(phone, lead_state) or [None]
    detail: List[Dict[str, Any]] = []
    ok = True
    blocking = None
    for zn in z["zones"]:
        local = at.astimezone(_zone(zn))
        lm = local.hour * 60 + local.minute
        for st in states:
            for w in rules.windows_for(st, local.date()):
                if w["window"] is None:
                    inside = False
                    why = w.get("why", "no calls today")
                else:
                    a, b = minutes(w["window"][0]), minutes(w["window"][1])
                    inside = a <= lm < b
                    why = f"{w['window'][0]}-{w['window'][1]} local"
                if not inside:
                    ok = False
                    if blocking is None:
                        blocking = {"rule": w["rule"], "zone": zn, "local": local.strftime("%a %H:%M %Z"), "why": why,
                                    "source": w.get("source", "")}
                detail.append({"zone": zn, "local": local.strftime("%a %Y-%m-%d %H:%M %Z"), "rule": w["rule"],
                               "ok": inside, "why": why})
    return {"ok": ok, "blocking": blocking, "zones": z["zones"], "basis": z["basis"], "states": [s for s in states if s],
            "detail": detail}


def next_open(rules: RulePack, phone: str, at: datetime, lead_state: Optional[str] = None, *,
              step_min: int = 5, horizon_days: int = 8) -> Optional[datetime]:
    """Earliest time >= ``at`` (rounded up to ``step_min``) when every window is open (for callback rescheduling)."""
    t = at.astimezone(timezone.utc).replace(second=0, microsecond=0)
    t += timedelta(minutes=(-t.minute) % step_min)
    end = at + timedelta(days=horizon_days)
    while t <= end:
        if evaluate(rules, phone, t, lead_state)["ok"]:
            return t
        t += timedelta(minutes=step_min)
    return None


def window_summary(rules: RulePack, phones: Sequence[str], at: datetime) -> Dict[str, int]:
    ok = sum(1 for p in phones if evaluate(rules, p, at)["ok"])
    return {"callable_now": ok, "outside_window": len(phones) - ok}
