"""Opt-in integration tests against a LIVE VICIdial (the local lab).

Skipped unless VICI_LIVE=1. They WRITE (lists, leads, DNC, campaign settings),
so they refuse any host but localhost unless VICI_LIVE_ALLOW_REMOTE=1. Never
point them at a production dialer.

Credentials come from the environment, or from an env-style file named by
VICI_LIVE_CREDENTIALS (the lab writes /workspace/vicidial-lab/credentials.env):

    VICI_LAB_URL            http://127.0.0.1:8088
    VICI_LAB_USER/PASS      API user (Non-Agent + Agent API)
    VICI_LAB_ADMIN_USER/PASS admin-UI user for the Selenium backend
                            (needs modify_leads=1, and change_agent_campaign=1
                            for the emergency-logout test)
Optional:
    VICI_LIVE_CAMPAIGN      existing campaign to use (default LABCAMP)
    VICI_LIVE_LOGOUT_AGENT  a logged-in (synthetic) agent the UI may log out
    VICI_LIVE_SEED_AGENTS   command that (re)creates synthetic live agents
                            (lab: "bash /workspace/vicidial-lab/fake_live_agents.sh")

Run:  VICI_LIVE=1 VICI_LIVE_CREDENTIALS=/workspace/vicidial-lab/credentials.env pytest -m live -v
Only synthetic data is used: phone numbers 312-555-01xx (reserved fictional range).
"""
from __future__ import annotations

import os
import random
import subprocess
from urllib.parse import urlparse

import pytest

from vicikit.errors import ApiError, NotSupported, UiError
from vicikit.models import Lead

pytestmark = pytest.mark.live

if os.environ.get("VICI_LIVE") != "1":
    pytest.skip("live lab tests are opt-in: set VICI_LIVE=1", allow_module_level=True)


def _load_env():
    path = os.environ.get("VICI_LIVE_CREDENTIALS")
    env = dict(os.environ)
    if path:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env.setdefault(k.strip(), v.strip().strip("'\""))
    return env


ENV = _load_env()
URL = ENV.get("VICI_LAB_URL", "")
CAMP = ENV.get("VICI_LIVE_CAMPAIGN", "LABCAMP")
if not URL:
    pytest.skip("VICI_LAB_URL not set", allow_module_level=True)
if urlparse(URL).hostname not in ("127.0.0.1", "localhost", "::1") and ENV.get("VICI_LIVE_ALLOW_REMOTE") != "1":
    pytest.skip(f"refusing to run write tests against non-local host {urlparse(URL).hostname}", allow_module_level=True)

RUN = random.randint(100, 899)                 # keeps ids unique per run
LIST_API, LIST_UI = f"88{RUN}1", f"88{RUN}2"


def phone(n: int) -> str:
    """312-555-01xx: the reserved fictional range."""
    return f"31255501{(RUN + n * 7) % 100:02d}"


@pytest.fixture(scope="module")
def api():
    from vicikit.api import ApiBackend
    b = ApiBackend(URL, ENV["VICI_LAB_USER"], ENV["VICI_LAB_PASS"], source="livetest")
    yield b
    for lid in (LIST_API, LIST_UI):            # cleanup, best effort
        try:
            b.delete_list(lid)
        except ApiError:
            pass
    b.close()


@pytest.fixture(scope="module")
def web():
    try:
        from vicikit.web import SeleniumBackend
        b = SeleniumBackend(URL, ENV["VICI_LAB_ADMIN_USER"], ENV["VICI_LAB_ADMIN_PASS"], headless=True,
                            timeout=15, retries=1, artifacts_dir=ENV.get("VICI_LIVE_ARTIFACTS", "artifacts-live"),
                            chrome_binary=ENV.get("VICI_CHROME_BINARY"))
    except Exception as e:  # selenium/chrome missing
        pytest.skip(f"selenium backend unavailable: {e}")
    yield b
    b.close()


@pytest.fixture(scope="module")
def agents(api):
    if ENV.get("VICI_LIVE_SEED_AGENTS"):
        subprocess.run(ENV["VICI_LIVE_SEED_AGENTS"], shell=True, check=True, capture_output=True)
    live = api.logged_in_agents()
    if not live:
        pytest.skip("no logged-in agents (lab: run fake_live_agents.sh)")
    return live


# ------------------------------------------------------------------ API
def test_api_version(api):
    v = api.version()
    assert v["version"].startswith("2.") and v["build"]


