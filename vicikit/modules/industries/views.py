"""Dashboard pages for the industry presets (mounted at /m/industries). Read-only: loading into a dialer is a CLI action
(``vici industries load``) so a page view can never write to a dialer."""
from __future__ import annotations

from flask import Blueprint, abort, render_template, request

from vicikit.industries import loader, registry
from vicikit.industries.leadgen import LeadGenerator


def blueprint(ctx):
    bp = Blueprint("industries", __name__, template_folder="templates")

    def _all():
        return sorted(registry.presets().values(), key=lambda p: p["lab"]["slot"])

    @bp.route("/")
    def index():
        rows = [dict(registry.summary(p), slot=p["lab"]["slot"], title=p["title"], cadence=p["cadence"],
                     tier_n=len(p["lists"]), qa_n=len(p["qa_scorecard"])) for p in _all()]
        return render_template("industries/index.html", rows=rows)

    @bp.route("/<name>")
    def detail(name):
        try:
            p = registry.get(name)
        except registry.PresetError:
            abort(404)
        n = max(1, min(int(request.args.get("n", 6) or 6), 50))
        sample = list(LeadGenerator(p, seed=20261129).rows(n))
        gen_cols = ["lead_uid", "tier", "first_name", "last_name", "phone_number", "state", "lead_age_days", "consent_type"] + \
            list(p["generator"]["fields"])[:4]
        return render_template("industries/detail.html", p=p, plan=loader.plan(p, leads=20), sample=sample, cols=gen_cols,
                               summary=registry.summary(p))

    return bp
