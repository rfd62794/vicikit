"""3% abandon guard, tied to the same numbers and pacing logic the balancer uses.

The balancer (analytics/pacing.py) already *steers* the dial level below the
ceiling. The guard is the compliance plane's independent backstop:

* ``OK``     effective drop rate under the watch level (default 2.5%)
* ``WATCH``  at/over the watch level: warn on every dial, recommend the
             pacing step-down, and refuse any dial-level increase
* ``HOLD``   at/over the 3% ceiling: the gate refuses new *automated*
             (predictive/progressive/prerecorded) dials for that campaign
             until the rate is back under the ceiling; manual dials still go
* ``UNKNOWN`` no answered-call data: automated dials allowed, no increases

"Effective" is the worse of the rolling 30-day rate and the recent-hours rate
(when the recent window has enough answered calls), the same rule pacing uses.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Dict, Optional

from .rules import RulePack


class AbandonGuard:
    def __init__(self, rules: RulePack, analytics=None, *, provider: Optional[Callable[[str], Dict]] = None,
                 ttl_sec: float = 60.0, min_answered: int = 100, recent_hours: int = 3):
        self.rules = rules
        self.analytics = analytics
        self.provider = provider
        self.ttl = ttl_sec
        self.min_answered = min_answered
        self.recent_hours = recent_hours
        self.refresh: Optional[Callable[[], Any]] = None   # called before each status lookup (e.g. pull new call events)
        self._cache: Dict[str, Any] = {}
        self._manual: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    def set_rates(self, campaign: str, drop_30d: Optional[float], drop_recent: Optional[float] = None,
                  answered_recent: int = 0) -> None:
        """Feed rates directly (stub dialers, demos, tests)."""
        with self._lock:
            self._manual[campaign] = {"drop_30d": drop_30d, "drop_recent": drop_recent, "answered_recent": answered_recent}
            self._cache.pop(campaign, None)

    def invalidate(self, campaign: Optional[str] = None) -> None:
        """Drop cached status (call after new call events arrive) so the next check sees fresh rates."""
        with self._lock:
            if campaign is None:
                self._cache.clear()
            else:
                self._cache.pop(campaign, None)

    def _rates(self, campaign: str) -> Dict[str, Any]:
        if campaign in self._manual:
            return dict(self._manual[campaign], source="reported")
        if self.provider is not None:
            return dict(self.provider(campaign), source="provider")
        if self.analytics is not None:
            days = int(self.rules.federal.get("abandon_window_days", 30))
            d30 = self.analytics.campaign_drop_pct(campaign, days=days)
            st = self.analytics.campaign_pacing_stats(campaign, hours=self.recent_hours)
            return {"drop_30d": d30, "drop_recent": st.get("drop_pct_recent"),
                    "answered_recent": st.get("answered_recent") or 0, "wait_per_call": st.get("wait_per_call"),
                    "source": "analytics"}
        return {"drop_30d": None, "drop_recent": None, "answered_recent": 0, "source": "none"}

    def status(self, campaign: str) -> Dict[str, Any]:
        if not campaign:
            return {"status": "UNKNOWN", "effective": None, "ceiling": self.rules.abandon_ceiling,
                    "watch": self.rules.abandon_watch, "source": "none"}
        if self.refresh is not None:
            try:
                self.refresh()
            except Exception:  # pragma: no cover - never let a feed problem break a status read
                pass
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(campaign)
            if hit and now - hit[0] < self.ttl:
                return hit[1]
        r = self._rates(campaign)
        vals = [r.get("drop_30d")]
        if (r.get("answered_recent") or 0) >= self.min_answered:
            vals.append(r.get("drop_recent"))
        vals = [v for v in vals if v is not None]
        eff = max(vals) if vals else None
        ceiling, watch = self.rules.abandon_ceiling, self.rules.abandon_watch
        st = "UNKNOWN" if eff is None else "HOLD" if eff >= ceiling else "WATCH" if eff >= watch else "OK"
        out = {**r, "campaign": campaign, "effective": eff, "status": st, "ceiling": ceiling, "watch": watch,
               "headroom_pct": None if eff is None else round(ceiling - eff, 2)}
        with self._lock:
            self._cache[campaign] = (now, out)
        return out

    def pacing_advice(self, campaign: str, dial_level: Optional[float], dial_method: str = "RATIO",
                      pacing_cfg: Optional[Dict] = None) -> Dict[str, Any]:
        """What the existing pacer would do at the current rates (same function the balancer calls)."""
        from ..analytics.pacing import decide
        s = self.status(campaign)
        dec = decide(dial_level, dial_method, pacing_cfg or {}, {"max_drop_pct": self.rules.abandon_ceiling},
                     drop_30d=s.get("drop_30d"), drop_recent=s.get("drop_recent"),
                     answered_recent=int(s.get("answered_recent") or 0), wait_per_call=s.get("wait_per_call"))
        return {"campaign": campaign, "status": s["status"], "current": dec.current, "recommended": dec.new,
                "reason": dec.reason, "soft_target_pct": dec.soft_target_pct, "ceiling_pct": dec.ceiling_pct,
                "allow_increase": s["status"] in ("OK",)}