def test_api_campaign_read_and_not_found(api):
    camps = {c.campaign_id: c for c in api.campaigns()}
    assert CAMP in camps and camps[CAMP].dial_statuses
    assert api.get_campaign("NOPE_X") is None


def test_api_list_lead_lifecycle(api):
    assert api.add_list(LIST_API, "Live API list", CAMP, active=True).ok
    info = api.list_info(LIST_API)
    assert info.list_name == "Live API list" and info.active == "Y"
    assert api.list_info("999999991") is None

    r = api.add_lead(Lead(phone_number=phone(1), list_id=LIST_API, first_name="Live", last_name="Api",
                          vendor_lead_code=f"LIVE{RUN}"))
    assert r.ok and r.id and r.id.isdigit(), r.raw      # live field order differs from the docs
    lead = api.get_lead(r.id)
    assert lead.phone_number == phone(1) and lead.list_id == LIST_API and lead.vendor_lead_code == f"LIVE{RUN}"

    hits = api.search_leads([phone(1), "3125559999"])
    assert r.id in hits[0].lead_ids and hits[1].lead_ids == []   # the fictional range may hold lab seeds too

    assert api.update_lead(r.id, {"first_name": "Live2", "status": "CALLBK"}).ok
    assert api.get_lead(r.id).first_name == "Live2"
    assert api.list_info(LIST_API).all_leads_count == 1

    with pytest.raises(ValueError):            # VICIdial would strip "-" and hit lead 6!
        api.update_lead("-6", {"first_name": "x"})

    with pytest.raises(ApiError, match="DUPLICATE"):
        api.add_lead(Lead(phone_number=phone(1), list_id=LIST_API), duplicate_check="DUPLIST")

    assert api.delete_lead(r.id).ok
    assert api.get_lead(r.id) is None
    assert api.get_lead("999999991") is None


def test_api_hopper_notice_only_reset(api):
    assert api.add_list(LIST_API + "9", "Live hopper list", CAMP, active=True).ok
    try:
        r = api.add_lead(Lead(phone_number=phone(2), list_id=LIST_API + "9"), add_to_hopper=True, campaign_id=CAMP)
        assert any("ADDED TO HOPPER" in n for n in r.notices), r.raw
        assert r.id in [h.lead_id for h in api.hopper(CAMP)]
        res = api.reset_hopper(CAMP)            # NOTICE-only reply on 2.14
        assert res.ok and "HOPPER HAS BEEN RESET" in res.message
        assert api.hopper(CAMP) == []
        with pytest.raises(ApiError):
            api.hopper("NOPE_X")
    finally:
        api.delete_list(LIST_API + "9")


def test_api_campaign_update_and_validation(api):
    before = api.get_campaign(CAMP)
    try:
        assert api.update_campaign(CAMP, dial_method="RATIO", auto_dial_level="2.0").ok
        assert api.get_campaign(CAMP).dial_level == 2.0
        with pytest.raises(ApiError):
            api.update_campaign(CAMP, dial_method="BOGUS")
    finally:
        api.update_campaign(CAMP, dial_method=before.dial_method, auto_dial_level=str(before.dial_level or 0))


def test_api_dnc(api):
    n = phone(3)
    assert api.add_dnc(n).ok
    again = api.add_dnc(n)                      # ALREADY EXISTS => idempotent
    assert again.ok
    assert api.delete_dnc(n).ok


def test_api_agents(api, agents):
    a = api.agent_status(agents[0].user)
    assert a and a.campaign_id and a.session_id
    assert api.agent_status("nobody_x") is None
    # Agent API: accepted and queued (vicidial_live_agents.external_pause);
    # without an agent screen polling it the agent's status does not change.
    assert api.pause_agent(agents[0].user).ok


# ------------------------------------------------------------- Selenium
def test_web_version_and_pages(web):
    assert web.version()["version"].startswith("2.")
    report = web.check_pages({"campaign_id": CAMP, "list_id": LIST_API or "", "lead_id": "1",
                              "agent_user": "x"})
    bad = {k: v for k, v in report.items() if v != "ok" and not v.startswith("skipped")}
    assert not bad, bad


def test_web_campaign_parity(web, api):
    w = {c.campaign_id: c for c in web.campaigns()}
    a = {c.campaign_id: c for c in api.campaigns()}
    assert set(w) == set(a)
    for cid in a:
        assert (w[cid].campaign_name, w[cid].dial_method, w[cid].dial_statuses) == \
               (a[cid].campaign_name, a[cid].dial_method, a[cid].dial_statuses)
        assert w[cid].hopper_level            # UI only: campaigns_list does not return hopper_level
    assert web.campaigns("NOPE_X") == []


