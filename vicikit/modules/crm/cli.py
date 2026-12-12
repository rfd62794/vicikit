"""``vici crm ...`` (needs ``-c CONFIG`` with ``modules: {crm: {}}``)."""
from __future__ import annotations

import csv
import json
from datetime import datetime

import click

from ...core.actor import Actor
from .service_base import CrmError


class _Group(click.Group):
    """Service errors become clean one-line CLI errors (exit code 1)."""

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (CrmError, PermissionError) as e:
            raise click.ClickException(str(e))


def _svc():
    from ...platform.cli import platform_ctx
    p = platform_ctx()
    if "crm" not in p.extensions:
        raise click.ClickException("the crm module is not enabled (add `modules: {crm: {}}` to the config)")
    return p.extensions["crm"]


def _actor():
    return Actor(name="cli", role="admin", kind="cli")


def _when(svc, v: str) -> float:
    if v.startswith("+"):
        return svc.now() + float(v[1:-1]) * {"m": 60, "h": 3600, "d": 86400}[v[-1]]
    dt = datetime.fromisoformat(v)
    return (dt.replace(tzinfo=svc.tz) if dt.tzinfo is None else dt).timestamp()


def _j(o):
    click.echo(json.dumps(o, indent=2, default=str))


def crm_group():
    @click.group("crm", cls=_Group)
    def grp():
        """Built-in CRM: leads, dispositions, callbacks, pipelines, screen-pop."""

    @grp.command("status")
    def status():
        s = _svc()
        _j(s.health())

    @grp.command("c2d-status")
    def c2d_status():
        """Click-to-dial adapter state (enable with modules.crm.dialer.mode: backend|record)."""
        a = getattr(_svc(), "c2d", None)
        _j({"enabled": a is not None, "dialer": a.dialer.name if a else None, "require_gate": a.require_gate if a else None})

    @grp.command("c2d-run")
    def c2d_run():
        """Dispatch unseen crm.click_to_dial requests to the dialer (each re-checked by the predial gate). Idempotent."""
        a = getattr(_svc(), "c2d", None)
        if a is None:
            raise click.ClickException("click-to-dial adapter is off: set modules.crm.dialer.mode to backend or record")
        _j(a.run_once())

    @grp.command("industries")
    def industries():
        for i in _svc().industries():
            click.echo(f"{i['name']:24} {i['leads']:6} leads  ruleset={i['ruleset'] or '-':18} stages: {' > '.join(i['stages'])}")

    @grp.command("seed")
    @click.argument("industry")
    @click.option("-n", default=100, show_default=True)
    @click.option("--seed", default=20261129, show_default=True)
    def seed(industry, n, seed):
        """Load synthetic leads (555-01xx numbers, example.com e-mail) for an industry preset."""
        _j(_svc().seed_synthetic(_actor(), industry, n, seed=seed))

    @grp.command("import")
    @click.argument("csv_path", type=click.Path(exists=True))
    @click.option("--industry", required=True)
    @click.option("--campaign")
    def import_csv(csv_path, industry, campaign):
        """Import a CSV made by the industries lead generator (synthetic data only)."""
        with open(csv_path, newline="", encoding="utf-8") as f:
            _j(_svc().import_rows(_actor(), csv.DictReader(f), industry=industry, campaign=campaign))

    @grp.command("leads")
    @click.option("--status")
    @click.option("--industry")
    @click.option("--stage")
    @click.option("--owner")
    @click.option("-q")
    @click.option("-n", "limit", default=20)
    def leads(status, industry, stage, owner, q, limit):
        r = _svc().list_leads(_actor(), status=status, industry=industry, stage=stage, owner=owner, q=q, limit=limit)
        click.echo(f"{r['total']} leads")
        for l in r["leads"]:
            click.echo(f"{l['id']:>6} {l['name'][:24]:24} {l.get('phone') or '':>11} {l['industry'][:18]:18} {l['status']:5} "
                       f"{l['stage'][:22]:22} {l.get('disposition') or '-':7} score={l['score']:.0f}")

    @grp.command("lead")
    @click.argument("lead_id", type=int)
    def lead(lead_id):
        s = _svc()
        l = s.lead(lead_id)
        l.pop("pipeline_def", None)
        _j({"lead": l, "calls": s.call_history(lead_id)})

    @grp.command("timeline")
    @click.argument("lead_id", type=int)
    @click.option("-n", "limit", default=30)
    def timeline(lead_id, limit):
        for a in reversed(_svc().timeline(lead_id=lead_id, limit=limit)):
            click.echo(f"{a['when']}  {a['kind']:24} {a['summary']}")

    @grp.command("screenpop")
    @click.option("--phone")
    @click.option("--call-id")
    @click.option("--lead", "lead_id", type=int)
    @click.option("--agent", default="cli")
    def screenpop(phone, call_id, lead_id, agent):
        _j(_svc().screenpop(phone=phone, call_id=call_id, lead_id=lead_id, agent=agent, record=False))

    @grp.command("disposition")
    @click.argument("lead_id", type=int)
    @click.argument("code")
    @click.option("--note")
    @click.option("--callback", help="'2026-12-03 14:30' (platform tz) or '+2h'")
    @click.option("--value", type=float)
    def disposition(lead_id, code, note, callback, value):
        s = _svc()
        l = s.disposition(_actor(), lead_id, code, note=note, callback_at=_when(s, callback) if callback else None,
                          value=value)
        click.echo(f"lead {lead_id}: {l['disposition']} -> status={l['status']} stage={l['stage']}")

    @grp.command("dispositions")
    @click.option("--industry")
    def dispositions(industry):
        for d in _svc().dispositions(industry):
            click.echo(f"{d['code']:8} {d['category']:13} {d['status']:5} {d['origin']:8} {d['name']}")

    @grp.group("callback", cls=_Group)
    def callback():
        """Callbacks."""

    @callback.command("add")
    @click.argument("lead_id", type=int)
    @click.argument("when")
    @click.option("--owner")
    @click.option("--personal", is_flag=True)
    @click.option("--note")
    def cb_add(lead_id, when, owner, personal, note):
        s = _svc()
        _j(s.schedule_callback(_actor(), lead_id, _when(s, when), owner=owner, personal=personal, note=note))

    @callback.command("list")
    @click.option("--owner")
    @click.option("--due", is_flag=True, help="only those due now")
    @click.option("--status", default="pending")
    def cb_list(owner, due, status):
        s = _svc()
        for c in s.callbacks(None, owner=owner, status=status, due_before=s.now() if due else None):
            click.echo(f"#{c['id']:<5} {c['due']}  {'OVERDUE ' if c['overdue'] else '        '}lead {c['lead_id']:<6} "
                       f"{c['name'][:22]:22} {c['kind']:12} owner={c['owner'] or '-'}")

    @callback.command("place")
    @click.argument("cb_id", type=int)
    @click.option("--agent")
    def cb_place(cb_id, agent):
        """Place a callback: runs the compliance predial gate first."""
        _j(_svc().place_callback(_actor(), cb_id, agent))

    @grp.command("board")
    @click.argument("industry")
    def board(industry):
        b = _svc().board(industry)
        for c in b["columns"]:
            click.echo(f"{c['stage']:28} {c['n']:6}  ${c['value']:>12,.0f}")
        click.echo(f"closed: {b['closed']}")

    @grp.command("stage")
    @click.argument("lead_id", type=int)
    @click.argument("stage")
    def stage(lead_id, stage):
        l = _svc().move_stage(_actor(), lead_id, stage)
        click.echo(f"lead {lead_id}: stage={l['stage']} status={l['status']}")

    @grp.command("precheck")
    @click.argument("lead_id", type=int)
    def precheck(lead_id):
        """Run the compliance predial gate for a lead. Dials nothing."""
        _j(_svc().precheck(_actor(), lead_id))

    @grp.command("dial")
    @click.argument("lead_id", type=int)
    @click.option("--agent", default="cli")
    @click.option("--yes", is_flag=True, help="release the dial request (otherwise only previews the gate decision)")
    def dial(lead_id, agent, yes):
        """Click-to-dial. Without --yes: gate preview only."""
        s = _svc()
        _j(s.click_to_dial(_actor(), lead_id, agent=agent) if yes else s.precheck(_actor(), lead_id))

    @grp.command("sync")
    def sync():
        """Catch up the lead history from the durable event log."""
        click.echo(f"{_svc().sync_events()} events processed")

    @grp.command("stats")
    @click.option("--industry")
    def stats(industry):
        _j(_svc().stats(None, industry))

    return grp
