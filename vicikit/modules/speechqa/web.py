"""Speech QA dashboard blueprint (mounted at /m/speechqa; core login + CSRF apply)."""
from __future__ import annotations

import os
import re
import tempfile
import time

from flask import Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for

from vicikit.dashboard.auth import admin_required

from . import engine as eng
from . import viz
from .coaching import TIPS
from .diarize import overlaps, silences

CRIT_LABEL = {"missing_disclosure": "Missing required disclosure", "prohibited_phrase": "Prohibited phrase",
              "dnc_not_honored": "Do-not-call request not honored", "watch": "Watchlist phrase"}


def blueprint(ctx):
    bp = Blueprint("speechqa", __name__, template_folder="templates", static_folder="static")
    q = lambda: eng.get(ctx)  # noqa: E731

    @bp.app_template_filter("score_color")
    def _sc(v):
        return viz.score_color(v)

    @bp.app_template_filter("score_class")
    def _scc(v):
        return "sq-n" if v is None else "sq-g" if v >= 80 else "sq-m" if v >= 65 else "sq-b"

    @bp.app_template_filter("score_cclass")
    def _sccc(v):
        return "" if v is None else "sq-cg" if v >= 80 else "sq-cm" if v >= 65 else "sq-cb"

    @bp.app_template_filter("qa_ts")
    def _ts(sec):
        sec = float(sec or 0)
        return f"{int(sec // 60)}:{sec % 60:04.1f}"

    def _mine(rows):
        """Only rows from campaigns in the signed-in user's scope."""
        camps = session.get("campaigns") or ["*"]
        return list(rows) if "*" in camps else [r for r in rows if r.get("campaign_id") in camps]

    def _filters():
        return {k: (request.args.get(k) or None) for k in ("agent", "team", "list_type", "since", "until")}

    @bp.route("/")
    def home():
        flt = _filters()
        ov = q().overview(**flt)
        agents = q().agents(**flt)
        worst = _mine(q().calls(order="worst", limit=500, **flt))[:6]
        recent_flags = _mine(q().flags(severity="critical", limit=500))[:6]
        return render_template("speechqa/overview.html", ov=ov, agents=agents, worst=worst, flags=recent_flags, flt=flt,
                               trend_svg=viz.line_chart(ov["trend"]), crit_svg=viz.hbars(ov["criteria"]),
                               crit_label=CRIT_LABEL, q_active="home", form=q().form)

    @bp.route("/calls")
    def calls():
        flt = _filters()
        mode = request.args.get("show", "")
        rows = _mine(q().calls(limit=200, flagged=mode == "flagged", failed=mode == "failed",
                               order=request.args.get("order", "recent"), **flt))
        return render_template("speechqa/calls.html", rows=rows, flt=flt, mode=mode, order=request.args.get("order", "recent"),
                               agents=[a["agent"] for a in q().agents()], list_types=sorted({r["list_type"] for r in q().calls(limit=500) if r["list_type"]}))

    @bp.route("/calls/<path:call_id>")
    def call(call_id):
        c = q().call(call_id)
        if not c or not _mine([c]):
            abort(404)
        tr, card = c["transcript"], c["card"]
        spans = tr.get("spans") or {}
        spans = {k: [tuple(s) for s in v] for k, v in spans.items()}
        if not spans:
            spans = {s: [(u["start"], u["end"]) for u in tr["utterances"] if u["speaker"] == s] for s in ("agent", "customer")}
        ev = {}
        for r in card.get("results", []):
            ev[r["id"]] = r
        gaps = ev.get("dead_air", {}).get("evidence") or []
        ovl = ev.get("interruptions", {}).get("evidence") or []
        utts = []
        for u in tr["utterances"]:
            fl = [f for f in c["flags"] if u["start"] - 0.8 <= f["t"] <= u["end"] + 0.1 and (f["kind"] != "missing_disclosure")]
            utts.append({**u, "flags": fl})
        return render_template("speechqa/call.html", c=c, card=card, utts=utts, metrics=card.get("metrics", {}),
                               timeline=viz.timeline(spans, tr.get("duration", c["duration"]), flags=[f for f in c["flags"] if f["t"] > 0],
                                                     gaps=gaps, overlaps=ovl),
                               tips=TIPS, crit_label=CRIT_LABEL, q_active="calls")

    @bp.route("/audio/<path:call_id>")
    def audio_file(call_id):
        c = q().store.one("SELECT audio_path, campaign_id FROM qa_calls WHERE call_id=?", (call_id,))
        if not c or not _mine([c]) or not c["audio_path"] or not os.path.exists(c["audio_path"]):
            abort(404)
        return send_file(c["audio_path"], conditional=True)

    @bp.route("/agents")
    def agents():
        rows = q().agents(**_filters())
        for r in rows:
            d = q().store.q("SELECT AVG(score) s FROM qa_calls WHERE agent=? AND status='scored' GROUP BY day ORDER BY day", (r["agent"],))
            r["spark"] = viz.spark([x["s"] for x in d])
        return render_template("speechqa/agents.html", rows=rows, q_active="agents")

    @bp.route("/agents/<agent>")
    def agent(agent):
        d = q().agent_detail(agent)
        if not d["summary"]:
            abort(404)
        return render_template("speechqa/agent.html", d=d, trend_svg=viz.line_chart(d["daily"]), crit_svg=viz.hbars(d["criteria"]),
                               q_active="agents")

    @bp.route("/coaching")
    def coaching():
        items = q().coaching.queue(status=request.args.get("status") or None, agent=request.args.get("agent") or None)
        by_agent = {}
        for it in items:
            by_agent.setdefault(it["agent"], []).append(it)
        # closing-the-loop evidence: pass rate for a coached criterion before vs after the item was closed
        for it in items:
            if it["status"] == "done" and it["closed_at"]:
                r = q().store.one("""SELECT AVG(CASE WHEN c.started_at < ? THEN r.passed END) before, AVG(CASE WHEN c.started_at >= ? THEN r.passed END) after,
                                     SUM(c.started_at >= ?) n_after FROM qa_results r JOIN qa_calls c USING(call_id)
                                     WHERE c.agent=? AND r.criterion=? AND r.applicable=1""",
                                  (it["closed_at"], it["closed_at"], it["closed_at"], it["agent"], it["criterion"]))
                it["impact"] = r
        return render_template("speechqa/coaching.html", items=items, by_agent=by_agent, summary=q().coaching.summary(),
                               status=request.args.get("status", ""), labels=q().form.labels(), q_active="coaching")

    @bp.route("/coaching/<int:item_id>", methods=["POST"])
    @admin_required
    def coaching_update(item_id):
        status = request.form.get("status", "assigned")
        try:
            row = q().coaching.set_status(item_id, status, by=g.user, coach=request.form.get("coach", ""),
                                          note=request.form.get("note", ""))
            ctx.audit.write(action="speechqa.coaching", user=g.user, item=item_id, status=status, agent=row["agent"],
                            criterion=row["criterion"])
            flash(f"Coaching item {item_id}: {status}", "ok")
        except ValueError as e:
            flash(str(e), "error")
        return redirect(request.referrer or url_for("speechqa.coaching"))

    @bp.route("/compliance")
    def compliance():
        sev = request.args.get("severity") or None
        kind = request.args.get("kind") or None
        flags = _mine(q().flags(severity=sev, kind=kind, agent=request.args.get("agent") or None, limit=300))
        ov = q().overview()
        return render_template("speechqa/compliance.html", flags=flags, ov=ov, sev=sev, kind=kind, crit_label=CRIT_LABEL,
                               watch=eng.WATCHLIST, form=q().form, q_active="compliance")

    @bp.route("/quality")
    def quality():
        acc = q().accuracy()
        sessions = q().calibration.sessions()
        cal = q().calibration.report(sessions[0]["session_id"]) if sessions else None
        return render_template("speechqa/quality.html", acc=acc, cal=cal, labels=q().form.labels(), engine=q().engine_label(),
                               acc_svg=viz.hbars([{"label": c["label"], "pass_rate": c["accuracy"]} for c in acc["criteria"]]),
                               q_active="quality")

    @bp.route("/scorecard")
    def scorecard():
        return render_template("speechqa/scorecard.html", form=q().form, q_active="scorecard")

    @bp.route("/process", methods=["POST"])
    @admin_required
    def process():
        r = q().consume()
        ctx.audit.write(action="speechqa.process", user=g.user, scored=r["scored"], errors=len(r["errors"]))
        flash(f"Scored {r['scored']} new recording(s)" + (f"; {len(r['errors'])} error(s)" if r["errors"] else ""),
              "ok" if not r["errors"] else "error")
        return redirect(url_for("speechqa.home"))

    @bp.route("/upload", methods=["POST"])
    @admin_required
    def upload():
        """Raw-body upload (``application/octet-stream``; CSRF in ``X-CSRF-Token``): the core's 256 KB form limit stays in
        force for every other POST, this route lifts it to 64 MB for the audio body only."""
        from flask import jsonify
        request.max_content_length = 64 * 1024 * 1024
        name = re.sub(r"[^A-Za-z0-9_.-]", "_", os.path.basename(request.args.get("filename", "upload.wav")))[:60]
        if not re.search(r"\.(wav|mp3|ogg|m4a|flac)$", name, re.I):
            return jsonify(error="Unsupported file type (wav, mp3, ogg, m4a, flac)"), 400
        data = request.get_data()
        if not data:
            return jsonify(error="empty upload"), 400
        dest = q().audio_dir / "uploads"
        dest.mkdir(parents=True, exist_ok=True)
        stamp = int(time.time())
        path = str(dest / f"{stamp}-{name}")
        with open(path, "wb") as fh:
            fh.write(data)
        cid = f"upload:{stamp}-{os.path.splitext(name)[0]}"
        try:
            q().score_file(path, call_id=cid, meta={"source": "upload", "agent": request.args.get("agent") or "unknown",
                                                    "list_type": request.args.get("list_type") or ""})
            q().store.rollup_agent_daily()
            q().sync_warehouse()
        except Exception as e:
            return jsonify(error=f"Could not score that file: {e}"), 422
        ctx.audit.write(action="speechqa.upload", user=g.user, call_id=cid)
        return jsonify(call_id=cid, url=url_for("speechqa.call", call_id=cid))

    return bp
