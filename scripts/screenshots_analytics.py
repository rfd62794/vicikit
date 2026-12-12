"""Regenerate docs/screenshots/analytics/*.png: the analytics pages at desktop and phone width, demo mode only.

    uv run --no-project python scripts/screenshots_analytics.py [page-prefix ...]

Synthetic data, mock dialer, a free localhost port; the server is stopped on exit. Prints any page
that is wider than the screen (horizontal page scroll).
"""
from __future__ import annotations

import os
import secrets
import sys
import tempfile
import time

from screenshots import OUT, driver, login, serve     # scripts/ is on sys.path when run as a script

PAGES = [("reports", "/reports?level=list&by=week&metrics=contact_rate,appt_per_dial,dials,drop_rate&days=90"),
         ("trends-list", "/analytics/trends?days=90"),
         ("trends-agent", "/analytics/trends?agent=sim01&days=90"),
         ("heatmap", "/analytics/heatmap"),
         ("leaderboard", "/analytics/agents"),
         ("lists", "/analytics/lists"),
         ("balancer", "/balancer")]
SIZES = {"desktop": (1366, 900, False), "phone": (390, 844, True)}


def capture(d, url, path, width, height, mobile):
    def size(h):
        d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride",
                          {"width": width, "height": h, "deviceScaleFactor": 1, "mobile": mobile})
    size(height)
    d.get(url)
    time.sleep(0.4)
    full = d.execute_script("return Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
    wide = d.execute_script("return document.documentElement.scrollWidth")
    size(full)
    d.save_screenshot(str(path))
    d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
    print(path, f"{width}x{full}" + (f"  OVERFLOW: page is {wide}px wide" if wide > width else ""))


def main():
    from vicikit.dashboard.demo import build_demo
    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=tempfile.mkdtemp(prefix="vicikit-shots-"), env=env)
    srv, base = serve(app)
    out = OUT / "analytics"
    out.mkdir(parents=True, exist_ok=True)
    d = driver()
    try:
        login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        time.sleep(0.5)
        for label, (width, height, mobile) in SIZES.items():
            for name, path in PAGES:
                if sys.argv[1:] and not name.startswith(tuple(sys.argv[1:])):
                    continue
                capture(d, base + path, out / f"{name}-{label}.png", width, height, mobile)
    finally:
        d.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