def test_web_campaign_update(web, api):
    before = api.get_campaign(CAMP)
    try:
        web.update_campaign(CAMP, dial_method="RATIO", auto_dial_level="3")   # two submits (level options)
        c = api.get_campaign(CAMP)
        assert c.dial_method == "RATIO" and c.dial_level == 3.0
    finally:
        api.update_campaign(CAMP, dial_method=before.dial_method, auto_dial_level=str(before.dial_level or 0))


def test_web_list_and_lead(web, api):
    assert web.add_list(LIST_UI, "Live UI list", CAMP, active=True).ok
    assert api.list_info(LIST_UI).list_name == "Live UI list"
    with pytest.raises(UiError):
        web.add_list(LIST_UI, "dup", CAMP)                 # LIST NOT ADDED
    web.update_list(LIST_UI, list_name="Live UI list 2")
    assert api.list_info(LIST_UI).list_name == "Live UI list 2"
    assert web.list_info("999999991") is None

    r = web.add_lead(Lead(phone_number=phone(4), list_id=LIST_UI, first_name="Live", last_name="Web",
                          vendor_lead_code=f"WEB{RUN}"))
    assert r.ok and r.id
    a = api.get_lead(r.id)
    assert a.list_id == LIST_UI and a.first_name == "Live" and a.vendor_lead_code == f"WEB{RUN}"
    w = web.get_lead(r.id)
    assert (w.phone_number, w.vendor_lead_code, w.extra["called_count"]) == (phone(4), f"WEB{RUN}", "0")
    web.update_lead(r.id, {"first_name": "Live2", "status": "CALLBK", "comments": "via ui"})
    a = api.get_lead(r.id)
    assert (a.first_name, a.status) == ("Live2", "CALLBK")
    assert r.id in web.search_leads([phone(4)])[0].lead_ids
    assert web.get_lead("999999991") is None
    li_w, li_a = web.list_info(LIST_UI), api.list_info(LIST_UI)
    assert li_w.all_leads_count == li_a.all_leads_count == 1
    with pytest.raises(NotSupported):
        web.delete_lead(r.id)


def test_web_dnc(web, api):
    n = phone(5)
    assert web.add_dnc(n).ok
    assert web.add_dnc(n).ok                                # already present => ok
    assert api.add_dnc(n).ok                                # API agrees it exists (ALREADY EXISTS)
    assert web.delete_dnc(n).ok
    assert api.add_dnc(n).message.endswith("HAS BEEN ADDED")   # really gone
    api.delete_dnc(n)


def test_web_hopper_parity(web, api):
    lid = LIST_UI + "9"
    api.add_list(lid, "Live hopper UI", CAMP, active=True)
    try:
        r = api.add_lead(Lead(phone_number=phone(6), list_id=lid), add_to_hopper=True, campaign_id=CAMP)
        hw = web.hopper(CAMP)
        assert r.id in [h.lead_id for h in hw]
        assert sorted(h.lead_id for h in hw) == sorted(h.lead_id for h in api.hopper(CAMP))
        api.reset_hopper(CAMP)
        assert web.hopper(CAMP) == []
    finally:
        api.delete_list(lid)


def test_web_agents_parity(web, api, agents):
    """Same agents/sessions/campaigns from both backends. Statuses can legitimately change between the two
    reads when the lab's call simulator is running, so a status mismatch is re-read a few times."""
    import time as _t
    for attempt in range(4):
        w = {a.user: a for a in web.logged_in_agents()}
        a = {x.user: x for x in api.logged_in_agents()}
        # VICIdial's realtime report hides agents sitting in PAUSED/DISPO/DEAD for 6h or more (call_time_S >= 21600
        # in AST_timeonVDADall.php); the Agent/Non-Agent API still lists them (e.g. a parked simulator agent).
        # So the web grid must be a subset of the API list, and anything it omits must be in one of those states.
        hidden_ok = {"PAUSED", "DISPO", "DEAD"}
        assert set(w) <= set(a), set(w) - set(a)
        assert all(a[u].status in hidden_ok for u in set(a) - set(w)), \
            [(u, a[u].status) for u in set(a) - set(w)]
        a = {u: x for u, x in a.items() if u in w}
        for u in a:
            assert (w[u].campaign_id, w[u].session_id) == (a[u].campaign_id, a[u].session_id)
        diff = [u for u in a if w[u].status != a[u].status]
        if not diff:
            return
        _t.sleep(0.5)
    busy = {"INCALL", "DISPO", "PAUSED", "READY", "QUEUE", "CLOSER"}
    assert all(w[u].status in busy and a[u].status in busy for u in diff), [(u, w[u].status, a[u].status) for u in diff]


