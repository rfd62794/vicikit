"""The rule pack: dated, sourced, versioned rules the gate enforces.

Every decision records the rule-pack version and hash, so an audit pack can
show *which* rules were applied, not just the outcome. Rules are data: a
client config can tighten them (``compliance.rules`` overrides) but the
3% abandon ceiling and the federal 8 am - 9 pm window can only be tightened,
never loosened.

LAB DEFAULTS, NOT LEGAL ADVICE. State entries are illustrative summaries of
public compliance guides as of the pack date; every one is marked
``verify: true``. Have counsel confirm what applies to each client, state
and campaign before relying on any of it.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date, timedelta
from typing import Any, Dict, List, Optional

RULEPACK_VERSION = "lab-2026.11.29"

ALL_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

FEDERAL = {
    "window": {"start": "08:00", "end": "21:00"},
    "source": "TSR 16 CFR 310.4(c); TCPA 47 CFR 64.1200(c)(1): 8 am - 9 pm called party's local time",
    "national_dnc_max_age_days": 31,
    "national_dnc_source": "TSR 16 CFR 310.4(b)(3)(iv): scrub against the National DNC Registry at least every 31 days",
    "abandon_ceiling_pct": 3.0,
    "abandon_source": "TSR 16 CFR 310.4(b)(4)(i); 47 CFR 64.1200(a)(7): at most 3% of live-answered calls per campaign per 30 days",
    "abandon_window_days": 30,
    "ebr_purchase_days": 548,     # 18 months after last purchase/transaction
    "ebr_inquiry_days": 90,       # 3 months after an inquiry/application
    "ebr_source": "TSR 16 CFR 310.2(o); 47 CFR 64.1200(f)(5): EBR 18 months (transaction) / 3 months (inquiry)",
    "revocation_processing_business_days": 10,
    "revocation_source": ("47 CFR 64.1200(a)(10)-(12) as amended; FCC 26-67 (eff. Nov 25, 2026): revoking telemarketing "
                          "consent stops all telemarketing robocalls/texts from that caller; revoking one informational "
                          "category applies to that category; honor within 10 business days. Lab gate applies revocations immediately."),
    "rnd_source": "47 CFR 64.1200(m): Reassigned Numbers Database safe harbor (lab uses a MOCK RND only)",
}

# Illustrative state rules (verify with counsel). windows: per-day "HH:MM-HH:MM" or None (no calls that day).
STATES: Dict[str, Dict[str, Any]] = {
    "FL": {"window": "08:00-20:00", "max_attempts_24h": 3, "dnc_list": True,
           "source": "Florida Telephone Solicitation Act (Fla. Stat. 501.059, as amended 2021)"},
    "OK": {"window": "08:00-20:00", "max_attempts_24h": 3, "dnc_list": True,
           "source": "Oklahoma Telephone Solicitation Act (2022)"},
    "MD": {"window": "08:00-20:00", "max_attempts_24h": 3,
           "source": "Maryland Stop the Spam Calls Act (2023)"},
    "TX": {"days": {"sun": "12:00-21:00"}, "window": "09:00-21:00", "dnc_list": True,
           "source": "Texas Bus. & Com. Code ch. 301 (telephone solicitation hours)"},
    "WA": {"window": "08:00-20:00", "source": "Washington RCW 80.36.390"},
    "LA": {"window": "08:00-20:00", "days": {"sun": None}, "no_holidays": True, "dnc_list": True,
           "source": "Louisiana telephone solicitation law (Sundays/holidays)"},
    "AL": {"window": "08:00-20:00", "days": {"sun": None}, "no_holidays": True,
           "source": "Alabama telephone solicitation law (Sundays/holidays)"},
    "MS": {"window": "08:00-20:00", "days": {"sun": None}, "source": "Mississippi telephone solicitation law"},
    "UT": {"window": "08:00-21:00", "days": {"sun": None}, "no_holidays": True,
           "source": "Utah Telephone Fraud Prevention Act (Sundays/holidays)"},
    "RI": {"window": "09:00-18:00", "days": {"sat": "10:00-17:00", "sun": None}, "no_holidays": True,
           "source": "Rhode Island telephone sales solicitation law"},
    "PA": {"window": "08:00-21:00", "days": {"sun": "13:30-21:00"}, "dnc_list": True,
           "source": "Pennsylvania Telemarketer Registration Act"},
    "CT": {"window": "09:00-20:00", "source": "Connecticut telemarketing law (2023 amendments)"},
    "MA": {"window": "08:00-20:00", "dnc_list": True, "source": "Massachusetts telemarketing solicitation law"},
    "CO": {"dnc_list": True, "source": "Colorado No-Call List Act"},
    "IN": {"dnc_list": True, "source": "Indiana Telephone Privacy (DNC) list"},
    "MO": {"dnc_list": True, "source": "Missouri No-Call list"},
    "TN": {"dnc_list": True, "source": "Tennessee Do Not Call program"},
    "WY": {"dnc_list": True, "source": "Wyoming DNC list"},
}
for _s in STATES.values():
    _s["verify"] = True

INTERNAL_DEFAULTS = {
    "window": None,                 # e.g. "09:00-20:00" company policy, applied on top of federal/state
    "max_attempts_24h": None,       # e.g. 3 for every state
    "rnd_max_age_days": 30,         # a consented number must have an RND check this recent
    "abandon_watch_pct": 2.5,       # warn (and stop raising dial level) from here
    "treat_unknown_line_as_wireless": True,
    "manual_ok_on_abandon_hold": True,
}

PURPOSES = ("telemarketing", "informational")
DIAL_MODES = ("manual", "auto", "prerecorded")      # auto = predictive/progressive/ATDS-style
FLOWS = ("outbound", "callback", "inbound_callback", "preview")


def _parse_window(s: Optional[str]):
    if s is None:
        return None
    a, b = s.split("-")
    return a.strip(), b.strip()


def us_holidays(year: int) -> Dict[date, str]:
    """US federal holidays (actual dates, not observed shifts)."""
    def nth(month, weekday, n):          # weekday 0=Mon
        d = date(year, month, 1)
        d += timedelta(days=(weekday - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    def last(month, weekday):
        d = date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1)
        return d - timedelta(days=(d.weekday() - weekday) % 7)
    return {date(year, 1, 1): "New Year's Day", nth(1, 0, 3): "Martin Luther King Jr. Day",
            nth(2, 0, 3): "Washington's Birthday", last(5, 0): "Memorial Day", date(year, 6, 19): "Juneteenth",
            date(year, 7, 4): "Independence Day", nth(9, 0, 1): "Labor Day", nth(10, 0, 2): "Columbus Day",
            date(year, 11, 11): "Veterans Day", nth(11, 3, 4): "Thanksgiving Day", date(year, 12, 25): "Christmas Day"}


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


class RulePack:
    """Federal + state + internal rules with a stable version hash."""

    def __init__(self, overrides: Optional[Dict[str, Any]] = None):
        o = copy.deepcopy(overrides or {})
        self.federal = copy.deepcopy(FEDERAL)
        self.states = copy.deepcopy(STATES)
        self.internal = dict(INTERNAL_DEFAULTS)
        self.internal.update(o.get("internal") or {})
        for st, rule in (o.get("states") or {}).items():
            self.states.setdefault(st.upper(), {}).update(rule)
        fed = o.get("federal") or {}
        # Tighten-only knobs
        if "abandon_ceiling_pct" in fed:
            self.federal["abandon_ceiling_pct"] = min(FEDERAL["abandon_ceiling_pct"], float(fed["abandon_ceiling_pct"]))
        if "national_dnc_max_age_days" in fed:
            self.federal["national_dnc_max_age_days"] = min(FEDERAL["national_dnc_max_age_days"],
                                                            int(fed["national_dnc_max_age_days"]))
        if fed.get("window"):
            w = fed["window"]
            self.federal["window"] = {"start": max(FEDERAL["window"]["start"], w.get("start", "08:00")),
                                      "end": min(FEDERAL["window"]["end"], w.get("end", "21:00"))}
        self.version = o.get("version") or RULEPACK_VERSION
        self.sha256 = hashlib.sha256(json.dumps(self.as_dict(include_hash=False), sort_keys=True).encode()).hexdigest()

    @property
    def abandon_ceiling(self) -> float:
        return float(self.federal["abandon_ceiling_pct"])

    @property
    def abandon_watch(self) -> float:
        return min(float(self.internal.get("abandon_watch_pct") or 2.5), self.abandon_ceiling)

    def as_dict(self, include_hash: bool = True) -> Dict[str, Any]:
        d = {"version": getattr(self, "version", RULEPACK_VERSION), "federal": self.federal, "states": self.states,
             "internal": self.internal, "disclaimer": "Lab defaults, not legal advice. State rules marked verify=true."}
        if include_hash:
            d["sha256"] = self.sha256
        return d

    def label(self) -> str:
        return f"{self.version}#{self.sha256[:12]}"

    # ------------------------------------------------------------- windows
    def windows_for(self, state: Optional[str], day: date) -> List[Dict[str, Any]]:
        """Every window that applies on ``day`` for a state (federal, state, internal). None = no calls."""
        dow = ALL_DAYS[day.weekday()]
        out = [{"rule": "federal", "window": (self.federal["window"]["start"], self.federal["window"]["end"]),
                "source": self.federal["source"]}]
        st = self.states.get((state or "").upper())
        if st:
            w = _parse_window(st["window"]) if st.get("window") else None
            if "days" in st and dow in st["days"]:
                w = _parse_window(st["days"][dow])
                if w is None:
                    out.append({"rule": f"state:{state}", "window": None, "source": st.get("source", ""),
                                "why": f"no telephone solicitation on {dow.title()} in {state}"})
                    return out + self._internal_windows()
            if st.get("no_holidays") and day in us_holidays(day.year):
                out.append({"rule": f"state:{state}", "window": None, "source": st.get("source", ""),
                            "why": f"{us_holidays(day.year)[day]}: no solicitation on holidays in {state}"})
                return out + self._internal_windows()
            if w:
                out.append({"rule": f"state:{state}", "window": w, "source": st.get("source", "")})
        return out + self._internal_windows()

    def _internal_windows(self):
        w = self.internal.get("window")
        return [{"rule": "internal", "window": _parse_window(w), "source": "internal policy"}] if w else []

    def attempt_cap(self, states: List[str]) -> Optional[Dict[str, Any]]:
        caps = []
        for s in states:
            c = (self.states.get(s) or {}).get("max_attempts_24h")
            if c:
                caps.append((int(c), f"state:{s}", (self.states[s] or {}).get("source", "")))
        if self.internal.get("max_attempts_24h"):
            caps.append((int(self.internal["max_attempts_24h"]), "internal", "internal policy"))
        if not caps:
            return None
        n, rule, src = min(caps)
        return {"max": n, "rule": rule, "source": src}

    def state_dnc_states(self) -> List[str]:
        return sorted(s for s, r in self.states.items() if r.get("dnc_list"))


def minutes(s: str) -> int:
    return _hm(s)
