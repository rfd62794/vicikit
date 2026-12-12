"""Click-to-dial adapter: consumes ``crm.click_to_dial`` and places the call in the dialer -- behind the compliance gate again.

The CRM already asks the ``predial`` gate before it publishes ``crm.click_to_dial``. The adapter does **not** trust that:
a request can sit in the log, the consent ledger can change, the clock can cross a calling-window edge. So at dispatch time it
re-runs the same ``predial`` gate (via :meth:`CrmService.precheck`) and refuses unless it is allowed. With ``require_gate``
(default) a platform with *no* predial handler also refuses (``NO_PREDIAL_GATE``): the adapter fails closed.

Dialers (``modules.crm.dialer.mode``):

* ``off``      (default) nothing is dispatched; ``crm.click_to_dial`` stays a plain request event.
* ``backend``  VICIdial Agent API ``external_dial`` through the platform's dialer backend (the mock simulator or the localhost
               lab). The agent must be logged in; the call is placed on that agent's session (the lab queues it exactly as
               the real agent screen would pick it up).
* ``record``   an in-memory dialer for tests and offline demos: records the call, places nothing.

Every request is handled once (idempotent on the event id, kept in ``<state>/crm/click_to_dial.sqlite``), whether it arrives
live (subscriber, ``live: true``) or through the durable cursor (``vici crm c2d-run``, another process). The outcome is written
to the lead's timeline, audited, and published as ``crm.click_to_dial.result``.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from typing import Any, Dict, List, Optional

from ...platform.events import Event

log = logging.getLogger("vicikit.crm.c2d")

CONSUMER = "crm-c2d"
RESULT_TYPE = "crm.click_to_dial.result"


class DialerPort:
    """What the adapter needs from a dialer."""
    name = "dialer"

    def agent_ready(self, agent: str) -> Optional[str]:
        """None when ``agent`` can take a dial, else a short reason code."""
        return None

    def dial(self, agent: str, phone: str, *, lead_id: int, campaign: str, flow: str) -> Dict[str, Any]:
        raise NotImplementedError


class RecordingDialer(DialerPort):
    name = "record"

    def __init__(self, agents: Optional[List[str]] = None):
        self.agents = set(agents) if agents is not None else None
        self.calls: List[Dict[str, Any]] = []

    def agent_ready(self, agent):
        return None if self.agents is None or agent in self.agents else "AGENT_NOT_LOGGED_IN"

    def dial(self, agent, phone, *, lead_id, campaign, flow):
        self.calls.append({"agent": agent, "phone": phone, "lead_id": lead_id, "campaign": campaign, "flow": flow})
        return {"ok": True, "ref": f"record:{len(self.calls)}", "message": "recorded (nothing was placed)"}


class BackendDialer(DialerPort):
    """Agent API ``external_dial`` on a :class:`~vicikit.backend.VicidialBackend` (API backend)."""
    name = "backend"

    def __init__(self, backend, *, phone_code: str = "1"):
        self.backend, self.phone_code = backend, phone_code

    def agent_ready(self, agent):
        try:
            st = self.backend.agent_status(agent)
        except Exception as e:                          # unreachable dialer, bad credentials: fail closed
            return f"DIALER_ERROR {e.__class__.__name__}"
        if st is None:
            return "AGENT_NOT_LOGGED_IN"
        if st.status in ("INCALL", "QUEUE", "3-WAY", "RING"):
            return f"AGENT_BUSY ({st.status})"
        return None

    def dial(self, agent, phone, *, lead_id, campaign, flow):
        digits = "".join(ch for ch in phone if ch.isdigit())
        digits = digits[1:] if len(digits) == 11 and digits.startswith("1") else digits
        res = self.backend.external_dial(agent, digits, phone_code=self.phone_code, search=True, preview=False)
        return {"ok": bool(res.ok), "ref": f"{self.backend.name}:{agent}:{digits}", "message": res.message}


def make_dialer(ctx, cfg: Dict[str, Any]) -> Optional[DialerPort]:
    mode = (cfg.get("mode") or "off").lower()
    if mode == "off":
        return None
    if mode == "record":
        return RecordingDialer(cfg.get("agents"))
    if mode == "backend":
        b = ctx.backend
        if b is None:
            if ctx.cfg is None:
                raise RuntimeError("crm dialer mode 'backend' needs a dialer backend: run with -c CONFIG or inside the dashboard")
            from ...config import make_backend
            b = ctx.backend = make_backend(ctx.cfg)
        return BackendDialer(b, phone_code=str(cfg.get("phone_code", "1")))
    raise ValueError(f"crm.dialer.mode must be off|backend|record, got {mode!r}")


class ClickToDialAdapter:
    def __init__(self, svc, dialer: DialerPort, *, require_gate: bool = True, default_agent: Optional[str] = None):
        self.svc, self.dialer, self.require_gate, self.default_agent = svc, dialer, require_gate, default_agent
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(svc.ctx.module_state("crm") / "click_to_dial.sqlite"), check_same_thread=False)
        self._db.execute("""CREATE TABLE IF NOT EXISTS dispatched (event_id TEXT PRIMARY KEY, lead_id INTEGER, phone TEXT,
                            agent TEXT, ok INTEGER, outcome TEXT, ref TEXT, at REAL)""")
        self._db.commit()

    # ------------------------------------------------------------------ wiring
    def attach_live(self):
        self.svc.ctx.bus.subscribe("crm.click_to_dial", self._on_live, name="crm-c2d")

    def _on_live(self, ev: Event):
        try:
            self.handle(ev)
        except Exception:
            log.exception("click-to-dial dispatch failed for %s", ev.event_id)

    def run_once(self, limit: int = 1000) -> Dict[str, int]:
        """Durable path: handle every unseen ``crm.click_to_dial`` (a second process, or catching up after downtime)."""
        out = {"seen": 0, "dialed": 0, "refused": 0, "skipped": 0}
        for ev in self.svc.ctx.bus.consume(CONSUMER, types=["crm.click_to_dial"], batch=100):
            r = self.handle(ev)
            out["seen"] += 1
            out["dialed" if r["outcome"] == "dialed" else "skipped" if r["outcome"] == "duplicate" else "refused"] += 1
            if out["seen"] >= limit:
                break
        return out

    # ------------------------------------------------------------------ one request
    def seen(self, event_id: str) -> Optional[Dict[str, Any]]:
        row = self._db.execute("SELECT event_id,lead_id,phone,agent,ok,outcome,ref,at FROM dispatched WHERE event_id=?",
                               [event_id]).fetchone()
        return dict(zip(("event_id", "lead_id", "phone", "agent", "ok", "outcome", "ref", "at"), row)) if row else None

    def handle(self, ev: Event) -> Dict[str, Any]:
        with self._lock:
            prior = self.seen(ev.event_id)
            if prior:
                return {"outcome": "duplicate", "prior": prior}
            d = ev.data or {}
            lead_id, phone = d.get("lead_id"), d.get("phone") or ev.dnis or ""
            agent = d.get("agent") or ev.agent or self.default_agent
            flow = d.get("flow") or "preview"
            outcome, reasons, ref, ok, msg = "refused", [], None, False, ""
            try:
                if not lead_id or not phone:
                    reasons = ["BAD_REQUEST"]
                elif not agent:
                    reasons = ["NO_AGENT"]
                else:
                    dec = self.svc.precheck(None, int(lead_id), phone=phone, flow=flow)      # the gate again, at dispatch time
                    if not dec["allowed"]:
                        reasons = dec["reasons"] or ["BLOCKED"]
                    elif dec.get("no_gate") and self.require_gate:
                        reasons = ["NO_PREDIAL_GATE"]
                    else:
                        why = self.dialer.agent_ready(agent)
                        if why:
                            reasons = [why]
                        else:
                            lead = self.svc.lead(int(lead_id))
                            res = self.dialer.dial(agent, phone, lead_id=int(lead_id), campaign=lead.get("campaign") or "",
                                                   flow=flow)
                            ok, ref, msg = bool(res["ok"]), res.get("ref"), res.get("message", "")
                            outcome = "dialed" if ok else "dialer_error"
                            if not ok:
                                reasons = [f"DIALER: {msg}"[:200]]
            except Exception as e:                                   # fail closed: nothing was placed
                outcome, reasons = "error", [f"{e.__class__.__name__}: {e}"[:200]]
            self._db.execute("INSERT INTO dispatched VALUES (?,?,?,?,?,?,?,?)",
                             [ev.event_id, lead_id, phone, agent, int(ok), outcome, ref, self.svc.now()])
            self._db.commit()
            self._record(ev, lead_id, phone, agent, flow, outcome, reasons, ref, msg)
            return {"outcome": outcome, "reasons": reasons, "ref": ref, "agent": agent, "phone": phone, "lead_id": lead_id}

    def _record(self, ev, lead_id, phone, agent, flow, outcome, reasons, ref, msg):
        svc = self.svc
        try:
            if lead_id:
                l = svc.store.one("SELECT id, contact_id FROM leads WHERE id=?", [int(lead_id)])
                if l:
                    ok = outcome == "dialed"
                    svc._log(l["id"], l["contact_id"], "dial.dispatched" if ok else "dial.not_dispatched",
                             f"Dialer {self.dialer.name}: call to {agent} placed" if ok else
                             "Dial not placed: " + ", ".join(reasons), agent=agent, actor="crm-c2d",
                             data={"event": ev.event_id, "outcome": outcome, "reasons": reasons, "ref": ref, "flow": flow})
            svc._audit("crm-c2d", "crm.c2d.dispatch" if outcome == "dialed" else "crm.c2d.refused", lead=lead_id, agent=agent,
                       outcome=outcome, reasons=reasons, event=ev.event_id)
            svc._publish(Event(type=RESULT_TYPE, source="crm", direction="outbound", agent=agent, dnis=phone,
                               tenant=ev.tenant, campaign=ev.campaign, contact_id=ev.contact_id, corr=ev.corr,
                               data={"ok": outcome == "dialed", "outcome": outcome, "reasons": reasons, "ref": ref,
                                     "dialer": self.dialer.name, "request_event": ev.event_id, "lead_id": lead_id,
                                     "flow": flow, "message": msg}))
        except Exception:
            log.exception("could not record click-to-dial outcome for %s", ev.event_id)
