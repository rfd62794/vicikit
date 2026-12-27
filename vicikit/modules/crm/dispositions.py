"""Disposition vocabulary: generic VICIdial-style system statuses + per-industry statuses from an industry preset.

Every disposition reduces to one *category*; the category drives lead status, pipeline stage, retry/callback
behaviour and the compliance side effect (a ``dnc`` category raises a DNC request, because the person asked;
``dnc_list`` closes the lead without one, because the dialer only matched the number to a list).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

# category -> (lead status after, human description). status: open | won | lost | dnc | bad
CATEGORIES: Dict[str, Dict[str, Any]] = {
    "new": {"status": "open", "label": "New / untouched", "contact": False},
    "no_contact": {"status": "open", "label": "No contact (retry)", "contact": False},
    "contact": {"status": "open", "label": "Talked, no outcome yet", "contact": True},
    "callback": {"status": "open", "label": "Callback scheduled", "contact": True},
    "qualified": {"status": "open", "label": "Qualified / in progress", "contact": True},
    "appt": {"status": "open", "label": "Appointment / transfer set", "contact": True},
    "sale": {"status": "won", "label": "Won / sale", "contact": True},
    "no_sale": {"status": "lost", "label": "Not interested / lost", "contact": True},
    "disqualified": {"status": "lost", "label": "Not qualified", "contact": True},
    "bad_number": {"status": "bad", "label": "Bad / wrong number", "contact": False},
    "dnc": {"status": "dnc", "label": "Do not contact", "contact": True},
    "dnc_list": {"status": "dnc", "label": "On a do-not-call list", "contact": False},
    "drop": {"status": "open", "label": "Dropped / abandoned", "contact": False},
}

# generic dispositions (code, name, category). Industry presets override/add by code.
GENERIC: List[tuple] = [
    ("NEW", "New lead", "new"), ("NA", "No answer", "no_contact"), ("B", "Busy", "no_contact"),
    ("AA", "Answering machine (auto)", "no_contact"), ("AM", "Answering machine", "no_contact"),
    ("AL", "Answering machine (left message)", "no_contact"), ("A", "Answering machine", "no_contact"),
    ("DROP", "Dropped call", "drop"), ("PDROP", "Pre-routing drop", "drop"), ("XDROP", "Agent not available", "drop"),
    ("DC", "Disconnected number", "bad_number"), ("ADC", "Disconnected (auto)", "bad_number"),
    ("WN", "Wrong number", "bad_number"), ("N", "No answer / no contact", "no_contact"),
    ("NI", "Not interested", "no_sale"), ("NP", "No pitch", "no_sale"), ("DEC", "Declined", "no_sale"),
    ("CALLBK", "Scheduled callback", "callback"), ("CBHOLD", "Callback hold", "callback"),
    ("XFER", "Transferred", "appt"), ("APPT", "Appointment set", "appt"), ("SALE", "Sale made", "sale"),
    ("DNC", "Do not call", "dnc"), ("DNCL", "On a do-not-call list", "dnc_list"),
    ("DNCC", "On a campaign do-not-call list", "dnc_list"),
    ("INFO", "Information given", "contact"), ("QUAL", "Qualified", "qualified"),
]


def category_for_status(s: Dict[str, Any]) -> str:
    """Derive the CRM category of an industry-preset status row (``statuses:`` entry, see industries schema)."""
    if s.get("sale"):
        return "sale"
    if s.get("dnc") or s.get("stage") == "dnc":
        return "dnc"
    if s.get("stage") == "bad_data":
        return "bad_number"
    if s.get("scheduled_callback") or s.get("stage") == "callback":
        return "callback"
    if s.get("not_interested"):
        return "no_sale"
    if s.get("unworkable"):
        return "disqualified"
    if s.get("answering_machine"):
        return "no_contact"
    if s.get("stage") == "conversion":
        return "appt"
    if s.get("stage") == "qualify":
        return "qualified"
    if s.get("customer_contact") or s.get("human_answered"):
        return "contact"
    return "no_contact"


def build(preset: Optional[Dict[str, Any]] = None, custom: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Disposition list for one industry: generic first, preset statuses (and custom rows) override by code."""
    out: Dict[str, Dict[str, Any]] = {c: {"code": c, "name": n, "category": cat, "origin": "generic"}
                                      for c, n, cat in GENERIC}
    for s in (preset or {}).get("statuses", []) or []:
        out[s["status"]] = {"code": s["status"], "name": s.get("name", s["status"]),
                            "category": category_for_status(s), "origin": "preset"}
    for r in custom or []:
        out[r["code"]] = {"code": r["code"], "name": r["name"], "category": r["category"], "origin": "custom"}
    for d in out.values():
        d["status"] = CATEGORIES[d["category"]]["status"]
    return sorted(out.values(), key=lambda d: (d["origin"] != "preset", d["category"], d["code"]))


def retry_minutes(preset: Optional[Dict[str, Any]], code: str, default: Optional[int] = None) -> Optional[int]:
    rm = ((preset or {}).get("cadence") or {}).get("retry_minutes") or {}
    return int(rm[code]) if code in rm else default
