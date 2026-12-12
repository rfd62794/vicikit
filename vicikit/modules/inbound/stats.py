"""Inbound call-center metrics computed from the facts store (wallboard, SLA, IVR funnel, agents, hourly volume)."""
from __future__ import annotations

import datetime as dt
import json
import time
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

from . import tenants as T

SLA, SHORT = T.SLA_SECONDS, T.SHORT_ABANDON


def start_of_day(tz: str, now: Optional[float] = None) -> float:
    now = now or time.time()
    d = dt.datetime.fromtimestamp(now, ZoneInfo(tz))
    return d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _r(x, n=1):
    return None if x is None else round(float(x), n)


class Stats:
    def __init__(self, store, tz: str = "America/New_York"):
        self.s, self.tz = store, tz

    def since(self, window: str = "today", now: Optional[float] = None) -> float:
        now = now or time.time()
        return {"today": start_of_day(self.tz, now), "hour": now - 3600, "4h": now - 4 * 3600, "24h": now - 86400,
                "7d": now - 7 * 86400, "all": 0.0}.get(window, start_of_day(self.tz, now))

    # ------------------------------------------------------------------ queue rollup
    def queue_stats(self, since: float, tenant: Optional[str] = None, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = now or time.time()
        out = []
        for q, c in T.QUEUES.items():
            if tenant and c["tenant"] != tenant:
                continue
            r = self.s.q1("""SELECT
                COUNT(*) AS offered,
                SUM(CASE WHEN answered IS NOT NULL THEN 1 ELSE 0 END) AS answered,
                SUM(CASE WHEN abandon_reason IS NOT NULL THEN 1 ELSE 0 END) AS abandoned,
                SUM(CASE WHEN abandon_reason IS NOT NULL AND wait > ? THEN 1 ELSE 0 END) AS aband_long,
                SUM(CASE WHEN answered IS NOT NULL AND wait <= ? THEN 1 ELSE 0 END) AS in_sla,
                AVG(CASE WHEN answered IS NOT NULL THEN wait END) AS asa,
                AVG(CASE WHEN answered IS NOT NULL THEN talk END) AS aht,
                MAX(CASE WHEN answered IS NOT NULL THEN wait END) AS max_wait,
                SUM(callback_requested) AS callbacks,
                SUM(callback_offered) AS cb_offered
                FROM calls WHERE queue=? AND offered>=? AND (queued IS NOT NULL OR callback_requested=1)""", (SHORT, SLA, q, since))
            w = self.s.q1("SELECT COUNT(*) n, MIN(queued) oldest FROM calls WHERE queue=? AND status='queued'", (q,))
            ic = self.s.q1("SELECT COUNT(*) n FROM calls WHERE queue=? AND status='answered'", (q,))
            ids = [a["id"] for a in T.AGENTS if q in a["queues"]]
            ag = self.s.q("SELECT state, COUNT(*) n FROM agents WHERE agent IN (%s) GROUP BY state" % ",".join("?" * len(ids)), ids)
            agc = {x["state"]: x["n"] for x in ag}
            off, ans, ab, abl = (r.get(k) or 0 for k in ("offered", "answered", "abandoned", "aband_long"))
            denom = ans + abl
            out.append({"queue": q, "title": c["title"], "tenant": c["tenant"], "offered": off, "answered": ans,
                        "abandoned": ab, "abandoned_long": abl,
                        "abandon_pct": _r(100.0 * abl / (ans + abl), 1) if (ans + abl) else 0.0,
                        "sla_pct": _r(100.0 * (r.get("in_sla") or 0) / denom, 1) if denom else None,
                        "asa": _r(r.get("asa")), "aht": _r(r.get("aht")), "max_wait": _r(r.get("max_wait")),
                        "callbacks": r.get("callbacks") or 0, "waiting": w.get("n") or 0,
                        "longest_wait": _r(now - w["oldest"]) if w.get("oldest") else 0.0,
                        "in_call": ic.get("n") or 0,
                        "agents": {"ready": agc.get("ready", 0), "on_call": agc.get("on_call", 0) + agc.get("ringing", 0),
                                   "paused": agc.get("paused", 0), "total": sum(agc.values())}})
        return out

    def tenant_rollup(self, since: float, now: Optional[float] = None) -> List[Dict[str, Any]]:
        out = []
        for t, c in T.TENANTS.items():
            r = self.s.q1("""SELECT COUNT(*) AS offered,
                SUM(CASE WHEN queued IS NOT NULL OR callback_requested=1 THEN 1 ELSE 0 END) AS to_queue,
                SUM(CASE WHEN answered IS NOT NULL THEN 1 ELSE 0 END) AS answered,
                SUM(CASE WHEN abandon_reason IS NOT NULL THEN 1 ELSE 0 END) AS abandoned,
                SUM(CASE WHEN blocked IS NOT NULL THEN 1 ELSE 0 END) AS blocked,
                SUM(CASE WHEN queued IS NULL AND callback_requested=0 AND answered IS NULL AND blocked IS NULL
                          AND status='ended' AND outcome IN ('self-service') THEN 1 ELSE 0 END) AS self_served,
                SUM(CASE WHEN outcome='after-hours' THEN 1 ELSE 0 END) AS after_hours
                FROM calls WHERE tenant=? AND offered>=?""", (t, since))
            off = r.get("offered") or 0
            out.append({"tenant": t, "title": c["title"], "industry": c["industry"], "offered": off,
                        "answered": r.get("answered") or 0, "abandoned": r.get("abandoned") or 0,
                        "blocked": r.get("blocked") or 0, "self_served": r.get("self_served") or 0,
                        "after_hours": r.get("after_hours") or 0,
                        "containment_pct": _r(100.0 * (r.get("self_served") or 0) / off) if off else None})
        return out

    # ------------------------------------------------------------------ wallboard
    def wallboard(self, window: str = "today", tenant: Optional[str] = None, now: Optional[float] = None) -> Dict[str, Any]:
        now = now or time.time()
        since = self.since(window, now)
        qs = self.queue_stats(since, tenant, now)
        tot = {k: sum(q[k] for q in qs) for k in ("offered", "answered", "abandoned", "abandoned_long", "waiting", "in_call", "callbacks")}
        r = self.s.q1("""SELECT SUM(CASE WHEN answered IS NOT NULL AND wait<=? THEN 1 ELSE 0 END) AS in_sla,
                     AVG(CASE WHEN answered IS NOT NULL THEN wait END) AS asa, AVG(CASE WHEN answered IS NOT NULL THEN talk END) AS aht
                     FROM calls WHERE offered>=? AND queue IN (%s)%s""" %
                      (",".join("?" * len([q for q in T.QUEUES if not tenant or T.QUEUES[q]["tenant"] == tenant])),
                       ""), [SLA, since, *[q for q in T.QUEUES if not tenant or T.QUEUES[q]["tenant"] == tenant]])
        den = tot["answered"] + tot["abandoned_long"]
        ivr_now = self.s.q1("SELECT COUNT(*) n FROM calls WHERE status='ivr'" + (" AND tenant=?" if tenant else ""),
                            [tenant] if tenant else []).get("n", 0)
        agents = self.agents(since, tenant)
        return {"window": window, "since": since, "now": now, "tenant": tenant,
                "totals": {**tot, "in_ivr": ivr_now,
                           "sla_pct": _r(100.0 * (r.get("in_sla") or 0) / den) if den else None,
                           "abandon_pct": _r(100.0 * tot["abandoned_long"] / den) if den else 0.0,
                           "asa": _r(r.get("asa")), "aht": _r(r.get("aht")),
                           "longest_wait": max([q["longest_wait"] for q in qs] or [0])},
                "queues": qs, "tenants": self.tenant_rollup(since, now),
                "agents": agents,
                "agent_counts": {k: sum(1 for a in agents if a["state"] == k) for k in
                                 ("ready", "on_call", "ringing", "paused", "logged_out")}}

    # ------------------------------------------------------------------ agents
    def agents(self, since: float, tenant: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = {a["agent"]: a for a in self.s.q("SELECT * FROM agents")}
        calls = {r["agent"]: r for r in self.s.q(
            """SELECT agent, COUNT(*) n, SUM(talk) talk, AVG(talk) aht FROM calls
               WHERE answered IS NOT NULL AND offered>=? GROUP BY agent""", (since,))}
        out = []
        now = time.time()
        for a in T.AGENTS:
            if tenant and a["tenant"] != tenant:
                continue
            row = rows.get(a["id"], {})
            c = calls.get(a["id"], {})
            cur = self.s.q1("SELECT call_id, queue, ani FROM calls WHERE agent=? AND status='answered'", (a["id"],))
            out.append({"agent": a["id"], "name": a["name"], "tenant": a["tenant"], "queues": a["queues"],
                        "state": row.get("state") or "logged_out", "reason": row.get("reason"),
                        "since": row.get("since"), "in_state": _r(now - row["since"], 0) if row.get("since") else None,
                        "handled": c.get("n") or 0, "talk": _r(c.get("talk"), 0) or 0, "aht": _r(c.get("aht")),
                        "current": cur or None})
        return out

    # ------------------------------------------------------------------ calls
    def calls(self, since: float = 0, tenant: Optional[str] = None, queue: Optional[str] = None,
              status: Optional[str] = None, limit: int = 100, q: Optional[str] = None) -> List[Dict[str, Any]]:
        sql, args = "SELECT * FROM calls WHERE offered>=?", [since]
        if tenant:
            sql += " AND tenant=?"; args.append(tenant)
        if queue:
            sql += " AND queue=?"; args.append(queue)
        if status == "abandoned":
            sql += " AND abandon_reason IS NOT NULL"
        elif status == "answered":
            sql += " AND answered IS NOT NULL"
        elif status == "self-service":
            sql += " AND outcome='self-service'"
        elif status == "callback":
            sql += " AND (callback_requested=1 OR callback_of IS NOT NULL)"
        elif status == "blocked":
            sql += " AND blocked IS NOT NULL"
        elif status == "live":
            sql += " AND status!='ended'"
        if q:
            sql += " AND (ani LIKE ? OR call_id LIKE ? OR agent=? OR disposition LIKE ?)"
            args += [f"%{q}%", f"%{q}%", q, f"%{q}%"]
        sql += " ORDER BY offered DESC LIMIT ?"
        args.append(int(limit))
        rows = self.s.q(sql, args)
        for r in rows:
            r["path"] = json.loads(r["path"]) if r.get("path") else []
        return rows

    def call(self, call_id: str) -> Optional[Dict[str, Any]]:
        r = self.s.q1("SELECT * FROM calls WHERE call_id=?", (call_id,))
        if not r:
            return None
        r["path"] = json.loads(r["path"]) if r.get("path") else []
        r["steps"] = self.s.q("SELECT * FROM ivr_steps WHERE call_id=? ORDER BY id", (call_id,))
        return r

    # ------------------------------------------------------------------ IVR funnel
    def ivr_funnel(self, since: float, tenant: Optional[str] = None) -> List[Dict[str, Any]]:
        out = []
        for ivr, spec in T.IVRS.items():
            if tenant and spec["tenant"] != tenant:
                continue
            entered = self.s.q1("SELECT COUNT(DISTINCT call_id) n FROM ivr_steps WHERE ivr=? AND kind='enter' AND ts>=?", (ivr, since))["n"]
            menu = []
            for d, (node, (kind, arg)) in spec["menu"].items():
                n = self.s.q1("SELECT COUNT(*) n FROM ivr_steps WHERE ivr=? AND kind='step' AND digit=? AND node=? AND ts>=?",
                              (ivr, d, node, since))["n"]
                menu.append({"digit": d, "node": node, "kind": kind, "target": arg, "count": n,
                             "pct": _r(100.0 * n / entered) if entered else 0})
            bad = self.s.q1("SELECT COUNT(*) n FROM ivr_steps WHERE ivr=? AND kind='step' AND node IN ('invalid','timeout') AND ts>=?",
                            (ivr, since))["n"]
            exits = self.s.q("""SELECT node AS outcome, COUNT(*) n FROM ivr_steps WHERE ivr=? AND kind='exit' AND ts>=?
                                GROUP BY node ORDER BY n DESC""", (ivr, since))
            # callers who hung up inside the IVR: ended, entered this IVR, no exit row
            drop = self.s.q1("""SELECT COUNT(*) n FROM calls c WHERE c.ivr=? AND c.offered>=? AND c.status='ended'
                                AND NOT EXISTS (SELECT 1 FROM ivr_steps s WHERE s.call_id=c.call_id AND s.kind='exit')
                                AND c.blocked IS NULL""", (ivr, since))["n"]
            out.append({"ivr": ivr, "tenant": spec["tenant"], "entered": entered, "menu": menu, "invalid_or_timeout": bad,
                        "exits": exits, "hung_up_in_ivr": drop})
        return out

    # ------------------------------------------------------------------ hourly volume
    def hourly(self, since: float, tenant: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self.s.q("""SELECT CAST(offered/3600 AS INTEGER)*3600 AS hr, COUNT(*) offered,
            SUM(CASE WHEN answered IS NOT NULL THEN 1 ELSE 0 END) answered,
            SUM(CASE WHEN abandon_reason IS NOT NULL THEN 1 ELSE 0 END) abandoned
            FROM calls WHERE offered>=?""" + (" AND tenant=?" if tenant else "") + " GROUP BY hr ORDER BY hr",
                        [since] + ([tenant] if tenant else []))
        return rows

    def agent_timeline(self, agent: str, since: float) -> List[Dict[str, Any]]:
        return self.s.q("SELECT ts, state, reason FROM agent_log WHERE agent=? AND ts>=? ORDER BY ts", (agent, since))
