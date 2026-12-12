"""Static lab topology: tenants (business lines), DIDs, IVR menus, queues and the synthetic agent roster.

Single source of truth: the Asterisk config renderer (``labgen``), the AMI->event mapper, the dashboard and the
simulators all read this, so the dialplan and the wallboard can never disagree about what a queue is called.
Everything is fictional: DIDs/ANIs are 312-555-01xx numbers, people are made up.
"""
from __future__ import annotations

from typing import Any, Dict, List

SLA_SECONDS = 20          # service level: answered within N seconds
SHORT_ABANDON = 5         # abandons shorter than this are not counted against the queue (industry convention)

TENANTS: Dict[str, Dict[str, Any]] = {
    "clinic": {
        "title": "Lakeview Family Clinic", "industry": "healthcare",
        "dids": {"3125550110": "main", "3125550111": "after-hours"},
        "hours": "08:00-17:00,mon-fri",             # Asterisk GotoIfTime syntax pieces
        "ivr": "clinic-main",
        "queues": ["clinic-appts", "clinic-billing", "clinic-es"],
    },
    "utility": {
        "title": "Prairie Power & Light", "industry": "utilities",
        "dids": {"3125550120": "main", "3125550121": "outage-line"},
        "hours": "07:00-19:00,mon-fri",
        "ivr": "utility-main",
        "queues": ["utility-outage", "utility-billing", "utility-service"],
    },
}

# IVR menus: digit -> (node label, action). Actions are interpreted by the dialplan generator.
#   ("queue", q) | ("self", name) | ("exit", outcome) | ("menu", ivr)
IVRS: Dict[str, Dict[str, Any]] = {
    "clinic-main": {"tenant": "clinic", "prompt": "basic-pbx-ivr-main",
                    "menu": {"1": ("appointments", ("queue", "clinic-appts")),
                             "2": ("billing", ("queue", "clinic-billing")),
                             "3": ("pharmacy-refill", ("self", "refill")),
                             "9": ("espanol", ("queue", "clinic-es")),
                             "0": ("front-desk", ("queue", "clinic-appts"))}},
    "utility-main": {"tenant": "utility", "prompt": "basic-pbx-ivr-main",
                     "menu": {"1": ("report-outage", ("self", "outage")),
                              "2": ("billing", ("self", "balance")),
                              "3": ("start-stop-service", ("queue", "utility-service")),
                              "0": ("operator", ("queue", "utility-billing"))}},
}

QUEUES: Dict[str, Dict[str, Any]] = {
    "clinic-appts":   {"tenant": "clinic",  "title": "Appointments", "strategy": "rrmemory", "timeout": 40, "callback_at": 3},
    "clinic-billing": {"tenant": "clinic",  "title": "Billing",      "strategy": "leastrecent", "timeout": 40, "callback_at": 3},
    "clinic-es":      {"tenant": "clinic",  "title": "Español",      "strategy": "rrmemory", "timeout": 40, "callback_at": 2},
    "utility-outage": {"tenant": "utility", "title": "Outage",       "strategy": "ringall", "timeout": 30, "callback_at": 99},
    "utility-billing": {"tenant": "utility", "title": "Billing",     "strategy": "leastrecent", "timeout": 40, "callback_at": 3},
    "utility-service": {"tenant": "utility", "title": "Start/Stop",  "strategy": "rrmemory", "timeout": 40, "callback_at": 3},
}

# Synthetic agent roster. skills = queues the agent is added to (penalty = position in list).
AGENTS: List[Dict[str, Any]] = [
    {"id": "1001", "name": "Alicia Moreno",   "tenant": "clinic",  "queues": ["clinic-appts", "clinic-es"]},
    {"id": "1002", "name": "Brandon Tate",    "tenant": "clinic",  "queues": ["clinic-appts", "clinic-billing"]},
    {"id": "1003", "name": "Carmen Ortiz",    "tenant": "clinic",  "queues": ["clinic-es", "clinic-appts"]},
    {"id": "1004", "name": "Devon Pierce",    "tenant": "clinic",  "queues": ["clinic-billing", "clinic-appts"]},
    {"id": "1005", "name": "Emi Watanabe",    "tenant": "clinic",  "queues": ["clinic-billing"]},
    {"id": "1101", "name": "Farid Haddad",    "tenant": "utility", "queues": ["utility-outage", "utility-service"]},
    {"id": "1102", "name": "Grace Okafor",    "tenant": "utility", "queues": ["utility-outage", "utility-billing"]},
    {"id": "1103", "name": "Hector Salazar",  "tenant": "utility", "queues": ["utility-billing", "utility-service"]},
    {"id": "1104", "name": "Ines Baptiste",   "tenant": "utility", "queues": ["utility-billing"]},
    {"id": "1105", "name": "Jonas Lindqvist", "tenant": "utility", "queues": ["utility-service", "utility-outage"]},
    {"id": "1106", "name": "Kira Novak",      "tenant": "utility", "queues": ["utility-billing", "utility-service"]},
]

PAUSE_REASONS = ["Break", "Lunch", "Training", "Meeting"]
DISPOSITIONS = {
    "clinic-appts": ["booked", "rescheduled", "cancelled", "info", "no-resolution"],
    "clinic-billing": ["paid", "plan-set-up", "dispute", "info"],
    "clinic-es": ["booked", "info", "no-resolution"],
    "utility-outage": ["ticket-created", "known-outage", "info"],
    "utility-billing": ["paid", "plan-set-up", "dispute", "info"],
    "utility-service": ["start-service", "stop-service", "transfer-move", "info"],
}


def queue_of_did(did: str):
    for t, c in TENANTS.items():
        if did in c["dids"]:
            return t
    return None


def tenant_of_queue(q: str) -> str:
    return QUEUES.get(q, {}).get("tenant") or q.split("-")[0]


def agent_by_id(aid: str):
    for a in AGENTS:
        if a["id"] == str(aid):
            return a
    return None
