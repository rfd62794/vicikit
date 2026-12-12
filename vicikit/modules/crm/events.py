"""Lead history from the shared bus: every ``call.*`` / ``qa.*`` event for a known customer becomes a CRM activity.

Matching order: explicit ``contact_id`` (``crm:lead:N`` / ``crm:contact:N`` / ``<system>:lead:<id>`` stored as the
lead's ``external_id``), the lead already linked to this ``call_id``, then the customer's phone (``ani`` for inbound
calls, ``dnis`` for outbound). Unknown inbound callers get a stub lead when ``auto_create_inbound`` is on.
Handling is idempotent on ``event_id`` so the in-process subscriber and the durable-cursor catch-up can both run.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

from ...platform.events import Event
from .service_base import norm_phone

log = logging.getLogger(__name__)

CONSUMES = ["call.*", "qa.*"]
_SUMMARY = {
    "call.offered": lambda e, d: ("Inbound call received" if e.direction == "inbound" else "Outbound dial attempt"),
    "call.queued": lambda e, d: f"Queued{' in ' + str(d['queue']) if d.get('queue') else ''}",
    "call.answered": lambda e, d: f"Answered by {e.agent or d.get('agent') or 'agent'}"
                                  + (f" after {d['wait']}s" if d.get("wait") is not None else ""),
    "call.abandoned": lambda e, d: "Caller hung up before an agent answered"
                                   + (f" ({d['wait']}s wait)" if d.get("wait") is not None else ""),
    "call.transferred": lambda e, d: f"Transferred to {d.get('to') or '?'}",
    "call.ended": lambda e, d: f"Call ended (talk {d.get('talk', '?')}s)",
    "call.recording.ready": lambda e, d: "Recording available",
    "call.callback.offered": lambda e, d: "Callback offered to caller",
    "call.callback.requested": lambda e, d: "Caller requested a callback",
    "call.callback.placed": lambda e, d: "Callback placed to caller",
    "call.ivr.exit": lambda e, d: f"IVR: {d.get('outcome') or 'exit'}" + (f" ({d['path']})" if d.get("path") else ""),
    "qa.scored": lambda e, d: f"QA score {d.get('score')} ({d.get('form') or 'form'})",
    "qa.transcript.ready": lambda e, d: "Transcript ready",
}
SKIP = {"call.hold", "call.ivr.enter", "call.ivr.step"}      # too chatty for a lead timeline (still in the event log)


class CrmEvents:
    def attach(self, bus=None):
        """Subscribe the live handler; ``sync_events`` is the durable catch-up path for out-of-process producers."""
        (bus or self.ctx.bus).subscribe("call.*", self._on_event, name="crm")
        (bus or self.ctx.bus).subscribe("qa.*", self._on_event, name="crm-qa")

    def _on_event(self, ev: Event):
        try:
            self.handle_event(ev)
        except Exception:
            log.exception("crm failed to handle %s", ev.type)

    def sync_events(self, limit: int = 100_000) -> int:
        n = 0
        for ev in self.ctx.bus.consume("crm", types=CONSUMES):
            self._on_event(ev)
            n += 1
            if n >= limit:
                break
        return n

    # ------------------------------------------------------------------ resolution
    def customer_phone(self, ev: Event) -> str:
        d = ev.data or {}
        order = [d.get("callback_number"), d.get("phone"), ev.ani, ev.dnis] if ev.direction == "inbound" else \
            [d.get("phone"), d.get("callback_number"), ev.dnis, ev.ani]
        for p in order:
            if norm_phone(p):
                return norm_phone(p)
        return ""

    def resolve_lead(self, ev: Event, *, create: bool = False) -> Optional[Dict[str, Any]]:
        S = self.store
        cid = ev.contact_id or ""
        if cid.startswith("crm:lead:"):
            return S.one("SELECT * FROM leads WHERE id=?", [int(cid.split(":")[2])]) if cid.split(":")[2].isdigit() else None
        if cid.startswith("crm:contact:") and cid.split(":")[2].isdigit():
            return self._best_lead_for_contact(int(cid.split(":")[2]), campaign=ev.campaign, tenant=ev.tenant)
        if cid:
            r = S.one("SELECT * FROM leads WHERE external_id=?", [cid])
            if r:
                return r
        if ev.call_id:
            r = S.one("SELECT l.* FROM activities a JOIN leads l ON l.id=a.lead_id WHERE a.call_id=? "
                      "ORDER BY a.id LIMIT 1", [ev.call_id])
            if r:
                return r
        ph = self.customer_phone(ev)
        if ph:
            c = self._find_contact_by_phone(ph)
            if c:
                return self._best_lead_for_contact(c["id"], campaign=ev.campaign, tenant=ev.tenant)
        if create and ph and ev.direction == "inbound" and self.cfg.get("auto_create_inbound", True):
            return self._stub_inbound_lead(ev, ph)
        return None

    def _industry_for(self, ev: Event) -> str:
        m = (self.cfg.get("tenant_industry") or {})
        for key in (ev.tenant, ev.campaign, ev.queue):
            if key and key in m and m[key] in self.presets():
                return m[key]
        for name, p in self.presets().items():
            if ev.campaign and (p.get("lab") or {}).get("campaign_id") == ev.campaign:
                return name
        return self.cfg.get("default_industry") if self.cfg.get("default_industry") in self.presets() else "generic"

    def _stub_inbound_lead(self, ev: Event, ph: str) -> Dict[str, Any]:
        c = self._find_contact_by_phone(ph) or self.create_contact(
            "system", first_name="Unknown", last_name="Caller", phones=[ph], synthetic=True, dedupe=False)
        lead = self.create_lead("system", contact_id=c["id"], industry=self._industry_for(ev), campaign=ev.campaign or ev.queue,
                                tenant=ev.tenant, source="inbound_call", direction="inbound", tier="inbound",
                                created_at=ev.ts, _audit=False, fields={"first_call_id": ev.call_id})
        return self.store.one("SELECT * FROM leads WHERE id=?", [lead["id"]])

    # ------------------------------------------------------------------ handler
    def handle_event(self, ev: Event) -> bool:
        """Apply one bus event to the CRM. Returns True if it changed anything."""
        if ev.source == "crm" or ev.type in SKIP:
            return False
        if ev.event_id and self.store.one("SELECT 1 FROM activities WHERE event_id=?", [ev.event_id]):
            return False
        create = ev.type in ("call.offered", "call.queued", "call.answered", "call.abandoned") and ev.direction == "inbound"
        l = self.resolve_lead(ev, create=create)
        d = ev.data or {}
        if l is None:
            if ev.type == "call.answered" and ev.agent:           # agent is on a call with a number we do not know
                self.screenpop(agent=ev.agent, phone=self.customer_phone(ev), call_id=ev.call_id, campaign=ev.campaign,
                               tenant=ev.tenant)
            return False
        lid, cid = l["id"], l["contact_id"]
        kind = ev.type
        summ = _SUMMARY.get(kind, lambda e, dd: kind)(ev, d)
        S = self.store
        if kind == "call.dispositioned":
            return self._event_disposition(ev, l, d)
        self._log(lid, cid, kind, summ, ts=ev.ts, call_id=ev.call_id, direction=ev.direction, agent=ev.agent,
                  data=d, event_id=ev.event_id, seq=ev.seq, actor=f"event:{ev.source}")
        ch: Dict[str, Any] = {"updated_at": max(ev.ts, l.get("updated_at") or 0)}
        if kind == "call.offered" and ev.direction == "outbound":
            if not self._link_release(ev, lid):
                ch["attempts"] = (l.get("attempts") or 0) + 1
            ch["last_attempt_at"] = ev.ts
            if not l.get("first_attempt_at"):
                ch["first_attempt_at"] = ev.ts
        elif kind == "call.answered":
            ch["last_contact_at"] = ev.ts
            ch["first_contact_at"] = l.get("first_contact_at") or ev.ts
            if l["direction"] == "inbound" and not l.get("first_attempt_at"):
                ch["first_attempt_at"] = ev.ts
            if ev.agent:
                self.screenpop(agent=ev.agent, phone=self.customer_phone(ev), call_id=ev.call_id, lead_id=lid,
                               campaign=ev.campaign, tenant=ev.tenant)
        elif kind == "call.abandoned" and ev.direction == "inbound":
            self._abandoned_callback(ev, l)
        elif kind == "call.callback.requested":
            self._requested_callback(ev, l, d)
        S.update("leads", lid, ch)
        return True

    def _link_release(self, ev: Event, lead_id: int) -> bool:
        """The dialer's call.offered for a call the CRM released: count the attempt once, not twice."""
        r = self.store.one("""SELECT id, data FROM activities WHERE lead_id=? AND kind='dial.released' AND ts>=? AND ts<=?
                              ORDER BY ts DESC LIMIT 1""", [lead_id, ev.ts - 900, ev.ts + 60])
        if not r:
            return False
        data = r["data"] if isinstance(r["data"], dict) else {}
        if data.get("call_id"):
            return False
        data["call_id"] = ev.call_id
        self.store.update("activities", r["id"], {"data": data, "call_id": ev.call_id})
        return True

    def _event_disposition(self, ev: Event, l: Dict[str, Any], d: Dict[str, Any]) -> bool:
        code = str(d.get("disposition") or "").upper()
        try:
            self.disposition("system", l["id"], code, call_id=ev.call_id, agent=ev.agent, event_id=ev.event_id,
                             seq=ev.seq, ts=ev.ts, _from_event=True, note=d.get("note"),
                             callback_at=d.get("callback_ts"))
            return True
        except ValueError:     # unknown code for this industry: keep it in the history, don't guess a category
            self._log(l["id"], l["contact_id"], "call.dispositioned", f"Dispositioned {code} (not in this industry's list)",
                      ts=ev.ts, call_id=ev.call_id, direction=ev.direction, agent=ev.agent, data=d, event_id=ev.event_id,
                      seq=ev.seq, actor=f"event:{ev.source}")
            return True

    def _abandoned_callback(self, ev: Event, l: Dict[str, Any]):
        if not self.cfg.get("abandoned_callback", True) or l.get("dnc") or l["status"] in ("dnc", "bad"):
            return
        if self.store.one("SELECT 1 FROM callbacks WHERE call_id=? AND kind='abandoned'", [ev.call_id]):
            return
        due = ev.ts + int(self.cfg.get("abandoned_callback_min", 10)) * 60
        self.schedule_callback("system", l["id"], due, note="Abandoned inbound call: return the call",
                               kind="abandoned", phone=self.customer_phone(ev), call_id=ev.call_id, source="event")

    def _requested_callback(self, ev: Event, l: Dict[str, Any], d: Dict[str, Any]):
        if l.get("dnc") or l["status"] in ("dnc", "bad"):
            return
        if self.store.one("SELECT 1 FROM callbacks WHERE call_id=? AND kind='virtual_hold'", [ev.call_id]):
            return
        due = float(d.get("due_ts") or (ev.ts + int(d.get("est_wait") or self.cfg.get("callback_default_min", 15) * 60)))
        self.schedule_callback("system", l["id"], due, note="Caller requested a callback (virtual hold)",
                               kind="virtual_hold", phone=norm_phone(d.get("callback_number")) or self.customer_phone(ev),
                               call_id=ev.call_id, source="event")
