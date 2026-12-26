"""Dashboard (v0.3) against the mock: routes, auth, CSRF, guardrails, audit, jobs."""
from __future__ import annotations

import json
import re

import pytest

pytest.importorskip("flask")

from vicikit.api import ApiBackend
from vicikit.dashboard import create_app, load_settings
from vicikit.dashboard.demo import DEMO_DASHBOARD, DEMO_JOBS, build_demo, seed_demo
from vicikit.errors import ConfigError
from vicikit.jobs.runner import JobRunner
from vicikit.mock.server import DEMO_PASS, DEMO_USER

pytestmark = pytest.mark.dashboard

ENV = {"VICI_DASH_DEMO_ADMIN_PASS": "admin-pw-test", "VICI_DASH_DEMO_VIEWER_PASS": "viewer-pw-test",
       "VICI_DASH_SECRET": "test-secret"}


def make_app(server, tmp_path, **guard):
    seed_demo(server.state.db)
    raw = json.loads(json.dumps(DEMO_DASHBOARD))
    raw["guardrails"].update(guard)
    s = load_settings(raw)
    s.cache_seconds = 0
    backend = ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest")
    return create_app(backend, s, state_dir=str(tmp_path), jobs=json.loads(json.dumps(DEMO_JOBS)),
                      job_defaults={"campaign_id": "TESTCAMP"}, env=ENV, testing=True)


@pytest.fixture
def app(server, tmp_path):
    return make_app(server, tmp_path)


def token(client, url="/login"):
    r = client.get(url)
    m = re.search(r'name="csrf_token" value="([^"]+)"', r.get_data(as_text=True))
    assert m, f"no csrf token on {url}"
    return m.group(1)


def login(client, user="demo-admin", pw=None):
    pw = pw or (ENV["VICI_DASH_DEMO_ADMIN_PASS"] if user == "demo-admin" else ENV["VICI_DASH_DEMO_VIEWER_PASS"])
    r = client.post("/login", data={"csrf_token": token(client), "username": user, "password": pw, "next": "/"})
    assert r.status_code == 302, r.get_data(as_text=True)[:500]
    return token(client, "/")


@pytest.fixture
def admin(app):
    c = app.test_client()
    c.tok = login(c)
    return c


@pytest.fixture
def viewer(app):
    c = app.test_client()
    c.tok = login(c, "demo-viewer")
    return c


def audit_rows(app, action=None):
    return app.extensions["vicikit"]["audit"].read(limit=500, action=action)


def preview(client, url, data):
    r = client.post(url, data={"csrf_token": client.tok, **data})
    return r


def apply(client, r):
    assert r.status_code == 302, r.get_data(as_text=True)[:800]
    plan_url = r.headers["Location"]
    page = client.get(plan_url)
    assert page.status_code == 200
    return client.post(plan_url + "/apply", data={"csrf_token": client.tok, "confirm": "yes"}), page


# ------------------------------------------------------------------ auth
@pytest.mark.parametrize("url", ["/", "/partials/live", "/settings", "/strategy", "/jobs", "/audit"])
def test_pages_require_login(app, url):
    r = app.test_client().get(url)
    assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_bad_login_and_lockout(app):
    c = app.test_client()
    for _ in range(5):
        r = c.post("/login", data={"csrf_token": token(c), "username": "demo-admin", "password": "nope"})
        assert r.status_code == 401
    r = c.post("/login", data={"csrf_token": token(c), "username": "demo-admin",
                               "password": ENV["VICI_DASH_DEMO_ADMIN_PASS"]})
    assert r.status_code == 429            # locked even with the right password
    rows = audit_rows(app, "login")
    assert rows[0]["error"] == "locked out" and all(not r["ok"] for r in rows)
    assert "nope" not in json.dumps(rows) and ENV["VICI_DASH_DEMO_ADMIN_PASS"] not in json.dumps(rows)


def test_open_redirect_blocked(app):
    c = app.test_client()
    r = c.post("/login", data={"csrf_token": token(c), "username": "demo-viewer",
                               "password": ENV["VICI_DASH_DEMO_VIEWER_PASS"], "next": "//evil.example/x"})
    assert r.headers["Location"] == "/"


def test_no_users_is_config_error(server, tmp_path):
    s = load_settings({"users": [{"user": "a", "role": "admin", "pass_env": "UNSET_ENV_X"}]})
    with pytest.raises(ConfigError):
        create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS), s, state_dir=str(tmp_path), env={})


