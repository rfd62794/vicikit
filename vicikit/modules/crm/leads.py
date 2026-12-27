"""Leads, lead history (activities), dispositions and pipeline movement."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

from ...platform.events import Event
from . import dispositions as D
from . import pipelines as P
from . import presets as PR
from .service_base import LEAD_SORTS, CrmError, norm_phone, fallback_rows

IMPORT_BASE = {"lead_uid", "industry", "tier", "list_type", "list_id", "lead_source", "source_cost_usd", "lead_age_days",
               "created_at", "rank", "first_name", "last_name", "phone_code", "phone_number", "line_type", "email",
               "address1", "city", "state", "postal_code", "timezone", "gmt_offset_now", "consent_type", "consent_ts",
               "consent_source", "consent_cert", "dnc_flag", "synthetic"}


class CrmLeads:
    # ================================================================== leads
    def create_lead(self, actor, *, contact_id: int = None, contact: Dict[str, Any] = None, industry: str = "generic",
                    campaign: str = None, list_id: str = None, tier: str = None, source: str = None,
                    direction: str = "outbound", tenant: str = None, owner: str = None, score: float = 0,
                    value: float = 0, external_id: str = None, consent_type: str = None, consent_ts: str = None,
                    dnc: bool = False, fields: Dict[str, Any] = None, created_at: float = None,
                    synthetic: bool = True, account_id: int = None, _audit: bool = True) -> Dict[str, Any]:
        self._check_campaign(actor, campaign)
        if contact_id is None:
            if not contact:
                raise CrmError("create_lead needs contact_id or a contact dict")
            contact_id = self.create_contact(actor, **{"synthetic": synthetic, **contact})["id"]
        c = self.store.one("SELECT * FROM contacts WHERE id=?", [contact_id])
        if not c:
            raise CrmError(f"no contact {contact_id}")
        if industry not in self.presets():
            raise CrmError(f"unknown industry {industry!r}; known: {', '.join(sorted(self.presets()))}")
        if external_id:
            ex = self.store.one("SELECT id FROM leads WHERE external_id=?", [external_id])
            if ex:
                return self.lead(ex["id"], actor=actor)
        pl = self.pipeline(industry)
        t = created_at or self.now()
        cd = self.preset(industry).get("cadence") or {}
        nxt = t + float(cd.get("speed_to_lead_sec", 300)) if direction == "outbound" and not dnc else None
        i = self.store.insert("leads", dict(
            contact_id=contact_id, account_id=account_id or c.get("account_id"), external_id=external_id, tenant=tenant,
            industry=industry, campaign=campaign, list_id=list_id, tier=tier, source=source, direction=direction,
            status="dnc" if dnc else "open", category="dnc" if dnc else "new", pipeline=pl["name"],
            stage=pl["stages"][0], stage_idx=0, owner=owner, score=score, value=value, consent_type=consent_type,
            consent_ts=consent_ts, dnc=int(dnc), fields=fields or {}, synthetic=int(synthetic), created_at=t,
            updated_at=t, next_action_at=nxt))
        self._log(i, c["id"], "lead.created", f"Lead created ({source or 'manual'}, {industry})", ts=t,
                  actor=self._who(actor), data={"tier": tier, "source": source, "campaign": campaign})
        self.store.insert("stage_history", dict(lead_id=i, ts=t, pipeline=pl["name"], from_stage=None,
                                                to_stage=pl["stages"][0], reason="created", actor=self._who(actor)))
        if _audit:
            self._audit(actor, "crm.lead.create", id=i, industry=industry, campaign=campaign)
        return self.lead(i)

    def lead(self, lead_id: int, *, actor=None) -> Dict[str, Any]:
        l = self.store.one("SELECT * FROM leads WHERE id=?", [lead_id])
        if not l:
            raise CrmError(f"no lead {lead_id}")
        self._check_scope(actor, l)
        l["contact"] = self.contact(l["contact_id"])
        l["pipeline_def"] = self.pipeline(l["industry"])
        l["open_callbacks"] = self.store.q("SELECT * FROM callbacks WHERE lead_id=? AND status='pending' ORDER BY due_at",
                                           [lead_id])
        return l

    def list_leads(self, actor=None, *, status: str = None, industry: str = None, campaign: str = None,
                   stage: str = None, owner: str = None, category: str = None, q: str = None, tier: str = None,
                   sort: str = "recent", limit: int = 50, offset: int = 0) -> Dict[str, Any]:
        sc, sa = self._scope_sql(actor)
        where, args = ["1=1"], []
        for col, val in (("status", status), ("industry", industry), ("campaign", campaign), ("stage", stage),
                         ("owner", owner), ("category", category), ("tier", tier)):
            if val:
                if col == "owner" and val == "-":
                    where.append("l.owner IS NULL")
                else:
                    where.append(f"l.{col}=?")
                    args.append(val)
        if q:
            digits = norm_phone(q)
            like = f"%{q}%"
            if digits.isdigit() and len(digits) >= 4:
                where.append("l.contact_id IN (SELECT contact_id FROM contact_phones WHERE phone LIKE ?)")
                args.append(f"%{digits}%")
            else:
                where.append("l.contact_id IN (SELECT id FROM contacts WHERE first_name LIKE ? OR last_name LIKE ? "
                             "OR email LIKE ? OR (first_name||' '||last_name) LIKE ?)")
                args += [like, like, like, like]
        w = " AND ".join(where) + sc
        total = self.store.scalar(f"SELECT COUNT(*) FROM leads l WHERE {w}", args + sa, 0)
        rows = self.store.q(f"""SELECT l.*, c.first_name, c.last_name, c.state AS c_state, c.tz AS c_tz,
              (SELECT phone FROM contact_phones p WHERE p.contact_id=l.contact_id ORDER BY is_primary DESC LIMIT 1) AS phone
              FROM leads l JOIN contacts c ON c.id=l.contact_id WHERE {w}
              ORDER BY {LEAD_SORTS.get(sort, LEAD_SORTS['recent'])} LIMIT ? OFFSET ?""", args + sa + [limit, offset])
        for r in rows:
            r["name"] = f"{r.get('first_name') or ''} {r.get('last_name') or ''}".strip() or "(unknown)"
            r["next"] = self.fmt_ts(r.get("next_action_at"))
        return {"total": total, "offset": offset, "leads": rows}

    def update_lead(self, actor, lead_id: int, **changes) -> Dict[str, Any]:
        l = self.lead(lead_id, actor=actor)
        allowed = {"owner", "score", "value", "campaign", "list_id", "tier", "source", "next_action_at"}
        bad = set(changes) - allowed
        if bad:
            raise CrmError(f"cannot update {sorted(bad)}; allowed {sorted(allowed)}")
        if "campaign" in changes:
            self._check_campaign(actor, changes["campaign"])
        self.store.update("leads", lead_id, {**changes, "updated_at": self.now()})
        if "owner" in changes and changes["owner"] != l.get("owner"):
            self._log(lead_id, l["contact_id"], "lead.assigned", f"Assigned to {changes['owner'] or 'nobody'}",
                      actor=self._who(actor), data={"from": l.get("owner"), "to": changes["owner"]})
        self._audit(actor, "crm.lead.update", id=lead_id, changes=changes)
        return self.lead(lead_id)

    def assign(self, actor, lead_ids: Iterable[int], owner: Optional[str]) -> int:
        n = 0
        for i in lead_ids:
            self.update_lead(actor, int(i), owner=owner)
            n += 1
        return n

    def add_note(self, actor, lead_id: int, text: str, *, call_id: str = None) -> Dict[str, Any]:
        l = self.lead(lead_id, actor=actor)
        if not text.strip():
            raise CrmError("note is empty")
        aid = self._log(lead_id, l["contact_id"], "note", text.strip()[:2000], actor=self._who(actor), call_id=call_id,
                        agent=getattr(actor, "name", None))
        self.store.update("leads", lead_id, {"updated_at": self.now()})
        return {"id": aid, "lead_id": lead_id}

    # ---------------------------------------------------------------- bulk import (industries LeadGenerator rows)
    def import_rows(self, actor, rows: Iterable[Dict[str, Any]], *, industry: str, campaign: str = None,
                    tenant: str = None, direction: str = "outbound", limit: int = None) -> Dict[str, Any]:
        """Import generator/CSV rows (``first_name,last_name,phone_number,state,...`` + industry fields)."""
        preset = self.preset(industry)
        campaign = campaign or (preset.get("lab") or {}).get("campaign_id")
        n = dup = 0
        t_now = self.now()
        with self.store.transaction():
            for r in rows:
                if limit and n >= limit:
                    break
                ext = f"synthetic:{r.get('lead_uid')}" if r.get("lead_uid") else None
                if ext and self.store.one("SELECT id FROM leads WHERE external_id=?", [ext]):
                    dup += 1
                    continue
                try:
                    created = datetime.strptime(str(r.get("created_at")), "%Y-%m-%dT%H:%M:%SZ").replace(
                        tzinfo=timezone.utc).timestamp()
                except (TypeError, ValueError):   # missing or non-ISO created_at
                    created = t_now
                fields = {k: v for k, v in r.items() if k not in IMPORT_BASE}
                for k in ("consent_source", "consent_cert", "lead_age_days", "source_cost_usd"):
                    fields[k] = r.get(k)
                try:
                    score = float(r.get("rank") or 0)
                except (TypeError, ValueError):
                    score = 0.0
                self.create_lead(
                    actor, industry=industry, campaign=campaign, list_id=str(r.get("list_id") or "") or None,
                    tier=r.get("tier"), source=r.get("lead_source"), direction=direction, tenant=tenant,
                    external_id=ext, score=score, consent_type=r.get("consent_type") or None,
                    consent_ts=r.get("consent_ts") or None, dnc=bool(int(r.get("dnc_flag") or 0)), fields=fields,
                    created_at=created, _audit=False,
                    contact=dict(first_name=r.get("first_name", ""), last_name=r.get("last_name", ""),
                                 phones=[r.get("phone_number")] if r.get("phone_number") else [], email=r.get("email"),
                                 state=r.get("state"), city=r.get("city"), postal_code=r.get("postal_code"),
                                 address1=r.get("address1"), tz=r.get("timezone"), line_type=r.get("line_type")))
                n += 1
        self._audit(actor, "crm.import", industry=industry, imported=n, duplicates=dup)
        return {"industry": industry, "imported": n, "duplicates": dup, "pipeline": self.pipeline(industry)["name"]}

    def seed_synthetic(self, actor, industry: str, n: int = 100, *, seed: int = 20261129, direction: str = None,
                       tenant: str = None) -> Dict[str, Any]:
        """Generate ``n`` fake leads for an industry (the industries LeadGenerator when present, else a small
        built-in generator: obviously fake names, 555-01xx numbers, RFC 2606 e-mail domains)."""
        preset = self.preset(industry)
        direction = direction or ("inbound" if (preset.get("direction") or {}).get("inbound", 0) > 0.5 else "outbound")
        gen = PR.lead_generator(preset, seed=seed, now=datetime.fromtimestamp(self.now(), timezone.utc))
        rows, used = None, "builtin"
        if gen is not None:
            try:
                rows, used = list(gen.rows(n)), "industries"
            except Exception as e:      # an incomplete preset must not block seeding
                import logging
                logging.getLogger(__name__).warning("industries generator failed for %s (%s); using built-in", industry, e)
        if rows is None:
            rows = fallback_rows(preset, n, seed, self.now())
        res = self.import_rows(actor, rows, industry=industry, tenant=tenant, direction=direction)
        res["generator"] = used
        return res

    # ================================================================== activities (the lead history)
    def _log(self, lead_id: Optional[int], contact_id: Optional[int], kind: str, summary: str, *, ts: float = None,
             call_id: str = None, direction: str = None, agent: str = None, data: Dict[str, Any] = None,
             event_id: str = None, seq: int = None, actor: str = None) -> Optional[int]:
        return self.store.insert("activities", dict(
            ts=ts or self.now(), lead_id=lead_id, contact_id=contact_id, kind=kind, call_id=call_id,
            direction=direction, agent=agent, summary=summary, data=data or {}, event_id=event_id, seq=seq,
            actor=actor), or_ignore=bool(event_id))

    def timeline(self, *, lead_id: int = None, contact_id: int = None, limit: int = 100, kinds: Iterable[str] = None,
                 actor=None) -> List[Dict[str, Any]]:
        if lead_id is not None:
            self.lead(lead_id, actor=actor)
            where, args = "lead_id=?", [lead_id]
        elif contact_id is not None:
            where, args = "contact_id=?", [contact_id]
        else:
            raise CrmError("timeline needs lead_id or contact_id")
        if kinds:
            ks = list(kinds)
            where += f" AND kind IN ({','.join('?' * len(ks))})"
            args += ks
        rows = self.store.q(f"SELECT * FROM activities WHERE {where} ORDER BY ts DESC, id DESC LIMIT ?", args + [limit])
        for r in rows:
            r["when"] = self.fmt_ts(r["ts"])
        return rows

    def call_history(self, lead_id: int, actor=None) -> List[Dict[str, Any]]:
        """One row per call (``call_id``) reconstructed from the shared event stream, newest first."""
        self.lead(lead_id, actor=actor)
        acts = self.store.q("SELECT * FROM activities WHERE lead_id=? AND call_id IS NOT NULL ORDER BY ts, id", [lead_id])
        calls: Dict[str, Dict[str, Any]] = {}
        for a in acts:
            c = calls.setdefault(a["call_id"], {"call_id": a["call_id"], "started": a["ts"], "direction": a["direction"],
                                                "agent": None, "wait": None, "talk": None, "disposition": None,
                                                "outcome": None, "recording": None, "qa_score": None, "events": []})
            c["events"].append(a["kind"])
            c["agent"] = c["agent"] or a.get("agent")
            d, k = a.get("data") or {}, a["kind"]
            if k == "call.answered":
                c["wait"], c["outcome"] = d.get("wait"), "answered"
            elif k == "call.abandoned":
                c["wait"], c["outcome"] = d.get("wait"), "abandoned"
            elif k == "call.ended":
                c["talk"] = d.get("talk")
                c["outcome"] = c["outcome"] or "ended"
            elif k == "disposition" and a["call_id"]:
                c["disposition"] = d.get("code")
            elif k == "call.dispositioned":
                c["disposition"] = d.get("disposition")
            elif k == "call.recording.ready":
                c["recording"] = d.get("uri")
            elif k == "qa.scored":
                c["qa_score"] = d.get("score")
        out = sorted(calls.values(), key=lambda c: -c["started"])
        for c in out:
            c["when"] = self.fmt_ts(c["started"])
        return out

    # ================================================================== dispositions / stages
    def disposition(self, actor, lead_id: int, code: str, *, note: str = None, callback_at: float = None,
                    call_id: str = None, value: float = None, agent: str = None, event_id: str = None,
                    seq: int = None, ts: float = None, _from_event: bool = False) -> Dict[str, Any]:
        l = self.lead(lead_id, actor=actor)
        d = self._disposition(l["industry"], code)
        cat, t = d["category"], ts or self.now()
        who = agent or getattr(actor, "name", None)
        status = D.CATEGORIES[cat]["status"]
        if l["status"] == "dnc":
            status = "dnc"                               # a DNC lead never reopens from a later disposition
        changes: Dict[str, Any] = {"disposition": d["code"], "category": cat, "updated_at": t, "status": status}
        if status in ("won", "lost", "dnc", "bad"):
            changes["closed_at"] = t
            changes["next_action_at"] = None
        if cat in ("dnc", "dnc_list"):
            changes["dnc"] = 1
        if D.CATEGORIES[cat]["contact"]:
            changes["contacts_made"] = (l.get("contacts_made") or 0) + 1
            changes["last_contact_at"] = t
            changes["first_contact_at"] = l.get("first_contact_at") or t
        if value is not None:
            changes["value"] = float(value)
        preset = self.preset(l["industry"])
        if status == "open":
            rm = D.retry_minutes(preset, d["code"])
            max_att = int((preset.get("cadence") or {}).get("max_attempts", 0) or 0)
            if cat == "callback" and callback_at:
                changes["next_action_at"] = callback_at
            elif rm is not None:
                changes["next_action_at"] = t + rm * 60
            elif cat in ("contact", "qualified", "appt"):
                changes["next_action_at"] = t + 86400
            if max_att and (l.get("attempts") or 0) >= max_att and cat in ("no_contact", "drop"):
                changes.update(status="lost", category="no_contact", closed_at=t, next_action_at=None)
                status = "lost"
        self.store.update("leads", lead_id, changes)
        self._log(lead_id, l["contact_id"], "disposition", f"{d['name']} ({d['code']})" + (f": {note}" if note else ""),
                  ts=t, call_id=call_id, agent=who, actor=self._who(actor), event_id=event_id, seq=seq,
                  data={"code": d["code"], "category": cat, "status": status, "note": note})
        pl = self.pipeline(l["industry"])
        if status in ("open", "won"):
            tgt = P.stage_for_category(pl, cat, l.get("stage_idx") or 0)
            if tgt is not None:
                self._set_stage(l, pl, tgt, reason=f"disposition {d['code']}", actor=self._who(actor), ts=t)
        elif status in ("lost", "bad"):
            self._set_stage(l, pl, None, reason=f"disposition {d['code']}", actor=self._who(actor), ts=t, closed=status)
        if cat == "callback" and callback_at and not _from_event:
            self.schedule_callback(actor, lead_id, callback_at, owner=who, note=note or d["name"], call_id=call_id)
        if cat in ("dnc", "dnc_list"):
            self.store.update("leads", lead_id, {"stage": "Do not contact"})
        if cat == "dnc_list" and d["code"] in ("DNCL", "DNCC"):
            self._list_match(self.lead(lead_id), d["code"], call_id)
        elif cat == "dnc":
            self._request_dnc(actor, self.lead(lead_id), d["code"], call_id)
        if status in ("won", "lost", "dnc", "bad"):
            self.store.exec("UPDATE callbacks SET status='canceled', done_at=?, result=? WHERE lead_id=? AND status='pending'",
                            [t, f"lead closed ({d['code']})", lead_id])
        if not _from_event:
            self._audit(actor, "crm.disposition", lead=lead_id, code=d["code"], category=cat)
            self._publish(Event(type="crm.activity", source="crm", contact_id=f"crm:lead:{lead_id}", agent=who,
                                call_id=call_id if call_id and ":" in call_id else None, campaign=l.get("campaign"),
                                data={"crm": "vicikit", "activity_id": lead_id, "kind": "disposition",
                                      "code": d["code"], "category": cat}))
        return self.lead(lead_id)

    def _set_stage(self, l: Dict[str, Any], pl: Dict[str, Any], idx: Optional[int], *, reason: str, actor: str,
                   ts: float = None, closed: str = None):
        ts = ts or self.now()
        frm = l.get("stage")
        if closed:
            to = {"lost": "Lost", "bad": "Bad data", "dnc": "Do not contact"}.get(closed, closed)
            self.store.update("leads", l["id"], {"stage": to})
        else:
            to = pl["stages"][idx]
            self.store.update("leads", l["id"], {"stage": to, "stage_idx": idx})
        if to != frm:
            self.store.insert("stage_history", dict(lead_id=l["id"], ts=ts, pipeline=pl["name"], from_stage=frm,
                                                    to_stage=to, reason=reason, actor=actor))
            self._log(l["id"], l["contact_id"], "stage", f"Stage: {frm} → {to}", ts=ts, actor=actor,
                      data={"from": frm, "to": to, "reason": reason})
            l["stage"] = to

    def move_stage(self, actor, lead_id: int, stage: str, reason: str = "manual") -> Dict[str, Any]:
        l = self.lead(lead_id, actor=actor)
        pl = self.pipeline(l["industry"])
        names = {s.lower(): i for i, s in enumerate(pl["stages"])}
        if stage.lower() not in names:
            raise CrmError(f"stage {stage!r} not in pipeline {pl['name']}: {', '.join(pl['stages'])}")
        idx = names[stage.lower()]
        if l["status"] in ("dnc", "bad"):
            raise CrmError(f"lead {lead_id} is {l['status']}; stage cannot change")
        self._set_stage(l, pl, idx, reason=reason, actor=self._who(actor))
        ch: Dict[str, Any] = {"updated_at": self.now()}
        if idx >= pl["won_index"]:
            ch.update(status="won", category="sale", closed_at=l.get("closed_at") or self.now(), next_action_at=None)
        elif l["status"] in ("won", "lost"):
            ch.update(status="open", closed_at=None)
        self.store.update("leads", lead_id, ch)
        self._audit(actor, "crm.stage", lead=lead_id, stage=stage, reason=reason)
        return self.lead(lead_id)

    def board(self, industry: str, actor=None) -> Dict[str, Any]:
        """Kanban data: one column per stage with counts, value and the best-scored leads in each."""
        pl = self.pipeline(industry)
        sc, sa = self._scope_sql(actor)
        cols = []
        for i, s in enumerate(pl["stages"]):
            rows = self.store.q(f"""SELECT l.id, l.score, l.value, l.owner, l.disposition, l.tier, l.next_action_at,
                    c.first_name, c.last_name FROM leads l JOIN contacts c ON c.id=l.contact_id
                    WHERE l.industry=? AND l.stage_idx=? AND l.stage=? AND l.status IN ('open','won') {sc}
                    ORDER BY l.score DESC LIMIT 12""", [industry, i, s] + sa)
            agg = self.store.one(f"""SELECT COUNT(*) AS n, COALESCE(SUM(l.value),0) AS value FROM leads l
                    WHERE l.industry=? AND l.stage_idx=? AND l.stage=? AND l.status IN ('open','won') {sc}""",
                                 [industry, i, s] + sa)
            for r in rows:
                r["name"] = f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
            cols.append({"stage": s, "index": i, "n": agg["n"], "value": agg["value"], "leads": rows,
                         "kind": "won" if i == pl["won_index"] else "open"})
        closed = self.store.q(f"SELECT l.status, COUNT(*) AS n FROM leads l WHERE l.industry=? AND l.status IN "
                              f"('lost','bad','dnc') {sc} GROUP BY l.status", [industry] + sa)
        return {"industry": industry, "pipeline": pl, "columns": cols, "closed": {r["status"]: r["n"] for r in closed}}

    def stage_history(self, lead_id: int) -> List[Dict[str, Any]]:
        return self.store.q("SELECT * FROM stage_history WHERE lead_id=? ORDER BY ts, id", [lead_id])
