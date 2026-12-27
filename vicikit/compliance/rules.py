"""The rule pack: dated, sourced, versioned rules the gate enforces.

Every decision records the rule-pack version and hash, so an audit pack can
show *which* rules were applied, not just the outcome. Rules are data: a
client config can tighten them (``compliance.rules`` overrides) but the
3% abandon ceiling and the federal 8 am - 9 pm window can only be tightened,
never loosened.

State calling hours, no-call days and state holidays come from the
``tcpa-hours`` library, which cites the statute or agency page behind each
one. This file holds what that library doesn't: attempt caps in a form the
gate can count, which states keep their own do-not-call list, and the
company's own limits.

LAB DEFAULTS, NOT LEGAL ADVICE. Have counsel confirm what applies to each
client, state and campaign before relying on any of it.
"""
from __future__ import annotations

import copy
import hashlib
import json
from datetime import date
from functools import lru_cache
from importlib import resources
from typing import Any, Dict, List, Optional

import tcpa_hours

RULEPACK_VERSION = "lab-2026.12.26"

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

# Attempt caps the gate counts. Texts and citations are the library's ``frequency_cap`` rows, and a test fails when
# that library adds a cap that isn't here. The statutes count calls about one subject (Maine: completed calls); the
# gate counts every attempt, which is stricter.
STATE_CAPS: Dict[str, Dict[str, Any]] = {
    "FL": {"max": 3, "hours": 24}, "MD": {"max": 3, "hours": 24}, "OK": {"max": 3, "hours": 24},
    "OR": {"max": 3, "hours": 24}, "ME": {"max": 1, "hours": 8, "autodialed_only": True},
}

# States listed here as keeping their own do-not-call list (information for the rules page; verify with counsel).
STATE_DNC_LISTS = ("CO", "FL", "IN", "LA", "MA", "MO", "OK", "PA", "TN", "TX", "WY")

INTERNAL_DEFAULTS = {
    "window": None,                 # e.g. "09:00-20:00" company policy, applied on top of federal/state
    "max_attempts_24h": None,       # e.g. 3 for every state
    "rnd_max_age_days": 30,         # a consented number must have an RND check this recent
    "abandon_watch_pct": 2.5,       # warn (and stop raising dial level) from here
    "treat_unknown_line_as_wireless": True,
    "manual_ok_on_abandon_hold": True,
    "emergency_states": [],         # states under a declared emergency now: LA and NY bar sales calls then
}

PURPOSES = ("telemarketing", "informational")
DIAL_MODES = ("manual", "auto", "prerecorded")      # auto = predictive/progressive/ATDS-style
FLOWS = ("outbound", "callback", "inbound_callback", "preview")


def _parse_window(s: Optional[str]):
    if s is None:
        return None
    a, b = s.split("-")
    return a.strip(), b.strip()


@lru_cache(maxsize=1)
def hours_library() -> str:
    """The library's version and a hash of its rule and holiday files, so a pack's own hash changes when they do."""
    h = hashlib.sha256()
    data = resources.files("tcpa_hours").joinpath("data")
    for name in ("rules/federal.json", "rules/states.json", "holidays.json",
                 "phone_prefixes.csv", "zips.csv.gz"):
        h.update(data.joinpath(*name.split("/")).read_bytes())
    return f"tcpa-hours {tcpa_hours.__version__}#{h.hexdigest()[:12]}"


def _state_codes(value: Any) -> List[str]:
    """State codes from a list or a comma-separated string. An unknown one is an error: a typo here allows calls."""
    codes = [c.strip().upper() for c in (value.split(",") if isinstance(value, str) else value or [])]
    unknown = [c for c in codes if c and c not in tcpa_hours.state_records()]
    if unknown:
        raise ValueError(f"emergency_states: use two-letter state codes, not {', '.join(unknown)}")
    return sorted(set(codes) - {""})