def test_password_hash_supported(server, tmp_path):
    from werkzeug.security import generate_password_hash
    s = load_settings({"users": [{"user": "h", "role": "viewer", "pass_env": "H_PASS"}]})
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS), s, state_dir=str(tmp_path),
                     env={"H_PASS": generate_password_hash("s3cret-pw")}, testing=True)
    c = app.test_client()
    assert c.post("/login", data={"csrf_token": token(c), "username": "h", "password": "s3cret-pw"}).status_code == 302


def test_csrf_required(admin):
    r = admin.post("/settings/preview", data={"c__EVENING__auto_dial_level": "2"})
    assert r.status_code == 400
    r = admin.post("/settings/preview", data={"csrf_token": "forged", "c__EVENING__auto_dial_level": "2"})
    assert r.status_code == 400
    r = admin.post("/logout")
    assert r.status_code == 400


def test_viewer_read_only(viewer, server, app):
    for url in ["/", "/partials/live", "/settings", "/strategy", "/jobs", "/audit"]:
        assert viewer.get(url).status_code == 200
    before = dict(server.state.db["campaigns"]["EVENING"])
    for url, data in [("/settings/preview", {"c__EVENING__auto_dial_level": "2"}),
                      ("/strategy/preview", {"preset__EVENING": "normal"}),
                      ("/jobs/preview", {"job": "hopper-watch", "action": "toggle_enabled"})]:
        assert preview(viewer, url, data).status_code == 403
    assert server.state.db["campaigns"]["EVENING"] == before
    html = viewer.get("/settings").get_data(as_text=True)
    assert "read-only" in html and "<button class=\"btn btn-primary\">Preview changes" not in html


def test_security_headers_and_cookie(app):
    c = app.test_client()
    r = c.get("/login")
    csp = r.headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp
    assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Cache-Control"] == "no-store"
    r = c.post("/login", data={"csrf_token": token(c), "username": "demo-viewer",
                               "password": ENV["VICI_DASH_DEMO_VIEWER_PASS"]})
    cookie = r.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie


def test_bind_refusal():
    s = load_settings({})
    assert s.check_bind("127.0.0.1") == "127.0.0.1" and s.check_bind("localhost") == "localhost"
    with pytest.raises(ConfigError):
        s.check_bind("0.0.0.0")
    s.allow_remote = True
    assert s.check_bind("0.0.0.0") == "0.0.0.0"


def test_no_inline_script_or_style(admin):
    for url in ["/", "/settings", "/strategy", "/jobs", "/audit"]:
        html = admin.get(url).get_data(as_text=True)
        assert "<script>" not in html and " style=" not in html and "onclick" not in html


# ------------------------------------------------------------- dashboard
def test_live_dashboard_content(admin, app):
    runner = app.extensions["vicikit"]["runner"]
    runner.run_job(runner.get("hopper-watch"), dry_run=True)
    html = admin.get("/").get_data(as_text=True)
    for needle in ["TESTCAMP", "EVENING", "RATIO", "Fresh Leads A", "Evening Fresh", "INCALL", "PAUSED", "QUEUE",
                   "data-refresh-url=\"/partials/live\"", "hopper-watch", "dry-run"]:
        assert needle in html, needle
    part = admin.get("/partials/live").get_data(as_text=True)
    assert "<html" not in part and "Campaigns" in part


# -------------------------------------------------------------- settings
def test_settings_diff_apply_audit(admin, server, app):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "2.25", "c__EVENING__dial_method": "RATIO",
                                             "c__EVENING__active": "Y", "l__103__active": "Y", "l__101__active": "Y"})
    resp, page = apply(admin, r)
    html = page.get_data(as_text=True)
    assert "1.5" in html and "2.25" in html and "list 103" in html
    assert html.count('class="before"') == 2            # unchanged fields are not in the diff
    assert resp.status_code == 200 and "Applied" in resp.get_data(as_text=True)
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "2.25"
    assert server.state.db["lists"]["103"]["active"] == "Y"
    rows = {(r["target"], r["field"]): r for r in audit_rows(app, "change")}
    ev = rows[("EVENING", "auto_dial_level")]
    assert ev["before"] == 1.5 and float(ev["after_requested"]) == 2.25 and ev["after_actual"] == 2.25
    assert ev["user"] == "demo-admin" and ev["role"] == "admin" and ev["ok"] and ev["ts"].endswith("+00:00")
    assert rows[("103", "active")]["before"] == "N" and rows[("103", "active")]["after_actual"] == "Y"


