"""Synthetic traffic for the inbound lab.

* ``LiveSim``    drives the *real* Asterisk lab through AMI: callers dial the fake carrier, press IVR digits, wait in
                 queues, hang up out of patience or accept a callback; simulated agents answer; Asterisk emits the
                 events that the bridge turns into ``vicikit.event/1``.
* ``OfflineSim`` generates days of plausible history straight onto the bus (``system="sim"``), with a small
                 discrete-event ACD model, for demos, dashboards and tests that need no telephony at all.
Everything is fiction: 555-01xx numbers, invented people, no real network.
"""
from __future__ import annotations

import asyncio
import heapq
import json
import math
import random
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from ...platform.events import Event
from . import synthetic as S
from . import tenants as T


# --------------------------------------------------------------------------------------------- personas
@dataclass
class Persona:
    tenant: str
    did: str
    ani: str
    name: str
    label: str
    script: List[Tuple[float, str]]
    patience: int
    contact: Optional[dict] = None


def _ani(tenant: str, rnd: random.Random):
    cs = S.contacts(tenant)
    if rnd.random() < 0.82:
        c = rnd.choice(cs)
        return c["ani"], c["name"], c
    area = rnd.choice(S.AREA)
    return f"{area}5550{rnd.randint(100, 199)}", "Unknown caller", None


def pick_persona(tenant: str, rnd: random.Random, *, outage_storm: bool = False, patience_scale: float = 1.0) -> Persona:
    ani, name, c = _ani(tenant, rnd)
    main, after = [d for d, k in T.TENANTS[tenant]["dids"].items() if k == "main"][0], \
                  [d for d, k in T.TENANTS[tenant]["dids"].items() if k != "main"][0]
    impatient = rnd.random() < 0.40
    patience = int((rnd.expovariate(1 / 14.0) + 5) if impatient else rnd.uniform(60, 150)) 
    patience = max(6, int(patience * patience_scale))
    r = rnd.random()
    cb = rnd.random() < 0.45        # would accept a callback offer if one is made
    cbd = [(3.0, "1")] if cb else []
    if rnd.random() < 0.02:
        return Persona(tenant, main, S.BLOCKED_ANI[0], "Nuisance caller", "blocked-ani", [(2.0, "1")], 20)
    if tenant == "clinic":
        if r < 0.06:
            return Persona(tenant, after, ani, name, "after-hours-voicemail", [(2.0, "2")], 20, c)
        if r < 0.08:
            return Persona(tenant, after, ani, name, "after-hours-urgent", [(2.0, "1")] + cbd, patience, c)
        if r < 0.40:
            return Persona(tenant, main, ani, name, "appointments", [(2.0, "1")] + cbd, patience, c)
        if r < 0.58:
            return Persona(tenant, main, ani, name, "billing", [(2.0, "2")] + cbd, patience, c)
        if r < 0.70:
            return Persona(tenant, main, ani, name, "espanol", [(2.0, "9")] + cbd, patience, c)
        if r < 0.86:
            rx = (c or rnd.choice(S.contacts("clinic")))["rx"] if rnd.random() < 0.85 else "999999"
            return Persona(tenant, main, ani, name, "pharmacy-refill", [(2.0, "3"), (4.0, rx)], patience, c)
        if r < 0.91:
            return Persona(tenant, main, ani, name, "mistyped-then-appts", [(2.0, "7"), (8.0, "1")] + cbd, patience, c)
        if r < 0.95:
            return Persona(tenant, main, ani, name, "no-input", [], 40, c)
        return Persona(tenant, main, ani, name, "front-desk", [(2.0, "0")] + cbd, patience, c)
    # utility
    if outage_storm and rnd.random() < 0.8:
        zip_ = rnd.choice(["60601", "60614", "60622"] if rnd.random() < 0.5 else ["60605", "60640", "60657"])
        return Persona(tenant, T.TENANTS[tenant]["dids"] and "3125550121", ani, name, "outage-storm",
                       [(2.0, "1"), (3.0, zip_)], patience, c)
    if r < 0.05:
        return Persona(tenant, after, ani, name, "outage-line", [(2.0, "1"), (3.0, rnd.choice(["60601", "60605", "60640"]))], patience, c)
    if r < 0.25:
        zip_ = rnd.choice(["60601", "60614", "60622", "60605", "60640", "60657"])
        return Persona(tenant, main, ani, name, "outage-report", [(2.0, "1"), (3.0, zip_)], patience, c)
    if r < 0.60:
        acct = (c or rnd.choice(S.contacts("utility")))["account"] if rnd.random() < 0.9 else "000000"
        opt = rnd.choice(["1", "2", "9", "9"])
        return Persona(tenant, main, ani, name, "balance-self-service", [(2.0, "2"), (4.0, acct), (4.0, opt)] + (cbd if opt == "2" else []), patience, c)
    if r < 0.80:
        return Persona(tenant, main, ani, name, "start-stop", [(2.0, "3")] + cbd, patience, c)
    if r < 0.93:
        return Persona(tenant, main, ani, name, "operator", [(2.0, "0")] + cbd, patience, c)
    return Persona(tenant, main, ani, name, "no-input", [], 40, c)


