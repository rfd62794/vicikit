"""CRM dashboard pages, JSON screen-pop API, and MCP/CLI wiring."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from vicikit.core.actor import Actor
from vicikit.platform import Decision, Event, PlatformContext

pytestmark = [pytest.mark.crm, pytest.mark.dashboard]

FIX = str(Path(__file__).parent / "crm_fixtures")
ADMIN = Actor(name="rob", role="admin", kind="cli")


@pytest.fixture
def app_ctx(server, tmp_path):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path), env=ENV,
                     testing=True, platform=ctx)
    c = app.test_client()
    login(c)
    return ctx, c


def csrf_of(c, path="/m/crm/"):
    c.get(path)
    with c.session_transaction() as s:
        return s["csrf"]


def seeded(ctx):
    crm = ctx.extensions["crm"]
    crm.seed_synthetic(ADMIN, "solar_demo", 40, seed=3)
    return crm


def test_pages_render(app_ctx):
    ctx, c = app_ctx
    crm = seeded(ctx)
    lead = crm.list_leads(industry="solar_demo", limit=1)["leads"][0]
    crm.disposition(ADMIN, lead["id"], "PROPOS", note="wants a quote")
    crm.schedule_callback(ADMIN, lead["id"], crm.now() + 1800, owner="a1")
    for path, needle in [("/m/crm/", "CRM overview"), ("/m/crm/leads", "Leads"), ("/m/crm/leads?q=Testwood&status=open", "Leads"),
                         (f"/m/crm/lead/{lead['id']}", "History"), ("/m/crm/pipeline?industry=solar_demo", "Contract signed"),
                         ("/m/crm/callbacks", "Callbacks"), ("/m/crm/contacts", "Contacts"),
                         ("/m/crm/screenpop", "Agent screen-pop"), ("/m/crm/industries", "Residential solar"),
                         ("/m/crm/import", "synthetic")]:
        r = c.get(path)
        assert r.status_code == 200, path
        assert needle in r.get_data(as_text=True), path
    assert 'href="/m/crm/' in c.get("/").get_data(as_text=True)          # CRM tab on core pages
    # the dashboard CSP forbids inline styles: pages must use the module stylesheet and no style attributes
    for path in ("/m/crm/", "/m/crm/leads", f"/m/crm/lead/{lead['id']}", "/m/crm/pipeline?industry=solar_demo",
                 "/m/crm/screenpop?phone=" + lead["phone"], "/m/crm/industries", "/m/crm/import"):
        html = c.get(path).get_data(as_text=True)
        assert "<style" not in html and ' style="' not in html, path
        assert "/m/crm/static/crm.css" in html
    css = c.get("/m/crm/static/crm.css")
    assert css.status_code == 200 and b".crm-steps" in css.data
    assert c.get("/m/crm/lead/99999").status_code == 404


def test_login_required_and_csrf(app_ctx, server, tmp_path):
    ctx, c = app_ctx
    anon = c.application.test_client()
    assert anon.get("/m/crm/").status_code == 302 and anon.get("/m/crm/api/screenpop?phone=1").status_code == 302
    seeded(ctx)
    lid = ctx.extensions["crm"].list_leads(limit=1)["leads"][0]["id"]
    assert c.post(f"/m/crm/lead/{lid}/note", data={"text": "x"}).status_code in (400, 403)   # no CSRF token


def test_write_flows_via_web(app_ctx):
    ctx, c = app_ctx
    crm = seeded(ctx)
    tok = csrf_of(c)
    lid = crm.list_leads(industry="solar_demo", status="open", limit=1)["leads"][0]["id"]
    r = c.post(f"/m/crm/lead/{lid}/disposition", data={"csrf_token": tok, "code": "INSTAL", "value": "21000", "note": "signed"},
               follow_redirects=True)
    assert r.status_code == 200 and "Contract signed" in r.get_data(as_text=True)
    l = crm.lead(lid)
    assert l["status"] == "won" and l["value"] == 21000
    lid2 = crm.list_leads(industry="solar_demo", status="open", limit=1)["leads"][0]["id"]
    c.post(f"/m/crm/lead/{lid2}/callback", data={"csrf_token": tok, "when": "2099-01-02T10:30", "owner": "a1", "personal": "on"})
    cb = crm.callbacks(owner="a1")[0]
    assert cb["personal"] == 1
    c.post(f"/m/crm/lead/{lid2}/note", data={"csrf_token": tok, "text": "called twice"})
    assert "called twice" in [a["summary"] for a in crm.timeline(lead_id=lid2)]
    c.post(f"/m/crm/lead/{lid2}/stage", data={"csrf_token": tok, "stage": "Proposal"})
    assert crm.lead(lid2)["stage"] == "Proposal"
    r = c.post("/m/crm/lead/new", data={"csrf_token": tok, "first_name": "Zed", "last_name": "Testwood", "phone": "3125550188",
                                         "industry": "solar_demo", "state": "IL"}, follow_redirects=True)
    assert "Zed Testwood" in r.get_data(as_text=True)
    r = c.post("/m/crm/import", data={"csrf_token": tok, "industry": "generic", "n": "5"}, follow_redirects=True)
    assert "Imported 5" in r.get_data(as_text=True)
    r = c.post(f"/m/crm/lead/{lid2}/disposition", data={"csrf_token": tok, "code": "ZZZZ"}, follow_redirects=True)
    assert "unknown disposition" in r.get_data(as_text=True)


def test_dial_button_is_gated(app_ctx):
    ctx, c = app_ctx
    crm = seeded(ctx)
    tok = csrf_of(c)
    ok = crm.list_leads(status="open", limit=1)["leads"][0]
    bad = crm.list_leads(status="open", limit=2)["leads"][1]
    ctx.bus.register_gate("predial", lambda p: Decision(p["lead_id"] != str(bad["id"]), ["OUTSIDE_CALLING_WINDOW"]
                                                       if p["lead_id"] == str(bad["id"]) else []), name="g")
    r = c.post(f"/m/crm/lead/{ok['id']}/dial", data={"csrf_token": tok}, follow_redirects=True)
    assert "pre-dial check" in r.get_data(as_text=True)
    assert len(ctx.bus.read(types=["crm.click_to_dial"])) == 1
    r = c.post(f"/m/crm/lead/{bad['id']}/dial", data={"csrf_token": tok}, follow_redirects=True)
    assert "OUTSIDE_CALLING_WINDOW" in r.get_data(as_text=True)
    assert len(ctx.bus.read(types=["crm.click_to_dial"])) == 1


def test_screenpop_api_and_pending_queue(app_ctx):
    ctx, c = app_ctx
    crm = seeded(ctx)
    l = crm.list_leads(industry="solar_demo", limit=1)["leads"][0]
    j = c.get(f"/m/crm/api/screenpop?phone={l['phone']}&agent=a7").get_json()
    assert j["matched"] and j["lead"]["id"] == l["id"] and j["pipeline"]["stages"] and j["compliance"]["flags"] is not None
    assert c.get("/m/crm/api/screenpop?phone=9995550000").get_json()["matched"] is False
    # an answered inbound call queues a pop for the agent; the agent's desktop polls and gets it once
    ctx.bus.publish(Event(type="call.answered", source="inbound", call_id="freepbx:77", direction="inbound",
                          ani=l["phone"], agent="a7", system="freepbx"))
    p = c.get("/m/crm/api/screenpop/pending?agent=a7").get_json()
    assert len(p["pops"]) == 1 and p["pops"][0]["record"]["lead"]["id"] == l["id"]
    assert c.get("/m/crm/api/screenpop/pending?agent=a7").get_json()["pops"] == []
    assert c.get("/m/crm/api/stats").get_json()["leads"] == 40
    html = c.get(f"/m/crm/screenpop?phone={l['phone']}").get_data(as_text=True)
    assert "pop" in html and l["phone"] in html


def test_scoped_viewer_cannot_see_other_campaign(app_ctx):
    ctx, c = app_ctx
    crm = seeded(ctx)
    with c.session_transaction() as s:
        s["campaigns"] = ["SOMETHING_ELSE"]
    lid = crm.list_leads(limit=1)["leads"][0]["id"]
    assert c.get(f"/m/crm/lead/{lid}").status_code == 403
    assert c.get("/m/crm/api/screenpop?lead=%d" % lid).status_code == 403
    assert "No leads match" in c.get("/m/crm/leads").get_data(as_text=True)


def test_mcp_tools(server, tmp_path):
    pytest.importorskip("mcp")
    from tests.test_mcp import CLIENTS, _call, make_gw
    from vicikit.mcp_server import build_mcp
    gw = make_gw(server, tmp_path, allow_writes=False)
    gw.platform = PlatformContext(state_dir=tmp_path / "p", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    crm = gw.platform.extensions["crm"]
    crm.seed_synthetic(ADMIN, "solar_demo", 20, seed=1)
    srv = build_mcp(gw, stdio_client=CLIENTS["desk"])
    st = _call(srv, "crm_stats", {})
    assert st["leads"] == 20
    found = _call(srv, "crm_search_leads", {"industry": "solar_demo", "limit": 3})
    assert found["total"] == 20 and len(found["leads"]) == 3
    lid = found["leads"][0]["id"]
    assert _call(srv, "crm_get_lead", {"lead_id": lid})["industry"] == "solar_demo"
    assert "calls" in _call(srv, "crm_timeline", {"lead_id": lid})
    assert _call(srv, "crm_pipeline_board", {"industry": "solar_demo"})["stages"][0]["stage"] == "New lead"
    assert _call(srv, "crm_screenpop", {"phone": found["leads"][0]["phone"]})["matched"] is True
    assert _call(srv, "crm_precheck_dial", {"lead_id": lid})["allowed"] is True
    names = {t.name for t in asyncio_tools(srv)}
    assert len([n for n in names if n.startswith("crm_")]) == 20
    assert {"crm_disposition", "crm_dial_preview", "crm_dial_confirm", "crm_seed_synthetic"} <= names


def asyncio_tools(srv):
    import asyncio
    return asyncio.run(srv.list_tools())


def test_mcp_writes_refused_when_read_only(server, tmp_path):
    pytest.importorskip("mcp")
    from tests.test_mcp import CLIENTS, _call, make_gw
    from vicikit.mcp_server import build_mcp
    gw = make_gw(server, tmp_path, allow_writes=False)
    gw.platform = PlatformContext(state_dir=tmp_path / "p", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    gw.platform.extensions["crm"].seed_synthetic(ADMIN, "solar_demo", 3, seed=1)
    srv = build_mcp(gw, stdio_client=CLIENTS["desk"])
    out = _call(srv, "crm_disposition", {"lead_id": 1, "code": "NA"})
    assert out["status"] == "error" and "read-only" in out["error"]
    assert gw.platform.extensions["crm"].lead(1)["disposition"] is None
    # a campaign-scoped client (SIMSALES) sees none of the ISOLT leads
    scoped = build_mcp(gw, stdio_client=CLIENTS["sales"])
    assert _call(scoped, "crm_stats", {})["leads"] == 0
    assert _call(scoped, "crm_search_leads", {})["total"] == 0
    assert _call(scoped, "crm_get_lead", {"lead_id": 1})["status"] == "error"


def test_mcp_dial_two_step(tmp_path):
    from vicikit.modules.crm.tools import tools
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    crm = ctx.extensions["crm"]
    crm.seed_synthetic(ADMIN, "solar_demo", 3, seed=1)
    t = {s.name: s.fn for s in tools(ctx)}
    a = Actor(name="claude", role="admin", kind="mcp")
    ctx.bus.register_gate("predial", lambda p: Decision(False, ["NATIONAL_DNC"]), name="g")
    assert t["dial_preview"](a, lead_id=1)["allowed"] is False and "token" not in t["dial_preview"](a, lead_id=1)
    ctx2 = PlatformContext(state_dir=tmp_path / "p2", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    ctx2.extensions["crm"].seed_synthetic(ADMIN, "solar_demo", 3, seed=1)
    t2 = {s.name: s.fn for s in tools(ctx2)}
    ctx2.bus.register_gate("predial", lambda p: Decision(True, []), name="g")
    prev = t2["dial_preview"](a, lead_id=1, agent="a1")
    assert prev["allowed"] and prev["token"]
    assert len(ctx2.bus.read(types=["crm.click_to_dial"])) == 0           # preview dials nothing
    assert t2["dial_confirm"](a, token=prev["token"])["allowed"] is True
    assert len(ctx2.bus.read(types=["crm.click_to_dial"])) == 1
    with pytest.raises(Exception):
        t2["dial_confirm"](a, token=prev["token"])                         # single use
    assert t2["disposition"](a, lead_id=1, code="RENTER")["status"] == "lost"
    cb = t2["schedule_callback"](a, lead_id=2, when="+2h")
    assert cb["status"] == "pending"
