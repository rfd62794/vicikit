"""Flask app factory for the dashboard."""
from __future__ import annotations

import logging
import os
import secrets
from datetime import datetime, timedelta, timezone as _tz
from pathlib import Path
from typing import List, Optional

from flask import Flask, abort, flash, g, redirect, render_template, request, session, url_for

from ..jobs.runner import JobRunner
from ..core import Actor
from ..core.audit import AuditLog
from ..errors import ConfigError
from ..core.guardrails import GuardrailViolation
from ..core.service import AdminService, Change, campaign_value
from .auth import UserStore, admin_required, csrf_token, login_required, verify_csrf
from .settings import DIAL_METHODS, LIST_ORDERS, DashboardSettings

log = logging.getLogger(__name__)


def _zone(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # pragma: no cover
        return None


def create_app(backend, settings: DashboardSettings, *, state_dir: str = "state/dashboard",
               jobs: Optional[List[dict]] = None, job_defaults: Optional[dict] = None, client_name: str = "",
               env=None, testing: bool = False, config=None, analytics=None, models=None,
               balancer: Optional[dict] = None, platform=None) -> Flask:
    """Build the dashboard around an existing ``VicidialBackend`` and the core AdminService.

    ``analytics``/``models`` (AnalyticsStore / ModelRegistry) enable the analytics and balancer pages; with a
    client ``config`` they are built from its ``analytics:`` section."""
    app = Flask(__name__)
    env = os.environ if env is None else env
    secret = env.get(settings.secret_env)
    if not secret:
        secret = secrets.token_urlsafe(48)
        log.info("%s not set: using a random session key (logins reset on restart)", settings.secret_env)
    app.config.update(SECRET_KEY=secret, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict",
                      SESSION_COOKIE_NAME="vicikit_dash", PERMANENT_SESSION_LIFETIME=timedelta(hours=settings.session_hours),
                      TESTING=testing, MAX_CONTENT_LENGTH=256 * 1024)
    users = UserStore(settings.users, env)
    audit = AuditLog(Path(state_dir) / "audit.jsonl")
    runner = JobRunner(backend, jobs or [], state_dir=state_dir, defaults=job_defaults or {},
                       timezone=settings.timezone) if jobs is not None else None
    if config is not None and analytics is None:
        from ..analytics.collectors import store_for
        from ..analytics.jobs import models_dir
        from ..analytics.model import ModelRegistry
        analytics, models = store_for(config), ModelRegistry(models_dir(config))
        balancer = balancer or (config.analytics or {}).get("balancer")
    svc = AdminService(backend, settings, runner=runner, audit=audit, list_ids=settings.lists, analytics=analytics,
                       models=models, balancer=balancer)
    from ..analytics.reports import ListTypes, SavedViews
    svc.views = SavedViews(str(Path(state_dir) / "report_views.json"))
    svc.list_types = ListTypes.from_config(config.analytics if config is not None else None)
    from ..core.profiles import Profiles
    svc.profiles = Profiles((config.raw.get("campaigns") if config is not None else None))
    dash_users = {u.user: u for u in settings.users}
    zone = _zone(settings.timezone)
    app.extensions["vicikit"] = {"service": svc, "audit": audit, "runner": runner, "users": users, "settings": settings}

    # ------------------------------------------------------------ helpers
    def fmt_ts(v) -> str:
        if v in (None, ""):
            return ""
        try:
            dt = datetime.fromtimestamp(v, _tz.utc) if isinstance(v, (int, float)) else datetime.fromisoformat(str(v))
        except ValueError:
            return str(v)
        if dt.tzinfo is None:          # job history: naive host-local time
            dt = dt.astimezone()
        if zone:
            dt = dt.astimezone(zone)
        return dt.strftime("%b %d, %I:%M:%S %p ") + (dt.tzname() or "")

    def fmt_val(v) -> str:
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "on" if v else "off"
        if isinstance(v, float):
            return f"{v:g}"
        return str(v)

    app.jinja_env.filters["ts"] = fmt_ts
    app.jinja_env.filters["val"] = fmt_val

    def actor() -> Actor:
        """The signed-in person as a core Actor (role + campaign/team scope from dashboard.users)."""
        return Actor(name=session.get("user", ""), role=session.get("role", "viewer"), kind="web",
                     campaigns=list(session.get("campaigns") or ["*"]),
                     user_groups=list(session.get("user_groups") or ["*"]), ip=request.remote_addr or "")

    def selected_campaign() -> str:
        c = session.get("campaign", "")
        return c if c and actor().can_campaign(c) else ""

    def scoped_snapshot(force: bool = False):
        """Snapshot limited to the actor's scope and the campaign switcher."""
        snap = svc.snapshot(force=force, actor=actor())
        sel = selected_campaign()
        if sel:
            snap = snap.scoped(Actor(name="switch", campaigns=[sel]))
        return snap

    def campaign_filter():
        sel = selected_campaign()
        return [sel] if sel else None

    @app.context_processor
    def inject():
        ctx = {"csrf_token": csrf_token, "settings": settings, "client_name": client_name,
               "user": session.get("user"), "role": session.get("role"), "is_admin": session.get("role") == "admin",
               "demo": settings.demo, "nav": request.endpoint, "has_analytics": svc.analytics is not None,
               "selected_campaign": "", "switch_campaigns": [], "scope_label": ""}
        if session.get("user"):
            a = actor()
            ctx["selected_campaign"] = selected_campaign()
            try:
                ctx["switch_campaigns"] = [c.campaign_id for c in svc.snapshot(actor=a).campaigns]
            except Exception:  # pragma: no cover - the page itself will show the backend error
                ctx["switch_campaigns"] = []
            if not a.full_scope:
                ctx["scope_label"] = ("campaigns " + ",".join(a.campaigns) if "*" not in a.campaigns else "") + \
                                     (" teams " + ",".join(a.user_groups) if "*" not in a.user_groups else "")
        return ctx

    @app.before_request
    def _csrf():
        if request.method == "POST":
            verify_csrf()

    @app.after_request
    def _headers(resp):
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self'; "
                                                   "script-src 'self'; form-action 'self'; frame-ancestors 'none'")
        if request.endpoint not in ("static",):
            resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.errorhandler(400)
    @app.errorhandler(403)
    @app.errorhandler(404)
    def _err(e):
        return render_template("error.html", code=e.code, message=e.description), e.code

    def ip() -> str:
        return request.remote_addr or ""

    # --------------------------------------------------------------- auth
    @app.route("/login", methods=["GET", "POST"])
    def login():
        nxt = request.values.get("next") or "/"
        if not nxt.startswith("/") or nxt.startswith("//"):
            nxt = "/"
        if request.method == "POST":
            u = request.form.get("username", "").strip()
            key = f"{ip()}|{u}"
            if users.locked(key):
                audit.write(action="login", user=u, ip=ip(), ok=False, error="locked out")
                flash("Too many failed attempts. Try again in a few minutes.", "error")
                return render_template("login.html", next=nxt), 429
            role = users.check(u, request.form.get("password", ""), key)
            audit.write(action="login", user=u, ip=ip(), ok=bool(role), role=role or "")
            if not role:
                flash("Wrong username or password.", "error")
                return render_template("login.html", next=nxt), 401
            session.clear()
            session.permanent = True
            du = dash_users.get(u)
            session.update(user=u, role=role, csrf=secrets.token_urlsafe(32),
                           campaigns=list(du.campaigns) if du else ["*"],
                           user_groups=list(du.user_groups) if du else ["*"])
            return redirect(nxt)
        return render_template("login.html", next=nxt)

    @app.route("/logout", methods=["POST"])
    def logout():
        if session.get("user"):
            audit.write(action="logout", user=session["user"], ip=ip(), ok=True)
        session.clear()
        return redirect(url_for("login"))

    @app.route("/healthz")
    def healthz():
        return {"ok": True}

    # --------------------------------------------------------- dashboard
    @app.route("/switch")
    @login_required
    def switch_campaign():
        c = request.args.get("campaign", "")
        session["campaign"] = c if c and actor().can_campaign(c) else ""
        back = request.args.get("next") or "/"
        return redirect(back if back.startswith("/") and not back.startswith("//") else "/")

    def live_context():
        snap = scoped_snapshot()
        hist = runner.history(limit=8) if runner else []
        return {"snap": snap, "history": hist, "counts": snap.agent_counts(),
                "hopper_total": sum(v or 0 for v in snap.hopper.values()),
                "dialable": sum((l.dialable_count if l.dialable_count is not None else (l.new_leads_count or 0))
                                for l in snap.lists if l.active == "Y")}

    @app.route("/")
    @login_required
    def dashboard():
        return render_template("dashboard.html", **live_context())

    @app.route("/partials/live")
    @login_required
    def live_partial():
        return render_template("_live.html", **live_context())

    # ---------------------------------------------------------- settings
    CAMPAIGN_FORM_FIELDS = ("active", "dial_method", "auto_dial_level", "hopper_level", "list_order")

    @app.route("/settings")
    @login_required
    def settings_page():
        snap = scoped_snapshot(force=True)
        return render_template("settings.html", snap=snap, dial_methods=DIAL_METHODS, list_orders=LIST_ORDERS,
                               g_=settings.guardrails, value=campaign_value)

    @app.route("/settings/preview", methods=["POST"])
    @admin_required
    def settings_preview():
        snap = svc.snapshot(force=True)       # unscoped on purpose: forged out-of-scope fields are refused by scope checks
        desired: List[Change] = []
        f = request.form
        for c in snap.campaigns:
            for fld in CAMPAIGN_FORM_FIELDS:
                v = (f.get(f"c__{c.campaign_id}__{fld}") or "").strip()
                if v == "":
                    continue
                if fld == "auto_dial_level":
                    try:
                        v = float(v)
                    except ValueError:
                        pass
                desired.append(Change("campaign", c.campaign_id, fld, campaign_value(c, fld), v,
                                      label=f"{c.campaign_id} · {fld.replace('_', ' ')}"))
        for l in snap.lists:
            key = f"l__{l.list_id}__active"
            if key in f:
                desired.append(Change("list", l.list_id, "active", l.active, f[key],
                                      label=f"list {l.list_id} ({l.list_name}) · active"))
        return _preview(desired, "settings", url_for("settings_page"))

    # ---------------------------------------------------------- strategy
    @app.route("/strategy")
    @login_required
    def strategy_page():
        snap = scoped_snapshot(force=True)
        return render_template("strategy.html", snap=snap, presets=settings.presets, g_=settings.guardrails)

    @app.route("/strategy/preview", methods=["POST"])
    @admin_required
    def strategy_preview():
        snap = svc.snapshot(force=True)
        f = request.form
        desired: List[Change] = []
        for c in snap.campaigns:
            choice = f.get(f"preset__{c.campaign_id}", "")
            target = None
            if choice in settings.presets:
                target = settings.presets[choice]
            elif choice == "custom":
                try:
                    target = {"dial_method": f.get(f"method__{c.campaign_id}") or c.dial_method,
                              "auto_dial_level": float(f.get(f"level__{c.campaign_id}", ""))}
                except ValueError:
                    target = {"auto_dial_level": f.get(f"level__{c.campaign_id}", "")}
            if target:
                for fld in ("dial_method", "auto_dial_level"):
                    if fld in target:
                        desired.append(Change("campaign", c.campaign_id, fld, campaign_value(c, fld), target[fld],
                                              label=f"{c.campaign_id} · {fld.replace('_', ' ')}"
                                                    + (f" ({choice})" if choice != 'custom' else " (custom)")))
        shown = [x for x in f.get("lists_shown", "").split(",") if x]
        for lid in shown:
            l = snap.list(lid)
            if l is None:
                continue
            want = "Y" if f.get(f"active__{lid}") == "Y" else "N"
            desired.append(Change("list", lid, "active", l.active, want,
                                  label=f"list {lid} ({l.list_name}) · active"))
        return _preview(desired, "strategy", url_for("strategy_page"), note=f.get("note", "")[:200])

    # -------------------------------------------------------------- jobs
    @app.route("/jobs")
    @login_required
    def jobs_page():
        jobs_ = runner.jobs if runner else []
        return render_template("jobs.html", jobs=jobs_, history=runner.history(limit=50) if runner else [],
                               overrides=runner.load_overrides() if runner else {})

    @app.route("/jobs/preview", methods=["POST"])
    @admin_required
    def jobs_preview():
        if not runner:
            abort(404)
        name, action = request.form.get("job", ""), request.form.get("action", "")
        try:
            sj = runner.get(name)
        except ConfigError:
            abort(404, description=f"no job named {name}")
        if action == "toggle_enabled":
            ch = Change("job", name, "enabled", sj.enabled, not sj.enabled, label=f"job {name} · enabled")
        elif action == "toggle_dry_run":
            ch = Change("job", name, "dry_run", sj.dry_run, not sj.dry_run, label=f"job {name} · dry-run")
        elif action == "run_dry":
            ch = Change("job", name, "run", "idle", "dry-run", label=f"job {name} · run once now (dry-run)")
        elif action == "run_live":
            if sj.dry_run:
                abort(400, description="this job is in dry-run mode; turn dry-run off first to run it live")
            ch = Change("job", name, "run", "idle", "live", label=f"job {name} · run once now (LIVE)")
        else:
            abort(400, description="unknown job action")
        return _preview([ch], "jobs", url_for("jobs_page"))

    # ------------------------------------------------------------- plans
    def _preview(desired, source, back, note="", explain=None):
        try:
            plan = svc.make_plan(actor(), source, desired, note=note, explain=explain)
        except GuardrailViolation as e:
            audit.write(action="rejected", user=session["user"], role=session.get("role"), ip=ip(), source=source,
                        problems=e.problems, requested=[c.__dict__ for c in desired if c.before != c.after])
            return render_template("rejected.html", problems=e.problems, back=back), 422
        return redirect(url_for("plan_page", plan_id=plan.id))

    @app.route("/plans/<plan_id>")
    @admin_required
    def plan_page(plan_id):
        plan = svc.get_plan(plan_id, session["user"])
        if not plan:
            abort(404, description="That preview has expired or was already used. Start again.")
        return render_template("preview.html", plan=plan)

    @app.route("/plans/<plan_id>/apply", methods=["POST"])
    @admin_required
    def plan_apply(plan_id):
        plan = svc.get_plan(plan_id, session["user"])
        if not plan:
            abort(404, description="That preview has expired or was already used. Start again.")
        if request.form.get("confirm") != "yes":
            abort(400, description="Tick the confirmation box to apply.")
        try:
            svc.apply(plan, user=session["user"], role=session.get("role"), ip=ip(),
                      typed_confirm=request.form.get("typed_confirm", ""))
        except GuardrailViolation as e:
            audit.write(action="rejected", user=session["user"], role=session.get("role"), ip=ip(),
                        plan_id=plan.id, source=plan.source, problems=e.problems)
            return render_template("rejected.html", problems=e.problems, back=url_for("dashboard")), 409
        secrets_once = dict(plan.secrets)
        plan.secrets.clear()            # shown on this response only; never stored or audited
        return render_template("applied.html", plan=plan, temp_passwords=secrets_once)

    @app.route("/plans/<plan_id>/cancel", methods=["POST"])
    @admin_required
    def plan_cancel(plan_id):
        plan = svc.get_plan(plan_id, session["user"])
        if plan:
            svc.cancel(plan)
        flash("Change cancelled. Nothing was sent to the dialer.", "info")
        return redirect(url_for("dashboard"))

    # ------------------------------------------------------------- audit
    @app.route("/audit")
    @login_required
    def audit_page():
        rows = audit.read(limit=300)
        a = actor()
        if not a.full_scope:     # scoped admins see their own actions and changes in their scope
            rows = [r for r in rows if r.get("user") == a.name or
                    (r.get("kind") in ("campaign",) and a.can_campaign(r.get("target"))) or
                    (r.get("kind") == "group" and a.can_group(r.get("target")))]
        return render_template("audit.html", rows=rows)

    # platform modules (inbound, compliance, qa, crm, ...): blueprints at /m/<name> + top-nav tabs
    if platform is None and config is not None:
        from ..platform import PlatformContext
        if PlatformContext.enabled_in(config):
            platform = PlatformContext.from_config(config, backend=backend)
    if platform is not None:
        if getattr(platform, "backend", None) is None:
            platform.backend = backend
        platform.registry.init_app(app, platform)

    from .admin_views import register
    register(app, svc=svc, actor=actor, preview=_preview, scoped_snapshot=scoped_snapshot,
             campaign_filter=campaign_filter, audit=audit)
    return app
