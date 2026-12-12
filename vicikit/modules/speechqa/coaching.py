"""Coaching queue + calibration sessions."""
from __future__ import annotations

import random
from typing import Any, Dict, Iterable, List, Optional

from .scorecard import truth_pass
from .store import QAStore, now_iso

SEVERITY = {"mini_miranda": 5, "dnc_handling": 5, "prohibited_language": 4, "recording_notice": 4,
            "objection_handling": 2, "greeting": 2, "closing": 1, "sentiment": 1, "talk_listen": 1, "dead_air": 1,
            "interruptions": 1.5}
TIPS = {
    "greeting": "Open with your name and the company in the first sentence, before the pitch.",
    "recording_notice": "Read the recording disclosure right after the greeting, every call.",
    "mini_miranda": "Read the full debt-collection disclosure word for word before discussing the account.",
    "objection_handling": "Acknowledge first (\"I understand\"), then answer with a question or a benefit.",
    "prohibited_language": "No pressure or guarantee language. Replace with a benefit statement.",
    "dnc_handling": "Confirm the do-not-call request out loud and stop the pitch. Never argue.",
    "closing": "Recap next steps and thank the customer before ending the call.",
    "sentiment": "Mirror the customer's tone; slow down and show empathy when they push back.",
    "talk_listen": "Ask open questions and let the customer talk; aim for under 65% agent talk time.",
    "dead_air": "Narrate what you're doing (\"one moment while I pull that up\") instead of going silent.",
    "interruptions": "Let the customer finish; pause a beat before you answer.",
}
SUPERVISORS = {"sup_alex": {"lenient": 0.25, "strict": 0.0, "label": "Alex (lenient)"},
               "sup_jordan": {"lenient": 0.0, "strict": 0.15, "label": "Jordan (strict)"}}
SOFT = {"greeting", "objection_handling", "closing", "sentiment", "talk_listen", "dead_air", "interruptions"}


SOFT_MIN_FAILS = 3        # soft-skill criteria need this many failed calls (since the last closed item) to raise an item


