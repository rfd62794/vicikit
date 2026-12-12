"""Dashboard against the LIVE lab (opt-in: VICI_LIVE=1). Renders every page with
both backends and applies + restores one LABCAMP change through the full
preview -> confirm -> audit path. Localhost only; synthetic data only."""
from __future__ import annotations

import json
import os
import re
from urllib.parse import urlparse

import pytest

pytestmark = [pytest.mark.live, pytest.mark.dashboard]

if os.environ.get("VICI_LIVE") != "1":
    pytest.skip("live lab tests are opt-in: set VICI_LIVE=1", allow_module_level=True)

from tests.test_live_lab import ENV, URL, CAMP  # noqa: E402  (shared credential loading + host check)
from vicikit.dashboard import create_app, load_settings  # noqa: E402

LISTS = os.environ.get("VICI_LIVE_DASH_LISTS", "1001,1002,1003").split(",")
DENV = {"LIVE_DASH_ADMIN": "live-admin-pw", "LIVE_DASH_VIEWER": "live-viewer-pw", "VICI_DASH_SECRET": "x" * 32}


def _settings():
    s = load_settings({"users": [{"user": "a", "role": "admin", "pass_env": "LIVE_DASH_ADMIN"},
                                 {"user": "v", "role": "viewer", "pass_env": "LIVE_DASH_VIEWER"}],
                       "lists": LISTS})
    s.cache_seconds = 0
    return s


def _login(c, user, pw):
    tok = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").get_data(as_text=True)).group(1)
    assert c.post("/login", data={"csrf_token": tok, "username": user, "password": pw}).status_code == 302
    return re.search(r'name="csrf_token" value="([^"]+)"', c.get("/").get_data(as_text=True)).group(1)


@pytest.fixture(scope="module")
def api_backend():
    from vicikit.api import ApiBackend
    b = ApiBackend(URL, ENV["VICI_LAB_USER"], ENV["VICI_LAB_PASS"], source="livedash")
    yield b
    b.close()


@pytest.fixture
def app(api_backend, tmp_path):
    jobs = [{"name": "hopper-watch", "type": "hopper_watchdog", "every": "5m", "hours": "17:00-20:00",
             "days": "mon-fri", "timezone": "America/New_York",
             "params": {"campaign_id": CAMP, "min_leads": 5, "action": "alert"}}]
    return create_app(api_backend, _settings(), state_dir=str(tmp_path), jobs=jobs, env=DENV, testing=True)


def test_live_pages_render(app):
    c = app.test_client()
    _login(c, "v", DENV["LIVE_DASH_VIEWER"])
    html = c.get("/").get_data(as_text=True)
    assert CAMP in html and "1001" in html and "Some data could not be read" not in html
    for url in ["/partials/live", "/settings", "/strategy", "/jobs", "/audit"]:
        assert c.get(url).status_code == 200, url


def test_live_apply_and_restore_dial_level(app, api_backend):
    orig = api_backend.get_campaign(CAMP)
    target = 1.25 if (orig.dial_level or 0) != 1.25 else 1.5
    c = app.test_client()
    tok = _login(c, "a", DENV["LIVE_DASH_ADMIN"])
    try:
        r = c.post("/settings/preview", data={"csrf_token": tok, f"c__{CAMP}__auto_dial_level": str(target)})
        assert r.status_code == 302, r.get_data(as_text=True)[:500]
        r = c.post(r.headers["Location"] + "/apply", data={"csrf_token": tok, "confirm": "yes"})
        assert r.status_code == 200 and "Applied" in r.get_data(as_text=True)
        assert api_backend.get_campaign(CAMP).dial_level == pytest.approx(target)
        row = app.extensions["vicikit"]["audit"].read(action="change")[0]
        assert row["target"] == CAMP and row["after_actual"] == pytest.approx(target) and row["ok"]
        # guardrail on the live system
        r = c.post("/settings/preview", data={"csrf_token": tok, f"c__{CAMP}__auto_dial_level": "9"})
        assert r.status_code == 422
    finally:
        api_backend.set_dial_level(CAMP, orig.dial_level)
    assert api_backend.get_campaign(CAMP).dial_level == pytest.approx(orig.dial_level)


def test_live_selenium_backend_dashboard(tmp_path):
    from tests.conftest import CHROME
    if not CHROME or not ENV.get("VICI_LAB_ADMIN_USER"):
        pytest.skip("needs Chrome and VICI_LAB_ADMIN_USER/PASS")
    from vicikit.web import SeleniumBackend
    b = SeleniumBackend(URL, ENV["VICI_LAB_ADMIN_USER"], ENV["VICI_LAB_ADMIN_PASS"], headless=True, timeout=15,
                        retries=1, artifacts_dir=str(tmp_path / "artifacts"))
    try:
        s = _settings()
        s.lists = []                          # discovered through the UI lists index (ADD=100)
        app = create_app(b, s, state_dir=str(tmp_path), env=DENV, testing=True)
        c = app.test_client()
        _login(c, "v", DENV["LIVE_DASH_VIEWER"])
        html = c.get("/").get_data(as_text=True)
        assert CAMP in html and "1001" in html
        snap = app.extensions["vicikit"]["service"].snapshot(force=True)
        assert {"1001", "1002", "1003"} <= {l.list_id for l in snap.lists}
        assert snap.campaign(CAMP).hopper_level is not None      # the UI exposes what the API doesn't
    finally:
        b.close()
