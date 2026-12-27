"""The pre-dial gate: one call per dial attempt, from any dialer or flow.

    gate = ComplianceGate(store, rules)
    d = gate.check(DialRequest(phone="3055550123", campaign="COLLECT", purpose="telemarketing", dial_mode="auto"))
    d.allowed, d.reasons, d.next_allowed_at

Every check is evaluated (no short-circuit) and the full result goes to the
append-only evidence log with the rule-pack version and the exact list
versions consulted. ``mode="shadow"`` (sandbox) logs what *would* have been
blocked but lets the dial through, for "guard off" demonstrations.

Reason codes (blocking): INVALID_NUMBER, INTERNAL_DNC, CONSENT_REVOKED,
NATIONAL_DNC, NATIONAL_DNC_MISSING, NATIONAL_DNC_STALE, STATE_DNC,
RISK_LIST, NO_CONSENT, REASSIGNED_NUMBER, OUTSIDE_CALLING_WINDOW,
ATTEMPT_CAP, ABANDON_HOLD. Warnings: ABANDON_WATCH, RND_NO_DATA,
EBR_EXPIRED, CROSS_STATE.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

from ..dnc import is_valid, normalize
from .abandon import AbandonGuard
from .consent import ConsentLedger
from .npa import states_for
from .rnd import MockRnd, RndClient
from .rules import DIAL_MODES, FLOWS, PURPOSES, RulePack
from .store import ComplianceStore, iso, parse_ts, utcnow
from .windows import evaluate as eval_window, next_open

BLOCK_LABELS = {
    "INVALID_NUMBER": "Not a valid US number", "INTERNAL_DNC": "Internal / company DNC",
    "CONSENT_REVOKED": "Consent revoked", "NATIONAL_DNC": "National DNC (no exemption)",
    "NATIONAL_DNC_MISSING": "No national DNC list loaded", "NATIONAL_DNC_STALE": "National DNC list older than 31 days",
    "STATE_DNC": "State DNC (no exemption)", "RISK_LIST": "Internal risk list", "NO_CONSENT": "No consent for this dial type",
    "REASSIGNED_NUMBER": "Reassigned number (RND)", "OUTSIDE_CALLING_WINDOW": "Outside calling window",
    "ATTEMPT_CAP": "State attempt cap reached", "ABANDON_HOLD": "Campaign at 3% abandon ceiling"}


@dataclass
class DialRequest:
    phone: str
    campaign: str = ""
    seller: str = ""
    purpose: str = "telemarketing"
    category: str = ""
    dial_mode: str = "auto"
    flow: str = "outbound"
    lead_state: str = ""
    line_type: str = ""          # wireless | landline | "" (unknown)
    list_id: str = ""
    lead_id: str = ""
    at: Optional[datetime] = None
    caller: str = ""             # which adapter/dialer asked

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "DialRequest":
        known = set(cls.__dataclass_fields__)
        kw = {k: v for k, v in d.items() if k in known and v is not None}
        if "at" in kw and not isinstance(kw["at"], datetime):
            kw["at"] = parse_ts(kw["at"])
        for k in ("phone", "campaign", "list_id", "lead_id"):
            if k in kw:
                kw[k] = str(kw[k])
        return cls(**kw)


@dataclass
class Decision:
    allowed: bool
    would_allow: bool
    reasons: List[str]
    warnings: List[str]
    checks: List[Dict[str, Any]]
    phone: str
    campaign: str
    seller: str
    at: str
    mode: str = "enforce"
    next_allowed_at: Optional[str] = None
    rulepack: str = ""
    id: Optional[int] = None
    hash: str = ""

    def as_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["labels"] = [BLOCK_LABELS.get(r.split(":")[0], r) for r in self.reasons]
        return d


class ComplianceGate:
    def __init__(self, store: ComplianceStore, rules: Optional[RulePack] = None, *, rnd: Optional[RndClient] = None,
                 ledger: Optional[ConsentLedger] = None, abandon: Optional[AbandonGuard] = None,
                 sellers: Optional[Dict[str, str]] = None, mode: str = "enforce", campaign_modes: Optional[Dict[str, str]] = None):
        self.store = store
        self.rules = rules or RulePack()
        self.rnd = rnd or MockRnd(store)
        self.ledger = ledger or ConsentLedger(store, self.rules)
        self.abandon = abandon or AbandonGuard(self.rules)
        self.sellers = dict(sellers or {})
        if mode not in ("enforce", "shadow"):
            raise ValueError("mode: enforce or shadow")
        self.mode = mode
        self.campaign_modes = dict(campaign_modes or {})   # per-campaign sandbox ("shadow")

    def seller_for(self, campaign: str) -> str:
        return self.sellers.get(campaign) or self.sellers.get("*") or "default"

    # ------------------------------------------------------------------ main
    def check(self, req: DialRequest, *, record: bool = True, record_attempt: bool = True) -> Decision:
        at = req.at or utcnow()
        if at.tzinfo is None:
            at = at.astimezone()
        if req.purpose not in PURPOSES:
            raise ValueError(f"purpose must be one of {PURPOSES}")
        if req.dial_mode not in DIAL_MODES:
            raise ValueError(f"dial_mode must be one of {DIAL_MODES}")
        if req.flow not in FLOWS:
            raise ValueError(f"flow must be one of {FLOWS}")
        phone = normalize(req.phone)
        seller = req.seller or self.seller_for(req.campaign)
        tm = req.purpose == "telemarketing"
        checks: List[Dict[str, Any]] = []
        block: List[str] = []
        warn: List[str] = []

        def add(check, result, detail="", **kw):
            checks.append({"check": check, "result": result, "detail": detail, **kw})
            if result == "block":
                block.append(kw.get("code", check.upper()))
            elif result == "warn":
                warn.append(kw.get("code", check.upper()))

        # 1. number
        if not is_valid(phone):
            add("number", "block", f"{req.phone!r} is not a 10-digit NANP number", code="INVALID_NUMBER")
            return self._finish(req, phone, seller, at, checks, block, warn, record, record_attempt, None)
        add("number", "pass", phone)
        states = states_for(phone, req.lead_state)

        # 2. internal DNC (global, seller, campaign scope)
        hits = self.store.internal_dnc(phone, ("*", seller, f"campaign:{req.campaign}"))
        if hits and (tm or any(h["reason"].startswith("revoke:all") for h in hits)):
            add("internal_dnc", "block", "; ".join(f"{h['scope']} since {h['added_at'][:10]} ({h['reason']})" for h in hits),
                code="INTERNAL_DNC")
        else:
            add("internal_dnc", "pass", "not on internal DNC" if not hits else "internal DNC covers telemarketing only")

        # 3. consent ledger
        cs = self.ledger.state(phone, seller, req.purpose, req.category, at=at)
        if cs.revoked:
            add("consent_revocation", "block", f"{cs.revoked['event']} #{cs.revoked['id']} {cs.revoked['purpose']}"
                f"{'/' + cs.revoked['category'] if cs.revoked['category'] else ''} via {cs.revoked['channel']} on "
                f"{cs.revoked['occurred_at'][:10]}", code="CONSENT_REVOKED", ledger_id=cs.revoked["id"])
        else:
            add("consent_revocation", "pass", "no applicable revocation")
        if cs.expired_ebr and not cs.ebr:
            add("ebr", "warn", f"EBR {cs.expired_ebr['consent_type']} expired {cs.expired_ebr['expires'][:10]}", code="EBR_EXPIRED")
        exempt = cs.written or cs.ebr_ok
        exempt_why = ("prior express written consent #%s" % cs.pewc["id"]) if cs.written else \
                     ("EBR #%s until %s" % (cs.ebr["id"], cs.ebr["expires"][:10])) if cs.ebr_ok else ""

        # 4. national DNC (telemarketing only)
        fed = self.store.active_version("federal", "US")
        if not tm:
            add("national_dnc", "skip", "informational call: DNC registry applies to telemarketing")
        elif fed is None:
            add("national_dnc", "block", "no national DNC version loaded; cannot verify", code="NATIONAL_DNC_MISSING")
        else:
            age = (at.date() - parse_ts(fed["as_of"]).date()).days
            maxage = int(self.rules.federal["national_dnc_max_age_days"])
            ver = {"list_version": fed["id"], "as_of": fed["as_of"], "sha256": fed["sha256"][:16]}
            if age > maxage:
                add("national_dnc_freshness", "block", f"national list as of {fed['as_of']} is {age} days old (> {maxage})",
                    code="NATIONAL_DNC_STALE", **ver)
            hit = any(h["kind"] == "federal" for h in self.store.suppression_hits(phone))
            if hit and exempt:
                add("national_dnc", "exempt", f"on national DNC; exempt by {exempt_why}", **ver)
            elif hit:
                add("national_dnc", "block", "on national DNC, no written consent or live EBR", code="NATIONAL_DNC", **ver)
            else:
                add("national_dnc", "pass", f"not on national DNC (version {fed['id']} as of {fed['as_of']})", **ver)

        # 5. state DNC + risk lists
        hits = self.store.suppression_hits(phone)
        for h in hits:
            if h["kind"] == "state" and tm:
                ver = {"list_version": h["id"], "as_of": h["as_of"], "sha256": h["sha256"][:16]}
                if exempt:
                    add("state_dnc", "exempt", f"on {h['scope']} state DNC; exempt by {exempt_why}", **ver)
                else:
                    add("state_dnc", "block", f"on {h['scope']} state DNC", code=f"STATE_DNC:{h['scope']}", **ver)
            elif h["kind"] in ("litigator", "custom"):
                add("risk_list", "block", f"on internal risk list {h['name']}", code="RISK_LIST", list_version=h["id"])
        if tm and not any(c["check"] == "state_dnc" for c in checks):
            loaded = [s for s in states if self.store.active_version("state", s)]
            add("state_dnc", "pass", ("checked " + ", ".join(loaded)) if loaded else "no state DNC list for " + (", ".join(states) or "unknown state"))

        # 6. consent for the dial type
        line = req.line_type or ("wireless" if self.rules.internal.get("treat_unknown_line_as_wireless", True) else "landline")
        needs = req.dial_mode == "prerecorded" or (req.dial_mode == "auto" and line == "wireless")
        if not needs:
            add("consent_for_dial_type", "pass", f"{req.dial_mode} dial to {line}: no robocall consent required")
        elif tm and cs.written:
            add("consent_for_dial_type", "pass", f"prior express written consent #{cs.pewc['id']} ({cs.pewc['channel']}, "
                f"{cs.pewc['occurred_at'][:10]})", ledger_id=cs.pewc["id"])
        elif not tm and cs.any_consent:
            e = cs.pewc or cs.pec
            add("consent_for_dial_type", "pass", f"consent #{e['id']} for informational calls", ledger_id=e["id"])
        else:
            add("consent_for_dial_type", "block", f"{req.dial_mode} {req.purpose} call to {line} needs "
                f"{'prior express written consent' if tm else 'prior express consent'}"
                + (f" ({'; '.join(cs.notes)})" if cs.notes else ""), code="NO_CONSENT")

        # 7. reassigned numbers (only when relying on consent/EBR)
        basis = cs.basis_date() if (cs.any_consent or cs.ebr_ok or cs.written) else None
        if basis:
            res = self._rnd(phone, basis, at)
            if res == "yes":
                add("rnd", "block", f"permanently disconnected since consent date {basis} (mock RND): consent "
                    "belonged to a previous subscriber", code="REASSIGNED_NUMBER", rnd=self.rnd.name)
            elif res == "no_data":
                add("rnd", "warn", f"RND has no data for {phone[:3]}", code="RND_NO_DATA", rnd=self.rnd.name)
            else:
                add("rnd", "pass", f"not disconnected since {basis} ({self.rnd.name})", rnd=self.rnd.name)
        else:
            add("rnd", "skip", "no consent relied on")

        # 8. calling window
        autodialed = req.dial_mode != "manual"
        w = eval_window(self.rules, phone, at, req.lead_state, autodialed=autodialed)
        nxt = None
        if w["ok"]:
            add("calling_window", "pass", f"inside every window ({w['basis']})", zones=w["zones"])
        else:
            b = w["blocking"]
            nx = next_open(self.rules, phone, at, req.lead_state, autodialed=autodialed)
            nxt = iso(nx) if nx else None
            add("calling_window", "block", f"{b['rule']}: {b['why']} (local {b['local']}; {w['basis']})",
                code="OUTSIDE_CALLING_WINDOW", zones=w["zones"], next_open=nxt)
        if len(states) > 1:
            add("cross_state", "warn", f"area code and address states differ ({', '.join(states)}): strictest rules applied",
                code="CROSS_STATE")

        # 9. state attempt caps
        caps = [(c, self.store.attempts_since(phone, at - timedelta(hours=c["hours"])))
                for c in self.rules.attempt_caps(states, autodialed)]
        if caps:
            cap, n = min(caps, key=lambda x: x[0]["max"] - x[1])       # the one with the least room left
            if n >= cap["max"]:
                add("attempt_cap", "block", f"{n} attempts in {cap['hours']} h (max {cap['max']}, {cap['rule']})",
                    code="ATTEMPT_CAP")
            else:
                add("attempt_cap", "pass", f"{n}/{cap['max']} attempts in {cap['hours']} h ({cap['rule']})")

        # 10. abandon guard
        ab = self.abandon.status(req.campaign)
        if req.dial_mode != "manual" and ab["status"] == "HOLD":
            add("abandon_guard", "block", f"campaign {req.campaign} abandon {ab['effective']}% >= {ab['ceiling']}% ceiling: "
                "automated dials held", code="ABANDON_HOLD", drop_pct=ab["effective"])
        elif ab["status"] == "WATCH":
            add("abandon_guard", "warn", f"abandon {ab['effective']}% >= {ab['watch']}% watch level", code="ABANDON_WATCH",
                drop_pct=ab["effective"])
        else:
            add("abandon_guard", "pass", f"abandon {ab['effective'] if ab['effective'] is not None else 'n/a'}% "
                f"({ab['status']})", drop_pct=ab["effective"])
        return self._finish(req, phone, seller, at, checks, block, warn, record, record_attempt, nxt)

    def _rnd(self, phone: str, basis: str, at: datetime) -> str:
        last = self.store.last_rnd_query(phone)
        maxage = int(self.rules.internal.get("rnd_max_age_days", 30))
        if last and last["as_of"] <= basis and parse_ts(last["queried_at"]) >= at - timedelta(days=maxage) \
                and last["result"] in ("no", "no_data"):
            return last["result"]
        res = self.rnd.query(phone, basis)
        self.store.log_rnd_query(phone, basis, res, ref=self.rnd.name, at=at)
        return res

    def _finish(self, req, phone, seller, at, checks, block, warn, record, record_attempt, nxt) -> Decision:
        mode = self.campaign_modes.get(req.campaign, self.mode)
        would = not block
        allowed = would or mode == "shadow"
        d = Decision(allowed=allowed, would_allow=would, reasons=block, warnings=warn, checks=checks, phone=phone,
                     campaign=req.campaign, seller=seller, at=iso(at), mode=mode, next_allowed_at=nxt,
                     rulepack=self.rules.label())
        if record:
            rec = self.store.append_decision({"at": d.at, "phone": phone, "campaign": req.campaign, "list_id": req.list_id,
                                              "lead_id": req.lead_id, "flow": req.flow, "purpose": req.purpose,
                                              "dial_mode": req.dial_mode, "allowed": would, "reasons": block,
                                              "checks": checks, "rulepack": d.rulepack, "mode": mode,
                                              "caller": req.caller})
            d.id, d.hash = rec["id"], rec["hash"]
        if allowed and record_attempt and is_valid(phone):
            self.store.record_attempt(phone, req.campaign, req.purpose, at)
        return d

    def check_many(self, reqs: Sequence[DialRequest], **kw) -> List[Decision]:
        return [self.check(r, **kw) for r in reqs]
