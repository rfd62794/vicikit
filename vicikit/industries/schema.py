"""Industry preset schema + validation.

A preset is one YAML file (see ``presets/*.yaml`` and docs/industries/PRESETS.md). Validation is strict on
anything that is later written to VICIdial or that encodes a compliance limit (campaign ids, status codes,
ring time, the 3% drop ceiling, calling hours, list slots), and lenient on descriptive text.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List

from .expr import ExprError, compile_expr

OBJECTIVES = ("appointment", "sale", "transfer", "transfer_sale", "contact", "value")   # analytics/balancer.py
DIAL_METHODS = ("MANUAL", "RATIO", "ADAPT_HARD_LIMIT", "ADAPT_TAPERED", "ADAPT_AVERAGE", "INBOUND_MAN")
CALL_TIMES = ("24hours", "9am-9pm", "9am-5pm", "12pm-5pm", "12pm-9pm", "5pm-9pm")   # stock VICIdial call times
LEAD_ORDERS = ("DOWN", "UP", "RANDOM", "DOWN COUNT", "UP COUNT", "DOWN LAST CALL TIME", "UP LAST CALL TIME",
               "DOWN RANK", "UP RANK")
STATUS_FLAGS = ("human_answered", "sale", "dnc", "customer_contact", "not_interested", "unworkable",
                "scheduled_callback", "completed", "answering_machine")
FUNNEL_STAGES = ("contact", "qualify", "conversion")
SYSTEM_STATUSES = {"NEW", "NA", "B", "A", "AA", "AB", "AM", "AL", "DROP", "PDROP", "XDROP", "DC", "ADC", "N", "NI",
                   "NP", "SALE", "CALLBK", "CBHOLD", "DNC", "DNCL", "DNCC", "XFER", "INCALL", "QUEUE", "DISPO",
                   "PU", "PM", "LRERR", "TIMEOT", "AFTHRS", "ERI", "DEC"}
COMPLIANCE_RULESETS = ("tcpa_telemarketing", "cms_medicare", "fdcpa_regf", "hipaa_patient", "charitable",
                       "political", "b2b", "existing_customer", "tsr_debt_relief")
CONSENT_TYPES = ("pewc", "pec", "ebr", "inbound_initiated", "none_required_landline", "b2b_business_line",
                 "patient_relationship", "creditor_relationship", "donor_relationship", "survey_noncommercial")
SIM_KEYS = ("human", "machine", "busy", "disconnected", "conversion", "dnc", "callback_interest")
FIELD_TYPES = ("int", "float", "lognormal", "normal", "choice", "bool", "const", "expr", "date_ago", "pattern")
BASE_FIELDS = {"rank", "lead_age_days", "age_hint", "state", "tier"}
MAX_DROP = 3.0
TIER_KEYS = {"tier", "list_type", "name", "source", "share", "rank", "age_days", "consent_rate", "consent_type",
             "cost_usd", "mobile_rate", "dnc_rate", "consent_host", "sim"}
SOURCE_KEYS = {"type", "cost", "quality", "note"}

_ID = re.compile(r"^I[A-Z0-9]{2,7}$")
_STATUS = re.compile(r"^[A-Z0-9]{1,6}$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def _hm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def validate(p: Dict[str, Any]) -> List[str]:
    """Return a list of problems (empty = valid)."""
    out: List[str] = []
    name = p.get("name") or "?"

    def bad(msg):
        out.append(f"{name}: {msg}")

    for k in ("name", "title", "vertical", "summary", "direction", "lab", "campaign", "statuses", "funnel",
              "cadence", "lists", "compliance", "ivr", "qa_scorecard", "crm_pipeline", "kpis", "lead_sources",
              "generator", "components", "sources"):
        if k not in p:
            bad(f"missing key {k!r}")
    if out:
        return out
    if not re.match(r"^[a-z][a-z0-9_]{2,40}$", p["name"]):
        bad("name must be snake_case")
    d = p["direction"]
    if abs(float(d.get("outbound", 0)) + float(d.get("inbound", 0)) - 1.0) > 0.01:
        bad("direction.outbound + direction.inbound must be 1.0")

    lab = p["lab"]
    if not isinstance(lab.get("slot"), int) or not 0 <= lab["slot"] <= 19:
        bad("lab.slot must be an int 0..19 (lab lists 3020+4*slot .. +3)")
    cid = str(lab.get("campaign_id", ""))
    if not _ID.match(cid):
        bad(f"lab.campaign_id {cid!r}: 3-8 chars, uppercase, starting with I")

    c = p["campaign"]
    if c.get("dial_method") not in DIAL_METHODS:
        bad(f"campaign.dial_method must be one of {DIAL_METHODS}")
    if c.get("local_call_time") not in CALL_TIMES:
        bad(f"campaign.local_call_time must be a stock call time {CALL_TIMES}")
    if c.get("lead_order") not in LEAD_ORDERS:
        bad(f"campaign.lead_order must be one of {LEAD_ORDERS}")
    if int(c.get("dial_timeout", 0)) < 15:
        bad("campaign.dial_timeout must be >= 15 s (TSR/FCC: ring 15 s or 4 rings before abandoning)")
    if float(c.get("auto_dial_level", 0)) < 0 or float(c.get("auto_dial_level", 0)) > 4:
        bad("campaign.auto_dial_level must be 0..4")
    if float(c.get("max_drop_pct", MAX_DROP)) > MAX_DROP:
        bad("campaign.max_drop_pct may not exceed the 3% hard ceiling")
    if int(c.get("hopper_level", 0)) < 1:
        bad("campaign.hopper_level must be >= 1")

    codes = set()
    for s in p["statuses"]:
        st = str(s.get("status", ""))
        if not _STATUS.match(st):
            bad(f"status {st!r}: 1-6 uppercase letters/digits")
        if st in codes:
            bad(f"duplicate status {st}")
        codes.add(st)
        if not s.get("name") or len(s["name"]) > 30:
            bad(f"status {st}: name required, max 30 chars")
        for f in s:
            if f not in ("status", "name", "stage") + STATUS_FLAGS:
                bad(f"status {st}: unknown key {f!r}")
        if s.get("stage") and s["stage"] not in FUNNEL_STAGES + ("none", "callback", "dnc", "bad_data"):
            bad(f"status {st}: unknown stage {s['stage']!r}")
    known = codes | SYSTEM_STATUSES
    for st in c.get("dial_statuses", []):
        if st not in known:
            bad(f"campaign.dial_statuses: unknown status {st}")
    for st in ("SALE", "DNC", "NI"):
        if st in c.get("dial_statuses", []):
            bad(f"campaign.dial_statuses must not redial {st}")
    f = p["funnel"]
    if f.get("objective") not in OBJECTIVES:
        bad(f"funnel.objective must be one of {OBJECTIVES}")
    for stage in FUNNEL_STAGES:
        for st in f.get(stage, []):
            if st not in known:
                bad(f"funnel.{stage}: unknown status {st}")
    if not f.get("conversion"):
        bad("funnel.conversion needs at least one status")

    cad = p["cadence"]
    for k in ("speed_to_lead_sec", "max_attempts", "max_attempts_per_day", "retry_minutes", "recycle"):
        if k not in cad:
            bad(f"cadence.{k} missing")
    if cad.get("max_attempts_per_day", 1) > cad.get("max_attempts", 1):
        bad("cadence.max_attempts_per_day > max_attempts")

    tiers = p["lists"]
    if not 1 <= len(tiers) <= 4:
        bad("lists: 1..4 quality tiers")
    share = 0.0
    seen = set()
    for t in tiers:
        tn = t.get("tier")
        if tn in seen:
            bad(f"duplicate tier {tn}")
        seen.add(tn)
        share += float(t.get("share", 0))
        sim = t.get("sim", {})
        for k in SIM_KEYS:
            v = sim.get(k)
            if not isinstance(v, (int, float)) or not 0 <= v <= 1:
                bad(f"lists.{tn}.sim.{k} must be 0..1")
        if sum(float(sim.get(k, 0)) for k in ("human", "machine", "busy", "disconnected")) > 1.0:
            bad(f"lists.{tn}.sim: human+machine+busy+disconnected > 1")
        r = t.get("rank", [])
        if len(r) != 2 or not 1 <= r[0] <= r[1] <= 100:
            bad(f"lists.{tn}.rank must be [lo, hi] within 1..100")
        a = t.get("age_days", [])
        if len(a) != 2 or a[0] > a[1] or a[0] < 0:
            bad(f"lists.{tn}.age_days must be [lo, hi]")
        extra = set(t) - TIER_KEYS
        if extra:
            bad(f"lists.{tn}: unknown keys {sorted(extra)} (quote text that contains commas)")
        if not t.get("list_type") or not t.get("source"):
            bad(f"lists.{tn}: list_type and source required")
        if not 0 <= float(t.get("consent_rate", 1)) <= 1:
            bad(f"lists.{tn}.consent_rate must be 0..1")
    if abs(share - 1.0) > 0.01:
        bad(f"lists: tier shares sum to {share:.2f}, must be 1.0")

    comp = p["compliance"]
    if comp.get("ruleset") not in COMPLIANCE_RULESETS:
        bad(f"compliance.ruleset must be one of {COMPLIANCE_RULESETS}")
    for ct in comp.get("consent", []):
        if ct not in CONSENT_TYPES:
            bad(f"compliance.consent: unknown {ct!r}")
    h = comp.get("calling_hours", {})
    if not (_HHMM.match(str(h.get("start", ""))) and _HHMM.match(str(h.get("end", "")))):
        bad("compliance.calling_hours start/end must be HH:MM")
    elif _hm(h["start"]) < _hm("08:00") or _hm(h["end"]) > _hm("21:00") or _hm(h["start"]) >= _hm(h["end"]):
        bad("compliance.calling_hours must sit inside 08:00-21:00 local (TSR/TCPA)")
    for st, o in (comp.get("state_overrides") or {}).items():
        if "end" in o and _HHMM.match(str(o["end"])) and _hm(o["end"]) > _hm(h.get("end", "21:00")):
            bad(f"compliance.state_overrides.{st}: may only narrow calling hours")

    qa = p["qa_scorecard"]
    w = sum(int(i.get("weight", 0)) for i in qa)
    if w != 100:
        bad(f"qa_scorecard weights sum to {w}, must be 100")
    for i in qa:
        if not i.get("item"):
            bad("qa_scorecard item without text")
        if set(i) - {"item", "weight", "critical"}:
            bad(f"qa_scorecard item {i.get('item')!r}: unknown keys {sorted(set(i) - {'item', 'weight', 'critical'})}"
                " (quote text that contains commas)")
    if not p["crm_pipeline"]:
        bad("crm_pipeline needs stages")
    for ls in p["lead_sources"]:
        if set(ls) - SOURCE_KEYS:
            bad(f"lead_sources {ls.get('type')!r}: unknown keys {sorted(set(ls) - SOURCE_KEYS)} (quote text with commas)")
    for q in (p.get("ivr") or {}).get("queues", []):
        if set(q) - {"name", "skills", "sla", "overflow"}:
            bad(f"ivr queue {q.get('name')}: unknown keys (quote text with commas)")
    comps = p["components"]
    if comps.get("balancer_objective") not in OBJECTIVES:
        bad("components.balancer_objective must be a balancer objective")
    if not p.get("sources"):
        bad("sources: cite at least one source")

    gen = p["generator"].get("fields", {})
    names = set(BASE_FIELDS)
    for fname, spec in gen.items():
        if not re.match(r"^[a-z][a-z0-9_]{0,30}$", fname):
            bad(f"generator field {fname!r}: snake_case, <= 31 chars")
        t = spec.get("type")
        if t not in FIELD_TYPES:
            bad(f"generator.{fname}: unknown type {t!r}")
        elif t == "expr":
            try:
                compile_expr(spec.get("expr", ""), names)
            except ExprError as e:
                bad(f"generator.{fname}: {e}")
        elif t == "choice":
            vals, wts = spec.get("values") or [], spec.get("weights")
            if not vals or (wts is not None and len(wts) != len(vals)):
                bad(f"generator.{fname}: choice needs values (and matching weights)")
        elif t in ("int", "float") and not spec.get("min", 0) <= spec.get("max", 0):
            bad(f"generator.{fname}: min > max")
        names.add(fname)
    return out