def test_web_emergency_logout(web, api, agents):
    who = ENV.get("VICI_LIVE_LOGOUT_AGENT")
    if not who:
        pytest.skip("set VICI_LIVE_LOGOUT_AGENT to allow the UI to log an agent out")
    if api.agent_status(who) is None:
        pytest.skip(f"{who} is not logged in")
    assert web.logout_agent(who).ok
    assert api.agent_status(who) is None


def test_industry_slot_load_into_lab(api):
    """Load an industry preset into the lab by slot (lists + synthetic leads) into an existing campaign, then remove it."""
    from vicikit.industries import loader, registry
    slot = max(p["lab"]["slot"] for p in registry.presets().values())
    ids = list(registry.list_ids(loader.by_slot(slot)).values())
    try:
        rep = loader.load(api, slot, leads=12, seed=RUN, apply=True, campaign=CAMP)
        assert rep["applied"] and rep["leads_added"] == 12 and rep["leads_failed"] == 0 and rep["created_lists"] == ids
        total = sum(int(api.list_info(i).all_leads_count or 0) for i in ids)
        assert total == 12
        assert all(api.list_info(i).active != "Y" for i in ids)           # created inactive: never dialed by accident
    finally:
        loader.unload(api, slot, apply=True)
    assert all(api.list_info(i, counts=False) is None for i in ids)


def test_crm_click_to_dial_into_lab(api, agents, tmp_path, monkeypatch):
    """CRM click-to-dial -> adapter -> Agent API external_dial on a synthetic lab agent, behind the compliance predial gate."""
    from datetime import datetime, timezone
    pytest.importorskip("vicikit.modules.crm")
    from pathlib import Path
    import vicikit.compliance.gate as g
    from vicikit.core.actor import Actor
    from vicikit.platform import PlatformContext
    noon = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(g, "utcnow", lambda: noon)
    agent = next((a.user for a in agents if a.user.startswith("labagent") and a.status not in ("INCALL", "QUEUE")), None)
    if not agent:
        pytest.skip("every lab agent is on a call")
    fix = str(Path(__file__).parent / "crm_fixtures")
    ctx = PlatformContext(state_dir=tmp_path, backend=api, modules={
        "compliance": {}, "crm": {"presets_dir": [fix], "catch_up": False, "dialer": {"mode": "backend", "live": False}}})
    comp, crm = ctx.extensions["compliance"], ctx.extensions["crm"]
    admin = Actor(name="livetest", role="admin", kind="cli")
    ph = phone(3)
    comp.consent(ph, event="grant", consent_type="pewc", channel="web_form", evidence="synthetic form")
    ok = crm.create_lead(admin, industry="solar_demo", campaign="ISOLT", tenant="acme", consent_type="pewc",
                         contact=dict(first_name="Lab", last_name="Synthetic", phones=[ph], state="NY"))
    comp.store.load_list("federal", "US", [phone(4)], as_of="2026-12-01", loaded_at=noon)
    bad = crm.create_lead(admin, industry="solar_demo", campaign="ISOLT", tenant="acme",
                          contact=dict(first_name="Lab", last_name="Dnc", phones=[phone(4)], state="NY"))
    assert crm.click_to_dial(admin, ok["id"], agent=agent)["allowed"] is True
    assert crm.click_to_dial(admin, bad["id"], agent=agent)["allowed"] is False         # blocked before any event
    out = crm.c2d.run_once()
    res0 = [e.data for e in ctx.bus.read(types=["crm.click_to_dial.result"])]
    if res0 and any("not allowed to place manual dial" in r for r in res0[0]["reasons"]):
        pytest.skip(f"lab agent {agent} lacks agentcall_manual=1 (lab/fake_live_agents.sh grants it)")
    assert out["dialed"] == 1 and out["refused"] == 0, (out, [e.data for e in ctx.bus.read(types=["crm.click_to_dial.result"])])
    res = [e.data for e in ctx.bus.read(types=["crm.click_to_dial.result"])]
    assert res and res[0]["ok"] and res[0]["dialer"] == "backend" and "external_dial" in res[0]["message"]
