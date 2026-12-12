"""CLI commands on the core AdminService: users, teams (user groups),
analytics, model/balancer, MCP server.

Every change is previewed, needs confirmation (``--yes`` to skip; deletes
need the typed phrase or ``--confirm "DELETE n"``) and is audited with actor
``cli:<os user>`` plus the VICIdial login that performed it.
"""
from __future__ import annotations

import csv
import getpass
import json
import sys
from datetime import datetime, timedelta

import click

from .cli import cli, pass_ctx


def _svc(c):
    from .core.factory import service_for_config
    if getattr(c, "_svc", None) is None:
        c._svc = service_for_config(c.cfg, c.vici)
    return c._svc


def _actor(c):
    from .core import Actor
    return Actor(name=getpass.getuser(), role="admin", kind="cli")


def _show_plan(plan):
    click.echo(f"Plan {plan.id} ({plan.source}) - {len(plan.changes)} change(s):")
    for ch in plan.changes:
        before = "—" if ch.before is None else ch.before
        click.echo(f"  {ch.label or (ch.kind + ' ' + ch.target + ' ' + ch.field)}: {before} -> {ch.after}")
    for line in plan.explain:
        click.echo(f"    why: {line}")


def _apply(c, plan, yes: bool, confirm_phrase: str = ""):
    from .core import GuardrailViolation
    svc = _svc(c)
    if not plan.changes:
        click.echo("Nothing to change.")
        return
    _show_plan(plan)
    typed = ""
    if plan.typed_confirm:
        typed = confirm_phrase or click.prompt(f"This deletes something. Type '{plan.typed_confirm}' to confirm",
                                               default="", show_default=False)
    elif not yes and not click.confirm("Apply these changes?", default=False):
        svc.cancel(plan)
        click.echo("Cancelled.")
        return
    try:
        svc.apply(plan, typed_confirm=typed)
    except GuardrailViolation as e:
        raise click.ClickException("refused: " + "; ".join(e.problems))
    for ch, r in zip(plan.changes, plan.results):
        mark = "ok " if r["ok"] else "FAIL"
        click.echo(f"  [{mark}] {ch.kind} {ch.target} {ch.field}: {r.get('after_actual')}"
                   f"{'  (' + r['error'] + ')' if r.get('error') else ''}  via login {r.get('login') or '?'}")
    if plan.secrets:
        click.echo("Temporary passwords (shown once, not logged - hand over securely):")
        for u, pw in plan.secrets.items():
            click.echo(f"  {u}: {pw}")
        plan.secrets.clear()
    if plan.status != "applied":
        sys.exit(2)


def _plan(c, source, changes, note=""):
    from .core import GuardrailViolation
    try:
        return _svc(c).make_plan(_actor(c), source, changes, note=note)
    except GuardrailViolation as e:
        raise click.ClickException("refused: " + "; ".join(e.problems))


yes_opt = click.option("--yes", "-y", is_flag=True, help="apply without the confirmation prompt")


# ================================================================== users
@cli.group()
def users():
    """VICIdial users: list, add (single / CSV), edit, reset password, deactivate, delete, copy."""


@users.command("list")
@click.option("--group", "group")
@click.option("--search", "-s")
@click.option("--inactive", is_flag=True, help="include inactive users")
@pass_ctx
def users_list(c, group, search, inactive):
    rows = _svc(c).users(force=True)
    s = (search or "").lower()
    rows = [u for u in rows if (not group or u.user_group == group) and (inactive or u.is_active)
            and (not s or s in u.user.lower() or s in (u.full_name or "").lower())]
    c.out([{"user": u.user, "full_name": u.full_name, "level": u.user_level, "team": u.user_group,
            "active": u.active} for u in rows])


@users.command("show")
@click.argument("user")
@pass_ctx
def users_show(c, user):
    c.out(c.vici.get_user(user))


