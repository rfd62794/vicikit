"""ComplianceService: the module's runtime. One per PlatformContext (``ctx.extensions['compliance']``).

* builds the CompliancePlane (store, rule pack, ledger, gate, abandon guard)
* registers the bus gates ``predial`` / ``preroute`` / ``prerecord`` / ``export``
* ``sync_events()`` consumes call.* events from the durable bus (other processes publish them) to
  - feed the abandon guard (answered vs abandoned per campaign/hour),
  - turn inbound callback requests into EBR-inquiry consent,
  - turn DNC/revoke dispositions into internal-DNC + ledger entries
* read models for the dashboard / MCP / CLI (overview, report, audit pack)
"""
from __future__ import annotations

import csv
import hashlib
import json
import logging
import shutil
import threading
import time
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ...compliance import CompliancePlane, DialRequest
from ...compliance.npa import states_for
from ...compliance.rules import RULEPACK_VERSION
from ...compliance.store import iso, parse_ts, utcnow
from ...core.actor import ALL
from ...dnc import is_valid, normalize
from ...platform.bus import Decision as BusDecision
from ...platform.events import Event

log = logging.getLogger(__name__)

# States that require all-party consent to record a call (lab summary; every entry needs counsel review).
ALL_PARTY_STATES = ["CA", "CT", "DE", "FL", "IL", "MD", "MA", "MI", "MT", "NV", "NH", "OR", "PA", "WA"]
# Codes that mean the person asked.
DEFAULT_DNC_DISPOSITIONS = ["DNC", "REVOKE", "STOP"]
# Codes VICIdial sets when a number matches its own do-not-call list, or one campaign's. The number is blocked, but
# nobody asked for anything on the call, so the consent ledger gets no request.
LIST_MATCH_DISPOSITIONS = {"DNCL": "*", "DNCC": "campaign"}
COUNT_DDL = """CREATE TABLE IF NOT EXISTS call_counts (hour TEXT NOT NULL, campaign TEXT NOT NULL,
  answered INTEGER NOT NULL DEFAULT 0, abandoned INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (hour, campaign))"""


def mask(phone: str) -> str:
    p = normalize(phone)
    return f"{p[:3]}***{p[-4:]}" if len(p) == 10 else phone


def all_campaigns(actor) -> bool:
    return ALL in actor.campaigns


def in_campaign_scope(actor, campaign: Optional[str]) -> bool:
    """May ``actor`` act on ``campaign``? No campaign means "every campaign", which needs full campaign scope."""
    return all_campaigns(actor) or (bool(campaign) and actor.can_campaign(campaign))


