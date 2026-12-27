"""Callbacks, compliance-aware click-to-dial and the agent screen-pop."""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from ...platform.events import Event
from .service_base import CrmError, norm_phone

log = logging.getLogger(__name__)


class CrmDialing:
    # ================================================================== callbacks
    def schedule_callback(self, actor, lead_id: int, due_at: float, *, owner: str = None, personal: bool = False,
                          note: str = None, kind: str = "callback", phone: str = None, call_id: str = None,
                          source: str = "agent") -> Dict[str, Any]:
        l = self.lead(lead_id, actor=actor)
        if l["status"] in ("dnc", "bad") or l.get("dnc"):
            raise CrmError(f"lead {lead_id} is {l['status']}: no callbacks")
        if due_at < self.now() - 60 and source != "event":
            raise CrmError("callback time is in the past")
        ph = norm_phone(phone) or (l["contact"]["phones"][0]["phone"] if l["contact"]["phones"] else None)
        who = owner or l.get("owner")
        cid = self.store.insert("callbacks", dict(
            lead_id=lead_id, contact_id=l["contact_id"], phone=ph, due_at=due_at, owner=who, personal=int(personal),
            kind=kind, note=note, status="pending", source=source, call_id=call_id, created_by=self._who(actor),
            created_at=self.now()))
        self.store.update("leads", lead_id, {"next_action_at": due_at, "updated_at": self.now()})
        self._log(lead_id, l["contact_id"], "callback.scheduled",
                  f"Callback for {self.fmt_ts(due_at)} ({'personal ' if personal else ''}{who or 'any agent'})",
                  actor=self._who(actor), call_id=call_id, data={"callback_id": cid, "due_at": due_at, "kind": kind})
        if source != "event":
            self._audit(actor, "crm.callback.schedule", lead=lead_id, callback=cid, due_at=due_at)
        return self.callback(cid)

    def callback(self, cb_id: int) -> Dict[str, Any]:
        cb = self.store.one("SELECT * FROM callbacks WHERE id=?", [cb_id])
        if not cb:
            raise CrmError(f"no callback {cb_id}")
        cb["due"] = self.fmt_ts(cb["due_at"])
        return cb

    def callbacks(self, actor=None, *, owner: str = None, status: str = "pending", due_before: float = None,
                  industry: str = None, limit: int = 100) -> List[Dict[str, Any]]:
        sc, sa = self._scope_sql(actor)
        where, args = ["1=1"], []
        if status and status != "all":
            where.append("cb.status=?")
            args.append(status)
        if owner:
            where.append("(cb.owner=? OR (cb.owner IS NULL AND cb.personal=0))")
            args.append(owner)
        if due_before:
            where.append("cb.due_at<=?")
            args.append(due_before)
        if industry:
            where.append("l.industry=?")
            args.append(industry)
        rows = self.store.q(f"""SELECT cb.*, l.industry, l.campaign, l.stage, c.first_name, c.last_name, c.tz, c.state
               FROM callbacks cb JOIN leads l ON l.id=cb.lead_id JOIN contacts c ON c.id=cb.contact_id
               WHERE {' AND '.join(where)} {sc} ORDER BY cb.due_at LIMIT ?""", args + sa + [limit])
        now = self.now()
        for r in rows:
            r["name"] = f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
            r["due"] = self.fmt_ts(r["due_at"])
            r["overdue"] = r["status"] == "pending" and r["due_at"] < now
        return rows

    def complete_callback(self, actor, cb_id: int, result: str = "done", *, status: str = "done") -> Dict[str, Any]:
        cb = self.callback(cb_id)
        self.lead(cb["lead_id"], actor=actor)          # scope check
        if cb["status"] != "pending":
            raise CrmError(f"callback {cb_id} is already {cb['status']}")
        self.store.exec("UPDATE callbacks SET status=?, done_at=?, result=? WHERE id=?", [status, self.now(), result, cb_id])
        self._log(cb["lead_id"], cb["contact_id"], "callback.done", f"Callback {status}: {result}",
                  actor=self._who(actor), data={"callback_id": cb_id})
        self._refresh_next_action(cb["lead_id"])
        self._audit(actor, "crm.callback.complete", callback=cb_id, status=status)
        return self.callback(cb_id)

    def cancel_callback(self, actor, cb_id: int, reason: str = "canceled") -> Dict[str, Any]:
        return self.complete_callback(actor, cb_id, reason, status="canceled")

    def _refresh_next_action(self, lead_id: int):
        nxt = self.store.scalar("SELECT MIN(due_at) FROM callbacks WHERE lead_id=? AND status='pending'", [lead_id])
        l = self.store.one("SELECT status FROM leads WHERE id=?", [lead_id])
        if l and l["status"] == "open":
            self.store.update("leads", lead_id, {"next_action_at": nxt})

    def sweep_callbacks(self, grace_min: int = None) -> int:
        """Mark pending callbacks that are far overdue as missed (and log it)."""
        grace = (grace_min if grace_min is not None else int(self.cfg.get("callback_grace_min", 120))) * 60
        late = self.store.q("SELECT * FROM callbacks WHERE status='pending' AND due_at<?", [self.now() - grace])
        for cb in late:
            self.store.exec("UPDATE callbacks SET status='missed', done_at=?, result='overdue' WHERE id=?",
                            [self.now(), cb["id"]])
            self._log(cb["lead_id"], cb["contact_id"], "callback.missed",
                      f"Callback missed (due {self.fmt_ts(cb['due_at'])})", data={"callback_id": cb["id"]})
        return len(late)

    def place_callback(self, actor, cb_id: int, agent: str = None) -> Dict[str, Any]:
        """Click-to-dial for a callback: pre-dial gate first; the callback completes only if the dial is released."""
        cb = self.callback(cb_id)
        if cb["status"] != "pending":
            raise CrmError(f"callback {cb_id} is {cb['status']}")
        flow = "inbound_callback" if cb["kind"] in ("abandoned", "virtual_hold") else "callback"
        res = self.click_to_dial(actor, cb["lead_id"], agent=agent or cb.get("owner"), phone=cb["phone"], flow=flow,
                                 callback_id=cb_id)
        if res["allowed"]:
            self.complete_callback(actor, cb_id, f"dial released ({res.get('call_ref')})")
        return res

    # ================================================================== compliance-aware dialing
    def _purpose(self, industry: str) -> str:
        rs = (self.preset(industry).get("compliance") or {}).get("ruleset", "")
        return (self.cfg.get("purpose_by_ruleset") or {}).get(rs) or self.cfg.get("purpose", "telemarketing")

    def predial_payload(self, lead: Dict[str, Any], phone: str = None, *, flow: str = "preview") -> Dict[str, Any]:
        c = lead["contact"]
        ph = norm_phone(phone) or (c["phones"][0]["phone"] if c["phones"] else "")
        return {"phone": ph, "campaign": lead.get("campaign") or "", "seller": lead.get("tenant") or "",
                "purpose": self._purpose(lead["industry"]), "dial_mode": "manual", "flow": flow,
                "lead_state": c.get("state") or "", "list_id": lead.get("list_id") or "", "lead_id": str(lead["id"]),
                "line_type": c.get("line_type") or "", "tz": c.get("tz") or "", "direction": "outbound",
                "caller": "crm", "tenant": lead.get("tenant") or "", "industry": lead["industry"]}

    def precheck(self, actor, lead_id: int, *, phone: str = None, flow: str = "preview") -> Dict[str, Any]:
        """Ask the platform ``predial`` gate whether this lead may be dialed now. Fails closed; never dials."""
        l = self.lead(lead_id, actor=actor)
        local = {"data": {}, "corr": None, "gate": "crm-local", "by": ["crm"]}
        if l.get("dnc") or l["status"] == "dnc":
            return {"allowed": False, "reasons": ["CRM_DNC"], **local}
        if l["status"] == "bad":
            return {"allowed": False, "reasons": ["CRM_BAD_NUMBER"], **local}
        payload = self.predial_payload(l, phone, flow=flow)
        if not payload["phone"]:
            return {"allowed": False, "reasons": ["NO_PHONE"], **local}
        try:
            d = self.ctx.bus.gate("predial", payload, source="crm")
        except Exception as e:      # fail closed
            return {"allowed": False, "reasons": [f"GATE_ERROR {e.__class__.__name__}"], **local}
        out = d.to_dict()
        out["gate"] = "predial"
        out["no_gate"] = out["reasons"] == ["no-gate"]
        return out

    def click_to_dial(self, actor, lead_id: int, *, agent: str = None, phone: str = None, flow: str = "preview",
                      callback_id: int = None) -> Dict[str, Any]:
        """Release a dial request by publishing ``crm.click_to_dial`` -- only if the ``predial`` gate allows."""
        l = self.lead(lead_id, actor=actor)
        agent = agent or getattr(actor, "name", None)
        ph = norm_phone(phone) or (l["contact"]["phones"][0]["phone"] if l["contact"]["phones"] else "")
        owned = {p["phone"] for p in l["contact"]["phones"]}
        res = {"lead_id": lead_id, "phone": ph, "agent": agent, "flow": flow, "allowed": False, "reasons": [],
               "decision": None, "no_gate": False}
        if ph and ph not in owned:       # never dial a number the CRM does not hold for this contact
            res["reasons"] = ["PHONE_NOT_ON_CONTACT"]
            return res
        dec = self.precheck(actor, lead_id, phone=ph, flow=flow)
        res.update(allowed=dec["allowed"], reasons=dec["reasons"], decision=dec.get("corr"),
                   no_gate=dec.get("no_gate", False))
        if not dec["allowed"]:
            self._log(l["id"], l["contact_id"], "compliance.blocked", "Dial blocked: " + ", ".join(dec["reasons"]),
                      agent=agent, actor=self._who(actor),
                      data={"reasons": dec["reasons"], "by": dec.get("by"), "corr": dec.get("corr"), "flow": flow})
            self._audit(actor, "crm.dial.blocked", lead=lead_id, reasons=dec["reasons"])
            return res
        now = self.now()
        ev = self._publish(Event(
            type="crm.click_to_dial", source="crm", direction="outbound", agent=agent, dnis=ph, tenant=l.get("tenant"),
            campaign=l.get("campaign"), contact_id=f"crm:lead:{lead_id}", corr=dec.get("corr"),
            data={"crm": "vicikit", "phone": ph, "agent": agent, "lead_id": lead_id, "flow": flow,
                  "callback_id": callback_id, "list_id": l.get("list_id"), "gate": dec.get("by")}))
        self.store.update("leads", lead_id, {"attempts": (l.get("attempts") or 0) + 1, "last_attempt_at": now,
                                             "first_attempt_at": l.get("first_attempt_at") or now, "updated_at": now})
        self._log(lead_id, l["contact_id"], "dial.released", f"Dial released to {agent or 'dialer'} ({flow})",
                  agent=agent, actor=self._who(actor),
                  data={"flow": flow, "corr": dec.get("corr"), "event": ev.event_id if ev else None,
                        "no_gate": dec.get("no_gate", False)})
        self._audit(actor, "crm.dial.release", lead=lead_id, agent=agent, flow=flow, corr=dec.get("corr"))
        res["call_ref"] = ev.event_id if ev else None
        return res

    def _list_match(self, lead: Dict[str, Any], code: str, call_id: Optional[str]) -> None:
        """The dialer found the number on a do-not-call list: block it, without recording a request nobody made."""
        fn = getattr((getattr(self.ctx, "extensions", {}) or {}).get("compliance"), "list_match", None)
        for p in lead["contact"]["phones"] if callable(fn) else []:
            try:
                fn(p["phone"], code, campaign=lead.get("campaign") or "", ref=call_id or f"crm lead {lead['id']}")
            except Exception:
                log.exception("compliance list match failed for lead %s", lead["id"])

    def _request_dnc(self, actor, lead: Dict[str, Any], code: str, call_id: Optional[str]):
        """A DNC disposition is a revocation: tell compliance (it owns the lists) and stop all CRM follow-up."""
        ph = [p["phone"] for p in lead["contact"]["phones"]]
        self._log(lead["id"], lead["contact_id"], "compliance.dnc_request", "Do-not-contact recorded; compliance notified",
                  actor=self._who(actor), call_id=call_id, data={"phones": ph, "code": code})
        self._publish(Event(type="crm.activity", source="crm", contact_id=f"crm:lead:{lead['id']}",
                            call_id=call_id if call_id and ":" in call_id else None, campaign=lead.get("campaign"),
                            tenant=lead.get("tenant"),
                            data={"crm": "vicikit", "activity_id": lead["id"], "kind": "dnc_request", "phones": ph,
                                  "scope": "all", "code": code}))
        # compliance owns the lists: hand it the revocation so the internal DNC / consent ledger update at once
        hook = (getattr(self.ctx, "extensions", {}) or {}).get("compliance")
        fn = getattr(hook, "consent", None)
        recorded = None
        if callable(fn):
            recorded = 0
            for p in ph:
                try:
                    fn(p, event="dnc_request", channel="agent", actor="crm", campaign=lead.get("campaign") or "",
                       evidence=f"crm lead {lead['id']} disposition {code}" + (f" {call_id}" if call_id else ""))
                    recorded += 1
                except Exception as e:      # invalid number etc.: the CRM side is still closed
                    self._log(lead["id"], lead["contact_id"], "compliance.dnc_request.failed", f"{p}: {e}",
                              actor=self._who(actor))
        if recorded is not None:
            self._log(lead["id"], lead["contact_id"], "compliance.dnc_recorded",
                      f"Compliance ledger updated for {recorded}/{len(ph)} number(s)", actor=self._who(actor),
                      call_id=call_id, data={"recorded": recorded})

    # ================================================================== screen-pop
    def screenpop(self, *, agent: str = None, phone: str = None, call_id: str = None, lead_id: int = None,
                  contact_id: int = None, campaign: str = None, tenant: str = None, actor=None, record: bool = True,
                  history: int = 15) -> Dict[str, Any]:
        """The record an agent sees when a call connects: who, where they are in the pipeline, what happened before,
        what is due, what compliance says, and which dispositions are valid. Unknown callers get ``matched: false``."""
        lead = contact = None
        if lead_id:
            lead = self.store.one("SELECT * FROM leads WHERE id=?", [lead_id])
        if lead is None and call_id:
            r = self.store.one("SELECT lead_id FROM activities WHERE call_id=? AND lead_id IS NOT NULL ORDER BY id LIMIT 1",
                               [call_id])
            lead = self.store.one("SELECT * FROM leads WHERE id=?", [r["lead_id"]]) if r else None
        if lead is None and contact_id:
            contact = self.store.one("SELECT * FROM contacts WHERE id=?", [contact_id])
        if lead is None and contact is None and phone:
            contact = self._find_contact_by_phone(phone)
        if lead is None and contact is not None:
            lead = self._best_lead_for_contact(contact["id"], campaign=campaign, tenant=tenant)
        if lead is not None:
            self._check_scope(actor, lead)
            contact = self.store.one("SELECT * FROM contacts WHERE id=?", [lead["contact_id"]])
        out: Dict[str, Any] = {"matched": contact is not None, "agent": agent, "call_id": call_id,
                               "phone": norm_phone(phone), "ts": self.now()}
        if contact is None:
            out.update(lead=None, contact=None, message="Unknown caller: no CRM record. Create a lead from this call.",
                       dispositions=self.dispositions(None))
            if record:
                self._record_pop(agent, call_id, None, None, phone, 0)
            return out
        c = self.contact(contact["id"])
        out["contact"] = {k: c.get(k) for k in ("id", "name", "email", "state", "city", "tz", "line_type", "phones",
                                                 "account", "tags")}
        out["other_leads"] = [x for x in c["leads"] if not lead or x["id"] != lead["id"]]
        if lead is None:
            out.update(lead=None, message="Known contact with no lead; create one.", dispositions=self.dispositions(None))
            if record:
                self._record_pop(agent, call_id, None, c["id"], phone, 1)
            return out
        full = self.lead(lead["id"])
        pl, preset = full["pipeline_def"], self.preset(lead["industry"])
        att = lead.get("attempts") or 0
        max_att = (preset.get("cadence") or {}).get("max_attempts")
        out["lead"] = {k: full.get(k) for k in ("id", "industry", "campaign", "tier", "source", "direction", "status",
                                                "disposition", "category", "stage", "stage_idx", "owner", "score",
                                                "value", "attempts", "contacts_made", "list_id", "consent_type",
                                                "consent_ts", "dnc", "fields", "external_id", "created_at")}
        out["pipeline"] = {"name": pl["name"], "stages": pl["stages"], "current": full["stage_idx"],
                           "won_index": pl["won_index"]}
        out["history"] = {"timeline": self.timeline(lead_id=lead["id"], limit=history),
                          "calls": self.call_history(lead["id"])[:5]}
        out["callbacks"] = full["open_callbacks"]
        flags = []
        if lead.get("dnc") or lead["status"] == "dnc":
            flags.append({"level": "stop", "text": "Do not contact: do not pitch or dial"})
        if lead["status"] in ("won", "lost", "bad"):
            flags.append({"level": "info", "text": f"Lead is closed ({lead['status']})"})
        if not lead.get("consent_type") or lead.get("consent_type") == "none":
            flags.append({"level": "warn", "text": "No marketing consent on file for this lead"})
        if max_att and att >= int(max_att) - 1 and lead["status"] == "open":
            flags.append({"level": "warn", "text": f"{att} of {max_att} attempts used"})
        out["compliance"] = {"flags": flags, "ruleset": (preset.get("compliance") or {}).get("ruleset"),
                             "consent": lead.get("consent_type"), "dnc": bool(lead.get("dnc")),
                             "dial_ok": not (lead.get("dnc") or lead["status"] in ("dnc", "bad"))}
        out["dispositions"] = [d for d in self.dispositions(lead["industry"]) if d["origin"] != "generic"
                               or d["category"] in ("no_contact", "callback", "dnc", "bad_number", "no_sale", "sale")]
        cb = (preset.get("cadence") or {}).get("callbacks")
        out["script_hints"] = [str(cb)] if cb else []
        if record:
            self._record_pop(agent, call_id, lead["id"], c["id"], phone, 1)
            self._publish(Event(type="crm.screenpop", source="crm", agent=agent,
                                call_id=call_id if call_id and ":" in call_id else None,
                                contact_id=f"crm:lead:{lead['id']}", campaign=lead.get("campaign"),
                                data={"crm": "vicikit", "record": f"lead:{lead['id']}", "agent": agent, "matched": True}))
        return out

    def _record_pop(self, agent, call_id, lead_id, contact_id, phone, matched):
        self.store.insert("screenpops", dict(ts=self.now(), agent=agent, call_id=call_id, lead_id=lead_id,
                                             contact_id=contact_id, phone=norm_phone(phone), matched=matched))

    def pending_pops(self, agent: str, consume: bool = True) -> List[Dict[str, Any]]:
        rows = self.store.q("SELECT * FROM screenpops WHERE agent=? AND consumed=0 ORDER BY id", [agent])
        if consume and rows:
            self.store.exec(f"UPDATE screenpops SET consumed=1 WHERE id IN ({','.join('?' * len(rows))})",
                            [r["id"] for r in rows])
        return rows

    def _best_lead_for_contact(self, contact_id: int, *, campaign: str = None, tenant: str = None):
        rows = self.store.q("""SELECT * FROM leads WHERE contact_id=? ORDER BY (status='open') DESC,
                               (campaign=?) DESC, (tenant=?) DESC, updated_at DESC LIMIT 1""",
                            [contact_id, campaign or "", tenant or ""])
        return rows[0] if rows else None