@users.command("add")
@click.argument("user")
@click.option("--name", "full_name", required=True)
@click.option("--level", type=int, default=1, show_default=True)
@click.option("--group", "user_group", required=True)
@click.option("--phone-login", default="")
@yes_opt
@pass_ctx
def users_add(c, user, full_name, level, user_group, phone_login, yes):
    """Add a user; a temporary password is generated and shown once."""
    _apply(c, _plan(c, "users", [_svc(c).new_user_change(user, full_name, level, user_group, phone_login)]), yes)


@users.command("bulk-add")
@click.argument("csv_path", type=click.Path(exists=True, dir_okay=False))
@yes_opt
@pass_ctx
def users_bulk(c, csv_path, yes):
    """CSV columns: user, full_name, user_level, user_group[, phone_login][, copy_from]."""
    from .core import GuardrailViolation
    with open(csv_path, newline="") as f:
        rows = list(csv.DictReader(f))
    try:
        changes = _svc(c).bulk_user_changes(rows)
    except GuardrailViolation as e:
        raise click.ClickException("; ".join(e.problems))
    _apply(c, _plan(c, "users", changes, note=f"bulk add from {csv_path}"), yes)


@users.command("edit")
@click.argument("user")
@click.option("--name", "full_name")
@click.option("--level", "user_level", type=int)
@click.option("--group", "user_group")
@click.option("--active", type=click.Choice(["Y", "N"]))
@click.option("--phone-login")
@yes_opt
@pass_ctx
def users_edit(c, user, yes, **fields):
    _apply(c, _plan(c, "users", _svc(c).user_changes(user, fields)), yes)


@users.command("reset-password")
@click.argument("user")
@yes_opt
@pass_ctx
def users_reset(c, user, yes):
    _apply(c, _plan(c, "users", _svc(c).user_changes(user, {"reset_password": True})), yes)


@users.command("deactivate")
@click.argument("users_", metavar="USER...", nargs=-1, required=True)
@yes_opt
@pass_ctx
def users_deactivate(c, users_, yes):
    """Preferred over delete: keeps the user's history and can be undone."""
    ch = [x for u in users_ for x in _svc(c).user_changes(u, {"active": "N"})]
    _apply(c, _plan(c, "users", ch), yes)


@users.command("activate")
@click.argument("users_", metavar="USER...", nargs=-1, required=True)
@yes_opt
@pass_ctx
def users_activate(c, users_, yes):
    ch = [x for u in users_ for x in _svc(c).user_changes(u, {"active": "Y"})]
    _apply(c, _plan(c, "users", ch), yes)


@users.command("delete")
@click.argument("users_", metavar="USER...", nargs=-1, required=True)
@click.option("--confirm", "phrase", default="", help='the typed confirmation, e.g. "DELETE 1"')
@pass_ctx
def users_delete(c, users_, phrase):
    """Permanently delete users (needs the typed confirmation)."""
    _apply(c, _plan(c, "users", [_svc(c).delete_user_change(u) for u in users_]), False, phrase)


@users.command("copy")
@click.argument("user")
@click.option("--from", "source", required=True, help="template user to copy settings/permissions from")
@click.option("--name", "full_name", required=True)
@yes_opt
@pass_ctx
def users_copy(c, user, source, full_name, yes):
    _apply(c, _plan(c, "users", [_svc(c).copy_user_change(user, source, full_name)]), yes)


# ================================================================= groups
@cli.group()
def groups():
    """User groups (= teams): list, add, edit allowed campaigns, move users, delete."""


@groups.command("list")
@pass_ctx
def groups_list(c):
    c.out([{"group": g.user_group, "name": g.group_name, "users": g.users,
            "campaigns": "ALL" if g.all_campaigns else ",".join(g.allowed_campaigns)}
           for g in _svc(c).user_groups(force=True)])


@groups.command("add")
@click.argument("group")
@click.option("--name", "group_name", default="")
@click.option("--campaigns", default="", help="comma-separated allowed campaigns (-ALL-CAMPAIGNS- for all)")
@yes_opt
@pass_ctx
def groups_add(c, group, group_name, campaigns, yes):
    camps = [x.strip() for x in campaigns.split(",") if x.strip()]
    _apply(c, _plan(c, "groups", [_svc(c).new_group_change(group, group_name, camps)]), yes)