class ComplianceService:
    def __init__(self, ctx):
        self.ctx = ctx
        cfg = ctx.module_config("compliance")
        self.cfg = cfg
        self.plane = CompliancePlane(str(ctx.module_state("compliance")), {
            k: cfg[k] for k in ("sellers", "mode", "campaign_modes", "rules", "db") if cfg.get(k) is not None})
        self.store = self.plane.store
        with self.store.tx() as db:
            db.execute(COUNT_DDL)
        self.plane.abandon.provider = self._abandon_provider
        self.plane.abandon.refresh = self.sync_events
        self.plane.abandon.ttl = float(cfg.get("abandon_ttl_sec", 2.0))
        self.dnc_dispositions = {d.upper() for d in cfg.get("dnc_dispositions", DEFAULT_DNC_DISPOSITIONS)}
        self.all_party = set(cfg.get("all_party_states", ALL_PARTY_STATES))
        self._sync_lock = threading.Lock()
        self._last_sync = 0.0
        self.packs_dir = ctx.module_state("compliance") / "audit-packs"
        self.register_gates()

    # ------------------------------------------------------------------ scope
    def in_seller_scope(self, actor, seller: str) -> bool:
        """May ``actor`` write consent / internal-DNC entries under ``seller``? ``*`` covers everyone, so it needs
        full campaign scope; otherwise the seller must be that of one of the actor's campaigns."""
        return all_campaigns(actor) or (seller != ALL and seller in {self.plane.gate.seller_for(c) for c in actor.campaigns})

    def pack_allowed(self, actor, name: str) -> bool:
        """May ``actor`` download the built audit pack ``name``? Decided by the manifest inside the zip itself."""
        if all_campaigns(actor):
            return True
        try:
            with zipfile.ZipFile(self.packs_dir / f"{name}.zip") as z:
                campaign = json.loads(z.read("manifest.json"))["filters"]["campaign"]
        except (OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile):
            return False
        return in_campaign_scope(actor, campaign)

    # ------------------------------------------------------------------ gates
    def register_gates(self) -> None:
        bus = self.ctx.bus
        bus.register_gate("predial", self.gate_predial, name="compliance")
        bus.register_gate("preroute", self.gate_preroute, name="compliance")
        bus.register_gate("prerecord", self.gate_prerecord, name="compliance")
        bus.register_gate("export", self.gate_export, name="compliance")

    def gate_predial(self, p: Dict[str, Any]) -> BusDecision:
        self.sync_events()
        dry = bool(p.get("dry_run"))
        q = {k: v for k, v in p.items() if k not in ("direction", "dry_run", "tz", "detail")}
        q.setdefault("caller", "bus")
        d = self.plane.gate.check(DialRequest.from_dict(q), record=not dry, record_attempt=not dry)
        shadow = [f"SHADOW:{r}" for r in d.reasons] if (d.allowed and not d.would_allow) else []
        c = {"decision_id": d.id, "hash": d.hash, "would_allow": d.would_allow, "warnings": d.warnings,
             "next_allowed_at": d.next_allowed_at, "rulepack": d.rulepack, "mode": d.mode, "dry_run": dry}
        if p.get("detail"):      # full check table only when asked (keeps the shared event log small)
            c.update(checks=d.checks, labels=d.as_dict()["labels"], phone=d.phone, seller=d.seller, at=d.at)
        return BusDecision(d.allowed, ([] if d.allowed else d.reasons) + shadow, data={"compliance": c})

    def gate_preroute(self, p: Dict[str, Any]) -> BusDecision:
        """Inbound: deny only blocked ANIs (custom list scope ``blocked_ani``); always return flags so the IVR, the
        agent desktop and the CRM can adapt (never offer a callback or upsell to a number on the DNC)."""
        ani = normalize(p.get("ani") or p.get("phone") or "")
        reasons, data = [], {}
        if is_valid(ani):
            blocked = self.store.query(
                "SELECT 1 FROM suppression s JOIN list_versions v ON v.id=s.version_id "
                "WHERE v.active=1 AND v.kind='custom' AND v.scope='blocked_ani' AND s.phone=?", (ani,))
            if blocked:
                reasons.append("BLOCKED_ANI")
            campaign = p.get("campaign") or p.get("queue") or ""
            seller = self.plane.gate.seller_for(campaign)
            cb = self.plane.gate.check(DialRequest(phone=ani, campaign=campaign, purpose="informational",
                                                   category="callback", dial_mode="manual", flow="inbound_callback",
                                                   caller="preroute"), record=False, record_attempt=False)
            data = {"compliance": {"on_internal_dnc": bool(self.store.internal_dnc(ani, ("*", seller, f"campaign:{campaign}"))),
                                   "callback_ok": cb.allowed, "callback_blocked_by": cb.reasons}}
        return BusDecision(not reasons, reasons, data=data)

    def gate_prerecord(self, p: Dict[str, Any]) -> BusDecision:
        phone = normalize(p.get("phone") or p.get("ani") or p.get("dnis") or "")
        states = [s for s in states_for(phone, p.get("lead_state") or p.get("state")) if s]
        allp = [s for s in states if s in self.all_party]
        ok = bool(p.get("announced") or p.get("consent"))
        reasons = [] if (not allp or ok) else [f"RECORDING_CONSENT:{s}" for s in allp]
        return BusDecision(not reasons, reasons, data={"compliance": {"states": states, "all_party_states": allp,
                                                                      "announcement_required": bool(allp)}})

    def gate_export(self, p: Dict[str, Any]) -> BusDecision:
        phones = [normalize(x) for x in (p.get("phones") or [])]
        bad = []
        scopes = ("*", f"campaign:{p.get('campaign') or ''}", *set(self.plane.gate.sellers.values()))
        for ph in phones:
            if self.store.internal_dnc(ph, scopes):
                bad.append(ph)
        return BusDecision(not bad, [f"EXPORT_SUPPRESSED:{len(bad)}"] if bad else [],
                           data={"compliance": {"checked": len(phones), "suppressed": len(bad),
                                                "examples": [mask(x) for x in bad[:3]]}})

    # ------------------------------------------------------------- bus events
    def sync_events(self, force: bool = False) -> Dict[str, int]:
        """Pull new call events from the durable bus. Cheap when idle; throttled to once per 0.25 s."""
        now = time.monotonic()
        if not force and now - self._last_sync < 0.25:
            return {}
        if not self._sync_lock.acquire(blocking=False):
            return {}
        n = {"answered": 0, "abandoned": 0, "callbacks": 0, "dnc": 0}
        try:
            self._last_sync = now
            for e in self.ctx.bus.consume("compliance", types=["call.answered", "call.abandoned",
                                                                "call.callback.requested", "call.dispositioned"]):
                try:
                    self._on_event(e, n)
                except Exception:  # pragma: no cover - one bad event must not stall the consumer
                    log.exception("compliance event %s failed", e.event_id)
        finally:
            self._sync_lock.release()
        return n

    def _on_event(self, e: Event, n: Dict[str, int]) -> None:
        camp = e.campaign or e.queue or ""
        if e.type in ("call.answered", "call.abandoned") and e.direction != "inbound" and camp:
            hour = datetime.fromtimestamp(e.ts, timezone.utc).strftime("%Y-%m-%dT%H")
            col = "answered" if e.type == "call.answered" else "abandoned"
            self.plane.abandon.invalidate(camp)
            with self.store.tx() as db:
                db.execute(f"INSERT INTO call_counts(hour, campaign, {col}) VALUES (?,?,1) "
                           f"ON CONFLICT(hour, campaign) DO UPDATE SET {col}={col}+1", (hour, camp))
            n[col] += 1
        elif e.type == "call.callback.requested":
            phone = normalize((e.data or {}).get("callback_number") or e.ani or "")
            if is_valid(phone):
                seller = self.plane.gate.seller_for(camp)
                if not self.store.internal_dnc(phone, ("*", seller)):
                    self.consent(phone, event="grant", seller=seller, consent_type="ebr_inquiry", purpose="telemarketing",
                                 channel="inbound_call", evidence=f"{e.call_id} event:{e.event_id}", actor="bus:callback",
                                 occurred_at=datetime.fromtimestamp(e.ts, timezone.utc), publish=True)
                    n["callbacks"] += 1
        elif e.type == "call.dispositioned" and str((e.data or {}).get("disposition", "")).upper() in self.dnc_dispositions:
            phone = normalize((e.dnis if e.direction == "outbound" else e.ani) or e.ani or e.dnis or "")
            if is_valid(phone):
                self.consent(phone, event="dnc_request", seller=self.plane.gate.seller_for(camp),
                             channel="agent", evidence=f"{e.call_id} disposition={e.data.get('disposition')}",
                             actor="bus:disposition", occurred_at=datetime.fromtimestamp(e.ts, timezone.utc), publish=True)
                n["dnc"] += 1
        elif e.type == "call.dispositioned" and str((e.data or {}).get("disposition", "")).upper() in LIST_MATCH_DISPOSITIONS:
            phone = normalize((e.dnis if e.direction == "outbound" else e.ani) or e.ani or e.dnis or "")
            if self.list_match(phone, e.data["disposition"], campaign=camp, ref=e.call_id or "",
                               at=datetime.fromtimestamp(e.ts, timezone.utc)):
                n["dnc"] += 1

    def list_match(self, phone: str, code: str, *, campaign: str = "", ref: str = "", at: Optional[datetime] = None) -> bool:
        """Block a number the dialer found on a do-not-call list. True when that is new."""
        code = code.upper()
        scope = f"campaign:{campaign}" if LIST_MATCH_DISPOSITIONS[code] == "campaign" and campaign else "*"
        return is_valid(phone) and self.store.add_internal_dnc(phone, scope=scope, reason=f"list_match:{code}",
                                                               source="dialer", ref=ref, at=at)

    def _abandon_provider(self, campaign: str) -> Dict[str, Any]:
        self.sync_events()
        now = datetime.now(timezone.utc)
        days = int(self.plane.rules.federal.get("abandon_window_days", 30))

        def agg(hours: int):
            since = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H")
            r = self.store.one("SELECT COALESCE(SUM(answered),0) a, COALESCE(SUM(abandoned),0) d FROM call_counts "
                               "WHERE campaign=? AND hour>=?", (campaign, since))
            return int(r["a"]), int(r["d"])
        a30, d30 = agg(days * 24)
        ar, dr = agg(self.plane.abandon.recent_hours)
        live = a30 + d30
        min_calls = int(self.cfg.get("abandon_min_calls", 100))     # a rate on a handful of calls is noise, not a violation
        return {"drop_30d": round(100.0 * d30 / live, 2) if live >= min_calls else None,
                "drop_recent": round(100.0 * dr / (ar + dr), 2) if (ar + dr) >= min_calls else None, "min_calls": min_calls,
                "answered_recent": ar + dr, "answered_30d": live, "abandoned_30d": d30}

    # --------------------------------------------------------------- mutations
    def consent(self, phone: str, *, event: str, seller: str = "", publish: bool = True, **kw) -> Dict[str, Any]:
        seller = seller or self.plane.gate.seller_for(kw.get("campaign", ""))
        kw.pop("campaign", None)
        rec = self.plane.ledger.record(phone, event=event, seller=seller, **kw)
        if publish:
            self.ctx.bus.publish(Event(type="compliance.consent", source="compliance", dnis=normalize(phone),
                                       data={"event": event, "seller": seller, "purpose": rec["purpose"],
                                             "category": rec["category"], "ledger_id": rec["id"],
                                             "hash": rec["hash"][:16]}))
        return rec

    def audit(self, actor, action: str, **kw) -> None:
        self.ctx.audit.write(action=f"compliance.{action}", user=getattr(actor, "label", lambda: str(actor))(),
                             module="compliance", **kw)

    def scrub(self, src, *, campaign: str, actor=None, **kw) -> Dict[str, Any]:
        from ...compliance.scrub import scrub as _scrub
        res = _scrub(self.plane.gate, src, campaign=campaign, actor=getattr(actor, "label", lambda: "")() if actor else "", **kw)
        self.ctx.bus.publish(Event(type="compliance.scrub", source="compliance", campaign=campaign,
                                   data={"rows": res["rows"], "clean": res["clean"], "removed": res["removed"],
                                         "by_reason": res["by_reason"], "run": res.get("id")}))
        if actor is not None:
            self.audit(actor, "scrub", campaign=campaign, rows=res["rows"], clean=res["clean"], run=res.get("id"))
        return res

    # ----------------------------------------------------------- read models
    def list_freshness(self) -> List[Dict[str, Any]]:
        out, maxage = [], int(self.plane.rules.federal["national_dnc_max_age_days"])
        for v in self.store.list_versions(active_only=True):
            age = (utcnow().date() - parse_ts(v["as_of"]).date()).days
            stale = v["kind"] == "federal" and age > maxage
            out.append({**v, "age_days": age, "stale": stale})
        return out

    def abandon_table(self, campaigns: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
        self.sync_events()
        names = set(campaigns or [])
        names |= {r["campaign"] for r in self.store.query("SELECT DISTINCT campaign FROM call_counts")}
        names |= set(self.plane.abandon._manual)
        names |= {r["campaign"] for r in self.store.query("SELECT DISTINCT campaign FROM decisions") if r["campaign"]}
        return [self.plane.abandon.status(c) for c in sorted(names)]

    def report(self, since: Optional[str] = None, until: Optional[str] = None, campaign: Optional[str] = None) -> Dict[str, Any]:
        w, args = ["1=1"], []
        for col, op, v in (("at", ">=", since), ("at", "<", until), ("campaign", "=", campaign)):
            if v:
                w.append(f"{col}{op}?")
                args.append(v)
        where = " AND ".join(w)
        tot = self.store.one(f"SELECT COUNT(*) n, COALESCE(SUM(allowed),0) ok FROM decisions WHERE {where}", args)
        shadow = self.store.one(f"SELECT COUNT(*) n FROM decisions WHERE {where} AND mode='shadow' AND allowed=0", args)["n"]
        reasons = self.store.query(
            f"SELECT substr(j.value,1,instr(j.value||':',':')-1) reason, COUNT(*) n FROM decisions, json_each(decisions.reasons) j "
            f"WHERE {where} GROUP BY 1 ORDER BY n DESC", args)
        by_campaign = self.store.query(
            f"SELECT campaign, COUNT(*) n, SUM(allowed) allowed FROM decisions WHERE {where} GROUP BY campaign ORDER BY n DESC", args)
        by_day = self.store.query(
            f"SELECT substr(at,1,10) day, COUNT(*) n, SUM(allowed) allowed FROM decisions WHERE {where} GROUP BY 1 ORDER BY 1 DESC LIMIT 14", args)
        n = int(tot["n"])
        return {"decisions": n, "allowed": int(tot["ok"]), "blocked": n - int(tot["ok"]), "shadow_would_block": int(shadow),
                "blocked_pct": round(100.0 * (n - int(tot["ok"])) / n, 1) if n else 0.0,
                "reasons": reasons, "by_campaign": by_campaign, "by_day": list(reversed(by_day))}

    def chains(self) -> Dict[str, Any]:
        d, c = self.store.verify_chain("decisions"), self.store.verify_chain("consent_events")
        return {"decisions": d, "consent": c, "ok": d["ok"] and c["ok"]}

    def overview(self) -> Dict[str, Any]:
        self.sync_events()
        since = iso(utcnow() - timedelta(hours=24))
        rep = self.report(since=since)
        sla = self.plane.ledger.revocation_sla()
        ab = self.abandon_table()
        return {"counts": self.store.counts(), "last24h": rep, "all_time": self.report(), "freshness": self.list_freshness(),
                "abandon": ab, "chains": self.chains(), "rulepack": self.plane.rules.label(), "mode": self.plane.gate.mode,
                "revocations": {"total": len(sla), "late": sum(1 for r in sla if not r["within_sla"])},
                "aging": self.plane.ledger.aging(), "gates": self.ctx.bus.gates(), "synthetic": self.store.meta("synthetic")}

    def check(self, phone: str, *, dry_run: bool = True, via_bus: bool = True, **kw) -> Dict[str, Any]:
        """One decision. Through the bus by default so it is published as ``compliance.decision``."""
        payload = {"phone": phone, "direction": "outbound", "dry_run": dry_run, "detail": True, **kw}
        if via_bus:
            d = self.ctx.bus.gate("predial", payload, source="compliance", publish=not dry_run)
            return {"allowed": d.allowed, "reasons": d.reasons, "event_id": d.corr, **d.data.get("compliance", {})}
        d = self.gate_predial(payload)
        return {"allowed": d.allowed, "reasons": d.reasons, **d.data.get("compliance", {})}

    # -------------------------------------------------------------- audit pack
    def audit_pack(self, *, since: Optional[str] = None, until: Optional[str] = None, campaign: Optional[str] = None,
                   mask_numbers: bool = True, name: str = "", actor: str = "") -> Dict[str, Any]:
        stamp = utcnow().strftime("%Y%m%dT%H%M%SZ")
        name = name or f"audit-pack-{stamp}"
        root = self.packs_dir / name
        if root.exists():
            shutil.rmtree(root)
        root.mkdir(parents=True)
        m = (lambda p: mask(p)) if mask_numbers else (lambda p: p)
        chains = self.chains()
        rep = self.report(since=since, until=until, campaign=campaign)

        def write_csv(fn, rows, cols):
            with open(root / fn, "w", newline="", encoding="utf-8") as f:
                w = csv.writer(f)
                w.writerow(cols)
                for r in rows:
                    w.writerow([r.get(c, "") for c in cols])

        decs = self.store.decisions(since=since, until=until, campaign=campaign, limit=1_000_000)
        decs.reverse()
        for r in decs:
            r["phone"] = m(r["phone"])
            r["reasons"] = "|".join(r["reasons"])
            r["checks"] = json.dumps(r["checks"], separators=(",", ":"))
        write_csv("decisions.csv", decs, ["id", "at", "phone", "campaign", "list_id", "lead_id", "flow", "purpose", "dial_mode",
                                          "allowed", "reasons", "mode", "rulepack", "caller", "prev_hash", "hash", "checks"])
        # a campaign pack must not carry other sellers' or campaigns' records
        seller = self.plane.gate.seller_for(campaign) if campaign else None
        cons = self.store.query("SELECT * FROM consent_events ORDER BY id")
        if seller:
            cons = [r for r in cons if r["seller"] == seller]
        for r in cons:
            r["phone"] = m(r["phone"])
        write_csv("consent_ledger.csv", cons, ["id", "phone", "seller", "event", "consent_type", "purpose", "category", "channel",
                                               "occurred_at", "recorded_at", "source", "evidence", "actor", "prev_hash", "hash"])
        sla = self.plane.ledger.revocation_sla()
        if seller:
            sla = [r for r in sla if r["seller"] == seller]
        for r in sla:
            r["phone"] = m(r["phone"])
        write_csv("revocation_sla.csv", sla, ["id", "phone", "seller", "event", "purpose", "category", "occurred_at",
                                               "recorded_at", "business_days", "within_sla"])
        versions = self.store.list_versions()
        write_csv("list_versions.csv", versions, ["id", "kind", "scope", "name", "as_of", "loaded_at", "count", "sha256", "source", "active"])
        runs = self.store.scrub_runs(campaign=campaign, limit=10_000)
        write_csv("scrub_runs.csv", runs, ["id", "at", "campaign", "name", "rows", "clean", "removed", "sha256_in",
                                           "sha256_clean", "rulepack", "actor", "mode"])
        (root / "rulepack.json").write_text(json.dumps(self.plane.rules.as_dict(), indent=2, default=str))
        (root / "abandon_status.json").write_text(json.dumps(
            [a for a in self.abandon_table() if not campaign or a["campaign"] == campaign], indent=2, default=str))
        (root / "summary.json").write_text(json.dumps(rep, indent=2))
        files = {}
        for p in sorted(root.iterdir()):
            files[p.name] = {"sha256": hashlib.sha256(p.read_bytes()).hexdigest(), "bytes": p.stat().st_size}
        manifest = {"pack": name, "generated_at": iso(utcnow()), "generated_by": actor, "created_by": actor,
                    "campaign": campaign, "synthetic": True, "lab_only": True,
                    "not_legal_advice": True, "rulepack": self.plane.rules.label(), "rulepack_version": RULEPACK_VERSION,
                    "filters": {"since": since, "until": until, "campaign": campaign}, "numbers_masked": mask_numbers,
                    "chains": chains, "counts": {"decisions": len(decs), "consent_events": len(cons), "lists": len(versions),
                                                 "scrub_runs": len(runs)}, "files": files}
        (root / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))
        (root / "README.txt").write_text(
            "Compliance audit pack (SYNTHETIC LAB DATA, not legal advice)\n"
            f"Pack: {name}\nGenerated: {manifest['generated_at']}\nRule pack: {manifest['rulepack']}\n"
            f"Hash chains intact: {chains['ok']}  (decisions rows={chains['decisions']['rows']}, consent rows={chains['consent']['rows']})\n"
            f"Numbers masked: {mask_numbers}\n\nEach decision row names the rule-pack version and the list versions in its `checks` JSON. "
            "`prev_hash`/`hash` chain every row to the one before it; `manifest.json` has the SHA-256 of every file. "
            "Run `vici compliance verify` on the live store to re-check the chains.\n")
        zpath = shutil.make_archive(str(root), "zip", root_dir=str(root))
        manifest["zip"] = zpath
        manifest["dir"] = str(root)
        manifest["zip_sha256"] = hashlib.sha256(Path(zpath).read_bytes()).hexdigest()
        return manifest

    def close(self):
        self.plane.close()


def get_service(ctx) -> ComplianceService:
    svc = ctx.extensions.get("compliance")
    if svc is None:
        raise RuntimeError("compliance module is not set up on this platform context")
    return svc
