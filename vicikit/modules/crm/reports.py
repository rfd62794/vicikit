"""Dashboard numbers, work queue and health."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List

from . import presets as PR


class CrmReports:
    def stats(self, actor=None, industry: str = None) -> Dict[str, Any]:
        sc, sa = self._scope_sql(actor)
        ind = " AND l.industry=?" if industry else ""
        ia = [industry] if industry else []
        S, now = self.store, self.now()
        day0 = datetime.now(self.tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        by_status = {r["status"]: r["n"] for r in S.q(
            f"SELECT l.status, COUNT(*) n FROM leads l WHERE 1=1 {ind} {sc} GROUP BY l.status", ia + sa)}
        total = sum(by_status.values())
        won = by_status.get("won", 0)
        contacted = S.scalar(f"SELECT COUNT(*) FROM leads l WHERE l.contacts_made>0 {ind} {sc}", ia + sa, 0)
        cap = float(self.cfg.get("speed_to_lead_max_days", 3)) * 86400     # only leads worked soon after they arrived
        stl = sorted(r["d"] for r in S.q(
            f"""SELECT (l.first_attempt_at - l.created_at) AS d FROM leads l
                WHERE l.first_attempt_at IS NOT NULL AND l.direction='outbound'
                AND l.first_attempt_at >= l.created_at AND l.first_attempt_at - l.created_at <= ? {ind} {sc}""",
            [cap] + ia + sa))
        due = S.scalar(f"""SELECT COUNT(*) FROM callbacks cb JOIN leads l ON l.id=cb.lead_id
                WHERE cb.status='pending' AND cb.due_at<=? {ind} {sc}""", [now] + ia + sa, 0)
        pend = S.scalar(f"""SELECT COUNT(*) FROM callbacks cb JOIN leads l ON l.id=cb.lead_id
                WHERE cb.status='pending' {ind} {sc}""", ia + sa, 0)
        by_ind = S.q(f"""SELECT l.industry, COUNT(*) n, SUM(l.status='won') won, SUM(l.status='open') open_n,
                COALESCE(SUM(l.value),0) value FROM leads l WHERE 1=1 {ind} {sc} GROUP BY l.industry ORDER BY n DESC""",
                     ia + sa)
        by_cat = {r["category"]: r["n"] for r in S.q(
            f"SELECT l.category, COUNT(*) n FROM leads l WHERE 1=1 {ind} {sc} GROUP BY l.category", ia + sa)}
        return {"leads": total, "by_status": by_status, "by_category": by_cat, "won": won,
                "win_rate": round(won / total, 4) if total else 0.0,
                "contact_rate": round(contacted / total, 4) if total else 0.0,
                "speed_to_lead_median_sec": round(stl[len(stl) // 2]) if stl else None,
                "callbacks_pending": pend, "callbacks_due": due,
                "dispositions_today": S.scalar("SELECT COUNT(*) FROM activities WHERE kind='disposition' AND ts>=?",
                                               [day0], 0),
                "dials_blocked_today": S.scalar("SELECT COUNT(*) FROM activities WHERE kind='compliance.blocked' "
                                                "AND ts>=?", [day0], 0),
                "dials_released_today": S.scalar("SELECT COUNT(*) FROM activities WHERE kind='dial.released' "
                                                 "AND ts>=?", [day0], 0),
                "pipeline_value": round(S.scalar(
                    f"SELECT SUM(l.value) FROM leads l WHERE l.status IN ('open','won') {ind} {sc}", ia + sa, 0) or 0, 2),
                "by_industry": by_ind, "counts": S.counts()}

    def next_leads(self, actor=None, *, industry: str = None, owner: str = None, limit: int = 10) -> List[Dict[str, Any]]:
        """Work queue: open, not DNC, due now, best score first. Compliance is checked when you dial."""
        sc, sa = self._scope_sql(actor)
        w, a = "l.status='open' AND l.dnc=0 AND COALESCE(l.next_action_at, 0)<=?", [self.now()]
        if industry:
            w += " AND l.industry=?"
            a.append(industry)
        if owner:
            w += " AND (l.owner=? OR l.owner IS NULL)"
            a.append(owner)
        rows = self.store.q(f"""SELECT l.id, l.industry, l.stage, l.score, l.attempts, l.tier, l.next_action_at,
               c.first_name, c.last_name, c.state,
               (SELECT phone FROM contact_phones p WHERE p.contact_id=l.contact_id ORDER BY is_primary DESC LIMIT 1) AS phone
               FROM leads l JOIN contacts c ON c.id=l.contact_id WHERE {w} {sc}
               ORDER BY l.score DESC, l.next_action_at LIMIT ?""", a + sa + [limit])
        for r in rows:
            r["name"] = f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
        return rows

    def health(self) -> Dict[str, Any]:
        gates = self.ctx.bus.gates().get("predial", [])
        return {"ok": True, "counts": self.store.counts(), "industries": len(self.presets()),
                "industries_module": PR.industries_available(),
                "predial_gate": gates or "none: dials are NOT compliance-gated", "compliance_gated": bool(gates)}
