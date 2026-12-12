"""``vici`` command-line interface.

    export VICI_CONFIG=config/acme.yaml VICI_USER=apiuser VICI_PASS=...
    vici info
    vici leads add 7275551212 --list 101 --first Bob --last Smith
    vici campaign set-dial-level TESTCAMP 2.5
    vici jobs run hopper-watch --dry-run
"""
from __future__ import annotations

import json
import logging
import sys
from dataclasses import asdict, is_dataclass

import click

from . import __version__
from .config import load_config, make_backend
from .csv_import import read_leads
from .errors import VicidialError
from .models import Lead


def _kv(pairs):
    out = {}
    for p in pairs:
        if "=" not in p:
            raise click.BadParameter(f"expected key=value, got {p!r}")
        k, v = p.split("=", 1)
        out[k.strip()] = v
    return out


class Ctx:
    def __init__(self, config, backend, as_json):
        self.config_path, self.backend_override, self.as_json = config, backend, as_json
        self._cfg = self._backend = None

    @property
    def cfg(self):
        if self._cfg is None:
            if not self.config_path:
                raise click.UsageError("no config: pass -c FILE or set VICI_CONFIG")
            self._cfg = load_config(self.config_path)
        return self._cfg

    @property
    def vici(self):
        if self._backend is None:
            self._backend = make_backend(self.cfg, self.backend_override)
        return self._backend

    def default(self, key, value=None):
        return value if value not in (None, "") else self.cfg.defaults.get(key)

    def out(self, obj):
        def conv(o):
            if is_dataclass(o):
                return asdict(o)
            if isinstance(o, list):
                return [conv(x) for x in o]
            if isinstance(o, dict):
                return {k: conv(v) for k, v in o.items()}
            return o
        data = conv(obj)
        if self.as_json:
            click.echo(json.dumps(data, indent=2, default=str))
        elif isinstance(data, list):
            if not data:
                click.echo("(none)")
            for row in data:
                click.echo("  ".join(f"{k}={v}" for k, v in (row.items() if isinstance(row, dict) else [("", row)])
                                     if v not in (None, "", [], {})))
        elif isinstance(data, dict):
            for k, v in data.items():
                if v not in (None, "", [], {}):
                    click.echo(f"{k}: {v}")
        else:
            click.echo(data)

    def close(self):
        if self._backend is not None:
            self._backend.close()


