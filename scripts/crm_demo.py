"""CRM demo: seed synthetic leads for several industries, replay call events, and (optionally) take screenshots.

    .venv/bin/python scripts/crm_demo.py --shots                 # docs/screenshots/crm-*.png
    .venv/bin/python scripts/crm_demo.py --serve --port 8091      # browse http://127.0.0.1:8091 (admin/viewer passwords are printed)
    ... --industries-path /path/to/checkout/vicikit               # use the `industries` package from another branch checkout

Everything is synthetic (555-01xx numbers, example.com e-mail) and bound to 127.0.0.1. If the compliance module is
importable it is enabled too, with a synthetic national DNC list, so blocked dials show real decisions.
"""
from __future__ import annotations

import argparse
import json
import os
import random
import secrets
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = ROOT / "docs" / "screenshots"
INDUSTRIES = ["medicare_aca", "solar", "final_expense", "home_services", "mortgage_refi", "collections"]


def build(state_dir: str, *, n_leads: int = 140, pin_clock: bool = True, seed: int = 7):
    from vicikit.api import ApiBackend  # noqa: F401
    from vicikit.core.actor import Actor
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import (DEMO_DASHBOARD, DEMO_PASS, DEMO_USER, DemoBackend, demo_env, seed_analytics_demo,
                                        seed_demo)
    from vicikit.mock.server import MockServer
    from vicikit.platform import Event, PlatformContext

    modules = {"crm": {"presets_dir": [str(ROOT / "tests" / "crm_fixtures")], "catch_up": False,
                       "tenant_industry": {"clinic": "medicare_aca"}}}
    comp_ok = True
    try:
        import vicikit.modules.compliance  # noqa: F401
        modules["compliance"] = {}
    except Exception:
        comp_ok = False
    if comp_ok and pin_clock:
        import vicikit.compliance.gate as g
        noon = datetime.now(timezone.utc).replace(hour=17, minute=0, second=0, microsecond=0)   # 12:00 New York
        g.utcnow = lambda: noon
    ctx = PlatformContext(state_dir=Path(state_dir) / "platform", modules=modules)
    crm = ctx.extensions["crm"]
    comp = ctx.extensions.get("compliance")
    admin = Actor(name="demo-admin", role="admin", kind="cli")
    rng = random.Random(seed)
    avail = [i for i in INDUSTRIES if i in crm.presets()] or ["solar_demo"]
    for ind in avail:
        crm.seed_synthetic(admin, ind, n_leads, seed=seed)
    # a few hand-made accounts (households)
    for i, nm in enumerate(["Testwood household", "Mockley family", "Sampleton Roofing LLC"]):
        a = crm.create_account(admin, nm, industry=avail[i % len(avail)], kind="company" if "LLC" in nm else "household")
        for c in crm.store.q("SELECT id FROM contacts WHERE account_id IS NULL ORDER BY id LIMIT 2 OFFSET ?", [i * 5]):
            crm.store.exec("UPDATE contacts SET account_id=? WHERE id=?", [a["id"], c["id"]])
    agents = [f"agent{i:02d}" for i in range(1, 7)]
    now = time.time()
    # compliance universe: consent for pewc leads, a synthetic national DNC list with some of our numbers
    if comp is not None:
        rows = crm.store.q("SELECT l.id, l.consent_type, p.phone FROM leads l JOIN contact_phones p ON p.contact_id=l.contact_id")
        dnc_numbers = [r["phone"] for r in rows if r["id"] % 17 == 0]
        comp.store.load_list("federal", "US", dnc_numbers, as_of=datetime.now().date().isoformat())
        for r in rows:
            if r["consent_type"] in ("pewc", "pec", "inbound_initiated") and r["id"] % 17:
                try:
                    comp.consent(r["phone"], event="grant", consent_type="pewc", channel="web_form",
                                 evidence="synthetic demo form", seller=comp.plane.gate.seller_for(""))
                except Exception:
                    pass
    # call history through the shared event bus
    codes = {}
    for ind in avail:
        by_cat = {}
        for d in crm.dispositions(ind):
            by_cat.setdefault(d["category"], []).append(d["code"])
        codes[ind] = by_cat
    weights = [("no_contact", 38), ("contact", 14), ("callback", 10), ("qualified", 10), ("appt", 8), ("sale", 6),
               ("no_sale", 8), ("bad_number", 3), ("dnc", 2)]
    cats, w = zip(*weights)
    leads = crm.store.q("SELECT id, industry, campaign, tenant FROM leads WHERE dnc=0 ORDER BY id")
    pick = rng.sample(leads, min(len(leads), 45 * len(avail)))
    seqn = 0
    for l in pick:
        for attempt in range(rng.choice([1, 1, 2, 3])):
            seqn += 1
            cid = f"sim:{seqn:06d}"
            t0 = now - rng.randint(3600, 3 * 86400) + attempt * 1800
            base = dict(system="sim", direction="outbound", contact_id=f"crm:lead:{l['id']}", campaign=l["campaign"],
                        tenant=l["tenant"], call_id=cid, agent=rng.choice(agents))
            ctx.bus.publish(Event(type="call.offered", source="dialer", ts=t0, **{**base, "agent": None}))
            if rng.random() < 0.42:
                ctx.bus.publish(Event(type="call.ended", source="dialer", ts=t0 + 28, data={"talk": 0, "cause": "NO ANSWER"},
                                      **{**base, "agent": None}))
                if attempt == 0:
                    code = "NA" if "NA" in [d["code"] for d in crm.dispositions(l["industry"])] else "N"
                    ctx.bus.publish(Event(type="call.dispositioned", source="dialer", ts=t0 + 40, data={"disposition": code}, **base))
                continue
            ctx.bus.publish(Event(type="call.answered", source="dialer", ts=t0 + 9, data={"wait": rng.randint(1, 9)}, **base))
            talk = rng.randint(40, 420)
            ctx.bus.publish(Event(type="call.ended", source="dialer", ts=t0 + 9 + talk, data={"talk": talk}, **base))
            ctx.bus.publish(Event(type="call.recording.ready", source="dialer", ts=t0 + talk + 15,
                                  data={"uri": f"file:///recordings/{cid}.wav", "format": "wav", "seconds": talk}, **base))
            cat = rng.choices(cats, w)[0]
            code = rng.choice(codes[l["industry"]].get(cat) or codes[l["industry"]]["no_contact"])
            d = {"disposition": code}
            if cat == "callback":
                d["callback_ts"] = now + rng.choice([-2 * 3600, -1800, 1800, 3600 * 3, 86400 + 3600 * 5])
            ctx.bus.publish(Event(type="call.dispositioned", source="dialer", ts=t0 + talk + 30, data=d, **base))
            if rng.random() < 0.5:
                ctx.bus.publish(Event(type="qa.scored", source="qa", call_id=cid, ts=t0 + talk + 600,
                                      data={"score": rng.randint(68, 98), "form": "standard"}))
    # deal values: closed-won get a real amount, open leads an estimate so the pipeline value is meaningful
    for r in crm.store.q("SELECT id, status, score FROM leads"):
        if r["status"] == "won":
            crm.store.exec("UPDATE leads SET value=? WHERE id=?", [rng.choice([480, 1250, 3400, 9800, 18500, 24000]), r["id"]])
        elif r["status"] == "open" and rng.random() < 0.5:
            crm.store.exec("UPDATE leads SET value=? WHERE id=?", [round(r["score"] * rng.uniform(5, 60), -1), r["id"]])
    # a callback or two per industry, some due now
    for ind in avail:
        for l in crm.list_leads(industry=ind, status="open", limit=8, sort="score")["leads"][:3]:
            try:
                crm.schedule_callback(admin, l["id"], now + rng.choice([-600, 900, 2700]), owner=rng.choice(agents),
                                      note="Called back as promised", personal=rng.random() < .3)
            except Exception:
                pass
    # inbound traffic: a known caller (answered), an abandoned call, an unknown caller
    inbound = crm.store.q("SELECT l.id, p.phone, l.campaign, l.tenant FROM leads l JOIN contact_phones p ON p.contact_id=l.contact_id "
                          "WHERE l.status='open' ORDER BY l.id DESC LIMIT 3")
    for i, l in enumerate(inbound):
        cid = f"freepbx:{1764450000 + i}.{i}"
        ev = dict(system="freepbx", direction="inbound", ani=l["phone"], dnis="8005550100", call_id=cid,
                  campaign=l["campaign"], tenant=l["tenant"])
        ctx.bus.publish(Event(type="call.offered", source="inbound", ts=now - 300 - i, **ev))
        if i == 1:
            ctx.bus.publish(Event(type="call.abandoned", source="inbound", ts=now - 270, data={"queue": "sales", "wait": 33}, **ev))
        else:
            ctx.bus.publish(Event(type="call.answered", source="inbound", ts=now - 290, agent=agents[i], data={"wait": 6}, **ev))
    ctx.bus.publish(Event(type="call.offered", source="inbound", ts=now - 60, system="freepbx", direction="inbound",
                          ani="3125550166", dnis="8005550100", call_id="freepbx:1764459999.1", campaign="IMEDI", tenant="clinic"))
    # demo dial attempts through the gate
    blocked = crm.store.q("SELECT l.id FROM leads l WHERE l.status='open' ORDER BY l.id LIMIT 60")
    for r in blocked[:40]:
        try:
            crm.click_to_dial(admin, r["id"], agent=rng.choice(agents))
        except Exception:
            pass
    # dashboard
    mock = MockServer(port=0)
    seed_demo(mock.state.db)
    seed_analytics_demo(mock.state.db)
    mock.__enter__()
    backend = DemoBackend(mock.url, DEMO_USER, DEMO_PASS, source="vicikit-demo", timeout=10, mock=mock)
    settings = load_settings(DEMO_DASHBOARD, timezone="America/New_York")
    settings.demo = True
    env, generated = demo_env(dict(os.environ))
    app = create_app(backend, settings, state_dir=state_dir, client_name="crm-demo", env=env, platform=ctx, jobs=[],
                     job_defaults={"campaign_id": "TESTCAMP"})
    return app, ctx, env, generated, mock


