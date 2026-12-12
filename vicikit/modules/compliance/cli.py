"""``vici compliance ...``: operate the compliance control plane from a shell. Needs ``-c CONFIG`` with ``modules: {compliance: {}}``."""
from __future__ import annotations

import json
from datetime import datetime

import click

from ...core.actor import Actor
from ...platform.cli import platform_ctx
from .service import get_service, mask


def _svc():
    return get_service(platform_ctx())


def _actor() -> Actor:
    return Actor("cli", role="admin", kind="cli")


def _dump(o):
    click.echo(json.dumps(o, indent=2, default=str))


def group():
    @click.group("compliance")
    def grp():
        """Outbound compliance control plane: pre-dial gate, lists, consent, abandon guard, evidence, audit packs."""

    @grp.command("status")
    def status():
        o = _svc().overview()
        a = o["last24h"]
        click.echo(f"rule pack {o['rulepack']}  mode={o['mode']}  chains={'OK' if o['chains']['ok'] else 'BROKEN'}")
        click.echo(f"decisions last 24h: {a['decisions']} ({a['blocked']} blocked = {a['blocked_pct']}%); all time {o['all_time']['decisions']}")
        for v in o["freshness"]:
            click.echo(f"  list {v['kind']:9} {v['scope']:10} as_of {v['as_of']} ({v['age_days']}d){' STALE' if v['stale'] else ''}  {v['count']:>8} numbers")
        for ab in o["abandon"]:
            click.echo(f"  abandon {ab['campaign']:10} {ab['status']:8} eff={ab['effective']} ceiling={ab['ceiling']}")
        click.echo("gates: " + ", ".join(f"{g}={'+'.join(h)}" for g, h in o["gates"].items()))

    @grp.command("seed")
    @click.option("--leads", default=3000, show_default=True)
    @click.option("--federal", "federal_size", default=30000, show_default=True)
    @click.option("--seed", "rng_seed", default=29, show_default=True)
    def seed(leads, federal_size, rng_seed):
        """Load the synthetic universe (lists, consent, RND, revocations, lead CSVs). 555-01XX numbers only."""
        from .sim import seed as _seed
        s = _svc()
        r = _seed(s, leads=leads, federal_size=federal_size, rng_seed=rng_seed)
        s.audit(_actor(), "seed", leads=leads)
        click.echo(f"seeded: rows={r['rows']} federal={r['federal']} consents={r['consents']} revocations={r['revocations']}")

    @grp.command("check")
    @click.argument("phone")
    @click.option("--campaign", default="")
    @click.option("--purpose", default="telemarketing", type=click.Choice(["telemarketing", "informational"]))
    @click.option("--mode", "dial_mode", default="auto", type=click.Choice(["manual", "auto", "prerecorded"]))
    @click.option("--state", "lead_state", default="")
    @click.option("--line", "line_type", default="")
    @click.option("--at", default="", help="ISO time, e.g. 2026-12-02T15:00:00+00:00")
    @click.option("--json", "as_json", is_flag=True)
    def check(phone, campaign, purpose, dial_mode, lead_state, line_type, at, as_json):
        """Dry-run the pre-dial gate (nothing recorded)."""
        kw = dict(campaign=campaign, purpose=purpose, dial_mode=dial_mode, lead_state=lead_state, line_type=line_type)
        if at:
            kw["at"] = datetime.fromisoformat(at)
        r = _svc().check(phone, **kw)
        if as_json:
            return _dump(r)
        click.echo(f"{mask(phone)}: {'ALLOWED' if r['allowed'] else 'BLOCKED ' + ', '.join(r['reasons'])}")
        for c in r.get("checks", []):
            click.echo(f"  {c['check']:22} {c['result']:8} {c.get('detail', '')}")
        if r.get("next_allowed_at"):
            click.echo(f"  next allowed: {r['next_allowed_at']}")

    @grp.command("scrub")
    @click.argument("csv_path")
    @click.option("--campaign", required=True)
    @click.option("--purpose", default="telemarketing")
    @click.option("--mode", "dial_mode", default="auto")
    @click.option("--out-clean")
    @click.option("--out-removed")
    def scrub(csv_path, campaign, purpose, dial_mode, out_clean, out_removed):
        """Scrub a lead CSV: DNC, consent, RND, windows, duplicates."""
        r = _svc().scrub(csv_path, campaign=campaign, purpose=purpose, dial_mode=dial_mode, out_clean=out_clean,
                         out_removed=out_removed, actor=_actor())
        click.echo(f"rows={r['rows']} clean={r['clean']} removed={r['removed']} callable_now={r['callable_now']} run={r.get('id')}")
        for k, v in sorted(r["by_reason"].items(), key=lambda kv: -kv[1]):
            click.echo(f"  {k:24} {v}")

    @grp.command("revoke")
    @click.argument("phone")
    @click.option("--seller", default="")
    @click.option("--purpose", default="telemarketing", type=click.Choice(["telemarketing", "informational", "all"]))
    @click.option("--category", default="")
    @click.option("--channel", default="agent")
    @click.option("--yes", is_flag=True, help="skip the confirmation prompt")
    def revoke(phone, seller, purpose, category, channel, yes):
        """Record a consent revocation (FCC 26-67)."""
        if not yes:
            click.confirm(f"Record revocation for {mask(phone)} ({purpose})?", abort=True)
        s = _svc()
        rec = s.consent(phone, event="revoke", seller=seller, purpose=purpose, category=category, channel=channel, actor="cli")
        s.audit(_actor(), "revoke", phone=mask(phone), ledger_id=rec["id"])
        click.echo(f"recorded ledger #{rec['id']} hash {rec['hash'][:16]}")

    @grp.command("verify")
    def verify():
        """Verify the evidence-log and consent-ledger hash chains."""
        r = _svc().chains()
        _dump(r)
        if not r["ok"]:
            raise SystemExit(2)

    @grp.command("abandon")
    @click.option("--set", "setrate", nargs=2, type=(str, float), help="CAMPAIGN PCT: report a 30-day drop rate (demos)")
    def abandon(setrate):
        s = _svc()
        if setrate:
            s.plane.abandon.set_rates(setrate[0], setrate[1])
        for a in s.abandon_table():
            click.echo(f"{a['campaign']:12} {a['status']:8} effective={a['effective']} ceiling={a['ceiling']} headroom={a.get('headroom_pct')}")

    @grp.command("simulate")
    @click.option("--campaign", default="INSURE")
    @click.option("--list-type", default="web_pewc")
    @click.option("--limit", default=400)
    @click.option("--abandon-rate", default=0.02)
    def simulate(campaign, list_type, limit, abandon_rate):
        """Stub dialer: run synthetic leads through the bus gate and publish call events."""
        from .sim import run
        _dump(run(_svc(), campaign=campaign, list_type=list_type, limit=limit, abandon_rate=abandon_rate))

    @grp.command("report")
    @click.option("--since", default="")
    @click.option("--campaign", default="")
    def report(since, campaign):
        _dump(_svc().report(since or None, None, campaign or None))

    @grp.command("audit-pack")
    @click.option("--since", default="")
    @click.option("--until", default="")
    @click.option("--campaign", default="")
    @click.option("--unmasked", is_flag=True, help="include full numbers (hash chains can then be re-verified offline)")
    def audit_pack(since, until, campaign, unmasked):
        """Write a zip: decisions, consent ledger, list versions, rule pack, chain proof, manifest."""
        s = _svc()
        m = s.audit_pack(since=since or None, until=until or None, campaign=campaign or None, mask_numbers=not unmasked, actor="cli")
        s.audit(_actor(), "audit_pack", pack=m["pack"])
        click.echo(f"{m['zip']}\n  sha256 {m['zip_sha256']}\n  counts {m['counts']}  chains_ok={m['chains']['ok']}")

    @grp.command("preflight")
    @click.argument("campaign")
    def preflight(campaign):
        """Is this VICIdial campaign safe to run? (needs the dialer backend from -c CONFIG)"""
        from .vicidial import get_backend, preflight as pf
        s = _svc()
        r = pf(s, get_backend(s.ctx), campaign)
        click.echo(f"{campaign}: {'READY' if r['ready'] else 'NOT READY'}")
        for c in r["checks"]:
            click.echo(f"  {c['check']:15} {c['result']:6} {c['detail']}")
        if not r["ready"]:
            raise SystemExit(2)

    @grp.command("sweep")
    @click.argument("campaign")
    @click.option("--apply", "do_apply", is_flag=True, help="set status DNCL on permanently-blocked hopper leads (writes to VICIdial)")
    @click.option("--yes", is_flag=True)
    def sweep(campaign, do_apply, yes):
        """Dry-run the campaign hopper through the gate; --apply marks blocked leads DNCL."""
        from .vicidial import apply_sweep, get_backend, sweep as sw
        s = _svc()
        b = get_backend(s.ctx)
        r = sw(s, b, campaign)
        click.echo(f"hopper {r['hopper']}, permanently blocked {r['permanent_blocks']} {r['by_permanent_reason']}  timing-only {r['timing_only']}")
        if do_apply and r["permanent_blocks"]:
            if not yes:
                click.confirm(f"Set {r['permanent_blocks']} leads to {r['would_set_status']} in VICIdial?", abort=True)
            click.echo(json.dumps(apply_sweep(s, b, campaign, actor=_actor()), default=str))

    @grp.command("rules")
    def rules():
        _dump(_svc().plane.rules.as_dict())

    return grp