@click.group()
@click.option("-c", "--config", envvar="VICI_CONFIG", type=click.Path(), help="client YAML (or $VICI_CONFIG)")
@click.option("-b", "--backend", type=click.Choice(["api", "selenium", "auto"]), help="override config backend")
@click.option("--json", "as_json", is_flag=True, help="JSON output")
@click.option("-v", "--verbose", count=True)
@click.version_option(__version__)
@click.pass_context
def cli(ctx, config, backend, as_json, verbose):
    """VICIdial automation (API or Selenium backend, chosen by config)."""
    logging.basicConfig(level=[logging.WARNING, logging.INFO, logging.DEBUG][min(verbose, 2)],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ctx.obj = Ctx(config, backend, as_json)
    ctx.call_on_close(ctx.obj.close)


pass_ctx = click.pass_obj


@cli.command()
@pass_ctx
def info(c):
    """Server version / connectivity check."""
    c.out({"client": c.cfg.name, "backend": c.vici.name, **c.vici.version()})


# ------------------------------------------------------------------ leads
@cli.group()
def leads():
    """Add, find, update, delete and bulk-upload leads."""


@leads.command("add")
@click.argument("phone")
@click.option("--list", "list_id")
@click.option("--first", default="")
@click.option("--last", default="")
@click.option("--field", "-f", multiple=True, help="extra field key=value (repeatable)")
@click.option("--dup", "duplicate_check", help="e.g. DUPLIST, DUPCAMP, DUPSYS")
@click.option("--hopper", is_flag=True, help="add to hopper")
@click.option("--dnc-check", is_flag=True)
@pass_ctx
def leads_add(c, phone, list_id, first, last, field, duplicate_check, hopper, dnc_check):
    lead = Lead(phone_number=phone, list_id=c.default("list_id", list_id), first_name=first, last_name=last,
                phone_code=str(c.default("phone_code", None) or "1"), extra=_kv(field))
    c.out(c.vici.add_lead(lead, duplicate_check=c.default("duplicate_check", duplicate_check),
                          add_to_hopper=hopper, dnc_check=dnc_check, campaign_id=c.default("campaign_id")))


@leads.command("get")
@click.argument("lead_id")
@pass_ctx
def leads_get(c, lead_id):
    lead = c.vici.get_lead(lead_id)
    if not lead:
        raise click.ClickException(f"lead {lead_id} not found")
    c.out(lead)


@leads.command("search")
@click.argument("phones", nargs=-1, required=True)
@pass_ctx
def leads_search(c, phones):
    c.out(c.vici.search_leads(list(phones)))


@leads.command("update")
@click.argument("lead_id")
@click.argument("fields", nargs=-1, required=True)
@pass_ctx
def leads_update(c, lead_id, fields):
    """vici leads update 193715 status=SALE comments="call back"."""
    c.out(c.vici.update_lead(lead_id, _kv(fields)))


@leads.command("delete")
@click.argument("lead_id")
@click.option("--yes", is_flag=True, help="skip confirmation")
@pass_ctx
def leads_delete(c, lead_id, yes):
    if not yes:
        click.confirm(f"Delete lead {lead_id}?", abort=True)
    c.out(c.vici.delete_lead(lead_id))


@leads.command("upload")
@click.argument("csv_file", type=click.Path(exists=True))
@click.option("--list", "list_id")
@click.option("--dup", "duplicate_check")
@click.option("--map", "mapping", multiple=True, help="CSV column=vicidial_field (repeatable)")
@click.option("--dry-run", is_flag=True, help="parse and show counts only")
@pass_ctx
def leads_upload(c, csv_file, list_id, duplicate_check, mapping, dry_run):
    list_id = c.default("list_id", list_id)
    if not list_id:
        raise click.UsageError("--list is required (or defaults.list_id in config)")
    rows = list(read_leads(csv_file, list_id=list_id, mapping=_kv(mapping),
                           phone_code=str(c.default("phone_code", None) or "1")))
    if dry_run:
        c.out({"file": csv_file, "list_id": list_id, "valid_rows": len(rows),
               "sample": [r.fields() for r in rows[:3]]})
        return
    c.out(c.vici.upload_leads(rows, list_id=list_id, duplicate_check=c.default("duplicate_check", duplicate_check)))


# ------------------------------------------------------------------ lists
@cli.group("lists")
def lists_():
    """Create and manage lists."""


@lists_.command("add")
@click.argument("list_id")
@click.argument("name")
@click.option("--campaign")
@click.option("--active/--inactive", default=False)
@pass_ctx
def lists_add(c, list_id, name, campaign, active):
    camp = c.default("campaign_id", campaign)
    if not camp:
        raise click.UsageError("--campaign is required (or defaults.campaign_id)")
    c.out(c.vici.add_list(list_id, name, camp, active=active))


@lists_.command("info")
@click.argument("list_id")
@pass_ctx
def lists_info(c, list_id):
    info = c.vici.list_info(list_id)
    if not info:
        raise click.ClickException(f"list {list_id} not found")
    c.out(info)


@lists_.command("update")
@click.argument("list_id")
@click.argument("fields", nargs=-1, required=True)
@pass_ctx
def lists_update(c, list_id, fields):
    c.out(c.vici.update_list(list_id, **_kv(fields)))


@lists_.command("activate")
@click.argument("list_id")
@pass_ctx
def lists_activate(c, list_id):
    c.out(c.vici.set_list_active(list_id, True))


@lists_.command("deactivate")
@click.argument("list_id")
@pass_ctx
def lists_deactivate(c, list_id):
    c.out(c.vici.set_list_active(list_id, False))


@lists_.command("reset")
@click.argument("list_id")
@click.option("--yes", is_flag=True)
@pass_ctx
def lists_reset(c, list_id, yes):
    """Reset called-since-last-reset on every lead in the list."""
    if not yes:
        click.confirm(f"Reset list {list_id}?", abort=True)
    c.out(c.vici.reset_list(list_id))


# --------------------------------------------------------------- campaign
@cli.group()
def campaign():
    """Campaign status and settings."""


@campaign.command("list")
@pass_ctx
def campaign_list(c):
    c.out(c.vici.campaigns())


@campaign.command("show")
@click.argument("campaign_id", required=False)
@pass_ctx
def campaign_show(c, campaign_id):
    cid = c.default("campaign_id", campaign_id)
    camp = c.vici.get_campaign(cid)
    if not camp:
        raise click.ClickException(f"campaign {cid} not found")
    c.out(camp)


@campaign.command("set-dial-level")
@click.argument("campaign_id")
@click.argument("level", type=float)
@pass_ctx
def campaign_dial_level(c, campaign_id, level):
    c.out(c.vici.set_dial_level(campaign_id, level))


@campaign.command("activate")
@click.argument("campaign_id")
@pass_ctx
def campaign_activate(c, campaign_id):
    c.out(c.vici.set_campaign_active(campaign_id, True))


@campaign.command("deactivate")
@click.argument("campaign_id")
@pass_ctx
def campaign_deactivate(c, campaign_id):
    c.out(c.vici.set_campaign_active(campaign_id, False))


@campaign.command("set")
@click.argument("campaign_id")
@click.argument("fields", nargs=-1, required=True)
@pass_ctx
def campaign_set(c, campaign_id, fields):
    """vici campaign set TESTCAMP dial_method=RATIO hopper_level=200"""
    c.out(c.vici.update_campaign(campaign_id, **_kv(fields)))


@campaign.command("reset-hopper")
@click.argument("campaign_id")
@pass_ctx
def campaign_reset_hopper(c, campaign_id):
    c.out(c.vici.reset_hopper(campaign_id))


@campaign.command("hopper")
@click.argument("campaign_id")
@click.option("--count", is_flag=True, help="only print the count")
@pass_ctx
def campaign_hopper(c, campaign_id, count):
    rows = c.vici.hopper(campaign_id)
    c.out({"campaign_id": campaign_id, "count": len(rows)} if count else rows)


# ----------------------------------------------------------------- agents
@cli.group()
def agents():
    """Live agent status and control."""


@agents.command("list")
@click.option("--campaign", multiple=True)
@pass_ctx
def agents_list(c, campaign):
    c.out(c.vici.logged_in_agents(list(campaign) or None))


@agents.command("status")
@click.argument("agent_user")
@pass_ctx
def agents_status(c, agent_user):
    st = c.vici.agent_status(agent_user)
    c.out(st if st else {"user": agent_user, "status": "NOT LOGGED IN"})


@agents.command("pause")
@click.argument("agent_user")
@click.option("--code", help="pause code to set after pausing")
@pass_ctx
def agents_pause(c, agent_user, code):
    r = c.vici.pause_agent(agent_user)
    if code:
        r = c.vici.set_pause_code(agent_user, code)
    c.out(r)


@agents.command("resume")
@click.argument("agent_user")
@pass_ctx
def agents_resume(c, agent_user):
    c.out(c.vici.resume_agent(agent_user))


@agents.command("logout")
@click.argument("agent_user")
@pass_ctx
def agents_logout(c, agent_user):
    c.out(c.vici.logout_agent(agent_user))


# ---------------------------------------------------------- dnc / calls
@cli.group()
def dnc():
    """Do-Not-Call list."""


@dnc.command("add")
@click.argument("phones", nargs=-1, required=True)
@click.option("--campaign", default="SYSTEM_INTERNAL", show_default=True)
@pass_ctx
def dnc_add(c, phones, campaign):
    c.out([c.vici.add_dnc(p, campaign) for p in phones])


@dnc.command("delete")
@click.argument("phones", nargs=-1, required=True)
@click.option("--campaign", default="SYSTEM_INTERNAL", show_default=True)
@pass_ctx
def dnc_delete(c, phones, campaign):
    c.out([c.vici.delete_dnc(p, campaign) for p in phones])


@cli.command()
@click.option("--lead", "lead_id")
@click.option("--agent", "agent_user")
@click.option("--date", help="YYYY-MM-DD")
@pass_ctx
def recordings(c, lead_id, agent_user, date):
    """Recording lookup."""
    if not (lead_id or agent_user):
        raise click.UsageError("give --lead or --agent (with --date)")
    c.out(c.vici.recordings(lead_id=lead_id, agent_user=agent_user, date=date))


@cli.command("call-log")
@click.argument("phone")
@pass_ctx
def call_log(c, phone):
    """Calls placed to a phone number."""
    c.out(c.vici.call_log(phone))


# ------------------------------------------------------------------- jobs
@cli.group()
def jobs():
    """Scheduled automations defined under `jobs:` in the config."""


def _runner(c, dry_run):
    from .jobs import JobRunner
    state_dir = c.cfg.defaults.get("state_dir") or f"state/{c.cfg.name}"
    return JobRunner(c.vici, c.cfg.jobs, state_dir=state_dir, dry_run=dry_run,
                     defaults={**c.cfg.defaults, "_config": c.cfg}, timezone=c.cfg.timezone)


@jobs.command("list")
@pass_ctx
def jobs_list(c):
    from .jobs import JOBS
    c.out({"available_types": sorted(JOBS),
           "configured": [f"{j.get('name')} ({j.get('type')}, every {j.get('every', '5m')})" for j in c.cfg.jobs]})


@jobs.command("run")
@click.argument("name", required=False)
@click.option("--dry-run", is_flag=True, help="log actions without changing anything")
@pass_ctx
def jobs_run(c, name, dry_run):
    """Run one job (or all enabled jobs) once - cron-friendly."""
    res = _runner(c, dry_run).run_once(name)
    c.out({k: {"ok": r.ok, "summary": r.summary, "actions": r.actions} for k, r in res.items()})
    if any(not r.ok for r in res.values()):
        sys.exit(2)


@jobs.command("start")
@click.option("--dry-run", is_flag=True)
@pass_ctx
def jobs_start(c, dry_run):
    """Run the scheduler loop in the foreground (Ctrl-C to stop)."""
    try:
        _runner(c, dry_run).run_forever()
    except KeyboardInterrupt:
        click.echo("stopped")


# -------------------------------------------------------------------- web
@cli.group()
def web():
    """Selenium-backend helpers."""


@web.command("check")
@click.option("--campaign", "campaign_id")
@click.option("--list", "list_id")
@click.option("--lead", "lead_id")
@click.option("--agent", "agent_user")
@pass_ctx
def web_check(c, campaign_id, list_id, lead_id, agent_user):
    """Read-only smoke test of every page in the selector profile."""
    from .web import SeleniumBackend
    vici = c.vici if c.vici.name == "selenium" else None
    if vici is None:
        c._backend.close()
        c._backend = make_backend(c.cfg, "selenium")
        vici = c._backend
    assert isinstance(vici, SeleniumBackend)
    sample = {k: v for k, v in dict(campaign_id=c.default("campaign_id", campaign_id),
                                    list_id=c.default("list_id", list_id), lead_id=lead_id,
                                    agent_user=agent_user).items() if v}
    c.out(vici.check_pages(sample))


# -------------------------------------------------------------- dashboard
@cli.command()
@click.option("--host", help="bind address (default from config: 127.0.0.1)")
@click.option("--port", type=int, help="port (default from config: 8090)")
@click.option("--demo", is_flag=True, help="run against the bundled mock dialer with demo data")
@click.option("--state-dir", help="where audit.jsonl, job history and overrides live (default: the config state_dir, shared with vici jobs start)")
@pass_ctx
def dashboard(c, host, port, demo, state_dir):
    """Web dashboard: live view, settings, strategy (beta), jobs, audit."""
    if demo:
        from .dashboard.demo import serve_demo
        serve_demo(host or "127.0.0.1", port or 8090, state_dir=state_dir)
        return
    from .dashboard import create_app, load_settings
    from .dashboard.settings import lists_from_config
    cfg = c.cfg
    settings = load_settings(cfg.dashboard, timezone=cfg.timezone, extra_lists=lists_from_config(cfg))
    host = settings.check_bind(host or settings.host)
    app = create_app(c.vici, settings, state_dir=state_dir or cfg.state_dir, jobs=cfg.jobs,
                     job_defaults={**cfg.defaults, "_config": cfg}, client_name=cfg.name, config=cfg)
    click.echo(f"vicikit dashboard for {cfg.name} ({c.vici.name} backend) on http://{host}:{port or settings.port}")
    app.run(host=host, port=port or settings.port, threaded=True, use_reloader=False)


@cli.command("hash-password")
@click.password_option()
def hash_password(password):
    """Print a werkzeug hash to put in a dashboard user's password env var."""
    from werkzeug.security import generate_password_hash
    click.echo(generate_password_hash(password))


from . import cli_admin  # noqa: E402,F401  (users, groups, analytics, balancer, mcp commands)
from .platform.cli import register as _register_platform  # noqa: E402
_register_platform(cli)  # vici modules / vici events / vici <module> ...


def main():
    try:
        cli(standalone_mode=True)
    except VicidialError as e:  # pragma: no cover - surfaced via click in tests
        click.echo(f"error: {e}", err=True)
        sys.exit(1)


# Make VicidialError a clean CLI error rather than a traceback.
_orig_invoke = click.Group.invoke


def _invoke(self, ctx):
    try:
        return _orig_invoke(self, ctx)
    except VicidialError as e:
        raise click.ClickException(str(e))


cli.invoke = _invoke.__get__(cli, type(cli))

if __name__ == "__main__":
    main()
