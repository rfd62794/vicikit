"""Synthetic compliance universe for the lab and the live dummy demonstration.

All numbers are in the reserved fictional range NPA-555-0100 to 555-0199
(100 per area code), so they are obviously synthetic, and nothing here is ever sent to a real carrier, the FTC National
DNC Registry or the FCC RND. Deterministic for a given seed.

Five list types with different quality and the failure modes a compliance
plane must catch:

==========  =========================================================
web_pewc    fresh web-form leads with written consent (best)
aged_pewc   consent 13-36 months old; some numbers since reassigned
purchased   no consent at all; heavy national/state DNC overlap
customers   EBR (purchases); some EBRs expired; some on DNC
callbacks   inbound callers who asked for a call back (EBR inquiry)
==========  =========================================================
"""
from __future__ import annotations

import csv
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from .consent import ConsentLedger
from .npa import NPA_STATE, STATE_ZONES
from .store import ComplianceStore, iso

LIST_TYPES = {
    "web_pewc":  {"list_id": "7001", "share": 0.25, "consent": "pewc", "age_days": (1, 120), "fed_dnc": 0.04,
                  "state_dnc": 0.02, "reassigned": 0.005, "revoked": 0.02},
    "aged_pewc": {"list_id": "7002", "share": 0.20, "consent": "pewc", "age_days": (400, 1100), "fed_dnc": 0.25,
                  "state_dnc": 0.06, "reassigned": 0.12, "revoked": 0.03},
    "purchased": {"list_id": "7003", "share": 0.25, "consent": None, "age_days": None, "fed_dnc": 0.35,
                  "state_dnc": 0.08, "reassigned": 0.0, "revoked": 0.0},
    "customers": {"list_id": "7004", "share": 0.20, "consent": "ebr_purchase", "age_days": (10, 900), "fed_dnc": 0.30,
                  "state_dnc": 0.05, "reassigned": 0.02, "revoked": 0.02},
    "callbacks": {"list_id": "7005", "share": 0.10, "consent": "ebr_inquiry", "age_days": (0, 20), "fed_dnc": 0.20,
                  "state_dnc": 0.03, "reassigned": 0.0, "revoked": 0.01},
}

# weight states so the interesting rules (FL/OK/MD caps, TX/PA Sundays, RI/LA/AL/UT no-call days, HI/AZ zones) show up
STATE_WEIGHTS = {"FL": 14, "TX": 12, "CA": 10, "NY": 8, "PA": 6, "OK": 4, "MD": 4, "LA": 3, "AL": 3, "UT": 2, "RI": 2,
                 "WA": 4, "AZ": 3, "HI": 1, "IL": 5, "GA": 4, "OH": 4, "CO": 3, "IN": 2, "TN": 3, "MA": 3, "MO": 2,
                 "WY": 1, "NJ": 3, "NC": 4, "MI": 3, "KY": 2, "ID": 1, "ND": 1, "OR": 2}

SELLERS = {"INSURE": "brightpath_insurance", "SOLAR": "northwind_solar", "REMIND": "lakeside_clinic",
           "SIMCAMP": "lab_seller", "*": "default"}
FIRST = ["Ava", "Ben", "Cara", "Dev", "Eli", "Fay", "Gus", "Hana", "Ivan", "Jade", "Kai", "Lena", "Milo", "Nia", "Omar",
         "Pia", "Quin", "Rosa", "Sam", "Tia", "Uma", "Vic", "Wes", "Xena", "Yara", "Zed"]
LAST = ["Abbott", "Banks", "Cole", "Diaz", "Ellis", "Ford", "Gray", "Hale", "Iver", "Jones", "Khan", "Lowe", "Moss",
        "Nash", "Ortiz", "Park", "Quill", "Reed", "Shaw", "Tran", "Usher", "Vance", "Webb", "Young", "Zane"]


def reserved_numbers(state: Optional[str] = None) -> List[str]:
    """Every reserved 555-0100..0199 number in the state's area codes (all area codes if ``state`` is None)."""
    return [f"{c}55501{i:02d}" for c, s in NPA_STATE.items() if state in (None, s) for i in range(100)]


def synth_phone(rng: random.Random, state: Optional[str] = None) -> str:
    codes = [c for c, s in NPA_STATE.items() if s == state] if state else list(NPA_STATE)
    return f"{rng.choice(codes)}55501{rng.randrange(100):02d}"