class Coaching:
    def __init__(self, store: QAStore):
        self.s = store

    @staticmethod
    def _recent_failures(c, agent: str, crit: str) -> int:
        """Failed (applicable) calls for this agent+criterion since the last time such an item was closed."""
        last = c.execute("SELECT MAX(closed_at) m FROM qa_coaching WHERE agent=? AND criterion=? AND status='done'",
                         (agent, crit)).fetchone()["m"]
        sql = ("SELECT COUNT(*) n FROM qa_results r JOIN qa_calls k USING(call_id) "
               "WHERE k.agent=? AND r.criterion=? AND r.applicable=1 AND r.passed=0")
        p = [agent, crit]
        if last:
            sql += " AND k.scored_at > ?"
            p.append(last)
        return c.execute(sql, p).fetchone()["n"]

    def add_failures(self, call: Dict[str, Any], failed: Iterable[str]) -> List[int]:
        ids = []
        with self.s.tx() as c:
            for crit in failed:
                row = c.execute("SELECT id, calls FROM qa_coaching WHERE agent=? AND criterion=? AND status!='done'",
                                (call["agent"], crit)).fetchone()
                if row:
                    item = row["id"]
                    seen = c.execute("SELECT 1 FROM qa_coaching_calls WHERE item_id=? AND call_id=?",
                                     (item, call["call_id"])).fetchone()
                    if not seen:
                        c.execute("UPDATE qa_coaching SET calls=calls+1, last_call_id=?, last_seen=?, priority=? WHERE id=?",
                                  (call["call_id"], call.get("started_at") or now_iso(),
                                   SEVERITY.get(crit, 1) * (row["calls"] + 1), item))
                else:
                    if crit in SOFT and self._recent_failures(c, call["agent"], crit) < SOFT_MIN_FAILS:
                        continue          # one slip on a soft skill is noise; repeat failures earn a coaching item
                    cur = c.execute("INSERT INTO qa_coaching (agent, team, persona, criterion, status, priority, calls,"
                                    " last_call_id, first_seen, last_seen) VALUES (?,?,?,?, 'open', ?, 1, ?, ?, ?)",
                                    (call["agent"], call.get("team"), call.get("persona"), crit, SEVERITY.get(crit, 1),
                                     call["call_id"], call.get("started_at") or now_iso(), call.get("started_at") or now_iso()))
                    item = cur.lastrowid
                c.execute("INSERT OR IGNORE INTO qa_coaching_calls VALUES (?,?)", (item, call["call_id"]))
                ids.append(item)
        return ids

    def queue(self, *, agent: Optional[str] = None, team: Optional[str] = None, status: Optional[str] = None,
              agents: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        sql, p = "SELECT * FROM qa_coaching WHERE 1=1", []
        if agent:
            sql += " AND agent=?"; p.append(agent)
        if team:
            sql += " AND team=?"; p.append(team)
        if status == "active":
            sql += " AND status!='done'"
        elif status:
            sql += " AND status=?"; p.append(status)
        rows = self.s.q(sql + " ORDER BY (status='done'), priority DESC, calls DESC", p)
        if agents is not None:
            rows = [r for r in rows if r["agent"] in agents]
        for r in rows:
            r["tip"] = TIPS.get(r["criterion"], "")
        return rows

    def set_status(self, item_id: int, status: str, *, by: str, coach: str = "", note: str = "") -> Dict[str, Any]:
        if status not in ("open", "assigned", "done"):
            raise ValueError("status must be open | assigned | done")
        row = self.s.one("SELECT * FROM qa_coaching WHERE id=?", (item_id,))
        if not row:
            raise ValueError(f"no coaching item {item_id}")
        with self.s.tx() as c:
            c.execute("UPDATE qa_coaching SET status=?, coach=COALESCE(NULLIF(?, ''), coach), note=COALESCE(NULLIF(?, ''), note),"
                      " closed_at=?, closed_by=? WHERE id=?",
                      (status, coach, note, now_iso() if status == "done" else None, by if status == "done" else None, item_id))
        return self.s.one("SELECT * FROM qa_coaching WHERE id=?", (item_id,))

    def done_criteria(self, agent: str) -> List[str]:
        return [r["criterion"] for r in self.s.q("SELECT DISTINCT criterion FROM qa_coaching WHERE agent=? AND status='done'",
                                                 (agent,))]

    def summary(self) -> Dict[str, Any]:
        r = self.s.q("SELECT status, COUNT(*) n FROM qa_coaching GROUP BY status")
        d = {x["status"]: x["n"] for x in r}
        tot = sum(d.values())
        return {"open": d.get("open", 0), "assigned": d.get("assigned", 0), "done": d.get("done", 0), "total": tot,
                "completion": round(d.get("done", 0) / tot, 3) if tot else None}


class Calibration:
    """Two fictional supervisors re-score a sample of calls; we measure agreement with the auto-scorer and
    each other (calibration drift). Their marks are simulated from the ground truth with a reviewer bias."""

    def __init__(self, store: QAStore):
        self.s = store

    def run(self, session_id: str, call_ids: List[str], truths: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
        rng = random.Random(session_id)
        rows = []
        for cid in call_ids:
            res = {r["criterion"]: r for r in self.s.q("SELECT * FROM qa_results WHERE call_id=? AND applicable=1", (cid,))}
            labels = truths.get(cid) or {}
            for crit, r in res.items():
                base = truth_pass(crit, labels) if labels else None
                if base is None:
                    base = bool(r["passed"]) if r["passed"] is not None else None
                if base is None:
                    continue
                for sup, b in SUPERVISORS.items():
                    v = base
                    if crit in SOFT:
                        if not v and rng.random() < b["lenient"]:
                            v = True
                        elif v and rng.random() < b["strict"]:
                            v = False
                    rows.append((session_id, cid, sup, crit, int(v), now_iso()))
        with self.s.tx() as c:
            c.execute("DELETE FROM qa_calibration WHERE session_id=?", (session_id,))
            c.executemany("INSERT INTO qa_calibration VALUES (?,?,?,?,?,?)", rows)
        return self.report(session_id)

    def sessions(self) -> List[Dict[str, Any]]:
        return self.s.q("SELECT session_id, COUNT(DISTINCT call_id) calls, MIN(created_at) created_at FROM qa_calibration "
                        "GROUP BY session_id ORDER BY created_at DESC")

    def report(self, session_id: str) -> Dict[str, Any]:
        marks = self.s.q("SELECT c.call_id, c.reviewer, c.criterion, c.passed, r.passed auto FROM qa_calibration c "
                         "JOIN qa_results r ON r.call_id=c.call_id AND r.criterion=c.criterion WHERE c.session_id=?",
                         (session_id,))
        by: Dict[str, Dict[str, Any]] = {}
        pair: Dict[tuple, Dict[str, int]] = {}
        for m in marks:
            k = by.setdefault(m["criterion"], {"n": 0, "auto_vs": {s: 0 for s in SUPERVISORS}, "pass": {s: 0 for s in SUPERVISORS},
                                               "auto_pass": 0})
            pair.setdefault((m["call_id"], m["criterion"]), {})[m["reviewer"]] = m["passed"]
            pair[(m["call_id"], m["criterion"])]["auto"] = m["auto"]
        for (cid, crit), v in pair.items():
            k = by[crit]
            k["n"] += 1
            k["auto_pass"] += int(bool(v.get("auto")))
            for s in SUPERVISORS:
                if s in v:
                    k["pass"][s] += v[s]
                    k["auto_vs"][s] += int(v[s] == v.get("auto"))
        sups = list(SUPERVISORS)
        crit_rows, agree_sup = [], [0, 0]
        for crit, k in sorted(by.items()):
            n = k["n"] or 1
            both = sum(1 for (cid, c), v in pair.items() if c == crit and all(s in v for s in sups) and v[sups[0]] == v[sups[1]])
            agree_sup[0] += both
            agree_sup[1] += k["n"]
            crit_rows.append({"criterion": crit, "n": k["n"], "auto_pass_rate": round(k["auto_pass"] / n, 3),
                              **{f"{s}_pass_rate": round(k["pass"][s] / n, 3) for s in sups},
                              **{f"auto_vs_{s}": round(k["auto_vs"][s] / n, 3) for s in sups},
                              "supervisor_agreement": round(both / n, 3),
                              "drift": round(abs(k["pass"][sups[0]] - k["pass"][sups[1]]) / n, 3)})
        tot = sum(r["n"] for r in crit_rows) or 1
        return {"session_id": session_id, "calls": len({c for c, _ in pair}), "criteria": crit_rows,
                "supervisors": {s: SUPERVISORS[s]["label"] for s in sups},
                "auto_agreement": {s: round(sum(r[f"auto_vs_{s}"] * r["n"] for r in crit_rows) / tot, 3) for s in sups},
                "supervisor_agreement": round(agree_sup[0] / agree_sup[1], 3) if agree_sup[1] else None}
