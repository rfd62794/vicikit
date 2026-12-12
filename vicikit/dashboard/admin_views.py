"""People (users, teams), analytics and Balancer v2 pages.

Same rules as the rest of the console: reads are scoped to the signed-in
person's campaigns/teams, every change is a core plan (preview -> confirm ->
guardrails re-checked -> audit) and nothing here talks to the dialer
directly - it all goes through the core AdminService.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from typing import Any, Dict, List, Optional

from flask import Response, abort, render_template, request

from ..core import GuardrailViolation
from ..errors import VicidialError
from .auth import admin_required, login_required

LIST_METRIC_LABELS = {"contact_rate": "Contact rate %", "conv_per_dial": "Sales per 100 dials",
                      "conv_per_contact": "Conversion % (per contact)", "am_rate": "Answering-machine rate %",
                      "drop_rate": "Drop rate % (of answered)", "dials": "Dials", "sales": "Sales",
                      "dials_per_hour": "Dials per hour"}
AGENT_METRIC_LABELS = {"conversion_rate": "Conversion % (sales per contact)", "sales_per_hour": "Sales per hour",
                       "utilization": "Utilization %", "sales": "Sales", "contacts": "Contacts", "calls": "Calls"}
SLICE_LABELS = {"hour": "Hour of day", "dow": "Day of week", "dom": "Day of month", "week": "Week", "month": "Month"}


def heat_class(v, lo, hi) -> str:
    if v is None or lo is None or hi is None:
        return "h-na"
    if hi == lo:
        return "h5"
    return f"h{min(9, max(0, int(9.999 * (v - lo) / (hi - lo))))}"


def svg_series(values: List[Optional[float]], width=900, height=220, pad=28, vmin=None, vmax=None) -> Dict[str, Any]:
    """Polyline points for a series (None = gap)."""
    vals = [v for v in values if v is not None]
    if not vals:
        return {"points": "", "ticks": [], "w": width, "h": height}
    lo = min(vals) if vmin is None else vmin
    hi = max(vals) if vmax is None else vmax
    if hi == lo:
        hi = lo + 1
    n = max(1, len(values) - 1)
    pts = []
    for i, v in enumerate(values):
        if v is None:
            continue
        x = pad + (width - 2 * pad) * i / n
        y = height - pad - (height - 2 * pad) * (v - lo) / (hi - lo)
        pts.append(f"{x:.1f},{y:.1f}")
    ticks = [{"y": height - pad - (height - 2 * pad) * k / 4, "label": f"{lo + (hi - lo) * k / 4:.2f}"}
             for k in range(5)]
    return {"points": " ".join(pts), "ticks": ticks, "w": width, "h": height, "lo": lo, "hi": hi}


def svg_bars(rows: List[Dict], key: str, width=420, height=170, pad=24) -> Dict[str, Any]:
    vals = [r.get(key) or 0 for r in rows]
    hi = max(vals) if vals else 1
    hi = hi or 1
    bw = (width - 2 * pad) / max(1, len(rows))
    bars = []
    for i, (r, v) in enumerate(zip(rows, vals)):
        h = (height - 2 * pad) * v / hi
        bars.append({"x": pad + i * bw + 2, "y": height - pad - h, "w": max(1, bw - 4), "h": h,
                     "label": r.get("label"), "value": v})
    return {"bars": bars, "w": width, "h": height, "hi": hi, "base": height - pad}


def calibration_view(backtest: Optional[Dict], campaign_id: str, target: str) -> Optional[Dict[str, Any]]:
    """Predicted vs actual per 100 dials for one campaign's lists, from the backtest's out-of-sample weeks."""
    weeks, lists = [], {}
    for w in (backtest or {}).get("weeks", []):
        cells = {k.split("|", 1)[1]: v for k, v in (w.get(target) or {}).get("by_list", {}).items()
                 if k.split("|", 1)[0] == campaign_id}
        if not cells:
            continue
        tot = {k: sum(v[k] for v in cells.values()) for k in ("dials", "predicted", "actual")}
        weeks.append({"week": w["week_start"], **tot})
        for lid, v in cells.items():
            acc = lists.setdefault(lid, {"dials": 0, "predicted": 0.0, "actual": 0})
            for k in acc:
                acc[k] += v[k]
    if not weeks:
        return None

    def per100(r):
        return {**r, "pred_rate": 100 * r["predicted"] / r["dials"], "act_rate": 100 * r["actual"] / r["dials"]}

    weeks = [per100(w) for w in weeks]
    vals = [w[k] for w in weeks for k in ("pred_rate", "act_rate")]
    lo, hi = min(vals) * 0.9, max(vals) * 1.1          # not zero-based: the y labels show the range
    charts = {k: svg_series([w[k] for w in weeks], width=520, height=150, vmin=lo, vmax=hi)
              for k in ("pred_rate", "act_rate")}
    return {"target": target, "weeks": weeks, "charts": charts,
            "lists": [{"list_id": lid, **per100(v)} for lid, v in sorted(lists.items())]}


def register(app, *, svc, actor, preview, scoped_snapshot, campaign_filter, audit):
    # ------------------------------------------------------------ helpers
    def problems_page(e: GuardrailViolation, back: str):
        return render_template("rejected.html", problems=e.problems, back=back), 422

    def visible_users():
        return svc.users(actor=actor(), force=False)

    def visible_groups():
        return svc.user_groups(actor=actor(), force=False)

    def range_args():
        days = request.args.get("days", type=int) or 28
        return {"since": request.args.get("since") or None, "until": request.args.get("until") or None, "days": days}

    def need_analytics():
        if svc.analytics is None:
            abort(404, description="Analytics is not configured for this client (analytics: in the YAML).")

    def q(kind, **kw):
        rng = range_args()
        return svc.analytics_query(actor(), kind, campaigns=campaign_filter(), **rng, **kw)

    def current_range():
        from ..analytics import queries as qq
        rng = range_args()
        if rng["since"] and rng["until"]:
            return rng["since"], rng["until"]
        return qq.default_range(svc.analytics, rng["days"])

    from .report_views import register as register_reports
    register_reports(app, svc=svc, actor=actor, campaign_filter=campaign_filter, audit=audit)

    # ============================================================== users
    @app.route("/users")
    @login_required
    def users_page():
        try:
            rows = visible_users()
        except VicidialError as e:
            abort(400, description=f"Could not read users from the dialer: {e}")
        s = (request.args.get("q") or "").strip().lower()
        team = request.args.get("team") or ""
        show_inactive = request.args.get("inactive") == "1"
        shown = [u for u in rows if (show_inactive or u.is_active) and (not team or u.user_group == team)
                 and (not s or s in u.user.lower() or s in (u.full_name or "").lower())]
        teams = sorted({u.user_group for u in rows if u.user_group})
        groups = [g.user_group for g in visible_groups()]
        return render_template("users.html", users=shown, total=len(rows), teams=teams, groups=groups or teams,
                               q=s, team=team, show_inactive=show_inactive,
                               templates=[u for u in rows if u.is_active])

    @app.route("/users/<user>")
    @login_required
    def user_page(user):
        u = next((x for x in visible_users() if x.user == user), None)
        if u is None:
            abort(404, description=f"No user {user} in your scope.")
        groups = [g.user_group for g in visible_groups()]
        if u.user_group not in groups:
            groups.append(u.user_group)
        g = svc.settings.guardrails
        protected = user in g.get("protected_users", [])
        return render_template("user_edit.html", u=u, groups=sorted(groups), protected=protected,
                               max_level=int(g.get("max_user_level", 9)), can_admin_level=actor().full_scope)

    @app.route("/users/preview", methods=["POST"])
    @admin_required
    def users_preview():
        f = request.form
        action = f.get("action", "")
        back = "/users"
        try:
            if action == "add":
                ch = [svc.new_user_change(f.get("user", "").strip(), f.get("full_name", "").strip(),
                                          f.get("user_level") or 1, f.get("user_group", ""),
                                          f.get("phone_login", "").strip())]
            elif action == "copy":
                ch = [svc.copy_user_change(f.get("user", "").strip(), f.get("source_user", ""),
                                           f.get("full_name", "").strip())]
            elif action == "bulk":
                up = request.files.get("csv_file")
                if not up:
                    abort(400, description="Choose a CSV file.")
                text = up.read().decode("utf-8-sig", errors="replace")
                ch = svc.bulk_user_changes(list(csv.DictReader(io.StringIO(text))))
            elif action in ("edit", "reset", "deactivate", "activate", "delete"):
                user = f.get("user", "")
                back = f"/users/{user}"
                if action == "edit":
                    fields = {k: f.get(k) for k in ("full_name", "user_level", "user_group", "active", "phone_login")}
                    ch = svc.user_changes(user, fields)
                elif action == "reset":
                    ch = svc.user_changes(user, {"reset_password": True})
                elif action == "deactivate":
                    ch = svc.user_changes(user, {"active": "N"})
                elif action == "activate":
                    ch = svc.user_changes(user, {"active": "Y"})
                else:
                    ch = [svc.delete_user_change(user)]
            elif action == "bulk_deactivate":
                ch = [x for u in f.getlist("users") for x in svc.user_changes(u, {"active": "N"})]
            else:
                abort(400, description="unknown action")
        except GuardrailViolation as e:
            return problems_page(e, back)
        except ValueError as e:
            return problems_page(GuardrailViolation([str(e)]), back)
        return preview(ch, "users", back, note=f.get("note", "")[:200])

    @app.route("/users/template.csv")
    @login_required
    def users_template():
        body = "user,full_name,user_level,user_group,phone_login,copy_from\n" \
               "agent101,Sample Agent,1,AGENTS,,\nagent102,Copied Agent,,,,agent101\n"
        return Response(body, mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=users_template.csv"})

    # ============================================================== teams
    @app.route("/teams")
    @login_required
    def teams_page():
        groups = visible_groups()
        roll = {}
        if svc.analytics is not None:
            try:
                roll = {r["user_group"]: r for r in svc.analytics_query(actor(), "teams", days=28)}
            except Exception:
                roll = {}
        derived = any(g.extra.get("derived") for g in groups)
        return render_template("teams.html", groups=groups, roll=roll, derived=derived,
                               campaigns=[c.campaign_id for c in scoped_snapshot().campaigns])

    @app.route("/teams/<group>")
    @login_required
    def team_page(group):
        g = next((x for x in visible_groups() if x.user_group == group), None)
        if g is None:
            abort(404, description=f"No team {group} in your scope.")
        try:
            g = svc.backend.get_user_group(group) or g
        except Exception:
            pass
        members = [u for u in visible_users() if u.user_group == group]
        others = [x.user_group for x in visible_groups() if x.user_group != group]
        camps = [c.campaign_id for c in svc.snapshot(actor=actor()).campaigns]
        if actor().full_scope:
            camps = ["-ALL-CAMPAIGNS-"] + camps
        stats = None
        if svc.analytics is not None:
            try:
                rows = svc.analytics_query(actor(), "agents", groups=[group], days=28)
                stats = {r["user"]: r for r in rows}
            except Exception:
                stats = None
        return render_template("team_edit.html", g=g, members=members, others=others, campaigns=camps,
                               protected=group in svc.settings.guardrails.get("protected_user_groups", []),
                               stats=stats)

    @app.route("/teams/preview", methods=["POST"])
    @admin_required
    def teams_preview():
        f = request.form
        action = f.get("action", "")
        group = f.get("group", "").strip()
        back = f"/teams/{group}" if action != "create" else "/teams"
        try:
            if action == "create":
                ch = [svc.new_group_change(group, f.get("group_name", "").strip(), f.getlist("campaigns"))]
            elif action == "edit":
                camps = f.getlist("campaigns") if f.get("campaigns_shown") else None
                ch = svc.group_changes(group, group_name=f.get("group_name"), allowed_campaigns=camps)
            elif action == "move":
                ch = svc.move_user_changes(f.getlist("users"), f.get("to_group", ""))
            elif action == "add_members":
                ch = svc.move_user_changes([u for u in f.get("add_users", "").replace(",", " ").split() if u], group)
            elif action == "delete":
                ch = [svc.delete_group_change(group)]
            else:
                abort(400, description="unknown action")
        except GuardrailViolation as e:
            return problems_page(e, back)
        return preview(ch, "groups", back)

    # ========================================================== analytics
    @app.route("/analytics")
    @login_required
    def analytics_home():
        return lists_analytics()

    @app.route("/analytics/lists")
    @login_required
    def lists_analytics():
        need_analytics()
        lists = q("lists")
        camps = q("campaigns")
        by = request.args.get("slice", "hour")
        if by not in SLICE_LABELS:
            by = "hour"
        sl = q("slice", by=by)
        chart = svg_bars(sl, "contact_rate")
        chart2 = svg_bars(sl, "conv_per_dial")
        since, until = current_range()
        return render_template("an_lists.html", lists=lists, camps=camps, slice_rows=sl, slice_by=by,
                               slice_labels=SLICE_LABELS, chart=chart, chart2=chart2, since=since, until=until,
                               rng=range_args())

    @app.route("/analytics/agents")
    @login_required
    def agents_analytics():
        need_analytics()
        metric = request.args.get("metric", "sales")
        agents = q("agents")
        teams = q("teams")
        board = q("leaderboard", metric=metric, min_contacts=request.args.get("min_contacts", type=int) or 20)
        since, until = current_range()
        return render_template("an_agents.html", agents=agents, teams=teams, board=board, metric=metric,
                               since=since, until=until, rng=range_args())

    @app.route("/analytics/heatmap")
    @login_required
    def heatmap_analytics():
        need_analytics()
        metric = request.args.get("metric", "contact_rate")
        if metric not in LIST_METRIC_LABELS:
            metric = "contact_rate"
        rows = request.args.get("rows", "list")
        cols = request.args.get("cols", "hour")
        if rows not in ("list", "dow", "campaign") or cols not in ("hour", "dow") or rows == cols:
            rows, cols = "list", "hour"
        hm = q("heatmap", metric=metric, rows=rows, cols=cols)
        grid = []
        for r, rl in zip(hm["rows"], hm["row_labels"]):
            cells = []
            for c in hm["cols"]:
                cell = hm["cells"].get((r, c))
                v = cell["value"] if cell else None
                cells.append({"v": v, "cls": heat_class(v, hm["min"], hm["max"]), "n": cell["dials"] if cell else 0})
            grid.append({"label": rl, "cells": cells})
        since, until = current_range()
        return render_template("an_heatmap.html", hm=hm, grid=grid, metric=metric, metrics=LIST_METRIC_LABELS,
                               rows=rows, cols=cols, since=since, until=until, rng=range_args())

    @app.route("/analytics/trends")
    @login_required
    def trends_analytics():
        need_analytics()
        agent = request.args.get("agent") or None
        labels = AGENT_METRIC_LABELS if agent else LIST_METRIC_LABELS
        metric = request.args.get("metric")
        if metric not in labels:
            metric = next(iter(labels))
        lst = None if agent else request.args.get("list") or None
        kw = {"metric": metric}
        if agent:
            kw["users"] = [agent]
        elif lst:
            kw["lists"] = [lst]
        rng = range_args()
        t = svc.analytics_query(actor(), "agent_trend" if agent else "trend", campaigns=campaign_filter(),
                                **{**rng, "days": request.args.get("days", type=int) or 120}, **kw)
        daily = t["daily"]
        vals = [d["value"] for d in daily] + [d["rolling_7d"] for d in daily] + [d["rolling_28d"] for d in daily]
        vv = [v for v in vals if v is not None]
        lo, hi = (min(vv), max(vv)) if vv else (0, 1)
        charts = {k: svg_series([d[k] for d in daily], vmin=lo, vmax=hi) for k in ("value", "rolling_7d", "rolling_28d")}
        list_ids = [r["list_id"] for r in q("lists")]
        dow = [] if agent else q("slice", by="dow")      # list-level patterns only
        dom = [] if agent else q("slice", by="dom")
        agent_ids = [r["user"] for r in q("agents")]
        return render_template("an_trends.html", t=t, charts=charts, metric=metric, metrics=labels,
                               agent_ids=agent_ids, sel_agent=agent or "", list_ids=list_ids, sel_list=lst or "", first=daily[0]["day"] if daily else "",
                               last=daily[-1]["day"] if daily else "", dow=dow, dom=dom,
                               dow_chart=svg_bars(dow, metric if metric in dow[0] else "contact_rate") if dow else None,
                               dom_chart=svg_bars(dom, metric if dom and metric in dom[0] else "contact_rate", width=860)
                               if dom else None, rng=rng)

    @app.route("/analytics/export/<kind>.csv")
    @login_required
    def analytics_export(kind):
        need_analytics()
        from ..analytics import queries as qq
        if kind not in ("lists", "agents", "teams", "leaderboard", "heatmap", "trend", "slice"):
            abort(404)
        kw: Dict[str, Any] = {}
        if kind == "slice":
            kw["by"] = request.args.get("by", "hour")
        if kind in ("heatmap", "trend"):
            kw["metric"] = request.args.get("metric", "contact_rate")
        agent = request.args.get("agent") if kind == "trend" else None
        if agent:
            kw["users"] = [agent]
            if kw["metric"] not in AGENT_METRIC_LABELS:
                kw["metric"] = "conversion_rate"
        data = q("agent_trend" if agent else kind, **kw)
        if kind == "heatmap":
            data = qq.heatmap_rows(data)
        elif kind == "trend":
            data = [{k: d[k] for k in ("day", "value", "rolling_7d", "rolling_28d",
                                       "contacts" if agent else "dials", "sales")}
                    for d in data["daily"]]
        audit.write(action="export", user=actor().name, role=actor().role, ip=actor().ip, kind=kind,
                    rows=len(data))
        return Response(qq.to_csv(data), mimetype="text/csv",
                        headers={"Content-Disposition": f"attachment; filename=vicikit_{kind}.csv"})

    # ============================================================ balancer
    def _at():
        at = request.values.get("at") or ""
        try:
            return datetime.strptime(at, "%Y-%m-%dT%H:%M") if at else None
        except ValueError:
            return None

    @app.route("/balancer")
    @login_required
    def balancer_page():
        model, err, recs, idx = None, "", [], {}
        if svc.models is None:
            err = "No model registry configured (analytics.models_dir)."
        else:
            idx = svc.models.index()
            try:
                model = svc.active_model()
                recs = svc.balancer_recommendations(actor(), campaign_filter(), _at())
            except VicidialError as e:
                err = str(e)
        active = next((v for v in idx.get("versions", []) if v["version"] == idx.get("active")), None)
        from ..analytics.balancer import OBJECTIVES, UNITS
        calib = {}
        if active and recs:
            bt = svc.models.backtest_for(active["version"])
            for r in recs:          # recs are already limited to the caller's campaigns
                target = OBJECTIVES.get(r.objective, "appt")
                calib[r.campaign_id] = calibration_view(bt, r.campaign_id, target)
        units = {r.campaign_id: UNITS.get(OBJECTIVES.get(r.objective), "conversions") for r in recs}
        return render_template("balancer.html", calib=calib, units=units, recs=recs, model=model, err=err, active=active,
                               versions=list(reversed(idx.get("versions", [])))[:8], at=request.args.get("at", ""))

    @app.route("/balancer/preview", methods=["POST"])
    @admin_required
    def balancer_preview():
        cid = request.form.get("campaign", "")
        try:
            recs = svc.balancer_recommendations(actor(), [cid], _at())
        except VicidialError as e:
            return problems_page(GuardrailViolation([str(e)]), "/balancer")
        if not recs:
            return problems_page(GuardrailViolation([f"no recommendation for {cid}"]), "/balancer")
        r = recs[0]
        return preview(r.to_changes(), "balancer", "/balancer", note=f"balancer v2 {r.model_version}",
                       explain=r.explanations())
