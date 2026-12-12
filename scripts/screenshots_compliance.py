"""Screenshots of the compliance module pages -> docs/screenshots/c01-*.png (headless Chrome, synthetic data only).

    .venv/bin/python scripts/screenshots_compliance.py

Builds the demo dashboard with the compliance module enabled, loads the synthetic universe, runs the stub dialer
(one healthy campaign, one that trips the 3% guard), then walks every page. Passwords are generated per run and
never written to disk. Nothing leaves localhost.
"""
from __future__ import annotations

import os
import secrets
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from screenshots import OUT, driver, login, serve, shot  # noqa: E402
from selenium.webdriver.common.by import By  # noqa: E402


def main():
    from vicikit.compliance.synthetic import SELLERS
    from vicikit.dashboard.demo import build_demo
    from vicikit.modules.compliance import sim
    from vicikit.modules.compliance.service import get_service
    from vicikit.platform import PlatformContext

    OUT.mkdir(parents=True, exist_ok=True)
    state = tempfile.mkdtemp(prefix="vicikit-cshots-")
    ctx = PlatformContext(state_dir=Path(state) / "platform", strict=True,
                          modules={"compliance": {"sellers": {**SELLERS, "WEBLEADS": SELLERS["INSURE"]}}})
    svc = get_service(ctx)
    sim.seed(svc, leads=3000, federal_size=30000)
    sim.run(svc, campaign="INSURE", limit=500, abandon_rate=0.015)
    sim.run(svc, campaign="WEBLEADS", limit=700, abandon_rate=0.07, rng_seed=11)
    svc.consent("3055550142", event="revoke", seller=SELLERS["INSURE"], purpose="telemarketing", channel="sms_reply", evidence="STOP reply (synthetic)")
    svc.scrub(svc.store.meta("synthetic")["files"]["purchased"], campaign="INSURE", name="purchased_leads.csv")
    svc.audit_pack(actor="screenshots")

    env = dict(os.environ, VICI_DASH_DEMO_ADMIN_PASS=secrets.token_urlsafe(9), VICI_DASH_DEMO_VIEWER_PASS=secrets.token_urlsafe(9))
    app, mock, _ = build_demo(state_dir=state, env=env, analytics=False, platform=ctx)
    srv, base = serve(app)
    d = driver()
    try:
        login(d, base, "demo-admin", env["VICI_DASH_DEMO_ADMIN_PASS"])
        for path, name in (("/m/compliance/", "c01-overview"), ("/m/compliance/decisions?result=blocked", "c03-evidence-log"),
                           ("/m/compliance/lists", "c04-lists"), ("/m/compliance/abandon", "c07-abandon-guard"),
                           ("/m/compliance/rules", "c08-rule-pack"), ("/m/compliance/audit", "c09-audit-packs")):
            d.get(base + path)
            shot(d, name)
        # check a number (form post)
        d.get(base + "/m/compliance/check")
        d.find_element(By.NAME, "phone").send_keys("3055550142")
        d.find_element(By.CSS_SELECTOR, "section.card input[name=campaign]").clear()
        d.find_element(By.CSS_SELECTOR, "section.card input[name=campaign]").send_keys("INSURE")
        d.find_element(By.CSS_SELECTOR, "section.card form .btn-primary").click()
        shot(d, "c02-check-number")
        d.get(base + "/m/compliance/consent?phone=3055550142&seller=brightpath_insurance")
        shot(d, "c05-consent-revocation")
        d.get(base + "/m/compliance/preflight")
        d.find_element(By.CSS_SELECTOR, "section.card select[name=campaign]").send_keys("TESTCAMP")
        d.find_element(By.CSS_SELECTOR, "section.card form .btn-primary").click()
        shot(d, "c10-campaign-preflight")
        d.get(base + "/m/compliance/scrub")
        d.find_element(By.CSS_SELECTOR, "section.card input[name=campaign]").clear()
        d.find_element(By.CSS_SELECTOR, "section.card input[name=campaign]").send_keys("INSURE")
        d.find_element(By.CSS_SELECTOR, "section.card form .btn-primary").click()
        shot(d, "c06-list-scrub")
    finally:
        d.quit()
        srv.shutdown()
        mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
