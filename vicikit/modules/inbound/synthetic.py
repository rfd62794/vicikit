"""Deterministic synthetic customers, accounts and outage areas for the inbound demo lab (fiction only)."""
from __future__ import annotations

import random
from functools import lru_cache
from typing import Any, Dict, List

FIRST = ["Maria", "James", "Linda", "Robert", "Patricia", "Michael", "Barbara", "William", "Elizabeth", "David", "Jennifer",
         "Richard", "Susan", "Joseph", "Jessica", "Thomas", "Sarah", "Charles", "Karen", "Daniel", "Nancy", "Luis", "Ana",
         "Wei", "Priya", "Omar", "Fatima", "Kenji", "Olga", "Tomas"]
LAST = ["Garcia", "Johnson", "Miller", "Davis", "Rodriguez", "Martinez", "Hernandez", "Lopez", "Gonzalez", "Wilson", "Anderson",
        "Thomas", "Taylor", "Moore", "Jackson", "Martin", "Lee", "Perez", "Thompson", "White", "Harris", "Sanchez", "Clark",
        "Ramirez", "Lewis", "Robinson", "Walker", "Young", "Allen", "King"]
OUTAGE_ZIPS = ["60601", "60614", "60622"]          # utility: zips with a known active outage
AREA = ["312", "773", "224", "708", "630", "847"]      # all numbers are NANP fiction: NXX-555-01xx
BLOCKED_ANI = ["3125550166"]                        # inbound.preroute demo: a persistent nuisance caller


@lru_cache(maxsize=None)
def contacts(tenant: str, n: int = 120) -> List[Dict[str, Any]]:
    rnd = random.Random(f"vk-{tenant}")
    out = []
    for i in range(n):
        ani = f"{rnd.choice(AREA[:3] if tenant == "clinic" else AREA[3:])}5550{rnd.randint(100, 199)}"
        rec = {"contact_id": f"crm:{tenant}:{i + 1}", "ani": ani, "name": f"{rnd.choice(FIRST)} {rnd.choice(LAST)}",
               "tier": "vip" if rnd.random() < 0.12 else "standard", "lang": "es" if rnd.random() < 0.18 else "en",
               "zip": rnd.choice(["60601", "60605", "60614", "60622", "60640", "60657"]),
               "account": f"{rnd.randint(100000, 999999)}", "balance": round(rnd.uniform(0, 420), 2),
               "rx": f"{rnd.randint(100000, 999999)}"}
        out.append(rec)
    # make ANIs unique
    seen, uniq = {"3125550166", "3125550110", "3125550111", "3125550120", "3125550121"}, []
    for r in out:
        while r["ani"] in seen:
            r["ani"] = f"{rnd.choice(AREA[:3] if tenant == "clinic" else AREA[3:])}5550{rnd.randint(100, 199)}"
        seen.add(r["ani"]); uniq.append(r)
    return uniq


def by_ani(tenant: str) -> Dict[str, Dict[str, Any]]:
    return {c["ani"]: c for c in contacts(tenant)}


def lookup_ani(ani: str) -> Dict[str, Any]:
    for t in ("clinic", "utility"):
        c = by_ani(t).get(ani)
        if c:
            return dict(c, tenant=t)
    return {}


def lookup_account(acct: str) -> Dict[str, Any]:
    for c in contacts("utility"):
        if c["account"] == acct:
            return c
    return {}


def lookup_rx(rx: str) -> Dict[str, Any]:
    for c in contacts("clinic"):
        if c["rx"] == rx:
            return c
    return {}
