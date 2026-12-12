"""MCP tools (exposed as ``compliance_<name>``). Writes follow propose -> confirm and are audited."""
from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any, Dict, List, Optional

from ...platform.manifest import ToolSpec
from ...core.actor import ALL
from .service import get_service, in_campaign_scope, mask

CONFIRM_TTL = 300


def _token(secret: str, *parts) -> str:
    return hmac.new(secret.encode(), "|".join(map(str, parts)).encode(), hashlib.sha256).hexdigest()[:20]


def tools(ctx) -> List[ToolSpec]:
    svc = lambda: get_service(ctx)       # noqa: E731
    secret = hashlib.sha256(str(ctx.state_dir).encode() + b"compliance-confirm").hexdigest()

    def scope_ok(actor, campaign: Optional[str]) -> None:
        if campaign and not actor.can_campaign(campaign):
            raise PermissionError(f"campaign {campaign} is outside your scope")

    def require_campaign(actor, campaign: Optional[str]) -> None:
        """For writes and unfiltered reads: an empty campaign means all of them."""
        if not in_campaign_scope(actor, campaign):
            raise PermissionError(f"campaign {campaign} is outside your scope" if campaign
                                  else "name a campaign: your scope does not cover all of them")

    def require_seller(actor, seller: str) -> None:
        if not svc().in_seller_scope(actor, seller):
            raise PermissionError(f"scope {seller!r} is outside yours: name the seller of one of your campaigns")

    def status(actor) -> Dict[str, Any]:
        o = svc().overview()
        ab = [a for a in o["abandon"] if actor.can_campaign(a["campaign"])]
        return {"rulepack": o["rulepack"], "mode": o["mode"], "chains_ok": o["chains"]["ok"], "counts": o["counts"],
                "last24h": {k: o["last24h"][k] for k in ("decisions", "allowed", "blocked", "blocked_pct", "shadow_would_block")},
                "top_block_reasons": o["last24h"]["reasons"][:5], "lists": [
                    {"kind": v["kind"], "scope": v["scope"], "as_of": v["as_of"], "age_days": v["age_days"], "stale": v["stale"],
                     "count": v["count"]} for v in o["freshness"]],
                "abandon": [{k: a.get(k) for k in ("campaign", "status", "effective", "ceiling", "headroom_pct")} for a in ab],
                "revocations": o["revocations"], "gates": o["gates"], "lab_only": True, "not_legal_advice": True}

    def check_number(actor, phone: str, campaign: str = "", purpose: str = "telemarketing", dial_mode: str = "auto",
                     lead_state: str = "", line_type: str = "", category: str = "", flow: str = "outbound") -> Dict[str, Any]:
        """Dry-run the pre-dial gate for one number: allowed?, reason codes, every check, next time it could be called.
        Nothing is recorded and nothing is dialed."""
        scope_ok(actor, campaign)
        r = svc().check(phone, dry_run=True, campaign=campaign, purpose=purpose, dial_mode=dial_mode, lead_state=lead_state,
                        line_type=line_type, category=category, flow=flow, caller=actor.label())
        r["phone"] = mask(phone)
        return r

    def decisions(actor, campaign: str = "", since: str = "", until: str = "", blocked_only: bool = False,
                  limit: int = 50) -> Dict[str, Any]:
        """Recent gate decisions (evidence log), newest first, with rule-pack version and hash."""
        scope_ok(actor, campaign or None)
        rows = svc().store.decisions(since=since or None, until=until or None, campaign=campaign or None,
                                     campaigns=None if ALL in actor.campaigns else actor.campaigns,
                                     limit=max(1, min(limit, 500)) * (4 if blocked_only else 1))
        if blocked_only:
            rows = [r for r in rows if not r["allowed"]]
        rows = rows[:max(1, min(limit, 500))]
        return {"count": len(rows), "decisions": [{k: (mask(r[k]) if k == "phone" else r[k]) for k in
                                                   ("id", "at", "phone", "campaign", "flow", "purpose", "dial_mode", "allowed",
                                                    "reasons", "mode", "rulepack", "hash")} for r in rows]}

    def report(actor, since: str = "", until: str = "", campaign: str = "") -> Dict[str, Any]:
        """Decision counts by reason, campaign and day."""
        require_campaign(actor, campaign)
        return svc().report(since or None, until or None, campaign or None)

    def consent_state(actor, phone: str, seller: str = "", purpose: str = "telemarketing", category: str = "") -> Dict[str, Any]:
        """Consent / revocation state for a number plus its ledger history."""
        s = svc()
        seller = seller or s.plane.gate.seller_for("")
        st = s.plane.ledger.state(phone, seller, purpose, category)
        ev = s.store.consent_events(phone=phone, seller=None, limit=50)
        return {"phone": mask(phone), "seller": seller, "state": st.summary(), "ledger": [
            {k: e[k] for k in ("id", "seller", "event", "consent_type", "purpose", "category", "channel", "occurred_at", "recorded_at")}
            for e in ev]}

    def lists(actor) -> Dict[str, Any]:
        """Active suppression list versions (federal / state / risk / custom) with freshness and counts."""
        return {"active": svc().list_freshness(), "history": svc().store.list_versions()[:30],
                "internal_dnc": svc().store.counts().get("internal_dnc")}

    def abandon(actor, campaign: str = "") -> Dict[str, Any]:
        """3% abandon guard status per campaign (OK / WATCH / HOLD), headroom and what the pacer would do."""
        rows = [a for a in svc().abandon_table([campaign] if campaign else None) if actor.can_campaign(a["campaign"])]
        return {"ceiling_pct": svc().plane.rules.abandon_ceiling, "campaigns": rows}

    def verify(actor) -> Dict[str, Any]:
        """Re-verify the hash chains of the decision evidence log and the consent ledger."""
        return svc().chains()

    def rules(actor, state: str = "") -> Dict[str, Any]:
        """The active rule pack (federal, state, internal) with sources. Lab summaries; verify with counsel."""
        r = svc().plane.rules.as_dict()
        if state:
            r = {"label": svc().plane.rules.label(), "federal": r.get("federal"), "state": (r.get("states") or {}).get(state.upper())}
        return r

    def scrub_list(actor, source: str, campaign: str, purpose: str = "telemarketing", dial_mode: str = "auto") -> Dict[str, Any]:
        """Scrub a lead CSV (path on the box) against every list, consent and window rule. Read-only on the source file;
        records a scrub run in the evidence store. Returns counts, not the rows."""
        require_campaign(actor, campaign)
        res = svc().scrub(source, campaign=campaign, purpose=purpose, dial_mode=dial_mode, actor=actor)
        return {k: v for k, v in res.items() if k not in ("clean_rows", "removed_rows")}

    def audit_pack(actor, since: str = "", until: str = "", campaign: str = "", mask_numbers: bool = True) -> Dict[str, Any]:
        """Build an audit pack (decisions, consent ledger, list versions, rule pack, chain proof, manifest) as a zip on the box."""
        require_campaign(actor, campaign)
        m = svc().audit_pack(since=since or None, until=until or None, campaign=campaign or None, mask_numbers=mask_numbers,
                             actor=actor.label())
        svc().audit(actor, "audit_pack", pack=m["pack"], zip=m["zip"])
        return {k: m[k] for k in ("pack", "zip", "zip_sha256", "counts", "chains", "numbers_masked", "rulepack")}

    def record_revocation(actor, phone: str, seller: str = "", purpose: str = "telemarketing", category: str = "",
                          channel: str = "agent", evidence: str = "", confirm: str = "") -> Dict[str, Any]:
        """Record a consent revocation (FCC 26-67) or DNC request. Two steps: call without ``confirm`` for a preview and a
        token, then call again with the token. Takes effect in the gate immediately; appended to the hash-chained ledger."""
        s = svc()
        seller = seller or s.plane.gate.seller_for("")
        require_seller(actor, seller)
        tok = _token(secret, actor.name, phone, seller, purpose, category, int(time.time() // CONFIRM_TTL))
        if confirm != tok:
            pre = s.plane.ledger.state(phone, seller, purpose, category).summary()
            return {"preview": True, "phone": mask(phone), "seller": seller, "purpose": purpose, "category": category,
                    "current_state": pre, "effect": "future calls to this number for this seller/purpose are blocked immediately",
                    "confirm_token": tok, "valid_seconds": CONFIRM_TTL}
        rec = s.consent(phone, event="revoke", seller=seller, purpose=purpose, category=category, channel=channel,
                        evidence=evidence, actor=actor.label())
        s.audit(actor, "revoke", phone=mask(phone), seller=seller, purpose=purpose, ledger_id=rec["id"])
        return {"recorded": True, "ledger_id": rec["id"], "hash": rec["hash"][:16], "phone": mask(phone)}

    def add_internal_dnc(actor, phone: str, scope: str = "*", reason: str = "request", confirm: str = "") -> Dict[str, Any]:
        """Add a number to the internal (company) DNC list. Two steps with a confirm token."""
        s = svc()
        require_seller(actor, scope)
        tok = _token(secret, actor.name, "dnc", phone, scope, int(time.time() // CONFIRM_TTL))
        if confirm != tok:
            return {"preview": True, "phone": mask(phone), "scope": scope, "confirm_token": tok, "valid_seconds": CONFIRM_TTL}
        s.store.add_internal_dnc(phone, scope=scope, reason=reason, source=f"mcp:{actor.name}")
        s.audit(actor, "internal_dnc", phone=mask(phone), scope=scope)
        return {"added": True, "phone": mask(phone), "scope": scope}

    def _backend():
        from .vicidial import get_backend
        return get_backend(ctx)

    def preflight(actor, campaign: str) -> Dict[str, Any]:
        """Is this VICIdial campaign safe to run? Lists fresh, consent seller mapped, abandon headroom, hopper sample vs the gate. Read-only."""
        scope_ok(actor, campaign)
        from .vicidial import preflight as pf
        return pf(svc(), _backend(), campaign)

    def hopper_sweep(actor, campaign: str, limit: int = 1000) -> Dict[str, Any]:
        """Dry-run the campaign hopper through the pre-dial gate: which leads are permanently blocked (DNC, revoked, invalid)? Read-only."""
        scope_ok(actor, campaign)
        from .vicidial import sweep
        return sweep(svc(), _backend(), campaign, limit=max(1, min(limit, 5000)))

    def hopper_apply(actor, campaign: str, confirm: str = "") -> Dict[str, Any]:
        """Set status DNCL on the permanently-blocked hopper leads of a campaign (writes to VICIdial). Preview first, then confirm."""
        require_campaign(actor, campaign)
        from .vicidial import apply_sweep, sweep
        rep = sweep(svc(), _backend(), campaign)
        tok = _token(secret, actor.name, "sweep", campaign, rep["permanent_blocks"], int(time.time() // CONFIRM_TTL))
        if confirm != tok:
            return {"preview": True, "campaign": campaign, "would_update": rep["permanent_blocks"], "by_reason": rep["by_permanent_reason"],
                    "examples": rep["leads"][:5], "confirm_token": tok, "valid_seconds": CONFIRM_TTL}
        return apply_sweep(svc(), _backend(), campaign, actor=actor)

    return [
        ToolSpec("preflight", preflight, "Campaign preflight: is it safe to dial? (lists, seller, abandon headroom, hopper sample)"),
        ToolSpec("hopper_sweep", hopper_sweep, "Dry-run a campaign hopper through the compliance gate (read-only)."),
        ToolSpec("hopper_apply", hopper_apply, "Mark permanently-blocked hopper leads DNCL in VICIdial (preview then confirm).",
                 write=True, destructive=True),
        ToolSpec("status", status, "Compliance overview: rule pack, list freshness, 24h decisions, abandon status, chain integrity."),
        ToolSpec("check_number", check_number, "Dry-run the pre-dial gate for one number (allowed? reasons, all checks, next allowed time)."),
        ToolSpec("decisions", decisions, "Recent pre-dial gate decisions from the hash-chained evidence log."),
        ToolSpec("report", report, "Decision counts by reason, campaign and day."),
        ToolSpec("consent_state", consent_state, "Consent/revocation state and ledger history for a number."),
        ToolSpec("lists", lists, "Active suppression list versions with freshness (31-day national DNC rule)."),
        ToolSpec("abandon", abandon, "3% abandon guard status per campaign with pacing advice."),
        ToolSpec("verify", verify, "Verify the evidence-log and consent-ledger hash chains."),
        ToolSpec("rules", rules, "Active rule pack with sources (lab summaries, verify with counsel)."),
        ToolSpec("scrub_list", scrub_list, "Scrub a lead CSV against all compliance rules and record the run.", write=True),
        ToolSpec("audit_pack", audit_pack, "Build an audit pack zip with manifest and chain proof.", write=True),
        ToolSpec("record_revocation", record_revocation, "Record a consent revocation / DNC request (preview then confirm).",
                 write=True, destructive=True),
        ToolSpec("add_internal_dnc", add_internal_dnc, "Add a number to the internal DNC list (preview then confirm).",
                 write=True, destructive=True),
    ]