def serve(app, port=0):
    from werkzeug.serving import make_server
    srv = make_server("127.0.0.1", port, app, threaded=True)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_port}"


def shots(app, ctx, env):
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    OUT.mkdir(parents=True, exist_ok=True)
    srv, base = serve(app)
    o = webdriver.ChromeOptions()
    for a in ("--headless=new", "--no-sandbox", "--disable-gpu", "--hide-scrollbars", "--window-size=1366,900",
              "--force-device-scale-factor=1"):
        o.add_argument(a)
    d = webdriver.Chrome(options=o)
    crm = ctx.extensions["crm"]

    def shot(name, full=True):
        time.sleep(0.4)
        if full:
            w = d.execute_script("return window.innerWidth")
            h = d.execute_script("return Math.max(document.body.scrollHeight, document.documentElement.scrollHeight)")
            d.execute_cdp_cmd("Emulation.setDeviceMetricsOverride", {"width": w, "height": min(h, 2600), "deviceScaleFactor": 1,
                                                                     "mobile": False})
        p = OUT / f"{name}.png"
        d.save_screenshot(str(p))
        d.execute_cdp_cmd("Emulation.clearDeviceMetricsOverride", {})
        print(p)

    try:
        d.get(base + "/login")
        d.find_element(By.NAME, "username").send_keys("demo-admin")
        d.find_element(By.NAME, "password").send_keys(env["VICI_DASH_DEMO_ADMIN_PASS"])
        d.find_element(By.CSS_SELECTOR, "form button").click()
        ind = next((i for i in INDUSTRIES if i in crm.presets()), "solar_demo")
        d.get(base + "/m/crm/"); shot("crm-01-overview")
        d.get(base + f"/m/crm/leads?industry={ind}&sort=score"); shot("crm-02-leads")
        rich = crm.store.one("""SELECT lead_id FROM activities WHERE call_id IS NOT NULL AND lead_id IN
            (SELECT id FROM leads WHERE industry=? AND status IN ('open','won')) GROUP BY lead_id
            ORDER BY COUNT(*) DESC LIMIT 1""", [ind])
        lid = rich["lead_id"] if rich else crm.list_leads(industry=ind, limit=1)["leads"][0]["id"]
        d.get(base + f"/m/crm/lead/{lid}"); shot("crm-03-lead-record")
        d.get(base + f"/m/crm/pipeline?industry={ind}"); shot("crm-04-pipeline")
        d.get(base + "/m/crm/callbacks"); shot("crm-05-callbacks")
        phone = crm.store.one("SELECT p.phone FROM contact_phones p JOIN leads l ON l.contact_id=p.contact_id WHERE l.id=?", [lid])["phone"]
        d.get(base + f"/m/crm/screenpop?phone={phone}&agent=agent03"); shot("crm-06-screenpop")
        d.get(base + "/m/crm/screenpop?phone=3125550166&agent=agent03"); shot("crm-07-screenpop-new-caller")
        d.get(base + "/m/crm/industries"); shot("crm-08-industries")
        d.get(base + "/m/crm/contacts"); shot("crm-09-contacts")
        blocked = crm.store.one("SELECT lead_id FROM activities WHERE kind='compliance.blocked' ORDER BY id DESC LIMIT 1")
        if blocked:
            d.get(base + f"/m/crm/lead/{blocked['lead_id']}"); shot("crm-10-lead-dial-blocked")
        d.get(base + "/m/crm/import"); shot("crm-11-import", full=False)
    finally:
        d.quit()
        srv.shutdown()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--shots", action="store_true")
    ap.add_argument("--serve", action="store_true")
    ap.add_argument("--port", type=int, default=8091)
    ap.add_argument("--leads", type=int, default=140, help="synthetic leads per industry")
    ap.add_argument("--industries-path", help="a checkout's `vicikit` dir that contains the `industries` package")
    ap.add_argument("--no-pin-clock", action="store_true", help="use the real clock for compliance calling windows")
    a = ap.parse_args(argv)
    if a.industries_path:
        import vicikit
        vicikit.__path__.append(a.industries_path)
    state = tempfile.mkdtemp(prefix="vicikit-crm-demo-")
    app, ctx, env, gen, mock = build(state, n_leads=a.leads, pin_clock=not a.no_pin_clock)
    print("CRM state:", state, "| industries:", ", ".join(sorted(ctx.extensions["crm"].presets())))
    print("compliance gate:", ctx.bus.gates().get("predial") or "none")
    if a.shots:
        shots(app, ctx, env)
    if a.serve:
        srv, base = serve(app, a.port)
        print(f"open {base}/m/crm/ ; users: {gen or '(passwords from env)'}")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    mock.__exit__(None, None, None)


if __name__ == "__main__":
    main()