@groups.command("edit")
@click.argument("group")
@click.option("--name", "group_name")
@click.option("--campaigns", help="comma-separated: replaces the allowed campaigns")
@yes_opt
@pass_ctx
def groups_edit(c, group, group_name, campaigns, yes):
    camps = None if campaigns is None else [x.strip() for x in campaigns.split(",") if x.strip()]
    _apply(c, _plan(c, "groups", _svc(c).group_changes(group, group_name=group_name, allowed_campaigns=camps)), yes)


@groups.command("move")
@click.argument("users_", metavar="USER...", nargs=-1, required=True)
@click.option("--to", "group", required=True)
@yes_opt
@pass_ctx
def groups_move(c, users_, group, yes):
    _apply(c, _plan(c, "groups", _svc(c).move_user_changes(list(users_), group)), yes)


@groups.command("delete")
@click.argument("group")
@click.option("--confirm", "phrase", default="")
@pass_ctx
def groups_delete(c, group, phrase):
    _apply(c, _plan(c, "groups", [_svc(c).delete_group_change(group)]), False, phrase)


# ============================================================== analytics
@cli.group()
def analytics():
    """Performance history: collect, backfill, slices, heatmaps, trends, model, export."""


def _store(c):
    from .analytics.collectors import store_for
    return store_for(c.cfg)


def _d(s):
    return datetime.strptime(s, "%Y-%m-%d") if len(s) == 10 else datetime.strptime(s, "%Y-%m-%d %H:%M")


@analytics.command("status")
@pass_ctx
def an_status(c):
    st = _store(c)
    c.out({"store": st.path, **st.counts(), **st.span(), "statuses": st.statuses.to_dict()})


@analytics.command("collect")
@click.option("--source", type=click.Choice(["auto", "db", "api", "synthetic"]))
@pass_ctx
def an_collect(c, source):
    """Incremental pull since the last run (what the hourly job does)."""
    from .analytics.collectors import Collector, build_source
    from .analytics.statuses import StatusMap
    st = _store(c)
    src = build_source(c.cfg, c.vici, kind=source)
    if getattr(src, "name", "") == "db":
        st.statuses = StatusMap.from_config(c.cfg.analytics, src.statuses())
    c.out(Collector(st, src).collect())


@analytics.command("backfill")
@click.option("--since", required=True, help="YYYY-MM-DD")
@click.option("--until", default=None, help="YYYY-MM-DD (exclusive; default now)")
@click.option("--source", type=click.Choice(["auto", "db", "api", "synthetic"]))
@click.option("--chunk-hours", default=24, show_default=True)
@pass_ctx
def an_backfill(c, since, until, source, chunk_hours):
    """Idempotent re-pull of a historic window."""
    from .analytics.collectors import Collector, build_source
    from .analytics.statuses import StatusMap
    st = _store(c)
    src = build_source(c.cfg, c.vici, kind=source)
    if getattr(src, "name", "") == "db":
        st.statuses = StatusMap.from_config(c.cfg.analytics, src.statuses())
    c.out(Collector(st, src).backfill(_d(since), _d(until) if until else datetime.now(), chunk_hours))


@analytics.command("synth")
@click.option("--days", default=150, show_default=True, help="history length ending today")
@click.option("--raw-days", default=7, show_default=True, help="most recent days as raw rows")
@click.option("--seed", default=7)
@pass_ctx
def an_synth(c, days, raw_days, seed):
    """Fill the store with synthetic history (demo / evaluation; fictional data only)."""
    from .analytics.synthetic import Generator
    st = _store(c)
    end = datetime.now().replace(minute=0, second=0, microsecond=0)
    mid = (end - timedelta(days=raw_days)).replace(hour=0)
    g = Generator(seed=seed)
    l, a = g.hourly(end - timedelta(days=days), mid)
    n = st.ingest_hourly(l, a, source="synthetic")
    calls, agent = g.raw(mid, end)
    r = st.ingest(calls, agent, source="synthetic")
    st.snapshot_inventory(g.inventory())
    c.out({"hourly_rows": n, "raw_calls": len(calls), **r, **st.span()})