def test_apply_requires_confirmation(admin, server):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "2"})
    url = r.headers["Location"]
    assert admin.post(url + "/apply", data={"csrf_token": admin.tok}).status_code == 400
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "1.5"
    assert admin.post(url + "/cancel", data={"csrf_token": admin.tok}).status_code == 302
    assert admin.get(url).status_code == 404


def test_plan_bound_to_user(app, admin):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "2"})
    other = app.test_client()
    login(other)              # same role, different session but same user name -> still fine
    assert other.get(r.headers["Location"]).status_code == 200
    svc = app.extensions["vicikit"]["service"]
    pid = r.headers["Location"].rsplit("/", 1)[1]
    assert svc.get_plan(pid, "someone-else") is None


def test_guardrail_max_dial_level(admin, server, app):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "4.5"})
    assert r.status_code == 422 and "outside the allowed range" in r.get_data(as_text=True)
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "1.5"
    assert audit_rows(app, "rejected")[0]["problems"]


def test_guardrail_dial_method_and_hopper(admin):
    r = preview(admin, "/settings/preview", {"c__EVENING__dial_method": "INBOUND_MAN", "c__EVENING__hopper_level": "9999"})
    t = r.get_data(as_text=True)
    assert r.status_code == 422 and "dial method INBOUND_MAN is not allowed" in t and "hopper level 9999" in t


def test_guardrail_protected_campaign_forged_post(admin, server):
    # the form disables QA_HOLD inputs; a hand-crafted POST must still be refused
    r = preview(admin, "/settings/preview", {"c__QA_HOLD__active": "Y", "l__301__active": "Y"})
    t = r.get_data(as_text=True)
    assert r.status_code == 422 and "do-not-touch" in t
    assert server.state.db["campaigns"]["QA_HOLD"]["active"] == "N"


def test_guardrail_protected_list(server, tmp_path):
    app = make_app(server, tmp_path, protected_lists=["202"])
    c = app.test_client(); c.tok = login(c)
    r = preview(c, "/settings/preview", {"l__202__active": "N"})
    assert r.status_code == 422 and "list 202 is on the do-not-touch list" in r.get_data(as_text=True)


def test_guardrail_keep_one_active_list(admin, server):
    r = preview(admin, "/settings/preview", {"l__201__active": "N", "l__202__active": "N"})
    assert r.status_code == 422 and "no active list" in r.get_data(as_text=True)
    assert server.state.db["lists"]["201"]["active"] == "Y"


def test_guardrail_batch_size(server, tmp_path):
    app = make_app(server, tmp_path, max_changes_per_batch=1)
    c = app.test_client(); c.tok = login(c)
    r = preview(c, "/settings/preview", {"c__EVENING__auto_dial_level": "2", "l__103__active": "Y"})
    assert r.status_code == 422 and "max_changes_per_batch" in r.get_data(as_text=True)


def test_guardrails_rechecked_at_apply(admin, app, server):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "3"})
    app.extensions["vicikit"]["settings"].guardrails["max_dial_level"] = 2.0    # tightened after preview
    resp, _ = apply(admin, r)
    assert resp.status_code == 409 and "outside the allowed range" in resp.get_data(as_text=True)
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "1.5"


def test_stale_plan_refused(admin, server):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "2"})
    server.state.db["campaigns"]["EVENING"]["auto_dial_level"] = "1.25"       # someone else changed it
    resp, _ = apply(admin, r)
    assert resp.status_code == 409 and "changed since the preview" in resp.get_data(as_text=True)
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "1.25"


def test_nothing_to_change(admin):
    r = preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "1.5"})
    assert r.status_code == 422 and "nothing to change" in r.get_data(as_text=True)


# -------------------------------------------------------------- strategy
def test_strategy_preset_batch(admin, server, app):
    r = preview(admin, "/strategy/preview", {"preset__TESTCAMP": "normal", "preset__EVENING": "conservative",
                                             "lists_shown": "101,102,103,201,202", "active__101": "Y",
                                             "active__103": "Y", "active__201": "Y", "active__202": "Y",
                                             "note": "evening push"})
    resp, page = apply(admin, r)
    assert "evening push" in page.get_data(as_text=True)
    assert resp.status_code == 200
    db = server.state.db
    assert db["campaigns"]["TESTCAMP"]["auto_dial_level"] == "2.0"
    assert db["campaigns"]["EVENING"]["auto_dial_level"] == "1.0"
    assert db["lists"]["103"]["active"] == "Y" and db["lists"]["102"]["active"] == "N"
    rows = audit_rows(app, "change")
    assert {r["plan_id"] for r in rows} == {rows[0]["plan_id"]} and all(r["source"] == "strategy" for r in rows)