# --------------------------------------------------------------------------------------------- live
class LiveSim:
    def __init__(self, rt, seed: int = 11):
        self.rt, self.rnd = rt, random.Random(seed)
        self.placed = 0

    async def place(self, p: Persona):
        r = await self.rt.originate_caller(did=p.did, ani=p.ani, script=p.script, patience=p.patience, name=p.name)
        self.placed += 1
        return r

    async def run(self, seconds: int = 120, rate: float = 0.25, burst_at: Optional[float] = None, burst_n: int = 14,
                  pauses: bool = True, tenants=("clinic", "utility"), log=print):
        """Poisson arrivals at ``rate`` calls/s overall for ``seconds``; optional outage-storm burst; random agent pauses."""
        t0 = time.time()
        next_pause = t0 + 25
        burst_done = burst_at is None
        paused: Dict[str, float] = {}
        while time.time() - t0 < seconds:
            now = time.time()
            if not burst_done and now - t0 >= burst_at:
                burst_done = True
                log(f"[sim] outage storm: {burst_n} calls on the utility outage line")
                for _ in range(burst_n):
                    await self.place(pick_persona("utility", self.rnd, outage_storm=True, patience_scale=1.0))
                    await asyncio.sleep(self.rnd.uniform(0.2, 0.9))
            if pauses and now >= next_pause:
                a = self.rnd.choice(T.AGENTS)["id"]
                if a not in paused:
                    reason = self.rnd.choice(T.PAUSE_REASONS)
                    await self.rt.pause_agent(a, reason, True)
                    paused[a] = now + self.rnd.uniform(18, 40)
                next_pause = now + self.rnd.uniform(15, 35)
            for a, until in list(paused.items()):
                if now >= until:
                    await self.rt.pause_agent(a, "", False)
                    del paused[a]
            await asyncio.sleep(self.rnd.expovariate(rate))
            t = self.rnd.choice(tenants)
            await self.place(pick_persona(t, self.rnd))
        for a in list(paused):
            await self.rt.pause_agent(a, "", False)
        log(f"[sim] placed {self.placed} calls")
        return self.placed


# --------------------------------------------------------------------------------------------- offline
def _hour_weight(hour: int, weekday: int) -> float:
    if weekday >= 5:
        return 0.15 if 9 <= hour < 14 else 0.03
    prof = {7: .25, 8: .7, 9: 1.0, 10: 1.15, 11: 1.0, 12: .7, 13: .85, 14: 1.0, 15: .9, 16: .75, 17: .35, 18: .15}
    return prof.get(hour, 0.03)


