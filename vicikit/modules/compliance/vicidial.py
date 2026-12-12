"""VICIdial hooks: campaign preflight and hopper sweep through the same gate every other dialer uses.

* ``preflight``: is this campaign safe to switch on? (lists fresh, consent seller mapped, abandon headroom, a sample of the
  hopper vs the gate). Read-only.
* ``hopper_sweep``: dry-run every lead in the campaign hopper through the pre-dial gate and report which ones the gate would
  refuse for a *permanent* reason (DNC, revoked, invalid, risk list). Consent gaps (NO_CONSENT, REASSIGNED_NUMBER) and
  time-based refusals (calling window, attempt cap, abandon hold) are reported separately and never auto-marked.
* ``apply_sweep``: set status ``DNCL`` on the permanently-blocked leads so VICIdial stops dialing them. Writes to the dialer, so
  callers (MCP / CLI) wrap it in preview -> confirm and it is audited.
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

from ...compliance.gate import DialRequest
from .service import mask

PERMANENT = {"INVALID_NUMBER", "INTERNAL_DNC", "CONSENT_REVOKED", "NATIONAL_DNC", "STATE_DNC", "RISK_LIST"}
TIMING = {"OUTSIDE_CALLING_WINDOW", "ATTEMPT_CAP", "ABANDON_HOLD"}
CONSENT = {"NO_CONSENT", "REASSIGNED_NUMBER"}      # not dialable *as auto-dial* until consent is captured; never auto-marked
SWEEP_STATUS = "DNCL"


def get_backend(ctx):
    if ctx.backend is not None:
        return ctx.backend
    if ctx.cfg is None:
        raise RuntimeError("no dialer backend: run with -c CONFIG (or inside the dashboard / MCP server)")
    from ...config import make_backend
    ctx.backend = make_backend(ctx.cfg)
    return ctx.backend


def _code(r: str) -> str:
    return r.split(":")[0]


def sweep(svc, backend, campaign: str, *, limit: int = 1000) -> Dict[str, Any]:
    entries = backend.hopper(campaign)[:limit]
    by_perm, by_time, by_consent, bad = Counter(), Counter(), Counter(), []
    for h in entries:
        d = svc.plane.gate.check(DialRequest(phone=h.phone_number, campaign=campaign, list_id=h.list_id or "", lead_id=h.lead_id,
                                             dial_mode="auto", caller="vicidial-sweep"), record=False, record_attempt=False)
        codes = [_code(r) for r in d.reasons]
        perm = [c for c in codes if c in PERMANENT]
        for c in codes:
            (by_perm if c in PERMANENT else by_consent if c in CONSENT else by_time)[c] += 1
        if perm:
            bad.append({"lead_id": h.lead_id, "list_id": h.list_id, "phone": mask(h.phone_number), "reasons": d.reasons})
    return {"campaign": campaign, "hopper": len(entries), "permanent_blocks": len(bad), "by_permanent_reason": dict(by_perm),
            "needs_consent": dict(by_consent), "timing_only": dict(by_time), "would_set_status": SWEEP_STATUS, "leads": bad[:200]}


def apply_sweep(svc, backend, campaign: str, *, actor=None, limit: int = 1000) -> Dict[str, Any]:
    rep = sweep(svc, backend, campaign, limit=limit)
    done, failed = 0, []
    for ld in rep["leads"]:
        r = backend.update_lead(str(ld["lead_id"]), {"status": SWEEP_STATUS})
        if r.ok:
            done += 1
        else:
            failed.append({"lead_id": ld["lead_id"], "error": r.message})
    if actor is not None:
        svc.audit(actor, "hopper_sweep_apply", campaign=campaign, set_status=SWEEP_STATUS, updated=done, failed=len(failed))
    return {"campaign": campaign, "updated": done, "failed": failed, "status": SWEEP_STATUS,
            "note": "leads in the hopper are not removed by the API; VICIdial skips them on the next hopper reload"}


def preflight(svc, backend, campaign: str) -> Dict[str, Any]:
    checks: List[Dict[str, Any]] = []

    def add(name, result, detail=""):
        checks.append({"check": name, "result": result, "detail": detail})

    c = backend.get_campaign(campaign) if hasattr(backend, "get_campaign") else None
    if c is None:
        cs = [x for x in backend.campaigns(campaign) if x.campaign_id == campaign]
        c = cs[0] if cs else None
    if c is None:
        add("campaign", "block", f"campaign {campaign} not found")
        return {"campaign": campaign, "ready": False, "checks": checks}
    add("campaign", "pass", f"{c.campaign_name or c.campaign_id}: {'active' if c.is_active else 'paused'}, {c.dial_method or '?'} "
                            f"level {c.dial_level}")
    fresh = [v for v in svc.list_freshness() if v["kind"] == "federal"]
    if not fresh:
        add("national_dnc", "block", "no national DNC list loaded; every auto-dial would be refused (NATIONAL_DNC_MISSING)")
    elif fresh[0]["stale"]:
        add("national_dnc", "block", f"national DNC is {fresh[0]['age_days']} days old (max 31)")
    else:
        add("national_dnc", "pass", f"as of {fresh[0]['as_of']} ({fresh[0]['age_days']} d), {fresh[0]['count']:,} numbers")
    seller = svc.plane.gate.sellers.get(campaign)
    add("seller", "pass" if seller else "warn",
        f"consent is evaluated for '{seller}'" if seller else f"no seller mapped for {campaign}: consent is checked against 'default'")
    ab = svc.plane.abandon.status(campaign)
    method = (c.dial_method or "").upper()
    auto = method not in ("MANUAL", "")
    if ab["status"] == "HOLD":
        add("abandon_guard", "block", f"abandon {ab['effective']}% is at/over the {ab['ceiling']}% ceiling")
    elif ab["status"] == "WATCH":
        add("abandon_guard", "warn", f"abandon {ab['effective']}% is above the {ab['watch']}% watch line")
    elif ab["status"] == "UNKNOWN" and auto:
        add("abandon_guard", "warn", "no abandon data yet for an auto-dial campaign: pace conservatively until 100+ live calls")
    else:
        add("abandon_guard", "pass", f"abandon {ab['effective']}% (ceiling {ab['ceiling']}%)" if ab["effective"] is not None else "manual/preview")
    if svc.plane.gate.campaign_modes.get(campaign, svc.plane.gate.mode) == "shadow":
        add("mode", "warn", "campaign is in SHADOW mode: violations are logged but calls are not blocked")
    else:
        add("mode", "pass", "enforce")
    try:
        sw = sweep(svc, backend, campaign, limit=200)
        pct = 100.0 * sw["permanent_blocks"] / sw["hopper"] if sw["hopper"] else 0.0
        add("hopper_sample", "block" if pct >= 5 else "warn" if sw["permanent_blocks"] else "pass",
            f"{sw['permanent_blocks']} of {sw['hopper']} sampled hopper leads are permanently blocked ({pct:.1f}%)"
            + (f": {sw['by_permanent_reason']}" if sw["permanent_blocks"] else ""))
    except Exception as e:  # pragma: no cover - dialer unreachable
        add("hopper_sample", "warn", f"could not read the hopper: {e}")
    ready = not any(x["result"] == "block" for x in checks)
    return {"campaign": campaign, "ready": ready, "checks": checks}