@analytics.command("rollup")
@click.option("--rebuild", is_flag=True, help="recompute every hour that still has raw rows")
@pass_ctx
def an_rollup(c, rebuild):
    st = _store(c)
    c.out({"rows": st.rebuild() if rebuild else 0})


@analytics.command("retention")
@click.option("--no-archive", is_flag=True)
@pass_ctx
def an_retention(c, no_archive):
    """Apply the retention policy (archives old months to Parquet first)."""
    c.out(_store(c).apply_retention(archive=not no_archive))


@analytics.command("archive")
@click.option("--month", "months", multiple=True, help="YYYY-MM (default: all months)")
@pass_ctx
def an_archive(c, months):
    st = _store(c)
    c.out({m: st.archive_month(m) for m in (months or st.months())})


def _range_opts(f):
    for o in reversed([click.option("--since"), click.option("--until"), click.option("--days", type=int, default=28,
                                                                                         show_default=True),
                       click.option("--campaign", "campaigns", multiple=True),
                       click.option("--out", "out_path", help="write .csv or .parquet instead of printing")]):
        f = o(f)
    return f


def _emit(c, rows, out_path):
    from .analytics import queries as q
    if out_path:
        q.export(rows, out_path)
        click.echo(f"wrote {len(rows)} rows to {out_path}")
    else:
        c.out(rows)


def _q(c, kind, since, until, days, campaigns, **kw):
    return _svc(c).analytics_query(None, kind, since=since, until=until, days=days, campaigns=list(campaigns) or None,
                                   **kw)


@analytics.command("lists")
@_range_opts
@pass_ctx
def an_lists(c, since, until, days, campaigns, out_path):
    """Per-list dials, contact/AM/drop rates, conversions, dials/hour, remaining leads, penetration."""
    _emit(c, _q(c, "lists", since, until, days, campaigns), out_path)


@analytics.command("agents")
@click.option("--group", "groups", multiple=True)
@_range_opts
@pass_ctx
def an_agents(c, groups, since, until, days, campaigns, out_path):
    """Per-agent calls, talk/wait/pause/dispo, conversions, conversion rate, utilization."""
    _emit(c, _q(c, "agents", since, until, days, campaigns, groups=list(groups) or None), out_path)


@analytics.command("teams")
@_range_opts
@pass_ctx
def an_teams(c, since, until, days, campaigns, out_path):
    """Team (user group) rollups."""
    _emit(c, _q(c, "teams", since, until, days, campaigns), out_path)


@analytics.command("leaderboard")
@click.option("--metric", default="sales", show_default=True)
@click.option("--min-contacts", default=20, show_default=True)
@_range_opts
@pass_ctx
def an_leader(c, metric, min_contacts, since, until, days, campaigns, out_path):
    _emit(c, _q(c, "leaderboard", since, until, days, campaigns, metric=metric, min_contacts=min_contacts), out_path)


@analytics.command("slice")
@click.argument("by", type=click.Choice(["hour", "dow", "dom", "day", "week", "month"]))
@click.option("--level", type=click.Choice(["list", "agent"]), default="list")
@click.option("--list", "lists", multiple=True)
@_range_opts
@pass_ctx
def an_slice(c, by, level, lists, since, until, days, campaigns, out_path):
    """Totals and rates by hour of day, weekday, day of month, day, week or month."""
    kw = {"level": level}
    if lists:
        kw["lists"] = list(lists)
    _emit(c, _q(c, "slice", since, until, days, campaigns, by=by, **kw), out_path)