class OfflineSim:
    """Generate ``days`` of history ending at ``end`` (default now) onto a bus with a tiny ACD model."""

    def __init__(self, ctx, seed: int = 7, scale: float = 1.0, tz: str = "America/New_York"):
        self.ctx, self.rnd, self.scale, self.tz = ctx, random.Random(seed), scale, tz
        self.n = 0

    def _ev(self, typ, cid, ts, p, **kw):
        base = dict(type=typ, source="sim", call_id=cid, system="sim", direction="inbound", ts=ts, tenant=p.tenant,
                    ani=p.ani, dnis=p.did, contact_id=(p.contact or {}).get("contact_id"))
        base.update(kw)
        return Event(**base)

    def generate(self, days: int = 2, end: Optional[float] = None, publish: bool = True) -> List[Event]:
        from zoneinfo import ZoneInfo
        import datetime as dt
        end = end or time.time()
        start_day = dt.datetime.fromtimestamp(end, ZoneInfo(self.tz)).replace(hour=0, minute=0, second=0, microsecond=0)
        start_day -= dt.timedelta(days=days - 1)
        arrivals: List[Tuple[float, str]] = []
        base = {"clinic": 32, "utility": 44}
        d = start_day
        while d.timestamp() < end:
            for h in range(24):
                t0 = d.replace(hour=h).timestamp()
                lam = base_total = sum(base.values())
                for tn, b in base.items():
                    k = b * self.scale * _hour_weight(h, d.weekday())
                    # storm: a 25 min outage burst on the utility line on one day mid-morning
                    if tn == "utility" and h == 10 and d.date() == (start_day + dt.timedelta(days=max(days - 2, 0))).date():
                        k *= 3.2
                    n = _poisson(self.rnd, k)
                    for _ in range(n):
                        t = t0 + self.rnd.random() * 3600
                        if t < end - 5:
                            arrivals.append((t, tn))
            d += dt.timedelta(days=1)
        arrivals.sort()
        free: Dict[str, float] = {a["id"]: 0.0 for a in T.AGENTS}
        evs: List[Event] = []
        queue_in: List[Tuple[float, Any]] = []
        calls = []
        for t, tn in arrivals:
            self.n += 1
            p = pick_persona(tn, self.rnd)
            calls.append((t, p, f"sim:{int(start_day.timestamp())}.{self.n}"))
        # IVR + routing times; sort queue entries chronologically
        routed = []
        for t, p, cid in calls:
            evs.append(self._ev("call.offered", cid, t, p, data={"did": p.did, "trunk": "labpstn"}))
            ivr = T.TENANTS[p.tenant]["ivr"]
            t1 = t + 0.4
            if p.label == "blocked-ani":
                evs.append(self._ev("call.ended", cid, t + 1, p, data={"wait": 0, "talk": 0, "cause": "blocked", "result": "blocked",
                                                                         "blocked": "inbound-blocklist", "total": 1.0}))
                continue
            hour = dt.datetime.fromtimestamp(t, ZoneInfo(self.tz)).hour
            oh, ch = {"clinic": (8, 17), "utility": (7, 19)}[p.tenant]
            closed = p.label.startswith("after-hours") or hour < oh or hour >= ch or dt.datetime.fromtimestamp(t, ZoneInfo(self.tz)).weekday() >= 5
            if closed and p.label not in ("after-hours-urgent",):
                evs.append(self._ev("call.ivr.enter", cid, t1, p, data={"ivr": ivr, "node": "after-hours"}))
                evs.append(self._ev("call.ivr.exit", cid, t1 + 9, p, data={"ivr": ivr, "outcome": "after-hours", "to": "voicemail", "path": []}))
                evs.append(self._ev("call.dispositioned", cid, t1 + 16, p, data={"disposition": "voicemail-left"}))
                evs.append(self._ev("call.ended", cid, t1 + 17, p, data={"wait": 0, "talk": 0, "cause": "Normal Clearing", "result": "ivr",
                                                                           "outcome": "after-hours", "total": 18.0}))
                continue
            evs.append(self._ev("call.ivr.enter", cid, t1, p, data={"ivr": ivr, "node": ivr}))
            q, tq, outcome, ivr_end = self._ivr(p, cid, t1, ivr, evs)
            if q is None:
                continue
            routed.append((tq, p, cid, q, outcome))
        routed.sort(key=lambda x: x[0])
        # ACD
        for tq, p, cid, q, outcome in routed:
            agents = [a["id"] for a in T.AGENTS if q in a["queues"]]
            on = [a for a in agents if self._on_shift(a, tq)]
            wait_est = (min(free[a] for a in on) - tq) if on else 9999
            wait_est = max(0.0, wait_est)
            qc = T.QUEUES[q]
            cbmark = wait_est >= 25 and self.rnd.random() < 0.45 and p.label not in ("blocked-ani",)
            if cbmark:
                evs.append(self._ev("call.callback.offered", cid, tq, p, queue=q, data={"queue": q, "est_wait": round(wait_est), "waiting": 3}))
                evs.append(self._ev("call.callback.requested", cid, tq + 4, p, queue=q, data={"queue": q, "callback_number": p.ani}))
                evs.append(self._ev("call.ended", cid, tq + 6, p, queue=q, data={"wait": 0, "talk": 0, "cause": "Normal Clearing",
                                                                                 "result": "callback", "outcome": "callback", "total": tq - 0}))
                tp = tq + 600 + self.rnd.random() * 400
                evs.append(self._ev("call.callback.placed", cid, tp, p, queue=q, data={"queue": q, "attempt": 1, "callback_number": p.ani}))
                self.n += 1
                ncid = f"sim:cb.{self.n}"
                evs.append(self._ev("call.offered", ncid, tp + 2, p, data={"did": p.did, "trunk": "callback", "callback_of": cid}))
                evs.append(self._ev("call.queued", ncid, tp + 3, p, queue=q, data={"queue": q, "position": 1}))
                ag, wait = self._assign(on or agents, free, tp + 3)
                talk = self._talk(q)
                ans = tp + 3 + wait
                self._complete(evs, ncid, p, q, ag, tp + 3, ans, talk, free)
                continue
            patience = max(4.0, p.patience * 1.0 * (2.5 if p.contact and p.contact.get("tier") == "vip" else 1.0))
            evs.append(self._ev("call.queued", cid, tq, p, queue=q, data={"queue": q, "position": 1 + int(wait_est // 40),
                                                                           "tier": (p.contact or {}).get("tier")}))
            if not on:
                evs.append(self._ev("call.abandoned", cid, tq + 1, p, queue=q, data={"queue": q, "wait": 1.0, "reason": "joinempty"}))
                evs.append(self._ev("call.ended", cid, tq + 1.2, p, queue=q, data={"wait": 1.0, "talk": 0, "cause": "Normal Clearing", "result": "abandoned"}))
                continue
            ag, wait = self._assign(on, free, tq, peek=True)
            if wait > patience * (3 if p.patience > 40 else 1):
                w = round(patience * (3 if p.patience > 40 else 1), 1)
                evs.append(self._ev("call.abandoned", cid, tq + w, p, queue=q, data={"queue": q, "wait": w, "position": 1,
                                                                                       "original_position": 1, "reason": "caller-hangup"}))
                evs.append(self._ev("call.ended", cid, tq + w + 0.2, p, queue=q, data={"wait": w, "talk": 0, "hold": 0, "wrap": 0,
                                                                                         "cause": "Normal Clearing", "result": "abandoned"}))
                continue
            ag, wait = self._assign(on, free, tq)
            self._complete(evs, cid, p, q, ag, tq, tq + wait, self._talk(q), free)
        # agent sessions (login at shift start, lunch pause, logout at end) every day
        for a in T.AGENTS:
            dd = start_day
            while dd.timestamp() < end:
                if dd.weekday() < 5:
                    sh, eh = self._shift(a)
                    t_in = dd.replace(hour=sh // 60, minute=sh % 60).timestamp()
                    if t_in < end:
                        evs.append(Event(type="agent.state", source="sim", system="sim", ts=t_in, agent=a["id"], tenant=a["tenant"],
                                         data={"state": "ready", "reason": None, "name": a["name"]}))
                    lt = dd.replace(hour=11 + int(a["id"]) % 3, minute=30).timestamp()
                    if lt < end:
                        evs.append(Event(type="agent.state", source="sim", system="sim", ts=lt, agent=a["id"], tenant=a["tenant"],
                                         data={"state": "paused", "reason": "Lunch", "name": a["name"]}))
                    if lt + 1800 < end:
                        evs.append(Event(type="agent.state", source="sim", system="sim", ts=lt + 1800, agent=a["id"], tenant=a["tenant"],
                                         data={"state": "ready", "reason": None, "name": a["name"]}))
                    t_out = dd.replace(hour=eh // 60, minute=eh % 60).timestamp()
                    if t_out < end:
                        evs.append(Event(type="agent.state", source="sim", system="sim", ts=t_out, agent=a["id"], tenant=a["tenant"],
                                         data={"state": "logged_out", "reason": None, "name": a["name"]}))
                dd += dt.timedelta(days=1)
        evs = [e for e in evs if e.ts <= end]
        evs.sort(key=lambda e: (e.ts))
        if publish:
            self.ctx.bus.publish_many(evs)
        return evs

    # -- pieces
    def _on_shift(self, agent: str, t: float) -> bool:
        import datetime as dt
        from zoneinfo import ZoneInfo
        d = dt.datetime.fromtimestamp(t, ZoneInfo(self.tz))
        if d.weekday() >= 5:
            return False
        lunch = 11 + int(agent) % 3
        mins = d.hour * 60 + d.minute
        if lunch * 60 + 30 <= mins < lunch * 60 + 60:
            return False
        a = T.agent_by_id(agent)
        start, end = self._shift(a)
        return start <= mins < end

    @staticmethod
    def _shift(a):
        if a["tenant"] == "utility":
            return 6 * 60 + 45 + (int(a["id"]) % 2) * 60, 19 * 60 + 15
        return 7 * 60 + 45 + (int(a["id"]) % 2) * 60, 17 * 60 + 15

    def _talk(self, q: str) -> float:
        mu = {"clinic-appts": 190, "clinic-billing": 260, "clinic-es": 230, "utility-outage": 150, "utility-billing": 280, "utility-service": 240}[q]
        return max(25.0, self.rnd.lognormvariate(math.log(mu), 0.45))

    def _assign(self, agents, free, t, peek=False):
        a = min(agents, key=lambda x: free[x])
        wait = max(0.0, free[a] - t)
        return a, wait

    def _complete(self, evs, cid, p, q, ag, tq, ans, talk, free):
        wait = round(ans - tq, 1)
        end = ans + talk
        free[ag] = end + 20           # wrap-up
        evs.append(self._ev("call.answered", cid, ans, p, queue=q, agent=ag, data={"queue": q, "agent": ag, "wait": wait, "ring": 2.0}))
        evs.append(Event(type="agent.state", source="sim", system="sim", ts=ans, agent=ag, tenant=T.agent_by_id(ag)["tenant"],
                         data={"state": "on_call", "reason": None, "name": T.agent_by_id(ag)["name"]}))
        evs.append(self._ev("call.dispositioned", cid, end + 3, p, queue=q, agent=ag,
                            data={"disposition": self.rnd.choice(T.DISPOSITIONS[q])}))
        evs.append(self._ev("call.ended", cid, end, p, queue=q, agent=ag, data={"wait": wait, "talk": round(talk, 1), "hold": 0.0,
                                                                                 "wrap": 20.0, "cause": "Normal Clearing", "result": "answered",
                                                                                 "total": round(wait + talk + 5, 1)}))
        evs.append(Event(type="agent.state", source="sim", system="sim", ts=end + 20, agent=ag, tenant=T.agent_by_id(ag)["tenant"],
                         data={"state": "ready", "reason": None, "name": T.agent_by_id(ag)["name"]}))
        if self.rnd.random() < 0.7:     # recording (consent gate allowed)
            evs.append(self._ev("call.recording.ready", cid, end + 1, p, queue=q, agent=ag,
                                data={"uri": f"file:///opt/ivrlab/recordings/{p.tenant}/{cid.split(':')[1]}.wav", "format": "wav",
                                      "seconds": round(wait + talk, 1)}))

    def _ivr(self, p: Persona, cid: str, t: float, ivr: str, evs: List[Event]):
        """Returns (queue|None, t_queue, outcome, t_exit). Emits the IVR events; None when the call ends in self-service."""
        spec = T.IVRS[ivr]
        menu = spec["menu"]
        path = []
        digit = p.script[0][1] if p.script else None
        t += 2.0
        if digit is None:
            for _ in range(2):
                evs.append(self._ev("call.ivr.step", cid, t + 7, p, data={"ivr": ivr, "node": "timeout"}))
                t += 7
            q = [a[1] for (_n, a) in menu.values() if a[0] == "queue"][0]
            evs.append(self._ev("call.ivr.exit", cid, t + 0.2, p, data={"ivr": ivr, "outcome": "default-route", "to": q, "path": ["timeout", "timeout"]}))
            return q, t + 0.5, "default-route", t
        if digit not in menu:
            evs.append(self._ev("call.ivr.step", cid, t, p, data={"ivr": ivr, "node": "invalid", "digit": digit}))
            path.append(f"invalid={digit}")
            t += 8
            digit = p.script[1][1] if len(p.script) > 1 and p.script[1][1] in menu else list(menu)[0]
        node, (kind, arg) = menu[digit]
        evs.append(self._ev("call.ivr.step", cid, t, p, data={"ivr": ivr, "node": node, "digit": digit, "next": arg}))
        path.append(f"{node}={digit}")
        if kind == "queue":
            evs.append(self._ev("call.ivr.exit", cid, t + 0.1, p, data={"ivr": ivr, "outcome": "queue", "to": arg, "path": path}))
            return arg, t + 0.4, "queue", t
        # self-service
        t += 9
        ok = self.rnd.random() < 0.82
        if arg == "refill":
            if ok:
                evs.append(self._ev("call.ivr.exit", cid, t, p, data={"ivr": ivr, "outcome": "self-service", "to": "refill-requested", "path": path}))
                self._finish_self(evs, cid, p, t, "refill-requested")
                return None, 0, "", t
            evs.append(self._ev("call.ivr.exit", cid, t, p, data={"ivr": ivr, "outcome": "self-service-failed", "to": "clinic-appts", "path": path}))
            return "clinic-appts", t + 0.3, "self-service-failed", t
        if arg == "outage":
            known = self.rnd.random() < 0.45
            if known:
                evs.append(self._ev("call.ivr.exit", cid, t, p, data={"ivr": ivr, "outcome": "self-service", "to": "known-outage", "path": path}))
                self._finish_self(evs, cid, p, t, "known-outage")
                return None, 0, "", t
            evs.append(self._ev("call.ivr.exit", cid, t, p, data={"ivr": ivr, "outcome": "self-service-failed", "to": "utility-outage", "path": path}))
            return "utility-outage", t + 0.3, "self-service-failed", t
        # balance
        if not ok:
            evs.append(self._ev("call.ivr.exit", cid, t, p, data={"ivr": ivr, "outcome": "queue", "to": "utility-billing", "path": path}))
            return "utility-billing", t + 0.3, "queue", t
        r = self.rnd.random()
        if r < 0.55:
            to = "paid-ivr" if r < 0.3 else "balance-only"
            evs.append(self._ev("call.ivr.exit", cid, t + 4, p, data={"ivr": ivr, "outcome": "self-service", "to": to, "path": path}))
            self._finish_self(evs, cid, p, t + 4, to)
            return None, 0, "", t
        evs.append(self._ev("call.ivr.exit", cid, t + 4, p, data={"ivr": ivr, "outcome": "queue", "to": "utility-billing", "path": path}))
        return "utility-billing", t + 4.3, "queue", t

    def _finish_self(self, evs, cid, p, t, disp):
        evs.append(self._ev("call.dispositioned", cid, t + 3, p, data={"disposition": disp}))
        evs.append(self._ev("call.ended", cid, t + 3.5, p, data={"wait": 0, "talk": 0, "cause": "Normal Clearing", "result": "ivr",
                                                                  "outcome": "self-service", "total": round(t + 3.5, 1)}))


def _poisson(rnd: random.Random, lam: float) -> int:
    if lam <= 0:
        return 0
    if lam > 30:
        return max(0, int(round(rnd.gauss(lam, math.sqrt(lam)))))
    L, k, p = math.exp(-lam), 0, 1.0
    while True:
        k += 1
        p *= rnd.random()
        if p <= L:
            return k - 1
