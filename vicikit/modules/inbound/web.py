"""Inbound dashboard blueprint: wallboard, calls + call detail, IVR funnel, agents, lab/topology.

All pages sit behind the core login (see docs/ARCHITECTURE.md). The live wallboard refreshes with the core's
``data-refresh-url`` mechanism (no inline JS: the dashboard CSP is script-src 'self'; charts are inline SVG).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo

from flask import (Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for)
from markupsafe import Markup

from ...dashboard.auth import admin_required
from . import tenants as T
from .sim import OfflineSim
from .stats import Stats
from .store import InboundStore

WINDOWS = [("today", "Today"), ("hour", "Last hour"), ("4h", "Last 4 h"), ("24h", "Last 24 h"), ("7d", "Last 7 days"), ("all", "All data")]


def get_runtime(ctx):
    rt = ctx.extensions.get("inbound")
    if rt is None:
        store = InboundStore(ctx)
        rt = ctx.extensions["inbound"] = {"store": store, "stats": Stats(store, ctx.timezone)}
    return rt


def fmt_dur(sec) -> str:
    if sec is None:
        return "–"
    sec = int(round(float(sec)))
    if sec < 60:
        return f"{sec}s"
    m, s = divmod(sec, 60)
    if m < 60:
        return f"{m}m{s:02d}s"
    return f"{m // 60}h{m % 60:02d}m"


def svg_bars(rows, tz: str, width: int = 960, height: int = 170) -> Markup:
    """Stacked hourly bars: answered (green) + abandoned (red) per hour."""
    if not rows:
        return Markup('<div class="muted">No calls in this window.</div>')
    z = ZoneInfo(tz)
    mx = max((r["offered"] for r in rows), default=1) or 1
    n = len(rows)
    pad_l, pad_b, pad_t = 34, 30, 8
    bw = max(3.0, (width - pad_l - 6) / max(n, 1) - 2)
    ph = height - pad_b - pad_t
    out = [f'<svg class="chart" viewBox="0 0 {width} {height}" role="img" aria-label="Calls per hour">']
    for frac in (0, .5, 1):
        y = pad_t + ph * (1 - frac)
        out.append(f'<line x1="{pad_l}" x2="{width - 4}" y1="{y:.1f}" y2="{y:.1f}" stroke="#e3e7ee"/>')
        out.append(f'<text x="{pad_l - 4}" y="{y + 4:.1f}" text-anchor="end" font-size="10" fill="#6b7686">{int(mx * frac)}</text>')
    for i, r in enumerate(rows):
        x = pad_l + i * (bw + 2)
        h_off = ph * r["offered"] / mx
        h_ab = ph * (r["abandoned"] or 0) / mx
        h_ans = ph * (r["answered"] or 0) / mx
        y0 = pad_t + ph
        out.append(f'<rect x="{x:.1f}" y="{y0 - h_ans:.1f}" width="{bw:.1f}" height="{h_ans:.1f}" fill="#2fa36b"/>')
        out.append(f'<rect x="{x:.1f}" y="{y0 - h_ans - h_ab:.1f}" width="{bw:.1f}" height="{h_ab:.1f}" fill="#d64a3f"/>')
        rest = h_off - h_ans - h_ab
        if rest > 0.5:
            out.append(f'<rect x="{x:.1f}" y="{y0 - h_off:.1f}" width="{bw:.1f}" height="{rest:.1f}" fill="#b9c6e4"/>')
        d = dt.datetime.fromtimestamp(r["hr"], z)
        if n <= 30 or d.hour % 6 == 0:
            lab = d.strftime("%H") if n > 30 else d.strftime("%a %H") if d.hour == 0 else d.strftime("%H")
            out.append(f'<text x="{x + bw / 2:.1f}" y="{height - 14}" text-anchor="middle" font-size="10" fill="#6b7686">{lab}</text>')
    out.append("</svg>")
    return Markup("".join(out))


def svg_hbar(value, maxv, color="#1f5eff", w=120, h=10) -> Markup:
    maxv = maxv or 1
    fw = max(0.0, min(1.0, (value or 0) / maxv)) * w
    return Markup(f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" class="hbar"><rect width="{w}" height="{h}" rx="3" fill="#eef0f4"/>'
                  f'<rect width="{fw:.1f}" height="{h}" rx="3" fill="{color}"/></svg>')


def blueprint(ctx):
    bp = Blueprint("inbound", __name__, template_folder="templates", static_folder="static", static_url_path="/static")
    bp.public_endpoints = ()

    def R():
        return get_runtime(ctx)

    def tz():
        return ctx.timezone

    @bp.app_template_filter("dur")
    def _dur(v):
        return fmt_dur(v)

    @bp.app_template_filter("hhmmss")
    def _hms(ts):
        if not ts:
            return "–"
        return dt.datetime.fromtimestamp(float(ts), ZoneInfo(tz())).strftime("%H:%M:%S")

    @bp.app_template_filter("when")
    def _when(ts):
        if not ts:
            return "–"
        return dt.datetime.fromtimestamp(float(ts), ZoneInfo(tz())).strftime("%a %b %d %H:%M:%S")

    @bp.app_template_filter("phone")
    def _phone(n):
        n = str(n or "")
        return f"({n[:3]}) {n[3:6]}-{n[6:]}" if len(n) == 10 and n.isdigit() else (n or "–")

    @bp.app_template_global("hbar")
    def _hbar(*a, **k):
        return svg_hbar(*a, **k)

    def common(**kw):
        kw.update(windows=WINDOWS, tenants_cfg=T.TENANTS, queues_cfg=T.QUEUES, sla=T.SLA_SECONDS, tzname=tz())
        return kw

    def args():
        win = request.args.get("window", "today")
        ten = request.args.get("tenant") or None
        if ten and ten not in T.TENANTS:
            ten = None
        return win if win in dict(WINDOWS) else "today", ten

    def wb_data():
        R()["store"].sync()
        win, ten = args()
        return win, ten, R()["stats"].wallboard(win, ten)

    @bp.route("/")
    def wallboard():
        win, ten, wb = wb_data()
        rows = R()["stats"].hourly(wb["since"] if win != "hour" else time.time() - 6 * 3600, ten)
        live = R()["stats"].calls(0, tenant=ten, status="live", limit=40)
        return render_template("inbound/wallboard.html", **common(wb=wb, win=win, ten=ten, chart=svg_bars(rows, tz()),
                                                                  live=live, refresh=3, nav_page="wallboard"))

    @bp.route("/_live")
    def wallboard_live():
        win, ten, wb = wb_data()
        rows = R()["stats"].hourly(wb["since"] if win != "hour" else time.time() - 6 * 3600, ten)
        live = R()["stats"].calls(0, tenant=ten, status="live", limit=40)
        return render_template("inbound/_wallboard_body.html", **common(wb=wb, win=win, ten=ten, chart=svg_bars(rows, tz()), live=live))

    @bp.route("/calls")
    def calls():
        R()["store"].sync()
        win, ten = args()
        status = request.args.get("status") or None
        queue = request.args.get("queue") or None
        q = (request.args.get("q") or "").strip() or None
        rows = R()["stats"].calls(R()["stats"].since(win), ten, queue, status, limit=int(request.args.get("limit", 150)), q=q)
        return render_template("inbound/calls.html", **common(rows=rows, win=win, ten=ten, status=status, queue=queue, q=q or "",
                                                              nav_page="calls"))

    @bp.route("/call/<path:call_id>")
    def call(call_id):
        R()["store"].sync()
        c = R()["stats"].call(call_id)
        if not c:
            abort(404)
        evs = ctx.bus.read(call_id=call_id, limit=500)
        rec_ok = bool(c.get("recording")) and _rec_path(ctx, c["recording"]) is not None
        return render_template("inbound/call.html", **common(c=c, evs=evs, rec_ok=rec_ok, nav_page="calls",
                                                             is_admin=session.get("role") == "admin",
                                                             pretty=lambda d: json.dumps(d, sort_keys=True)))

    @bp.route("/recording/<path:call_id>")
    @admin_required
    def recording(call_id):
        c = R()["stats"].call(call_id)
        p = _rec_path(ctx, (c or {}).get("recording"))
        if not p:
            abort(404)
        ctx.audit.write(action="inbound.recording.play", user=session.get("user", "?"), call_id=call_id)
        return send_file(p, mimetype="audio/wav", conditional=True)

    @bp.route("/ivr")
    def ivr():
        R()["store"].sync()
        win, ten = args()
        return render_template("inbound/ivr.html", **common(funnels=R()["stats"].ivr_funnel(R()["stats"].since(win), ten),
                                                            win=win, ten=ten, spec=T.IVRS, nav_page="ivr"))

    @bp.route("/agents")
    def agents():
        R()["store"].sync()
        win, ten = args()
        ag = R()["stats"].agents(R()["stats"].since(win), ten)
        mx = max([a["handled"] for a in ag] or [1]) or 1
        return render_template("inbound/agents.html", **common(agents=ag, win=win, ten=ten, maxh=mx, nav_page="agents"))

    @bp.route("/settings")
    @admin_required
    def settings():
        hb = {}
        p = ctx.module_state("inbound") / "runtime.json"
        if p.exists():
            try:
                hb = json.loads(p.read_text())
                hb["age"] = time.time() - hb.get("ts", 0)
            except Exception:
                hb = {}
        cfg = ctx.module_config("inbound")
        safe = {k: v for k, v in cfg.items() if not any(s in k for s in ("pass", "secret", "token"))}
        return render_template("inbound/settings.html", **common(hb=hb, cfg=safe, agents_cfg=T.AGENTS, ivrs=T.IVRS,
                                                                  gates=ctx.bus.gates(), nav_page="settings",
                                                                  events=ctx.bus.log.count("call.") if ctx.bus.log else 0))

    @bp.route("/simulate", methods=["POST"])
    @admin_required
    def simulate():
        days = max(1, min(14, int(request.form.get("days", 2))))
        evs = OfflineSim(ctx, seed=int(request.form.get("seed", 7))).generate(days=days)
        ctx.audit.write(action="inbound.simulate_history", user=session.get("user", "?"), days=days, events=len(evs))
        flash(f"Generated {len(evs)} synthetic events ({days} day(s) of history, system=sim).", "ok")
        return redirect(url_for("inbound.settings"))

    return bp


def _rec_path(ctx, uri: Optional[str]) -> Optional[str]:
    """Resolve a recording URI to a file, only inside the configured recordings dir (no path traversal)."""
    if not uri or not uri.startswith("file://"):
        return None
    root = os.path.realpath(ctx.module_config("inbound").get("recordings_dir", "/opt/ivrlab/recordings"))
    p = os.path.realpath(uri[7:])
    return p if p.startswith(root + os.sep) and os.path.isfile(p) else None
