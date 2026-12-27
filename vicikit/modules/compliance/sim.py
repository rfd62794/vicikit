"""Stub dialer: drives the compliance gate over the platform bus the way a real dialer integration would.

Reads a synthetic lead CSV, asks the ``predial`` gate for every lead, and for each allowed lead publishes
``call.offered`` then ``call.answered`` or ``call.abandoned`` (at the requested abandon rate) so the abandon guard,
the audit evidence and the warehouse all see realistic traffic. Localhost only; no telephony, nothing is dialed.
"""
from __future__ import annotations

import csv
import random
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from tcpa_hours import state_holidays

from ...platform.events import Event, call_id


def seed(svc, *, leads: int = 3000, federal_size: int = 30000, rng_seed: int = 29, out_dir: Optional[str] = None,
         now: Optional[datetime] = None) -> Dict[str, Any]:
    """Load the synthetic compliance universe (lists, consent, RND, revocations, lead CSVs) into the store."""
    from ...compliance.synthetic import generate
    out = out_dir or str(svc.ctx.module_state("compliance") / "synthetic")
    res = generate(svc.store, out, leads=leads, federal_size=federal_size, seed=rng_seed, now=now,
                   sellers=svc.plane.gate.sellers or None)
    return res


def business_time(now: Optional[datetime] = None) -> datetime:
    """Latest weekday 18:00 UTC (1 pm ET / 10 am PT) not after ``now``: inside every US calling window.
    Holidays are skipped because some states bar calls on them."""
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=18, minute=0, second=0, microsecond=0)
    if t > now:
        t -= timedelta(days=1)
    while t.weekday() >= 5 or any(t.date() in state_holidays(s, t.year) for s in ("AL", "LA", "NE", "PA", "RI", "UT")):
        t -= timedelta(days=1)
    return t


def run(svc, *, campaign: str = "INSURE", list_type: str = "web_pewc", limit: int = 400, abandon_rate: float = 0.02,
        dial_mode: str = "auto", at: Optional[datetime] = None, rng_seed: int = 7, src: Optional[str] = None,
        real_time: bool = False) -> Dict[str, Any]:
    """Run ``limit`` leads through the predial gate. By default the *decision time* is a business-hours moment so a
    demo is not blocked by the clock; ``real_time=True`` uses the wall clock."""
    if at is None and not real_time:
        at = business_time()
    meta = svc.store.meta("synthetic") or {}
    path = src or (meta.get("files") or {}).get(list_type)
    if not path or not Path(path).exists():
        raise FileNotFoundError("no synthetic leads: run `vici compliance seed` first")
    rng = random.Random(rng_seed)
    bus = svc.ctx.bus
    tally, evs = Counter(), []
    t0 = time.time()
    with open(path, newline="", encoding="utf-8") as f:
        rows = [r for _, r in zip(range(limit), csv.DictReader(f))]
    for i, r in enumerate(rows):
        d = bus.gate("predial", {"phone": r["phone_number"], "campaign": campaign, "list_id": r.get("list_id", ""),
                                 "lead_state": r.get("state", ""), "line_type": r.get("line_type", ""),
                                 "dial_mode": dial_mode, "direction": "outbound", "caller": "stub-dialer",
                                 **({"at": at} if at else {})}, source="sim", call_id=call_id("sim", f"{campaign}-{i}"))
        if not d.allowed:
            tally[d.reasons[0].split(":")[0] if d.reasons else "BLOCKED"] += 1
            continue
        cid = call_id("sim", f"{campaign}-{i}")
        base = dict(call_id=cid, system="sim", direction="outbound", campaign=campaign, dnis=r["phone_number"],
                    corr=d.corr, contact_id=f"sim:lead:{i}")
        batch = [Event(type="call.offered", source="sim", **base)]
        if rng.random() < abandon_rate:
            batch.append(Event(type="call.abandoned", source="sim", data={"wait": round(rng.uniform(2, 6), 1)}, **base))
            tally["ABANDONED"] += 1
        else:
            batch.append(Event(type="call.answered", source="sim", data={"wait": round(rng.uniform(0, 3), 1)}, **base))
            tally["ANSWERED"] += 1
            if rng.random() < 0.01:
                batch.append(Event(type="call.dispositioned", source="sim", data={"disposition": "DNC"}, **base))
                tally["DNC_DISPOSITION"] += 1
        evs += batch
        bus.publish_many(batch)
        if i % 10 == 9:                 # the guard sees the new call events and can trip mid-run
            svc.sync_events(force=True)
    synced = svc.sync_events(force=True)
    return {"campaign": campaign, "list_type": list_type, "leads": len(rows), "events": len(evs), "outcomes": dict(tally),
            "synced": synced, "seconds": round(time.time() - t0, 2), "abandon": svc.plane.abandon.status(campaign)}