def test_strategy_custom_and_aggressive_guardrail(server, tmp_path):
    app = make_app(server, tmp_path, max_dial_level=2.5)
    c = app.test_client(); c.tok = login(c)
    r = preview(c, "/strategy/preview", {"preset__EVENING": "aggressive"})
    assert r.status_code == 422
    html = c.get("/strategy").get_data(as_text=True)
    assert "will be refused" in html          # aggressive (3.0) flagged against the 2.5 cap
    r = preview(c, "/strategy/preview", {"preset__EVENING": "custom", "method__EVENING": "ADAPT_AVERAGE",
                                         "level__EVENING": "2.5"})
    resp, _ = apply(c, r)
    assert server.state.db["campaigns"]["EVENING"]["dial_method"] == "ADAPT_AVERAGE"
    assert server.state.db["campaigns"]["EVENING"]["auto_dial_level"] == "2.5"


def test_strategy_ignores_protected_lists_forged(admin, server):
    r = preview(admin, "/strategy/preview", {"lists_shown": "301", "active__301": "Y"})
    assert r.status_code == 422 and server.state.db["lists"]["301"]["active"] == "N"


# ------------------------------------------------------------------ jobs
def test_jobs_page_window(admin):
    html = admin.get("/jobs").get_data(as_text=True)
    assert "17:00-20:00" in html and "mon-fri" in html and "America/New_York" in html


def test_job_toggles_write_overrides_honored_by_runner(admin, app, tmp_path):
    resp, page = apply(admin, preview(admin, "/jobs/preview", {"job": "hopper-watch", "action": "toggle_enabled"}))
    assert resp.status_code == 200
    resp, _ = apply(admin, preview(admin, "/jobs/preview", {"job": "long-pauses", "action": "toggle_dry_run"}))
    ov = json.loads((tmp_path / "job_overrides.json").read_text())
    assert ov == {"hopper-watch": {"enabled": False}, "long-pauses": {"dry_run": True}}
    # a separately started scheduler (vici jobs start) picks the overrides up
    other = JobRunner(app.extensions["vicikit"]["runner"].backend, DEMO_JOBS, state_dir=str(tmp_path))
    assert not other.get("hopper-watch").enabled and other.get("long-pauses").dry_run
    rows = audit_rows(app, "change")
    assert rows[1]["kind"] == "job" and rows[1]["before"] is True and rows[1]["after_actual"] is False


def test_job_run_dry_writes_history_and_changes_nothing(admin, app, server):
    server.state.db["hopper"]["TESTCAMP"] = []
    before = json.dumps(server.state.db["campaigns"], sort_keys=True)
    resp, _ = apply(admin, preview(admin, "/jobs/preview", {"job": "dial-balance", "action": "run_dry"}))
    assert resp.status_code == 200
    h = app.extensions["vicikit"]["runner"].history(limit=1)[0]
    assert h["job"] == "dial-balance" and h["dry_run"] is True and h["trigger"] == "dashboard"
    assert json.dumps(server.state.db["campaigns"], sort_keys=True) == before
    assert "dial-balance" in admin.get("/jobs").get_data(as_text=True)


def test_run_live_refused_for_dry_run_job(admin):
    r = preview(admin, "/jobs/preview", {"job": "rotate-lists", "action": "run_live"})
    assert r.status_code == 400
    assert preview(admin, "/jobs/preview", {"job": "nope", "action": "run_dry"}).status_code == 404


def test_audit_page_lists_changes(admin, app):
    apply(admin, preview(admin, "/settings/preview", {"c__EVENING__auto_dial_level": "2"}))
    html = admin.get("/audit").get_data(as_text=True)
    assert "auto_dial_level" in html and "demo-admin" in html and "login" in html


def test_demo_mode_builds(tmp_path):
    app, mock, gen = build_demo(state_dir=str(tmp_path), env={})
    try:
        assert set(gen) == {"demo-admin", "demo-viewer", "demo-sales"}
        c = app.test_client()
        assert c.post("/login", data={"csrf_token": token(c), "username": "demo-admin",
                                      "password": gen["demo-admin"]}).status_code == 302
        assert "DEMO" in c.get("/").get_data(as_text=True)
        assert len(app.extensions["vicikit"]["runner"].history()) == len(DEMO_JOBS)
    finally:
        mock.__exit__(None, None, None)


def test_job_preview_unknown_job_is_404(admin):
    tok = token(admin, "/jobs")
    r = admin.post("/jobs/preview", data={"job": "no-such-job", "action": "toggle_enabled", "csrf_token": tok})
    assert r.status_code == 404
