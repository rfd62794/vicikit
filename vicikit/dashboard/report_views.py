"""/reports: the report builder (dimensions x metrics, compare, drill-down, saved views, export)."""
from __future__ import annotations

import io
from typing import Any, Dict, List
from urllib.parse import urlencode

from flask import Response, abort, redirect, render_template, request, url_for

from ..analytics import reports as R
from .auth import login_required

FILTER_KEYS = ("campaign", "list_type", "list", "team", "agent", "dow", "hour", "dom")
METRIC_LABELS = {
    "dials": "Dials", "contacts": "Contacts", "am": "AM", "drops": "Drops", "sales": "Sales", "appts": "Appts",
    "xfers": "Transfers", "xfer_sales": "Closed xfers", "contact_rate": "Contact %", "am_rate": "AM %",
    "drop_rate": "Drop %", "conv_per_dial": "Sales/100 dials", "conv_per_contact": "Sales/contact %",
    "appt_per_dial": "Appts/100 dials", "appt_per_contact": "Appts/contact %", "xfer_per_contact": "Xfer/contact %",
    "xfer_close_rate": "Xfer close %", "xfer_sale_per_dial": "Closed xfers/100 dials", "dials_per_hour": "Dials/hr",
    "calls": "Calls", "talk_sec": "Talk s", "wait_sec": "Wait s", "pause_sec": "Pause s", "dispo_sec": "Dispo s",
    "dead_sec": "Dead s", "conversion_rate": "Sales/contact %", "sales_per_hour": "Sales/hr", "appt_rate": "Appts/contact %",
    "appts_per_hour": "Appts/hr", "xfer_rate": "Xfer/contact %", "utilization": "Utilization %",
    "avg_talk_sec": "Avg talk s", "wait_per_call": "Wait/call s", "logged_sec": "Logged s"}
DIM_LABELS = {"campaign": "Campaign", "list": "List", "list_type": "List type", "agent": "Agent", "team": "Team",
              "hour": "Hour", "dow": "Weekday", "dom": "Day of month", "day": "Date", "week": "Week", "month": "Month"}
LOWER_IS_BETTER = {"drop_rate", "am_rate", "wait_per_call", "pause_sec"}


def spec_from_args(args) -> Dict[str, Any]:
    level = args.get("level", "list") if args.get("level") in ("list", "agent") else "list"
    by = [b for b in (args.get("by") or "").split(",") if b] or ["campaign"]
    metrics = [m for m in (args.get("metrics") or "").split(",") if m] or args.getlist("m") or None
    filters: Dict[str, List] = {}
    for k in FILTER_KEYS:
        v = args.get(f"f_{k}", "").strip()
        if v:
            filters[k] = [x.strip() for x in v.split(",") if x.strip()]
    spec = {"level": level, "by": by, "metrics": metrics, "filters": filters,
            "compare": args.get("compare") or None, "sort": args.get("sort") or None,
            "since": args.get("since") or None, "until": args.get("until") or None}
    if not spec["since"] and args.get("days"):
        spec["days"] = int(args.get("days"))
    return spec


def spec_to_args(spec: Dict[str, Any]) -> Dict[str, str]:
    a = {"level": spec.get("level", "list"), "by": ",".join(spec.get("by") or []),
         "metrics": ",".join(spec.get("metrics") or [])}
    for k in ("since", "until", "compare", "sort"):
        if spec.get(k) and not isinstance(spec[k], dict):
            a[k] = str(spec[k])
    for k, v in (spec.get("filters") or {}).items():
        if v:
            a[f"f_{k}"] = ",".join(str(x) for x in v)
    return a


