"""CRM dashboard pages (mounted at ``/m/crm``) and the JSON screen-pop API. Every route needs the core login; every
write is admin-only, CSRF-protected (core check) and audited by the service."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict

from flask import (Blueprint, abort, flash, g, jsonify, redirect, render_template, request, session, url_for)

from ...core.actor import Actor
from ...dashboard.auth import admin_required
from .service_base import CrmError, norm_phone


def make_blueprint(ctx) -> Blueprint:
    bp = Blueprint("crm", __name__, template_folder="templates", static_folder="static")

    def svc():
        return ctx.extensions["crm"]

    def actor() -> Actor:
        return Actor(name=session.get("user", ""), role=session.get("role", "viewer"), kind="web",
                     campaigns=list(session.get("campaigns") or ["*"]),
                     user_groups=list(session.get("user_groups") or ["*"]), ip=request.remote_addr or "")

    def parse_local(v: str) -> float:
        dt = datetime.fromisoformat(v)
        return (dt.replace(tzinfo=svc().tz) if dt.tzinfo is None else dt).timestamp()

    def back(default_endpoint="crm.leads", **kw):
        return redirect(request.form.get("next") or url_for(default_endpoint, **kw))

    def safe(fn):
        """Turn service errors into flash messages on the page the user came from."""
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except (CrmError, ValueError) as e:
                flash(str(e), "error")
                return redirect(request.form.get("next") or request.referrer or url_for("crm.home"))
            except PermissionError as e:
                return render_template("crm/error.html", message=str(e)), 403
        wrapper.__name__ = fn.__name__
        return wrapper

    @bp.errorhandler(CrmError)
    def _crm_err(e):
        return render_template("crm/error.html", message=str(e)), 404

    @bp.errorhandler(PermissionError)
    def _perm(e):
        return render_template("crm/error.html", message=str(e)), 403

    # ------------------------------------------------------------------ pages
    @bp.route("/")
    def home():
        s, a = svc(), actor()
        industry = request.args.get("industry") or None
        return render_template("crm/home.html", st=s.stats(a, industry), industry=industry, industries=s.industries(),
                               queue=s.next_leads(a, industry=industry, limit=8),
                               due=s.callbacks(a, due_before=s.now() + 4 * 3600, industry=industry, limit=8),
                               health=s.health(), fmt=s.fmt_ts)

    @bp.route("/leads")
    def leads():
        s, a = svc(), actor()
        f = {k: request.args.get(k) or None for k in ("status", "industry", "stage", "owner", "q", "tier", "category")}
        page = max(1, int(request.args.get("page", 1)))
        r = s.list_leads(a, **f, sort=request.args.get("sort", "recent"), limit=40, offset=(page - 1) * 40)
        stages = s.pipeline(f["industry"])["stages"] if f["industry"] else []
        qs = {**{k: v for k, v in f.items() if v}, "sort": request.args.get("sort", "recent")}
        return render_template("crm/leads.html", qs=qs, r=r, f=f, page=page, pages=max(1, -(-r["total"] // 40)),
                               industries=s.industries(), stages=stages, sort=request.args.get("sort", "recent"))

    @bp.route("/lead/<int:lead_id>")
    def lead(lead_id):
        s, a = svc(), actor()
        l = s.lead(lead_id, actor=a)
        return render_template("crm/lead.html", l=l, tl=s.timeline(lead_id=lead_id, limit=80, actor=a),
                               calls=s.call_history(lead_id, actor=a), dispo=[d for d in s.dispositions(l["industry"])],
                               sh=s.stage_history(lead_id), pre=s.precheck(a, lead_id), fmt=s.fmt_ts,
                               preset=s.preset(l["industry"]),
                               callbacks=s.store.q("SELECT * FROM callbacks WHERE lead_id=? ORDER BY due_at DESC LIMIT 20",
                                                   [lead_id]))

    @bp.route("/pipeline")
    def pipeline():
        s, a = svc(), actor()
        inds = [i for i in s.industries()]
        industry = request.args.get("industry") or next((i["name"] for i in inds if i["leads"]), "generic")
        return render_template("crm/pipeline.html", b=s.board(industry, a), industry=industry, industries=inds)

    @bp.route("/callbacks")
    def callbacks():
        s, a = svc(), actor()
        status = request.args.get("status", "pending")
        owner = request.args.get("owner") or None
        return render_template("crm/callbacks.html", rows=s.callbacks(a, status=status, owner=owner, limit=200),
                               status=status, owner=owner, now=s.now())

    @bp.route("/contacts")
    def contacts():
        s = svc()
        q = request.args.get("q", "").strip()
        rows = s.search_contacts(q, 40) if q else [s.contact(r["id"]) for r in s.store.q(
            "SELECT id FROM contacts ORDER BY updated_at DESC LIMIT 25")]
        return render_template("crm/contacts.html", rows=rows, q=q, accounts=s.accounts(limit=15))

    @bp.route("/screenpop")
    def screenpop():
        s, a = svc(), actor()
        phone, agent = request.args.get("phone", ""), request.args.get("agent", session.get("user", ""))
        sp = s.screenpop(phone=phone, agent=agent, lead_id=int(request.args["lead"]) if request.args.get("lead") else None,
                         call_id=request.args.get("call_id") or None, actor=a, record=False) if (
            phone or request.args.get("lead") or request.args.get("call_id")) else None
        demo = s.store.q("""SELECT p.phone, c.first_name, c.last_name, l.industry FROM contact_phones p JOIN contacts c
                            ON c.id=p.contact_id JOIN leads l ON l.contact_id=c.id WHERE l.status='open'
                            AND l.attempts>0 ORDER BY l.updated_at DESC LIMIT 6""")
        return render_template("crm/screenpop.html", sp=sp, phone=phone, agent=agent, demo=demo, fmt=s.fmt_ts)

    @bp.route("/industries")
    def industries():
        s = svc()
        rows = []
        for i in s.industries():
            p = s.preset(i["name"])
            rows.append({**i, "pipeline": s.pipeline(i["name"]), "dispositions": [d for d in s.dispositions(i["name"])
                                                                                  if d["origin"] == "preset"],
                         "cadence": p.get("cadence") or {}, "tiers": [t["tier"] for t in p.get("lists") or []]})
        return render_template("crm/industries.html", rows=rows, health=s.health())

    @bp.route("/import", methods=["GET", "POST"], endpoint="import_page")
    @admin_required
    @safe
    def import_page():
        s = svc()
        if request.method == "POST":
            r = s.seed_synthetic(actor(), request.form["industry"], min(int(request.form.get("n", 100)), 5000))
            flash(f"Imported {r['imported']} synthetic {r['industry']} leads ({r['duplicates']} already present; "
                  f"generator: {r['generator']}).", "ok")
            return redirect(url_for("crm.leads", industry=r["industry"]))
        return render_template("crm/import.html", industries=s.industries(), health=s.health())

    # ------------------------------------------------------------------ writes
    @bp.route("/lead/new", methods=["POST"])
    @admin_required
    @safe
    def lead_new():
        f = request.form
        l = svc().create_lead(actor(), industry=f.get("industry") or "generic", campaign=f.get("campaign") or None,
                              source="manual", contact=dict(first_name=f.get("first_name", ""), last_name=f.get("last_name", ""),
                                                            phones=[f["phone"]] if f.get("phone") else [], state=f.get("state") or None,
                                                            email=f.get("email") or None, synthetic=False))
        flash(f"Lead {l['id']} created.", "ok")
        return redirect(url_for("crm.lead", lead_id=l["id"]))

    @bp.route("/lead/<int:lead_id>/disposition", methods=["POST"])
    @admin_required
    @safe
    def lead_disposition(lead_id):
        f = request.form
        cb = parse_local(f["callback_at"]) if f.get("callback_at") else None
        l = svc().disposition(actor(), lead_id, f["code"], note=f.get("note") or None, callback_at=cb,
                              value=float(f["value"]) if f.get("value") else None)
        flash(f"Disposition {l['disposition']} saved: status {l['status']}, stage {l['stage']}.", "ok")
        return redirect(url_for("crm.lead", lead_id=lead_id))

    @bp.route("/lead/<int:lead_id>/note", methods=["POST"])
    @admin_required
    @safe
    def lead_note(lead_id):
        svc().add_note(actor(), lead_id, request.form.get("text", ""))
        return redirect(url_for("crm.lead", lead_id=lead_id))

    @bp.route("/lead/<int:lead_id>/callback", methods=["POST"])
    @admin_required
    @safe
    def lead_callback(lead_id):
        f = request.form
        svc().schedule_callback(actor(), lead_id, parse_local(f["when"]), owner=f.get("owner") or None,
                                personal=bool(f.get("personal")), note=f.get("note") or None)
        flash("Callback scheduled.", "ok")
        return redirect(url_for("crm.lead", lead_id=lead_id))

    @bp.route("/lead/<int:lead_id>/stage", methods=["POST"])
    @admin_required
    @safe
    def lead_stage(lead_id):
        svc().move_stage(actor(), lead_id, request.form["stage"], reason="manual (dashboard)")
        return redirect(request.form.get("next") or url_for("crm.lead", lead_id=lead_id))

    @bp.route("/lead/<int:lead_id>/assign", methods=["POST"])
    @admin_required
    @safe
    def lead_assign(lead_id):
        svc().update_lead(actor(), lead_id, owner=request.form.get("owner") or None)
        return redirect(url_for("crm.lead", lead_id=lead_id))

    @bp.route("/lead/<int:lead_id>/dial", methods=["POST"])
    @admin_required
    @safe
    def lead_dial(lead_id):
        r = svc().click_to_dial(actor(), lead_id, agent=request.form.get("agent") or session.get("user"))
        if r["allowed"]:
            flash("Dial released to the dialer" + (" (no compliance gate is installed: not gated!)" if r["no_gate"] else
                                                   " after the compliance pre-dial check."), "ok" if not r["no_gate"] else "info")
        else:
            flash("Dial blocked by compliance: " + ", ".join(r["reasons"]), "error")
        return redirect(url_for("crm.lead", lead_id=lead_id))

    @bp.route("/callbacks/<int:cb_id>/<action>", methods=["POST"])
    @admin_required
    @safe
    def callback_action(cb_id, action):
        s = svc()
        if action == "done":
            s.complete_callback(actor(), cb_id, request.form.get("result") or "done")
        elif action == "cancel":
            s.cancel_callback(actor(), cb_id)
        elif action == "place":
            r = s.place_callback(actor(), cb_id, agent=session.get("user"))
            flash("Callback dial released after the pre-dial check." if r["allowed"] else
                  "Callback blocked by compliance: " + ", ".join(r["reasons"]), "ok" if r["allowed"] else "error")
        else:
            abort(404)
        return back("crm.callbacks")

    # ------------------------------------------------------------------ screen-pop JSON API (any logged-in user)
    @bp.route("/api/screenpop")
    def api_screenpop():
        """GET ?phone=&call_id=&lead=&agent=  ->  the record to pop (does not queue a pop for an agent)."""
        sp = svc().screenpop(phone=request.args.get("phone"), call_id=request.args.get("call_id"),
                             lead_id=int(request.args["lead"]) if request.args.get("lead") else None,
                             agent=request.args.get("agent") or session.get("user"), actor=actor(), record=False)
        return jsonify(sp)

    @bp.route("/api/screenpop/pending")
    def api_pending():
        """Poll for pops the CRM queued for an agent when a call connected (``?agent=``, default: you)."""
        agent = request.args.get("agent") or session.get("user")
        s = svc()
        pops = s.pending_pops(agent, consume=request.args.get("peek") != "1")
        return jsonify({"agent": agent, "pops": [
            {**p, "record": s.screenpop(lead_id=p["lead_id"], contact_id=p["contact_id"], phone=p["phone"],
                                        agent=agent, call_id=p["call_id"], actor=actor(), record=False)} for p in pops]})

    @bp.route("/api/lead/<int:lead_id>")
    def api_lead(lead_id):
        s = svc()
        l = s.lead(lead_id, actor=actor())
        l.pop("pipeline_def", None)
        return jsonify({"lead": l, "timeline": s.timeline(lead_id=lead_id, limit=50, actor=actor())})

    @bp.route("/api/stats")
    def api_stats():
        return jsonify(svc().stats(actor(), request.args.get("industry") or None))

    return bp
