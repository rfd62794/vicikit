"""Regenerate docs/screenshots/*.png with headless Chrome against demo mode.

    .venv/bin/python scripts/screenshots.py            # demo (mock dialer)
    VICI_LIVE=1 ... scripts/screenshots.py --live CONFIG  # also one dashboard shot from a live config (lab)

Uses only synthetic demo data. Passwords are generated per run and never written to disk.
"""
from __future__ import annotations

import argparse
import os
import secrets
import sys
import tempfile
import threading
import time
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.common.by import By
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "docs" / "screenshots"


def serve(app):
    srv = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def driver(width=1366, height=900):
    o = webdriver.ChromeOptions()
    for a in ("--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", f"--window-size={width},{height}",
              "--force-device-scale-factor=1"):
        o.add_argument(a)
    return webdriver.Chrome(options=o)


def shot(d, name, full=True):
    time.sleep(0.3)
    if full:
        w = d.execute_script("return window.innerWidth")
        h = d.execute_script("return Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
        d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {"width": w, "height": h, "deviceScaleFactor": 1,
                                                                 "mobile": w < 600})
    p = OUT / f"{name}.png"
    d.save_screenshot(str(p))
    d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
    print(p)
    return p


def login(d, base, user, pw):
    d.get(base + "/login")
    d.find_element(By.NAME, "username").send_keys(user)
    d.find_element(By.NAME, "password").send_keys(pw)
    d.find_element(By.CSS_SELECTOR, "form button").click()


def demo_shots():
    from vicikit.dashboard.demo import build_demo
    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9),
               VICI_DASH_DEMO_VIEWER_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=tempfile.mkdtemp(prefix="vicikit-shots-"), env=env)
    srv, base = serve(app)
    d = driver()
    try:
        d.get(base + "/login")
        shot(d, "01-login", full=False)
        login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        shot(d, "02-dashboard")
        d.get(base + "/settings")
        lvl = d.find_element(By.NAME, "c__EVENING__auto_dial_level")
        lvl.clear(); lvl.send_keys("2.25")
        d.execute_script("document.querySelector('[name=\"l__103__active\"]').value='Y'")
        shot(d, "04-settings")
        d.find_element(By.CSS_SELECTOR, "form .actions .btn-primary").click()
        shot(d, "05-preview-diff")
        d.find_element(By.NAME, "confirm").click()
        d.find_element(By.CSS_SELECTOR, ".confirm-form button").click()
        shot(d, "06-applied")
        d.get(base + "/strategy")
        d.execute_script("document.querySelector('[name=\"preset__TESTCAMP\"]').value='normal';"
                         "document.querySelector('[name=\"preset__EVENING\"]').value='conservative';")
        shot(d, "07-strategy")
        d.find_element(By.CSS_SELECTOR, "form .actions .btn-primary").click()
        shot(d, "08-strategy-preview")
        d.get(base + "/settings")
        lvl = d.find_element(By.NAME, "c__TESTCAMP__auto_dial_level")
        d.execute_script("arguments[0].removeAttribute('max')", lvl)
        lvl.clear(); lvl.send_keys("4.5")
        d.find_element(By.CSS_SELECTOR, "form .actions .btn-primary").click()
        shot(d, "09-guardrail-refused")
        d.get(base + "/jobs")
        shot(d, "10-jobs")
        # ---- v0.4 pages
        for path, name in (("/analytics/lists", "14-analytics-lists"), ("/analytics/agents", "15-analytics-agents"),
                           ("/analytics/heatmap", "16-analytics-heatmap"), ("/analytics/trends", "17-analytics-trends"),
                           ("/reports?level=list&by=list_type,hour&metrics=dials,contact_rate,appt_per_dial,drop_rate"
                            "&compare=previous", "18-report-builder"),
                           ("/reports?level=agent&by=team&metrics=calls,conversions,conversion_rate,utilization",
                            "19-report-agents-by-team"),
                           ("/balancer", "20-balancer"), ("/users", "22-users"), ("/teams", "24-teams")):
            d.get(base + path)
            shot(d, name)
        try:
            d.get(base + "/balancer")
            d.find_element(By.CSS_SELECTOR, "form[action$='/balancer/preview'] button, form .btn-primary").click()
            shot(d, "21-balancer-preview")
        except Exception as e:  # noqa: BLE001
            print("balancer preview shot skipped:", e)
        try:
            d.get(base + "/users")
            links = d.find_elements(By.CSS_SELECTOR, "table a[href*='/users/']")
            if links:
                links[0].click()
                shot(d, "23-user-edit")
            d.get(base + "/teams")
            links = d.find_elements(By.CSS_SELECTOR, "table a[href*='/teams/']")
            if links:
                links[0].click()
                shot(d, "25-team-detail")
        except Exception as e:  # noqa: BLE001
            print("user/team detail shot skipped:", e)
        d.get(base + "/audit")
        shot(d, "11-audit")
    finally:
        d.quit()
    m = driver(390, 844)
    try:
        login(m, base, "demo-viewer", env["VICI_DASH_DEMO_VIEWER_PASS"])
        shot(m, "03-dashboard-mobile-viewer")
        m.get(base + "/settings")
        shot(m, "12-settings-mobile-viewer")
    finally:
        m.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


def live_shot(config_path):
    from vicikit.config import load_config, make_backend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.settings import lists_from_config
    cfg = load_config(config_path)
    s = load_settings(cfg.dashboard, timezone=cfg.timezone, extra_lists=lists_from_config(cfg))
    pw = secrets.token_urlsafe(9)
    s.users = [type(s.users[0])(user="shots", role="viewer", pass_env="VICI_SHOTS_PASS")] if s.users else []
    if not s.users:
        from vicikit.dashboard.settings import DashUser
        s.users = [DashUser("shots", "viewer", "VICI_SHOTS_PASS")]
    app = create_app(make_backend(cfg), s, state_dir=tempfile.mkdtemp(prefix="vicikit-shots-live-"), jobs=cfg.jobs,
                     job_defaults=cfg.defaults, client_name=cfg.name, env=dict(os.environ, VICI_SHOTS_PASS=pw))
    srv, base = serve(app)
    d = driver()
    try:
        login(d, base, "shots", pw)
        shot(d, "13-dashboard-live-lab")
    finally:
        d.quit()
        srv.shutdown()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", metavar="CONFIG", help="also capture the live dashboard for this config")
    ap.add_argument("--live-only", action="store_true")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    if not a.live_only:
        demo_shots()
    if a.live:
        live_shot(a.live)
