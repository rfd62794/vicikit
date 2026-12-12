"""MCP tools (exposed as ``crm_<name>``). Writes are refused unless the MCP server allows writes for an admin client;
dialing is two-step (``dial_preview`` -> ``dial_confirm`` with the returned token) and always passes the predial gate."""
from __future__ import annotations

import secrets
import time
from typing import Any, Dict, List, Optional

from ...platform import ToolSpec
from .service import CrmError

_PLANS: Dict[str, Dict[str, Any]] = {}
PLAN_TTL = 600


def _lead_brief(svc, l: Dict[str, Any]) -> Dict[str, Any]:
    c = l["contact"]
    return {"id": l["id"], "name": c["name"], "phones": [p["phone"] for p in c["phones"]], "state": c.get("state"),
            "industry": l["industry"], "campaign": l.get("campaign"), "status": l["status"], "stage": l["stage"],
            "disposition": l.get("disposition"), "category": l.get("category"), "owner": l.get("owner"),
            "score": l.get("score"), "value": l.get("value"), "attempts": l.get("attempts"),
            "dnc": bool(l.get("dnc")), "next_action": svc.fmt_ts(l.get("next_action_at"))}


def tools(ctx) -> List[ToolSpec]:
    def svc():
        return ctx.extensions["crm"]

    def parse_when(v: str) -> float:
        """'2026-12-03 14:30' (platform time zone), an ISO time, or '+90m' / '+2h' / '+1d' from now."""
        from datetime import datetime
        s = v.strip()
        if s.startswith("+"):
            n, u = float(s[1:-1]), s[-1]
            return svc().now() + n * {"m": 60, "h": 3600, "d": 86400}[u]
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return (dt.replace(tzinfo=svc().tz) if dt.tzinfo is None else dt).timestamp()

    def industries(actor) -> dict:
        return {"industries": svc().industries(), "from_industries_module": svc().health()["industries_module"]}

    def stats(actor, industry: Optional[str] = None) -> dict:
        return svc().stats(actor, industry)

    def search_leads(actor, q: Optional[str] = None, status: Optional[str] = None, industry: Optional[str] = None,
                     stage: Optional[str] = None, owner: Optional[str] = None, limit: int = 20) -> dict:
        r = svc().list_leads(actor, q=q, status=status, industry=industry, stage=stage, owner=owner,
                             limit=min(limit, 100))
        return {"total": r["total"], "leads": [{k: x.get(k) for k in ("id", "name", "phone", "industry", "status",
                                                                      "stage", "disposition", "owner", "score",
                                                                      "attempts", "next")} for x in r["leads"]]}

    def get_lead(actor, lead_id: int) -> dict:
        s = svc()
        l = s.lead(lead_id, actor=actor)
        return {**_lead_brief(s, l), "contact": {k: l["contact"].get(k) for k in ("id", "name", "email", "city", "tz",
                                                                                   "account")},
                "pipeline": l["pipeline_def"]["stages"], "fields": l.get("fields"),
                "open_callbacks": l["open_callbacks"], "consent": l.get("consent_type")}

    def timeline(actor, lead_id: int, limit: int = 30) -> dict:
        s = svc()
        return {"timeline": s.timeline(lead_id=lead_id, limit=min(limit, 200), actor=actor),
                "calls": s.call_history(lead_id, actor=actor)}

    def screenpop(actor, phone: Optional[str] = None, call_id: Optional[str] = None, lead_id: Optional[int] = None,
                  agent: Optional[str] = None) -> dict:
        return svc().screenpop(phone=phone, call_id=call_id, lead_id=lead_id, agent=agent, actor=actor, record=False)

    def pipeline_board(actor, industry: str) -> dict:
        b = svc().board(industry, actor)
        return {"industry": industry, "stages": [{"stage": c["stage"], "n": c["n"], "value": c["value"]}
                                                 for c in b["columns"]], "closed": b["closed"]}

    def list_callbacks(actor, owner: Optional[str] = None, status: str = "pending", due_now: bool = False,
                       limit: int = 50) -> dict:
        s = svc()
        return {"callbacks": s.callbacks(actor, owner=owner, status=status, due_before=s.now() if due_now else None,
                                         limit=min(limit, 200))}

    def next_leads(actor, industry: Optional[str] = None, owner: Optional[str] = None, limit: int = 10) -> dict:
        return {"leads": svc().next_leads(actor, industry=industry, owner=owner, limit=min(limit, 50))}

    def dispositions(actor, industry: Optional[str] = None) -> dict:
        return {"dispositions": svc().dispositions(industry)}

    def precheck_dial(actor, lead_id: int, phone: Optional[str] = None) -> dict:
        """Ask the compliance predial gate (read-only: nothing is dialed)."""
        return svc().precheck(actor, lead_id, phone=phone)

    # ---- writes
    def create_lead(actor, first_name: str, last_name: str, phone: str, industry: str = "generic",
                    campaign: Optional[str] = None, state: Optional[str] = None, email: Optional[str] = None,
                    source: str = "mcp", direction: str = "outbound") -> dict:
        l = svc().create_lead(actor, industry=industry, campaign=campaign, source=source, direction=direction,
                              contact=dict(first_name=first_name, last_name=last_name, phones=[phone], state=state,
                                           email=email))
        return _lead_brief(svc(), l)

    def disposition(actor, lead_id: int, code: str, note: Optional[str] = None, callback_at: Optional[str] = None,
                    value: Optional[float] = None) -> dict:
        s = svc()
        l = s.disposition(actor, lead_id, code, note=note, callback_at=parse_when(callback_at) if callback_at else None,
                          value=value)
        return _lead_brief(s, l)

    def add_note(actor, lead_id: int, text: str) -> dict:
        return svc().add_note(actor, lead_id, text)

    def schedule_callback(actor, lead_id: int, when: str, owner: Optional[str] = None, personal: bool = False,
                          note: Optional[str] = None) -> dict:
        return svc().schedule_callback(actor, lead_id, parse_when(when), owner=owner, personal=personal, note=note)

    def move_stage(actor, lead_id: int, stage: str, reason: str = "mcp") -> dict:
        return _lead_brief(svc(), svc().move_stage(actor, lead_id, stage, reason))

    def assign(actor, lead_ids: List[int], owner: Optional[str] = None) -> dict:
        return {"assigned": svc().assign(actor, lead_ids, owner), "owner": owner}

    def seed_synthetic(actor, industry: str, n: int = 100) -> dict:
        """Load fake leads for an industry (synthetic 555-01xx data only)."""
        return svc().seed_synthetic(actor, industry, min(n, 5000))

    def dial_preview(actor, lead_id: int, phone: Optional[str] = None, agent: Optional[str] = None) -> dict:
        """Step 1: run the predial gate and return a token. Nothing is dialed."""
        s = svc()
        dec = s.precheck(actor, lead_id, phone=phone)
        out = {"lead_id": lead_id, "allowed": dec["allowed"], "reasons": dec["reasons"], "no_gate": dec.get("no_gate", False)}
        if dec["allowed"]:
            tok = secrets.token_hex(8)
            _PLANS[tok] = {"lead_id": lead_id, "phone": phone, "agent": agent, "actor": actor.label(),
                           "exp": time.time() + PLAN_TTL}
            out.update(token=tok, expires_in_sec=PLAN_TTL,
                       note="call crm_dial_confirm with this token to release the dial (re-checked at confirm)")
        return out

    def dial_confirm(actor, token: str) -> dict:
        """Step 2: re-run the gate and release the dial request (publishes crm.click_to_dial)."""
        p = _PLANS.pop(token, None)
        if not p or p["exp"] < time.time():
            raise CrmError("unknown or expired dial token")
        if p["actor"] != actor.label():
            raise CrmError("this token belongs to another client")
        return svc().click_to_dial(actor, p["lead_id"], agent=p["agent"], phone=p["phone"])

    return [
        ToolSpec("industries", industries, "List industry presets (pipelines, ruleset) and lead counts."),
        ToolSpec("stats", stats, "CRM KPIs: leads by status, win/contact rate, speed-to-lead, callbacks due, blocked dials."),
        ToolSpec("search_leads", search_leads, "Search leads by name/phone/status/industry/stage/owner."),
        ToolSpec("get_lead", get_lead, "One lead with contact, pipeline, open callbacks."),
        ToolSpec("timeline", timeline, "Lead history: notes, dispositions, stage moves and every call event; plus per-call summary."),
        ToolSpec("screenpop", screenpop, "What an agent would see for a caller (match by phone, call_id or lead_id); does not log a pop."),
        ToolSpec("pipeline_board", pipeline_board, "Stage counts and value for one industry pipeline."),
        ToolSpec("list_callbacks", list_callbacks, "Scheduled callbacks (status pending/done/missed/canceled/all)."),
        ToolSpec("next_leads", next_leads, "Work queue: open, not-DNC leads due now, best score first."),
        ToolSpec("dispositions", dispositions, "Valid dispositions (code, name, category) for an industry."),
        ToolSpec("precheck_dial", precheck_dial, "Run the compliance predial gate for a lead (read-only, dials nothing)."),
        ToolSpec("create_lead", create_lead, "Create a contact + lead.", write=True),
        ToolSpec("disposition", disposition, "Set a disposition (moves stage; DNC raises a revocation; callbacks scheduled).", write=True),
        ToolSpec("add_note", add_note, "Add a note to a lead's history.", write=True),
        ToolSpec("schedule_callback", schedule_callback, "Schedule a callback ('2026-12-03 14:30' local, or '+2h').", write=True),
        ToolSpec("move_stage", move_stage, "Move a lead to a pipeline stage.", write=True),
        ToolSpec("assign", assign, "Assign leads to an owner (agent id).", write=True),
        ToolSpec("seed_synthetic", seed_synthetic, "Load synthetic leads for an industry.", write=True),
        ToolSpec("dial_preview", dial_preview, "Step 1 of click-to-dial: predial gate decision + confirmation token.", write=True),
        ToolSpec("dial_confirm", dial_confirm, "Step 2 of click-to-dial: release the dial request with the token.", write=True),
    ]
