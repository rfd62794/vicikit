"""Dashboard pages (mounted at /m/compliance). Everything sits behind the core login; writes need admin + CSRF."""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from flask import (Blueprint, abort, flash, g, redirect, render_template, request, send_file, session, url_for)

from ...compliance.consent import CHANNELS, GRANT_TYPES
from ...compliance.rules import DIAL_MODES, FLOWS, PURPOSES
from ...compliance.store import iso, utcnow
from ...core.actor import Actor
from ...dashboard.auth import admin_required
from .service import get_service, in_campaign_scope, mask


def blueprint(ctx):
    bp = Blueprint("compliance", __name__, template_folder="templates")
    S = lambda: get_service(ctx)    # noqa: E731

    def actor() -> Actor:
        return Actor(name=session.get("user", ""), role=session.get("role", "viewer"), kind="web",
                     campaigns=list(session.get("campaigns") or ["*"]), user_groups=list(session.get("user_groups") or ["*"]),
                     ip=request.remote_addr or "")

    def in_scope(c: str) -> bool:
        return not c or actor().can_campaign(c)

    def require_campaign(c: str) -> None:
        """For writes and exports: an empty campaign means all of them."""
        if not in_campaign_scope(actor(), c):
            abort(403, description="Pick a campaign inside your scope.")

    def require_seller(seller: str) -> None:
        if not S().in_seller_scope(actor(), seller):
            abort(403, description="That scope is outside yours: name the seller of one of your campaigns.")

    @bp.app_template_filter("c_when")
    def c_when(v):
        if not v:
            return ""
        try:
            return datetime.fromisoformat(str(v).replace("Z", "+00:00")).astimezone().strftime("%b %d %H:%M")
        except ValueError:
            return str(v)

    @bp.app_template_filter("c_mask")
    def c_mask(v):
        return mask(str(v))

    def ctxd(**kw):
        return dict(kw, svc=S(), rules=S().plane.rules)

    # ------------------------------------------------------------------ overview
    @bp.route("/")
    def overview():
        o = S().overview()
        o["abandon"] = [a for a in o["abandon"] if in_scope(a["campaign"])]
        return render_template("compliance/overview.html", o=o, **ctxd())

    # --------------------------------------------------------------------- check
    @bp.route("/check", methods=["GET", "POST"])
    def check():
        res, form = None, {}
        if request.method == "POST":
            form = request.form.to_dict()
            if not in_scope(form.get("campaign", "")):
                abort(403, description="That campaign is outside your scope.")
            kw = {k: form.get(k, "") for k in ("campaign", "purpose", "dial_mode", "lead_state", "line_type", "category", "flow")}
            if form.get("at"):
                try:
                    kw["at"] = datetime.fromisoformat(form["at"]).replace(tzinfo=timezone.utc) if "T" in form["at"] else None
                except ValueError:
                    flash("Could not read that time; using now.", "error")
            kw = {k: v for k, v in kw.items() if v not in ("", None)}
            res = S().check(form.get("phone", ""), dry_run=True, caller=f"web:{session.get('user')}", **kw)
            res["phone_masked"] = mask(form.get("phone", ""))
        return render_template("compliance/check.html", res=res, form=form, purposes=PURPOSES, modes=DIAL_MODES, flows=FLOWS,
                               **ctxd())

    # ----------------------------------------------------------------- decisions
    @bp.route("/decisions")
    def decisions():
        f = {k: request.args.get(k, "") for k in ("campaign", "result", "reason", "since")}
        a = actor()
        rows = S().store.decisions(campaign=f["campaign"] or None, since=f["since"] or None,
                                   campaigns=None if "*" in a.campaigns else a.campaigns, limit=1500)
        if f["result"] == "blocked":
            rows = [r for r in rows if not r["allowed"]]
        elif f["result"] == "allowed":
            rows = [r for r in rows if r["allowed"]]
        elif f["result"] == "shadow":
            rows = [r for r in rows if r["mode"] == "shadow" and not r["allowed"]]
        if f["reason"]:
            rows = [r for r in rows if any(x.split(":")[0] == f["reason"] for x in r["reasons"])]
        camps = sorted({r["campaign"] for r in S().store.decisions(limit=5000) if r["campaign"]})
        return render_template("compliance/decisions.html", rows=rows[:200], f=f, camps=camps, total=len(rows),
                               chain=S().store.verify_chain("decisions"), **ctxd())

    @bp.route("/decisions/<int:did>")
    def decision(did):
        r = S().store.one("SELECT * FROM decisions WHERE id=?", (did,))
        if not r or not in_scope(r["campaign"]):
            abort(404)
        r["reasons"], r["checks"] = json.loads(r["reasons"]), json.loads(r["checks"])
        return render_template("compliance/decision.html", r=r, **ctxd())

    @bp.route("/decisions.csv")
    def decisions_csv():
        a = actor()
        rows = S().store.decisions(campaigns=None if "*" in a.campaigns else a.campaigns, limit=20000)
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(["id", "at", "phone", "campaign", "allowed", "reasons", "mode", "rulepack", "hash"])
        for r in rows:
            w.writerow([r["id"], r["at"], mask(r["phone"]), r["campaign"], r["allowed"], "|".join(r["reasons"]), r["mode"],
                        r["rulepack"], r["hash"]])
        return send_file(io.BytesIO(out.getvalue().encode()), mimetype="text/csv", as_attachment=True,
                         download_name="compliance-decisions.csv")

    # --------------------------------------------------------------------- lists
    @bp.route("/lists", methods=["GET", "POST"])
    def lists():
        s = S()
        if request.method == "POST":
            if session.get("role") != "admin":
                abort(403, description="Your role is read-only (viewer).")
            act = request.form.get("do")
            if act == "internal_dnc":
                ph = request.form.get("phone", "")
                scope = request.form.get("scope") or "*"
                require_seller(scope)
                try:
                    s.store.add_internal_dnc(ph, scope=scope, reason="request",
                                             source=f"web:{session.get('user')}")
                    s.audit(actor(), "internal_dnc", phone=mask(ph))
                    flash(f"{mask(ph)} added to the internal DNC list.", "ok")
                except ValueError as e:
                    flash(str(e), "error")
            elif act == "seed":
                if not in_campaign_scope(actor(), None):
                    abort(403, description="Loading the synthetic universe needs full campaign scope.")
                from .sim import seed
                r = seed(s, leads=int(request.form.get("leads") or 3000))
                s.audit(actor(), "seed", leads=r["rows"])
                flash(f"Synthetic universe loaded: {sum(r['rows'].values())} leads, {r['federal']} national DNC numbers.", "ok")
            return redirect(url_for("compliance.lists"))
        return render_template("compliance/lists.html", active=s.list_freshness(), history=s.store.list_versions()[:40],
                               internal=s.store.internal_dnc_rows(25), counts=s.store.counts(), **ctxd())

    # ------------------------------------------------------------------- consent
    @bp.route("/consent", methods=["GET", "POST"])
    def consent():
        s = S()
        if request.method == "POST":
            if session.get("role") != "admin":
                abort(403, description="Your role is read-only (viewer).")
            f = request.form
            seller = f.get("seller") or s.plane.gate.seller_for("")
            require_seller(seller)
            try:
                ev = f.get("event", "revoke")
                rec = s.consent(f.get("phone", ""), event=ev, seller=seller, consent_type=f.get("consent_type", ""),
                                purpose=f.get("purpose", "telemarketing"), category=f.get("category", ""),
                                channel=f.get("channel", "agent"), evidence=f.get("evidence", ""), actor=f"web:{session.get('user')}")
                s.audit(actor(), ev, phone=mask(f.get("phone", "")), ledger_id=rec["id"])
                flash(f"Recorded {ev} (ledger #{rec['id']}, hash {rec['hash'][:12]}). The gate honours it immediately.", "ok")
            except ValueError as e:
                flash(str(e), "error")
            return redirect(url_for("compliance.consent", phone=f.get("phone", "")))
        phone = request.args.get("phone", "").strip()
        look = None
        if phone:
            seller = request.args.get("seller") or s.plane.gate.seller_for("")
            look = {"phone": mask(phone), "seller": seller, "events": s.store.consent_events(phone=phone, limit=100),
                    "tm": s.plane.ledger.state(phone, seller, "telemarketing").summary(),
                    "inf": s.plane.ledger.state(phone, seller, "informational").summary()}
        sla = s.plane.ledger.revocation_sla()
        return render_template("compliance/consent.html", look=look, phone=phone, sla=sla[-25:][::-1], aging=s.plane.ledger.aging(),
                               grant_types=GRANT_TYPES, channels=CHANNELS, chain=s.store.verify_chain("consent_events"),
                               sellers=sorted(set(s.plane.gate.sellers.values())), **ctxd())

    # --------------------------------------------------------------------- scrub
    @bp.route("/scrub", methods=["GET", "POST"])
    def scrub():
        s = S()
        res = None
        if request.method == "POST":
            if session.get("role") != "admin":
                abort(403, description="Your role is read-only (viewer).")
            campaign = request.form.get("campaign", "").strip()
            if not campaign:
                abort(403, description="Pick a campaign inside your scope.")
            require_campaign(campaign)
            up = request.files.get("file")
            src = None
            if up and up.filename:
                src = up.read().decode("utf-8-sig", "replace")
            else:
                src = (s.store.meta("synthetic") or {}).get("files", {}).get(request.form.get("list_type", ""))
            if not src:
                flash("Upload a CSV or load the synthetic universe first.", "error")
                return redirect(url_for("compliance.scrub"))
            res = s.scrub(src, campaign=campaign, purpose=request.form.get("purpose", "telemarketing"),
                          dial_mode=request.form.get("dial_mode", "auto"), name=(up.filename if up and up.filename else request.form.get("list_type", "")),
                          actor=actor())
            res["removed_rows"] = res["removed_rows"][:25]
            res.pop("clean_rows", None)
        syn = (s.store.meta("synthetic") or {}).get("files", {})
        return render_template("compliance/scrub.html", res=res, runs=s.store.scrub_runs(limit=15), types=sorted(syn),
                               modes=DIAL_MODES, purposes=PURPOSES, **ctxd())

    # ------------------------------------------------------------------- abandon
    @bp.route("/abandon", methods=["GET", "POST"])
    def abandon():
        s = S()
        if request.method == "POST":
            if session.get("role") != "admin":
                abort(403, description="Your role is read-only (viewer).")
            if request.form.get("do") == "simulate":
                from .sim import run
                c = request.form.get("campaign", "INSURE")
                require_campaign(c)
                r = run(s, campaign=c, limit=int(request.form.get("limit") or 300),
                        abandon_rate=float(request.form.get("rate") or 2) / 100.0)
                s.audit(actor(), "simulate", campaign=c, outcomes=r["outcomes"])
                flash(f"Stub dialer ran {r['leads']} leads through the pre-dial gate: {r['outcomes']}.", "ok")
            else:
                require_campaign(request.form.get("campaign", ""))
                try:
                    s.plane.abandon.set_rates(request.form["campaign"], float(request.form["drop30"]))
                    flash("Reported rate set for the demo (the guard uses the worse of the 30-day and recent rate).", "ok")
                except (KeyError, ValueError):
                    flash("Campaign and a numeric 30-day rate are required.", "error")
            return redirect(url_for("compliance.abandon"))
        rows = [a for a in s.abandon_table() if in_scope(a["campaign"])]
        for a in rows:
            try:
                a["advice"] = s.plane.abandon.pacing_advice(a["campaign"], 3.0)
            except Exception:
                a["advice"] = None
        hist = s.store.query("SELECT campaign, hour, answered, abandoned FROM call_counts ORDER BY hour DESC LIMIT 48")
        return render_template("compliance/abandon.html", rows=rows, hist=hist, **ctxd())

    # ----------------------------------------------------------------- preflight
    @bp.route("/preflight", methods=["GET", "POST"])
    def preflight():
        from .vicidial import get_backend, preflight as pf, sweep as sw
        s = S()
        res = rep = err = None
        camps = []
        try:
            b = get_backend(ctx)
            camps = [c.campaign_id for c in b.campaigns() if in_scope(c.campaign_id)]
            campaign = (request.form.get("campaign") if request.method == "POST" else request.args.get("campaign")) or ""
            if campaign:
                if not in_scope(campaign):
                    abort(403, description="That campaign is outside your scope.")
                res = pf(s, b, campaign)
                rep = sw(s, b, campaign, limit=500)
        except RuntimeError as e:
            err = str(e)
        return render_template("compliance/preflight.html", camps=camps, res=res, rep=rep, err=err, **ctxd())

    # --------------------------------------------------------------------- rules
    @bp.route("/rules")
    def rules():
        return render_template("compliance/rules.html", rp=S().plane.rules.as_dict(), **ctxd())

    # --------------------------------------------------------------------- audit
    @bp.route("/audit", methods=["GET", "POST"])
    def audit():
        s = S()
        if request.method == "POST":
            if session.get("role") != "admin":
                abort(403, description="Your role is read-only (viewer).")
            camp = request.form.get("campaign") or None
            require_campaign(camp)
            m = s.audit_pack(since=request.form.get("since") or None, until=request.form.get("until") or None, campaign=camp,
                             mask_numbers=request.form.get("mask") == "1", actor=actor().label())
            s.audit(actor(), "audit_pack", pack=m["pack"])
            flash(f"Built {m['pack']}: {m['counts']['decisions']} decisions, {m['counts']['consent_events']} ledger rows.", "ok")
            return redirect(url_for("compliance.audit"))
        packs = []
        if session.get("role") == "admin" and s.packs_dir.exists():
            mine = [z for z in sorted(s.packs_dir.glob("*.zip"), reverse=True) if s.pack_allowed(actor(), z.stem)]
            for z in mine[:15]:
                packs.append({"name": z.name, "bytes": z.stat().st_size,
                              "at": datetime.fromtimestamp(z.stat().st_mtime).strftime("%b %d %H:%M")})
        return render_template("compliance/audit.html", packs=packs, chains=s.chains(), **ctxd())

    @bp.route("/audit/<name>.zip")
    @admin_required
    def audit_download(name):
        p = (S().packs_dir / f"{Path(name).name}.zip")
        if not p.exists():
            abort(404)
        if not S().pack_allowed(actor(), p.stem):
            abort(403, description="That audit pack covers campaigns outside your scope.")
        S().audit(actor(), "audit_pack_download", pack=p.stem)
        return send_file(p, as_attachment=True, download_name=p.name)

    nav_endpoints = ["overview", "check", "decisions", "lists", "consent", "scrub", "abandon", "rules", "audit"]
    bp.public_endpoints = ()
    return bp
