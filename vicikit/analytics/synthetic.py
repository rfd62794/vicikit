"""Synthetic multi-month dialer history (no real data anywhere).

Lists differ in hour-of-day curve, weekday pattern, day-of-month (payday /
fresh-batch) effects, answering-machine rate and fatigue as they are worked;
agents differ in skill (conversion), talk time and pause habits. The historic
"operator" activates lists semi-randomly each hour so every list x hour cell
gets some data - exactly the kind of history a balancer learns from.

Two outputs:
  * ``hourly()``  aggregated hourly rows (fast; months of history in seconds)
  * ``raw()``     individual dial rows + agent-log rows for a window (same
                  shape as vicidial_log / vicidial_agent_log), used to test the
                  raw->hourly->daily path and to seed the lab DB.
Phone numbers are always fictional 312-555-01xx.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Dict, Iterator, List, Optional, Tuple

DOW = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def _bell(peak: float, width: float, floor: float = 0.35):
    return {h: floor + (1 - floor) * math.exp(-((h - peak) ** 2) / (2 * width ** 2)) for h in range(24)}


@dataclass
class SynthList:
    list_id: str
    campaign_id: str
    name: str
    size: int
    contact: float                 # base human-contact rate per dial
    conv: float                    # sales per contact (average agent)
    am: float                      # answering-machine rate per dial
    hour_curve: Dict[int, float]
    dow: Tuple[float, ...]         # mon..sun multipliers
    payday: float = 1.0            # multiplier on the 1st/15th (+ next day)
    fresh_batch: float = 0.0       # extra contact right after the monthly refresh (1st), decaying over the month
    fatigue: float = 0.25          # contact drop at 100% penetration
    appt_ratio: float = 1.6        # appointments per contact = conv * appt_ratio (average agent)
    xfer_ratio: float = 0.8        # transfers per contact = conv * xfer_ratio
    xfer_close: float = 0.35       # closer-leg sale rate on transfers


@dataclass
class SynthAgent:
    user: str
    full_name: str
    user_group: str
    campaign_id: str
    skill: float                   # conversion multiplier
    talk_mean: int                 # seconds per contact
    pause_share: float             # share of logged-in time paused
    shift: Tuple[int, int] = (9, 21)
    days: Tuple[int, ...] = (0, 1, 2, 3, 4, 5)


@dataclass
class Scenario:
    lists: List[SynthList]
    agents: List[SynthAgent]
    hours: Tuple[int, int] = (9, 21)         # dialing window [start, end)
    days: Tuple[int, ...] = (0, 1, 2, 3, 4, 5)
    dial_level: Dict[str, float] = field(default_factory=dict)
    dials_per_line_hour: int = 90
    active_prob: float = 0.7

    def true_rates(self, li: SynthList, when: datetime, penetration: float = 0.3) -> Tuple[float, float]:
        """Expected (contact per dial, sale per dial) for a list at a time (the hidden truth)."""
        m = li.hour_curve[when.hour] * li.dow[when.weekday()]
        if when.day in (1, 2, 15, 16):
            m *= li.payday
        if li.fresh_batch:
            m *= 1 + li.fresh_batch * math.exp(-(when.day - 1) / 6)
        m *= 1 - li.fatigue * penetration
        c = min(0.95, li.contact * m)
        return c, c * li.conv


def default_scenario() -> Scenario:
    wk = (1.0, 1.0, 1.02, 1.0, 0.92, 0.75, 0.6)
    lists = [
        SynthList("5001", "SIMSALES", "Daytime landlines", 40000, 0.11, 0.09, 0.30, _bell(11.5, 2.0), wk),
        SynthList("5002", "SIMSALES", "Evening mobiles", 40000, 0.085, 0.10, 0.18, _bell(18.5, 1.6, 0.25),
                  (0.95, 1.0, 1.0, 1.05, 1.0, 1.15, 0.9), appt_ratio=2.4, xfer_close=0.45),
        SynthList("5003", "SIMSALES", "Aged leads 2025", 60000, 0.045, 0.06, 0.34, _bell(13, 6, 0.8), wk,
                  fatigue=0.45, appt_ratio=1.2),
        SynthList("5004", "SIMSALES", "Web leads (monthly batch)", 15000, 0.10, 0.16, 0.15, _bell(15, 3.5, 0.5), wk,
                  fresh_batch=0.9),
        SynthList("6001", "SIMRETN", "Renewals due", 20000, 0.13, 0.20, 0.22, _bell(12.5, 3, 0.5), wk, payday=1.35),
        SynthList("6002", "SIMRETN", "Lapsed customers", 25000, 0.07, 0.11, 0.26, _bell(17.5, 2.5, 0.4),
                  (0.9, 0.95, 1.0, 1.0, 1.05, 1.1, 0.8), payday=1.25),
    ]
    names = ["Avery Lane", "Blake Moss", "Casey Reed", "Devon Hale", "Emery Park", "Finley Cruz", "Gray Holt",
             "Harper Quinn", "Indy Shaw", "Jules Vance", "Kai Brooks", "Logan Pierce"]
    skills = [1.45, 1.25, 1.15, 1.05, 1.0, 0.95, 0.9, 0.85, 1.1, 0.8, 0.7, 0.6]
    agents = []
    for i, (n, s) in enumerate(zip(names, skills)):
        camp = "SIMSALES" if i < 8 else "SIMRETN"
        team = ("TEAM_A", "TEAM_B", "TEAM_C")[i % 3] if camp == "SIMSALES" else "TEAM_R"
        shift = (9, 17) if i % 2 == 0 else (13, 21)
        agents.append(SynthAgent(f"sim{i + 1:02d}", n, team, camp, s, int(150 + 40 * (i % 4)),
                                 0.08 + 0.02 * (i % 5), shift))
    return Scenario(lists, agents, dial_level={"SIMSALES": 2.5, "SIMRETN": 2.0})


def phone_for(n: int) -> str:
    return f"31255501{n % 100:02d}"


class Generator:
    def __init__(self, scenario: Optional[Scenario] = None, seed: int = 7):
        self.sc = scenario or default_scenario()
        self.rng = random.Random(seed)

    def _binom(self, n: int, p: float) -> int:
        p = min(max(p, 0.0), 1.0)
        return self.rng.binomialvariate(n, p) if n > 0 else 0

    def _hours(self, start: datetime, end: datetime) -> Iterator[datetime]:
        t = start.replace(minute=0, second=0, microsecond=0)
        while t < end:
            if t.weekday() in self.sc.days and self.sc.hours[0] <= t.hour < self.sc.hours[1]:
                yield t
            t += timedelta(hours=1)

    def simulate(self, start: datetime, end: datetime):
        """Yield one dict per campaign-hour with per-list and per-agent outcomes."""
        sc = self.sc
        dialed: Dict[str, int] = {li.list_id: 0 for li in sc.lists}
        month = None
        for t in self._hours(start, end):
            if t.month != month:      # monthly refresh: penetration resets
                month = t.month
                dialed = {k: 0 for k in dialed}
            for camp in sorted({li.campaign_id for li in sc.lists}):
                lists = [li for li in sc.lists if li.campaign_id == camp]
                active = [li for li in lists if self.rng.random() < sc.active_prob] or [self.rng.choice(lists)]
                agents = [a for a in sc.agents if a.campaign_id == camp and t.weekday() in a.days
                          and a.shift[0] <= t.hour < a.shift[1]]
                if not agents:
                    continue
                level = sc.dial_level.get(camp, 2.0) * self.rng.uniform(0.85, 1.15)
                total = int(len(agents) * level * sc.dials_per_line_hour * self.rng.uniform(0.9, 1.1))
                per = total // len(active)
                lrows = []
                for li in active:
                    pen = min(1.0, dialed[li.list_id] / li.size)
                    c, _ = sc.true_rates(li, t, pen)
                    c *= self.rng.lognormvariate(0, 0.08)
                    n = per
                    answered = self._binom(n, c)
                    # drops grow with dial level and with the share of humans answering
                    drop_p = min(0.25, max(0.0, 0.012 * (level - 1.0) ** 1.6 + 0.08 * (c - 0.08)))
                    drops = self._binom(answered, drop_p)
                    contacts = answered - drops
                    am = self._binom(n - answered, li.am / (1 - c) if c < 1 else 0)
                    dialed[li.list_id] += n
                    lrows.append({"list": li, "dials": n, "contacts": contacts, "drops": drops, "am": am})
                # distribute contacts over agents (weighted by availability), then sales by skill
                weights = [1 - a.pause_share for a in agents]
                arows = {a.user: {"agent": a, "calls": 0, "contacts": 0, "sales": 0, "appts": 0, "xfers": 0}
                         for a in agents}
                for lr in lrows:
                    lr.update(sales=0, appts=0, xfers=0, xfer_sales=0)
                    li = lr["list"]
                    for _ in range(lr["contacts"]):
                        a = self.rng.choices(agents, weights)[0]
                        ar = arows[a.user]
                        ar["calls"] += 1
                        ar["contacts"] += 1
                        u = self.rng.random()
                        p_sale = li.conv * a.skill
                        p_appt = li.conv * li.appt_ratio * a.skill
                        p_xfer = li.conv * li.xfer_ratio * a.skill
                        if u < p_sale:
                            ar["sales"] += 1
                            lr["sales"] += 1
                        elif u < p_sale + p_appt:
                            ar["appts"] += 1
                            lr["appts"] += 1
                        elif u < p_sale + p_appt + p_xfer:
                            ar["xfers"] += 1
                            lr["xfers"] += 1
                            if self.rng.random() < li.xfer_close:
                                lr["xfer_sales"] += 1
                    for _ in range(lr["am"] // 6):      # a few AMs reach an agent before AMD cuts them
                        arows[self.rng.choices(agents, weights)[0].user]["calls"] += 1
                yield {"hour": t, "campaign_id": camp, "lists": lrows, "agents": list(arows.values()),
                       "dial_level": level}

    # ---------------------------------------------------------------- outputs
    def hourly(self, start: datetime, end: datetime):
        """(list_rows, agent_rows) ready for ``AnalyticsStore.ingest_hourly``."""
        lrows, arows = [], []
        for ch in self.simulate(start, end):
            h = ch["hour"].strftime("%Y-%m-%d %H")
            for lr in ch["lists"]:
                lrows.append({"hour": h, "campaign_id": ch["campaign_id"], "list_id": lr["list"].list_id,
                              "dials": lr["dials"], "contacts": lr["contacts"], "am": lr["am"], "drops": lr["drops"],
                              "sales": lr["sales"], "talk_sec": lr["contacts"] * 170, "appts": lr["appts"],
                              "xfers": lr["xfers"], "xfer_sales": lr["xfer_sales"]})
            for ar in ch["agents"]:
                arows.append(self._agent_hour(h, ch["campaign_id"], ar))
        return lrows, arows

    def _agent_hour(self, h: str, camp: str, ar: Dict) -> Dict:
        a = ar["agent"]
        talk = min(3000, int(ar["contacts"] * a.talk_mean * self.rng.uniform(0.85, 1.15)))
        dispo = min(600, ar["calls"] * 12)
        pause = int(3600 * a.pause_share * self.rng.uniform(0.6, 1.4))
        wait = max(0, 3600 - talk - dispo - pause)
        return {"hour": h, "user": a.user, "campaign_id": camp, "user_group": a.user_group, "calls": ar["calls"],
                "contacts": ar["contacts"], "sales": ar["sales"], "talk_sec": talk, "wait_sec": wait,
                "pause_sec": pause, "dispo_sec": dispo, "dead_sec": 0, "appts": ar.get("appts", 0),
                "xfers": ar.get("xfers", 0)}

    def raw(self, start: datetime, end: datetime, uid_prefix: str = "synth"):
        """(call_rows, agent_rows) shaped like vicidial_log / vicidial_agent_log."""
        calls, agent = [], []
        human_other = ["NI", "NI", "NI", "CALLBK", "NP", "DEC", "DNC"]
        none = ["NA", "NA", "NA", "B", "DC"]
        k = 0
        for ch in self.simulate(start, end):
            t0 = ch["hour"]
            for lr in ch["lists"]:
                conv = lr["sales"] + lr["appts"] + lr["xfers"]
                st = (["SALE"] * lr["sales"] + ["APPT"] * lr["appts"] + ["XFER"] * lr["xfers"]
                      + [self.rng.choice(human_other) for _ in range(lr["contacts"] - conv)]
                      + ["DROP"] * lr["drops"] + [self.rng.choice(["AA", "AA", "AM", "AL"]) for _ in range(lr["am"])])
                st += [self.rng.choice(none) for _ in range(lr["dials"] - len(st))]
                self.rng.shuffle(st)
                for s in st:
                    k += 1
                    ts = t0 + timedelta(seconds=self.rng.randrange(3600))
                    calls.append({"uid": f"{uid_prefix}.{k}", "ts": ts, "campaign_id": ch["campaign_id"],
                                  "list_id": lr["list"].list_id, "lead_id": str(900000 + k % 50000),
                                  "phone_number": phone_for(k), "user": "VDAD", "status": s,
                                  "length_sec": self.rng.randint(60, 400) if s not in none else 0})
                for j in range(lr["xfers"]):          # closer legs (vicidial_closer_log) of the transfers
                    k += 1
                    calls.append({"uid": f"{uid_prefix}.c{k}", "ts": t0 + timedelta(seconds=self.rng.randrange(3600)),
                                  "campaign_id": "SIMCLOSER", "list_id": lr["list"].list_id,
                                  "lead_id": str(900000 + k % 50000), "phone_number": phone_for(k), "user": "closer",
                                  "status": "SALE" if j < lr["xfer_sales"] else "NI", "direction": "in",
                                  "length_sec": self.rng.randint(120, 600)})
            for ar in ch["agents"]:
                a = ar["agent"]
                hr = self._agent_hour(t0.strftime("%Y-%m-%d %H"), ch["campaign_id"], ar)
                n = max(1, ar["calls"])
                sales, contacts = ar["sales"], ar["contacts"]
                ap, xf = sales + ar.get("appts", 0), sales + ar.get("appts", 0) + ar.get("xfers", 0)
                for i in range(ar["calls"]):
                    k += 1
                    s = ("SALE" if i < sales else "APPT" if i < ap else "XFER" if i < xf
                         else ("NI" if i < contacts else "AA"))
                    agent.append({"uid": f"{uid_prefix}.a{k}", "ts": t0 + timedelta(seconds=int(i * 3600 / n)),
                                  "user": a.user, "user_group": a.user_group, "campaign_id": ch["campaign_id"],
                                  "talk_sec": hr["talk_sec"] // n, "wait_sec": hr["wait_sec"] // n,
                                  "dispo_sec": hr["dispo_sec"] // n, "pause_sec": 0, "dead_sec": 0, "status": s})
                k += 1
                agent.append({"uid": f"{uid_prefix}.a{k}", "ts": t0 + timedelta(seconds=3599), "user": a.user,
                              "user_group": a.user_group, "campaign_id": ch["campaign_id"], "pause_sec": hr["pause_sec"],
                              "wait_sec": 0, "talk_sec": 0, "dispo_sec": 0, "dead_sec": 0, "status": None})
        return calls, agent

    def inventory(self) -> List[Dict]:
        return [{"list_id": li.list_id, "campaign_id": li.campaign_id, "list_name": li.name, "active": "Y",
                 "all_leads_count": li.size, "dialable_count": int(li.size * self.rng.uniform(0.25, 0.7)),
                 "new_leads_count": int(li.size * self.rng.uniform(0.05, 0.3))} for li in self.sc.lists]