def generate(store: ComplianceStore, out_dir: str, *, leads: int = 5000, federal_size: int = 30000, seed: int = 29,
             now: Optional[datetime] = None, federal_as_of_days: int = 10, sellers: Optional[Dict[str, str]] = None,
             seller_campaign: str = "INSURE") -> Dict[str, Any]:
    rng = random.Random(seed)
    now = now or datetime.now(timezone.utc)
    sellers = sellers or SELLERS
    seller = sellers.get(seller_campaign, "default")
    ledger = ConsentLedger(store)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    states = list(STATE_WEIGHTS)
    weights = [STATE_WEIGHTS[s] for s in states]
    used = set()
    fed, state_lists, internal, litig, rnd = set(), {}, [], set(), []
    consents: List[Dict[str, Any]] = []
    revocations: List[Dict[str, Any]] = []
    files: Dict[str, str] = {}
    counts: Dict[str, int] = {}
    all_rows: List[Dict[str, str]] = []

    def new_phone(st):
        # the reserved range is small, so a state (or a very large --leads) can run out
        free = [p for p in reserved_numbers(st) if p not in used] or [p for p in reserved_numbers() if p not in used]
        if not free:
            raise ValueError("no reserved 555-01XX numbers left; ask for fewer leads")
        p = rng.choice(free)
        used.add(p)
        return p

    n_left = leads
    types = list(LIST_TYPES.items())
    for i, (lt, spec) in enumerate(types):
        n = n_left if i == len(types) - 1 else int(round(leads * spec["share"]))
        n_left -= n
        rows = []
        for k in range(n):
            st = rng.choices(states, weights)[0]
            ph = new_phone(st)
            addr_state = st if rng.random() > 0.05 else rng.choices(states, weights)[0]   # 5% moved out of state
            row = {"phone_number": ph, "first_name": rng.choice(FIRST), "last_name": rng.choice(LAST), "state": addr_state,
                   "list_type": lt, "list_id": spec["list_id"], "line_type": "landline" if rng.random() < 0.12 else "wireless",
                   "vendor_lead_code": f"{lt[:3].upper()}{k:06d}"}
            r = rng.random()
            consent_at = None
            if spec["consent"]:
                a, b = spec["age_days"]
                consent_at = now - timedelta(days=rng.uniform(a, b), hours=rng.uniform(0, 12))
                consents.append({"phone": ph, "seller": seller, "event": "grant", "consent_type": spec["consent"],
                                 "purpose": "telemarketing", "category": "", "channel":
                                 {"pewc": "web_form", "ebr_purchase": "import", "ebr_inquiry": "inbound_call"}[spec["consent"]],
                                 "occurred_at": iso(consent_at), "recorded_at": iso(consent_at + timedelta(minutes=3)),
                                 "source": f"synthetic:{lt}", "evidence": f"synthetic-capture-{lt}-{k}", "actor": "synthetic"})
                row["consent_date"] = consent_at.date().isoformat()
            if r < spec["fed_dnc"]:
                fed.add(ph)
            if rng.random() < spec["state_dnc"]:
                state_lists.setdefault(st, set()).add(ph)
            if consent_at and rng.random() < spec["reassigned"]:
                days = max(1, (now - consent_at).days)
                rnd.append((ph, (consent_at + timedelta(days=rng.uniform(1, days))).date().isoformat()))
            elif rng.random() < 0.03:     # disconnected long before consent: harmless
                rnd.append((ph, (now - timedelta(days=1400 + rng.uniform(0, 400))).date().isoformat()))
            if consent_at and rng.random() < spec["revoked"]:
                when = consent_at + timedelta(days=rng.uniform(0, max(1, (now - consent_at).days - 1)))
                revocations.append({"phone": ph, "when": min(when, now - timedelta(hours=1)),
                                    "purpose": "telemarketing", "channel": rng.choice(["agent", "sms_reply", "ivr", "email"])})
            if rng.random() < 0.015:
                internal.append(ph)
            if rng.random() < 0.002:
                litig.add(ph)
            rows.append(row)
        # data-quality noise: invalid numbers and duplicates
        for _ in range(max(1, n // 100)):
            rows.append({**rng.choice(rows), "phone_number": rng.choice([f"1{rng.randrange(10, 99)}55501{rng.randrange(100):02d}",
                                                                      f"55501{rng.randrange(100):02d}"]),
                         "vendor_lead_code": "BADNUM"})
        for _ in range(max(1, n // 100)):
            rows.append(dict(rng.choice(rows[:n])))
        rng.shuffle(rows)
        path = out / f"leads_{spec['list_id']}_{lt}.csv"
        cols = ["phone_number", "first_name", "last_name", "state", "list_type", "list_id", "line_type",
                "vendor_lead_code", "consent_date"]
        with open(path, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
        files[lt] = str(path)
        counts[lt] = len(rows)
        all_rows += rows

    # informational (clinic) consents with category-specific revocations (FCC 26-67 nuance)
    clinic = sellers.get("REMIND", "lakeside_clinic")
    clinic_rows = []
    for k in range(max(50, leads // 20)):
        st = rng.choices(states, weights)[0]
        ph = new_phone(st)
        t = now - timedelta(days=rng.uniform(5, 300))
        consents.append({"phone": ph, "seller": clinic, "event": "grant", "consent_type": "pec", "purpose": "informational",
                         "category": "", "channel": "agent", "occurred_at": iso(t), "recorded_at": iso(t + timedelta(minutes=1)),
                         "source": "synthetic:patients", "evidence": f"intake-form-{k}", "actor": "synthetic"})
        rv = rng.random()
        if rv < 0.08:
            revocations.append({"phone": ph, "when": t + timedelta(days=2), "purpose": "informational",
                                "category": "billing", "channel": "sms_reply", "seller": clinic})
        elif rv < 0.11:
            revocations.append({"phone": ph, "when": t + timedelta(days=2), "purpose": "informational",
                                "category": "", "channel": "agent", "seller": clinic})
        clinic_rows.append({"phone_number": ph, "first_name": rng.choice(FIRST), "last_name": rng.choice(LAST), "state": st,
                            "list_type": "patients", "list_id": "7101", "line_type": "wireless",
                            "vendor_lead_code": f"PAT{k:06d}", "consent_date": t.date().isoformat()})
    path = out / "leads_7101_patients.csv"
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(clinic_rows[0]))
        w.writeheader()
        w.writerows(clinic_rows)
    files["patients"] = str(path)
    counts["patients"] = len(clinic_rows)

    # national list = flagged leads + filler (other synthetic numbers)
    # filler never reuses a lead's number, and the list is capped by what the reserved range holds
    spare = [p for p in reserved_numbers() if p not in used]
    fed.update(rng.sample(spare, max(0, min(federal_size - len(fed), len(spare)))))
    fed_as_of = (now - timedelta(days=federal_as_of_days)).date().isoformat()
    store.load_list("federal", "US", fed, name="National DNC (synthetic)", as_of=fed_as_of, source="synthetic", loaded_at=now)
    for st in sorted(set(state_lists) | {s for s in STATE_ZONES if s in ("CO", "FL", "IN", "LA", "MA", "MO", "OK", "PA",
                                                                       "TN", "TX", "WY")}):
        free = [p for p in reserved_numbers(st) if p not in used]
        nums = state_lists.get(st, set()) | set(rng.sample(free, min(200, len(free))))
        store.load_list("state", st, nums, name=f"{st} state DNC (synthetic)", as_of=fed_as_of, source="synthetic",
                        loaded_at=now)
    spare = [p for p in reserved_numbers() if p not in used]
    store.load_list("litigator", "*", litig | set(rng.sample(spare, min(100, len(spare)))), name="Risk list (synthetic)",
                    as_of=fed_as_of, source="synthetic", loaded_at=now)
    store.load_rnd(rnd)
    store.append_consents(consents)
    for ph in internal:
        store.add_internal_dnc(ph, scope="*", reason="request", source="synthetic", at=now - timedelta(days=rng.uniform(1, 200)))
    for rv in revocations:
        ledger.record(rv["phone"], event="revoke", seller=rv.get("seller", seller), purpose=rv["purpose"],
                      category=rv.get("category", ""), channel=rv["channel"], occurred_at=rv["when"],
                      source="synthetic", actor="synthetic",
                      # processed within hours, with a few late ones so the SLA report has something to show
                      recorded_at=min(now, rv["when"] + (timedelta(days=rng.uniform(15, 22)) if rng.random() < 0.03
                                                         else timedelta(hours=rng.uniform(0.1, 72)))))
    summary = {"files": files, "rows": counts, "federal": len(fed), "federal_as_of": fed_as_of,
               "state_lists": {s: len(v) for s, v in state_lists.items()}, "rnd": len(rnd), "consents": len(consents),
               "revocations": len(revocations), "internal_dnc": len(internal), "litigator": len(litig), "seed": seed,
               "seller": seller, "generated_at": iso(now)}
    store.set_meta("synthetic", summary)
    return summary