@analytics.command("heatmap")
@click.option("--metric", default="contact_rate", show_default=True)
@click.option("--rows", "rows_", type=click.Choice(["list", "dow", "campaign"]), default="list")
@click.option("--cols", type=click.Choice(["hour", "dow"]), default="hour")
@_range_opts
@pass_ctx
def an_heatmap(c, metric, rows_, cols, since, until, days, campaigns, out_path):
    from .analytics import queries as q
    hm = _q(c, "heatmap", since, until, days, campaigns, metric=metric, rows=rows_, cols=cols)
    _emit(c, q.heatmap_rows(hm), out_path)


@analytics.command("trend")
@click.option("--metric", default="contact_rate", show_default=True)
@click.option("--period", type=click.Choice(["daily", "weekly", "monthly"]), default="daily")
@click.option("--list", "lists", multiple=True)
@_range_opts
@pass_ctx
def an_trend(c, metric, period, lists, since, until, days, campaigns, out_path):
    """Daily values with 7/28-day rolling averages, or weekly / monthly averages."""
    t = _q(c, "trend", since, until, days, campaigns, metric=metric, **({"lists": list(lists)} if lists else {}))
    rows = t[period]
    if period == "daily":
        rows = [{"day": r["day"], "value": r["value"], "rolling_7d": r["rolling_7d"], "rolling_28d": r["rolling_28d"],
                 "dials": r["dials"], "sales": r["sales"]} for r in rows]
    _emit(c, rows, out_path)


# ------------------------------------------------------------ model
def _registry(c):
    from .analytics.jobs import models_dir
    from .analytics.model import ModelRegistry
    return ModelRegistry(models_dir(c.cfg))


@analytics.command("train")
@click.option("--lookback-days", default=180, show_default=True)
@click.option("--backtest-weeks", default=6, show_default=True)
@click.option("--promote", type=click.Choice(["if_better", "always", "never"]), default="if_better", show_default=True)
@click.option("--no-tune", is_flag=True)
@pass_ctx
def an_train(c, lookback_days, backtest_weeks, promote, no_tune):
    """Train + backtest a new model version (what the weekly job does)."""
    from .analytics.model import backtest, train
    st = _store(c)
    objective = ((c.cfg.analytics or {}).get("balancer") or {}).get("objective", "appointment")
    m = train(st, lookback_days=lookback_days, tune_params=not no_tune, objective=objective)
    bt = backtest(st, weeks=backtest_weeks, lookback_days=lookback_days, params=m.params)
    entry = _registry(c).save(m, bt, promote=promote)
    c.out(entry if c.as_json else {"version": entry["version"], "promoted": entry["promoted"],
                                   "params": entry["params"], **{f"{t}_vs_naive": v for t, v in bt["summary"].items()}})


@analytics.command("backtest")
@click.option("--weeks", default=6, show_default=True)
@click.option("--lookback-days", default=180, show_default=True)
@click.option("--tune", is_flag=True, help="re-tune parameters for every week (slower)")
@pass_ctx
def an_backtest(c, weeks, lookback_days, tune):
    from .analytics.model import backtest
    bt = backtest(_store(c), weeks=weeks, lookback_days=lookback_days, tune_params=tune)
    click.echo(json.dumps(bt if c.as_json else bt["summary"], indent=2))


@analytics.command("models")
@pass_ctx
def an_models(c):
    idx = _registry(c).index()
    c.out([{"version": v["version"], "active": v["version"] == idx["active"], "as_of": v["as_of"],
            "promoted": v["promoted"],
            "sale_logloss_vs_naive_pct": (v.get("backtest") or {}).get("sale", {}).get("logloss_improvement_pct")}
           for v in idx["versions"]])


@analytics.command("promote")
@click.argument("version")
@pass_ctx
def an_promote(c, version):
    _registry(c).promote(version)
    click.echo(f"active model: {version}")


# =============================================================== balancer
@cli.group()
def balancer():
    """Balancer v2: recommended lists/weights and dial level per campaign for the hour."""