def register(app, *, svc, actor, campaign_filter, audit):
    def need():
        if svc.analytics is None:
            abort(404, description="Analytics is not configured for this client (analytics: in the YAML).")

    def build_spec():
        spec = spec_from_args(request.args)
        if request.args.get("view"):
            v = svc.views.get(request.args["view"], actor().name) if svc.views else None
            if not v:
                abort(404, description="No such saved view.")
            spec = dict(v["spec"])
            for k in ("since", "until"):                 # a saved view can be re-run over another period
                if request.args.get(k):
                    spec[k] = request.args[k]
        sel = campaign_filter()
        if sel and not (spec.get("filters") or {}).get("campaign"):
            spec.setdefault("filters", {})["campaign"] = sel
        days = spec.pop("days", None)
        if days and not spec.get("since"):
            from datetime import datetime, timedelta
            last = svc.analytics.span()["last_day"] or datetime.now().strftime("%Y-%m-%d")
            spec["until"] = spec.get("until") or last
            spec["since"] = (datetime.strptime(spec["until"], "%Y-%m-%d") - timedelta(days=days - 1)).strftime(
                "%Y-%m-%d")
        return spec

    @app.route("/reports")
    @login_required
    def reports_page():
        need()
        spec = build_spec()
        err, res = "", None
        try:
            res = svc.report(actor(), spec)
        except ValueError as e:
            err = str(e)
        level = spec.get("level", "list")
        drill_links = []
        if res:
            for row in res["rows"]:
                nxt = res.get("drill_next")
                drill_links.append(url_for("reports_page", **spec_to_args(R.drill(res["spec"], row))) if nxt else None)
        chart = None
        if res and len(res["spec"]["by"]) == 1 and res["rows"]:
            from .admin_views import svg_bars
            m = res["spec"]["metrics"][0]
            dim = res["spec"]["by"][0]
            rows = [{"label": R.label(dim, r[dim]), m: r.get(m)} for r in res["rows"][:60]]
            chart = {"metric": m, "svg": svg_bars(rows, m, width=760)}
        return render_template("reports.html", spec=spec, res=res, err=err, level=level,
                               dims=[d for d, v in R.DIMENSIONS.items() if level in v[2]],
                               metrics=R.metrics_for(level), metric_labels=METRIC_LABELS, dim_labels=DIM_LABELS,
                               lower_better=LOWER_IS_BETTER, drill_links=drill_links, chart=chart,
                               views=svc.report_views(actor()), label=R.label, args=spec_to_args(res["spec"])
                               if res else spec_to_args(spec), filter_keys=FILTER_KEYS,
                               export_qs=urlencode(spec_to_args(res["spec"]) if res else {}))

    @app.route("/reports/export.<fmt>")
    @login_required
    def reports_export(fmt):
        need()
        if fmt not in ("csv", "parquet"):
            abort(404)
        res = svc.report(actor(), build_spec())
        rows = res["rows"]
        audit.write(action="export", user=actor().name, role=actor().role, ip=actor().ip, kind=f"report.{fmt}",
                    rows=len(rows), spec=res["spec"])
        if fmt == "csv":
            from ..analytics.queries import to_csv
            return Response(to_csv(rows), mimetype="text/csv",
                            headers={"Content-Disposition": "attachment; filename=vicikit_report.csv"})
        import pyarrow as pa
        import pyarrow.parquet as pq
        buf = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows), buf, compression="zstd")
        return Response(buf.getvalue(), mimetype="application/vnd.apache.parquet",
                        headers={"Content-Disposition": "attachment; filename=vicikit_report.parquet"})

    @app.route("/reports/views", methods=["POST"])
    @login_required
    def reports_save_view():
        need()
        f = request.form
        spec = spec_from_args(f)
        spec.pop("days", None)
        if not f.get("keep_dates"):
            spec["since"] = spec["until"] = None              # a view is a layout; dates follow the period picker
        try:
            svc.save_report_view(actor(), f.get("name", ""), spec, shared=bool(f.get("shared")))
        except (ValueError, PermissionError) as e:
            abort(400, description=str(e))
        return redirect(url_for("reports_page", view=f.get("name", "").strip()[:80]))

    @app.route("/reports/views/delete", methods=["POST"])
    @login_required
    def reports_delete_view():
        need()
        try:
            svc.delete_report_view(actor(), request.form.get("name", ""))
        except PermissionError as e:
            abort(403, description=str(e))
        return redirect(url_for("reports_page"))