def hours_text(state: str, autodialed: bool = True) -> str:
    """The library's hours for one state in words, like ``mon-sat 09:00-19:00, no sun, no holidays``."""
    rule = tcpa_hours.state_rules().get(state)
    if rule is None or (rule.autodialer_only and not autodialed):
        return "federal hours"
    days = [", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in rule.spans(i, False, autodialed)) for i in range(7)]
    parts, i = [], 0
    while i < 7:
        j = i
        while j < 6 and days[j + 1] == days[i]:
            j += 1
        name = ALL_DAYS[i] if i == j else f"{ALL_DAYS[i]}-{ALL_DAYS[j]}"
        parts.append(f"{name} {days[i]}" if days[i] else f"no {name}")
        i = j + 1
    if rule.holidays_banned:
        parts.append("no holidays")
    elif rule.holiday_windows:
        parts.append("holidays " + ", ".join(f"{a:%H:%M}-{b:%H:%M}" for a, b in rule.holiday_windows))
    if rule.emergency_banned:
        parts.append("none in a declared emergency")
    return ", ".join(parts)


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


class RulePack:
    """Federal + state + internal rules with a stable version hash."""

    def __init__(self, overrides: Optional[Dict[str, Any]] = None):
        o = copy.deepcopy(overrides or {})
        self.federal = copy.deepcopy(FEDERAL)
        self.internal = dict(INTERNAL_DEFAULTS)
        self.internal.update(o.get("internal") or {})
        self.internal["emergency_states"] = _state_codes(self.internal.get("emergency_states"))
        self.states = self._states({k.upper(): v for k, v in (o.get("states") or {}).items()})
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

    @staticmethod
    def _states(overrides: Dict[str, Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
        """Every state with a rule. Client overrides (``window``, ``days``, ``no_holidays``, ``max_attempts_24h``)
        are kept apart in ``client`` and apply on top, so they can tighten a state's rule and never loosen it."""
        records, out = tcpa_hours.state_records(), {}
        for st in sorted(set(tcpa_hours.state_rules()) | set(STATE_CAPS) | set(STATE_DNC_LISTS) | set(overrides)):
            rec = records.get(st, {})
            out[st] = {"hours": hours_text(st, False), "hours_autodialed": hours_text(st, True),
                       "dnc_list": bool(overrides.get(st, {}).get("dnc_list", st in STATE_DNC_LISTS)), "source": rec.get("citation", ""),
                       "retrieved": rec.get("retrieved", ""), "verify": True}
            if st in STATE_CAPS:
                out[st]["cap"] = dict(STATE_CAPS[st])
            if st in overrides:
                out[st]["client"] = copy.deepcopy(overrides[st])
        return out

    @property
    def abandon_ceiling(self) -> float:
        return float(self.federal["abandon_ceiling_pct"])

    @property
    def abandon_watch(self) -> float:
        return min(float(self.internal.get("abandon_watch_pct") or 2.5), self.abandon_ceiling)

    def as_dict(self, include_hash: bool = True) -> Dict[str, Any]:
        d = {"version": getattr(self, "version", RULEPACK_VERSION), "federal": self.federal, "states": self.states,
             "internal": self.internal, "hours_library": hours_library(),
             "disclaimer": "Lab defaults, not legal advice. State rules marked verify=true."}
        if include_hash:
            d["sha256"] = self.sha256
        return d

    def label(self) -> str:
        return f"{self.version}#{self.sha256[:12]}"

    # ------------------------------------------------------------- windows
    def own_windows(self, state: Optional[str], day: date) -> List[Dict[str, Any]]:
        """The windows set here on top of the library's state rules: federal, client and company. None = no calls."""
        dow = ALL_DAYS[day.weekday()]
        out = [{"rule": "federal", "window": (self.federal["window"]["start"], self.federal["window"]["end"]),
                "source": self.federal["source"]}]
        c = (self.states.get((state or "").upper()) or {}).get("client")
        if c:
            w, why = _parse_window(c["window"]) if c.get("window") else None, None
            if dow in (c.get("days") or {}):
                w = _parse_window(c["days"][dow])
                why = None if w else f"client policy: no calls on {dow.title()} in {state}"
            if c.get("no_holidays") and day in tcpa_hours.state_holidays(state, day.year):
                w, why = None, f"client policy: no calls on holidays in {state}"
            if w or why:
                out.append({"rule": f"client:{state}", "window": w, "source": c.get("source", "client policy"),
                            **({"why": why} if why else {})})
        w = self.internal.get("window")
        if w:
            out.append({"rule": "internal", "window": _parse_window(w), "source": "internal policy"})
        return out

    def attempt_caps(self, states: List[str], autodialed: bool = True) -> List[Dict[str, Any]]:
        """Every cap that applies: ``{"max", "hours", "rule", "source"}``."""
        out = []
        for s in states:
            r = self.states.get(s) or {}
            cap, client = r.get("cap"), (r.get("client") or {}).get("max_attempts_24h")
            if cap and (autodialed or not cap.get("autodialed_only")):
                out.append({"max": cap["max"], "hours": cap["hours"], "rule": f"state:{s}", "source": r["source"]})
            if client:
                out.append({"max": int(client), "hours": 24, "rule": f"client:{s}", "source": "client policy"})
        if self.internal.get("max_attempts_24h"):
            out.append({"max": int(self.internal["max_attempts_24h"]), "hours": 24, "rule": "internal",
                        "source": "internal policy"})
        return out

    def state_dnc_states(self) -> List[str]:
        return sorted(s for s, r in self.states.items() if r.get("dnc_list"))


def minutes(s: str) -> int:
    return _hm(s)