@balancer.command("recommend")
@click.option("--campaign", "campaigns", multiple=True)
@click.option("--at", "at", help='"YYYY-MM-DD HH:MM" (default: now in the client timezone)')
@pass_ctx
def bal_recommend(c, campaigns, at):
    recs = _svc(c).balancer_recommendations(None, list(campaigns) or None, _d(at) if at else None)
    if not recs:
        raise click.ClickException("no recommendation: campaign unknown to the active model, or none of its lists "
                                   "could be read")
    if c.as_json:
        click.echo(json.dumps([r.to_dict() for r in recs], indent=2))
        return
    for r in recs:
        click.echo("\n".join(r.explanations()))
        click.echo("")


@balancer.command("apply")
@click.argument("campaign")
@click.option("--at", "at")
@yes_opt
@pass_ctx
def bal_apply(c, campaign, at, yes):
    """Preview the recommendation as a plan, confirm, apply through guardrails."""
    from .core import GuardrailViolation
    try:
        plan = _svc(c).balancer_plan(_actor(c), campaign, _d(at) if at else None)
    except GuardrailViolation as e:
        raise click.ClickException("refused: " + "; ".join(e.problems))
    _apply(c, plan, yes)


# ==================================================================== mcp
@cli.command("mcp")
@click.option("--transport", type=click.Choice(["stdio", "http"]), default="stdio", show_default=True)
@click.option("--host", default="127.0.0.1", show_default=True)
@click.option("--port", default=8765, show_default=True)
@click.option("--client", "client_name", help="stdio: which mcp.clients entry this process acts as")
@pass_ctx
def mcp_cmd(c, transport, host, port, client_name):
    """Run the MCP server (stdio for Claude Desktop / Cursor; http on localhost with a bearer token)."""
    from .mcp_server import serve
    serve(c.cfg, c.vici, transport=transport, host=host, port=port, client_name=client_name)


# ================================================================= reports
@cli.group()
def report():
    """Report builder: any dimensions x metrics, compare periods, saved views, CSV/Parquet export."""


def _report_spec(level, by, metrics, since, until, days, compare, filters, sort, limit):
    spec = {"level": level, "by": [b for b in by.split(",") if b], "metrics": [m for m in (metrics or "").split(",") if m]
            or None, "compare": compare, "sort": sort, "limit": limit, "filters": {}}
    for f in filters:
        if "=" not in f:
            raise click.BadParameter(f"filter {f!r}: use key=v1,v2")
        k, v = f.split("=", 1)
        spec["filters"][k.strip()] = [x.strip() for x in v.split(",") if x.strip()]
    if since:
        spec["since"], spec["until"] = since, until
    elif days:
        spec["days"] = days
    return spec


@report.command("run")
@click.option("--level", type=click.Choice(["list", "agent"]), default="list", show_default=True)
@click.option("--by", default="campaign", show_default=True,
              help="dimensions, outer to inner: campaign,list,list_type,agent,team,hour,dow,dom,day,week,month")
@click.option("--metrics", help="comma-separated (default: a sensible set for the level)")
@click.option("--since")
@click.option("--until")
@click.option("--days", type=int, default=28, show_default=True)
@click.option("--compare", type=click.Choice(["previous", "prior_year"]))
@click.option("--filter", "-f", "filters", multiple=True, help="key=v1,v2  (campaign, list, list_type, team, agent, "
                                                                  "hour, dow, dom)")
@click.option("--sort", help="metric, prefix - for descending")
@click.option("--limit", default=500, show_default=True)
@click.option("--view", help="run a saved view instead")
@click.option("--out", "out_path", help="write .csv or .parquet")
@pass_ctx
def report_run(c, level, by, metrics, since, until, days, compare, filters, sort, limit, view, out_path):
    from .analytics.queries import export
    svc = _svc(c)
    if view:
        v = svc.views.get(view, _actor(c).name)
        if not v:
            raise click.ClickException(f"no saved view {view!r}")
        spec = dict(v["spec"])
    else:
        spec = _report_spec(level, by, metrics, since, until, days, compare, filters, sort, limit)
    days_ = spec.pop("days", None)
    if days_ and not spec.get("since"):
        last = (svc.analytics.span()["last_day"] if svc.analytics else None) or datetime.now().strftime("%Y-%m-%d")
        spec["until"] = last
        spec["since"] = (datetime.strptime(last, "%Y-%m-%d") - timedelta(days=days_ - 1)).strftime("%Y-%m-%d")
    try:
        res = svc.report(_actor(c), spec)
    except ValueError as e:
        raise click.ClickException(str(e))
    if out_path:
        click.echo(export(res["rows"], out_path))
        return
    c.out(res if c.as_json else res["rows"])


@report.command("views")
@pass_ctx
def report_views(c):
    c.out([{"name": v["name"], "owner": v["owner"], "shared": v["shared"], "level": v["spec"]["level"],
            "by": ",".join(v["spec"]["by"])} for v in _svc(c).report_views(_actor(c))])


@report.command("save")
@click.argument("name")
@click.option("--level", type=click.Choice(["list", "agent"]), default="list")
@click.option("--by", default="campaign")
@click.option("--metrics")
@click.option("--compare", type=click.Choice(["previous", "prior_year"]))
@click.option("--filter", "-f", "filters", multiple=True)
@click.option("--sort")
@click.option("--shared", is_flag=True)
@pass_ctx
def report_save(c, name, level, by, metrics, compare, filters, sort, shared):
    spec = _report_spec(level, by, metrics, None, None, None, compare, filters, sort, 500)
    try:
        v = _svc(c).save_report_view(_actor(c), name, spec, shared=shared)
    except (ValueError, PermissionError) as e:
        raise click.ClickException(str(e))
    c.out({"saved": v["name"], "shared": v["shared"]})


# ============================================================== dnc scrub
from .cli import dnc as _dnc_group  # noqa: E402


@_dnc_group.command("scrub")
@click.argument("leads", type=click.Path(exists=True, dir_okay=False))
@click.option("--phone-column", default="phone_number", show_default=True)
@click.option("--blacklist", "-b", "blacklists", multiple=True, type=click.Path(exists=True, dir_okay=False),
              help="file of numbers (one per line or first CSV column); repeatable")
@click.option("--vicidial-dnc", is_flag=True, help="also check vicidial_dnc (+ campaign DNC) via the read-only DB")
@click.option("--campaign", help="campaign DNC list to include (with --vicidial-dnc)")
@click.option("--out-dir", type=click.Path(file_okay=False))
@click.option("--engine", type=click.Choice(["auto", "duckdb", "python"]), default="auto", show_default=True)
@pass_ctx
def dnc_scrub_cmd(c, leads, phone_column, blacklists, vicidial_dnc, campaign, out_dir, engine):
    """Bulk-scrub a lead CSV (millions of rows): writes <name>.clean.csv and <name>.removed.csv (with reasons)."""
    from .core.factory import service_for_config
    svc = service_for_config(c.cfg, None, with_analytics=False) if vicidial_dnc else None
    if svc is None:
        from .core import AdminService, AuditLog
        from .dashboard.settings import load_settings
        from pathlib import Path
        svc = AdminService(None, load_settings({}), audit=AuditLog(Path(c.cfg.state_dir) / "audit.jsonl"))
    res = svc.bulk_scrub(_actor(c), leads, phone_column=phone_column, blacklists=list(blacklists),
                         vicidial_dnc=vicidial_dnc, campaign_id=campaign, out_dir=out_dir, engine=engine)
    c.out(res)


# ============================================================== campaign profiles
@cli.command("profiles")
@pass_ctx
def profiles_cmd(c):
    """Per-campaign profiles (campaigns: in the YAML): objective, login, effective guardrails."""
    from .core.factory import service_for_config
    svc = service_for_config(c.cfg, None, with_analytics=False)
    c.out(svc.campaign_profiles(_actor(c)))
