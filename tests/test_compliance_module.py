"""Compliance as a platform module: bus gates, event consumption, MCP tools, dashboard pages, CLI, audit pack."""
from __future__ import annotations

import csv
import json
import time
import zipfile
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner

from vicikit.core.actor import Actor
from vicikit.modules.compliance import MODULE, sim
from vicikit.modules.compliance.service import get_service
from vicikit.platform import Event, PlatformContext, call_id

pytestmark = pytest.mark.compliance

MON_10ET = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def ctx(tmp_path):
    c = PlatformContext(state_dir=tmp_path / "p", modules={"compliance": {"sellers": {"C1": "acme", "*": "acme"}}}, strict=True)
    s = get_service(c)
    s.store.load_list("federal", "US", ["3055550100", "3055550101"], as_of=datetime.now(timezone.utc).date().isoformat())
    s.store.load_list("custom", "blocked_ani", ["3055550177"])
    yield c


def test_module_registers_and_publishes_decisions(ctx):
    assert ctx.bus.gates() == {g: ["compliance"] for g in ("predial", "preroute", "prerecord", "export")}
    assert MODULE.kind == "compliance" and "predial" in MODULE.gates
    s = get_service(ctx)
    d = ctx.bus.gate("predial", {"phone": "3055550100", "campaign": "C1", "direction": "outbound", "dial_mode": "manual",
                                 "at": MON_10ET})
    assert not d.allowed and "NATIONAL_DNC" in d.reasons[0] and d.corr
    ev = ctx.bus.read(types=["compliance.decision"])[-1]
    assert ev.event_id == d.corr and ev.data["gate"] == "predial" and ev.data["data"]["compliance"]["decision_id"]
    assert s.store.verify_chain("decisions")["ok"]
    # dry run: same answer, not recorded, not published
    n_dec, n_ev = s.store.counts()["decisions"], ctx.bus.log.count("compliance.decision")
    r = s.check("3055550100", campaign="C1", dial_mode="manual", at=MON_10ET)
    assert not r["allowed"] and r["checks"] and r["dry_run"]
    assert s.store.counts()["decisions"] == n_dec and ctx.bus.log.count("compliance.decision") == n_ev


def test_shadow_mode_lets_call_through_but_reports(tmp_path):
    c = PlatformContext(state_dir=tmp_path, modules={"compliance": {"mode": "shadow"}})
    s = get_service(c)
    d = c.bus.gate("predial", {"phone": "3055550104", "campaign": "X", "at": MON_10ET})
    assert d.allowed and any(r.startswith("SHADOW:") for r in d.reasons)
    assert s.report()["shadow_would_block"] == 1


def test_preroute_prerecord_export(ctx):
    s = get_service(ctx)
    assert not ctx.bus.gate("preroute", {"ani": "3055550177", "queue": "billing"}).allowed          # blocked ANI
    s.store.add_internal_dnc("3055550150", scope="*", reason="request")
    d = ctx.bus.gate("preroute", {"ani": "3055550150", "queue": "billing", "campaign": "C1"})
    assert d.allowed and d.data["compliance"]["on_internal_dnc"] is True                              # flags, never blocks
    ca = ctx.bus.gate("prerecord", {"phone": "4155550100"})                                           # CA all-party
    assert not ca.allowed and ca.reasons == ["RECORDING_CONSENT:CA"]
    assert ctx.bus.gate("prerecord", {"phone": "4155550100", "announced": True}).allowed
    assert ctx.bus.gate("prerecord", {"phone": "2125550100"}).allowed                                 # NY one-party
    ex = ctx.bus.gate("export", {"phones": ["3055550150", "3055550199"]})
    assert not ex.allowed and ex.reasons == ["EXPORT_SUPPRESSED:1"]


def pub(ctx, t, i, **kw):
    kw.setdefault("campaign", "C1")
    ctx.bus.publish(Event(type=t, source="sim", call_id=call_id("sim", str(i)), direction="outbound", **kw))


def test_bus_events_drive_abandon_guard(ctx):
    s = get_service(ctx)
    for i in range(150):
        pub(ctx, "call.answered", i)
    s.sync_events(force=True)
    assert s.plane.abandon.status("C1")["status"] == "OK"
    for i in range(150, 156):
        pub(ctx, "call.abandoned", i)                   # 6 / 156 = 3.8%
    s.sync_events(force=True)
    st = s.plane.abandon.status("C1")
    assert st["status"] == "HOLD" and 3.5 < st["effective"] < 4.2
    d = ctx.bus.gate("predial", {"phone": "3055550104", "campaign": "C1", "dial_mode": "auto", "at": MON_10ET})
    assert "ABANDON_HOLD" in d.reasons
    assert s.sync_events(force=True) == {"answered": 0, "abandoned": 0, "callbacks": 0, "dnc": 0}   # cursor: nothing counted twice
    # inbound abandons never count against the outbound ceiling
    ctx.bus.publish(Event(type="call.abandoned", source="inbound", call_id="freepbx:1", direction="inbound", queue="Q"))
    s.sync_events(force=True)
    assert s.store.one("SELECT COUNT(*) n FROM call_counts WHERE campaign='Q'")["n"] == 0


def test_small_samples_do_not_trip_the_guard(ctx):
    s = get_service(ctx)
    pub(ctx, "call.answered", 1)
    pub(ctx, "call.abandoned", 2)
    s.sync_events(force=True)
    assert s.plane.abandon.status("C1")["status"] == "UNKNOWN"


def test_callback_and_dnc_disposition_events(ctx):
    s = get_service(ctx)
    ctx.bus.publish(Event(type="call.callback.requested", source="inbound", call_id="freepbx:9", direction="inbound",
                          queue="C1", ani="3055550120", data={"callback_number": "3055550120"}))
    ctx.bus.publish(Event(type="call.dispositioned", source="sim", call_id="sim:5", direction="outbound", campaign="C1",
                          dnis="3055550121", data={"disposition": "DNC"}))
    n = s.sync_events(force=True)
    assert n["callbacks"] == 1 and n["dnc"] == 1
    st = s.plane.ledger.state("3055550120", "acme", "telemarketing")
    assert st.ebr_ok
    assert s.store.internal_dnc("3055550121", ("acme", "*"))
    assert ctx.bus.log.count("compliance.consent") == 2
    d = ctx.bus.gate("predial", {"phone": "3055550121", "campaign": "C1", "dial_mode": "manual", "at": MON_10ET})
    assert not d.allowed and d.reasons[0].startswith("INTERNAL_DNC")


def test_stub_dialer_and_guard_trip(tmp_path):
    c = PlatformContext(state_dir=tmp_path, modules={"compliance": {}})
    s = get_service(c)
    seeded = sim.seed(s, leads=1500, federal_size=5000)
    assert seeded["rows"]["web_pewc"] > 300
    ok = sim.run(s, limit=300, abandon_rate=0.01, rng_seed=3)
    assert ok["outcomes"].get("ANSWERED", 0) > 100 and ok["abandon"]["status"] in ("OK", "WATCH", "UNKNOWN")
    rep = s.report()
    assert rep["decisions"] >= 300 and rep["reasons"]
    s.plane.gate.sellers["HOTCAMP"] = s.plane.gate.sellers["INSURE"]
    bad = sim.run(s, campaign="HOTCAMP", limit=800, abandon_rate=0.08, rng_seed=5)
    assert bad["abandon"]["status"] == "HOLD" and bad["outcomes"].get("ABANDON_HOLD", 0) > 0
    assert s.chains()["ok"]
    assert all(r["event"] for r in [{"event": e.type} for e in c.bus.read(types=["call.*"], limit=5)])


def test_audit_pack(ctx, tmp_path):
    s = get_service(ctx)
    for ph in ("3055550100", "3055550104"):
        ctx.bus.gate("predial", {"phone": ph, "campaign": "C1", "at": MON_10ET})
    s.consent("3055550104", event="revoke", purpose="telemarketing", channel="sms_reply")
    m = s.audit_pack(actor="test")
    z = zipfile.ZipFile(m["zip"])
    names = set(z.namelist())
    assert {"manifest.json", "decisions.csv", "consent_ledger.csv", "rulepack.json", "list_versions.csv", "README.txt"} <= names
    man = json.loads(z.read("manifest.json"))
    assert man["chains"]["ok"] and man["numbers_masked"] and man["counts"]["decisions"] == 2
    rows = list(csv.DictReader(z.read("decisions.csv").decode().splitlines()))
    assert rows[0]["phone"] == "305***0100" and rows[0]["hash"]
    import hashlib
    for fn, meta in man["files"].items():
        assert hashlib.sha256(z.read(fn)).hexdigest() == meta["sha256"]
    full = s.audit_pack(mask_numbers=False, name="full")
    assert list(csv.DictReader(zipfile.ZipFile(full["zip"]).read("decisions.csv").decode().splitlines()))[0]["phone"] == "3055550100"
    # tamper detection: the store's chain check catches an edited decision
    with pytest.raises(Exception, match="append-only"):
        with s.store.tx() as db:
            db.execute("UPDATE decisions SET allowed=1 WHERE id=1")        # the log refuses edits...
    with s.store.tx() as db:                                               # ...and an attacker who drops the trigger is caught by the chain
        db.execute("DROP TRIGGER decisions_no_update")
        db.execute("UPDATE decisions SET allowed=1 WHERE id=1")
    assert not s.chains()["ok"]


def test_mcp_tools(ctx):
    tools = {t.name: t for t in MODULE.mcp_tools(ctx)}
    assert {"status", "check_number", "decisions", "consent_state", "abandon", "verify", "audit_pack", "record_revocation"} <= set(tools)
    admin = Actor("desk", role="admin", kind="mcp")
    scoped = Actor("sales", role="admin", kind="mcp", campaigns=["C1"])
    r = tools["check_number"].fn(admin, "3055550100", campaign="C1", dial_mode="manual", purpose="telemarketing")
    assert not r["allowed"] and r["phone"] == "305***0100"
    with pytest.raises(PermissionError):
        tools["check_number"].fn(scoped, "3055550100", campaign="OTHER")
    assert tools["status"].fn(admin)["chains_ok"]
    # two-step revocation
    p = tools["record_revocation"].fn(admin, "3055550130", seller="acme")
    assert p["preview"] and p["confirm_token"]
    assert get_service(ctx).store.consent_events(phone="3055550130") == []
    done = tools["record_revocation"].fn(admin, "3055550130", seller="acme", confirm=p["confirm_token"])
    assert done["recorded"]
    bad = tools["record_revocation"].fn(admin, "3055550131", seller="acme", confirm="nope")
    assert bad.get("preview") and not bad.get("recorded")
    cs = tools["consent_state"].fn(admin, "3055550130", seller="acme")
    assert cs["ledger"][0]["event"] == "revoke"
    assert all(t.write for n, t in tools.items() if n in ("scrub_list", "audit_pack", "record_revocation", "add_internal_dnc"))
    assert tools["audit_pack"].fn(admin)["chains"]["ok"]
    assert ctx.audit.read(action="compliance.revoke")


def test_cli(tmp_path):
    from vicikit.cli import cli
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"""client: t
server: {{base_url: "http://127.0.0.1:9"}}
backend: api
credentials: {{user_env: T_USER, pass_env: T_PASS}}
defaults: {{campaign_id: X, state_dir: "{tmp_path.as_posix()}/state"}}
modules:
  compliance: {{}}
""")

    def go(*a, ok=True):
        r = CliRunner().invoke(cli, ["-c", str(cfg), *a], catch_exceptions=False)
        assert (r.exit_code == 0) == ok, r.output
        return r.output
    assert "enforce" in go("compliance", "status")
    assert "seeded" in go("compliance", "seed", "--leads", "400", "--federal", "2000")
    out = go("compliance", "check", "3055550104", "--campaign", "INSURE", "--at", "2026-11-30T15:00:00+00:00")
    assert "BLOCKED" in out and "NO_CONSENT" in out
    assert "recorded ledger" in go("compliance", "revoke", "3055550104", "--seller", "default", "--yes")
    assert '"ok": true' in go("compliance", "verify")
    out = go("compliance", "simulate", "--limit", "120")
    assert "outcomes" in out
    assert "zip" in go("compliance", "audit-pack").lower() or "audit-pack" in go("compliance", "audit-pack")
    assert "compliance" in go("modules", "list")


def test_dashboard_pages(server, tmp_path):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"compliance": {}}, strict=True)
    s = get_service(ctx)
    sim.seed(s, leads=900, federal_size=3000)
    sim.run(s, limit=200, abandon_rate=0.02)
    st = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), st, state_dir=str(tmp_path), env=ENV,
                     testing=True, platform=ctx)
    c = app.test_client()
    assert c.get("/m/compliance/").status_code == 302
    login(c)
    for path, needle in [("/m/compliance/", "Outbound compliance control plane"), ("/m/compliance/check", "Pre-dial check"),
                         ("/m/compliance/decisions", "Evidence log"), ("/m/compliance/decisions?result=blocked", "blocked"),
                         ("/m/compliance/lists", "Suppression lists"), ("/m/compliance/consent", "Consent"),
                         ("/m/compliance/scrub", "List scrub"), ("/m/compliance/abandon", "Abandon guard"),
                         ("/m/compliance/rules", "Rule pack"), ("/m/compliance/audit", "Audit packs"), ("/m/compliance/preflight", "Campaign preflight"),
                         ("/m/compliance/decisions.csv", "id,at,phone")]:
        r = c.get(path)
        assert r.status_code == 200, (path, r.get_data(as_text=True)[:300])
        assert needle in r.get_data(as_text=True), path
    tok = lambda: __import__("re").search(r'name="csrf_token" value="([^"]+)"', c.get("/m/compliance/check").get_data(as_text=True)).group(1)  # noqa: E731
    r = c.post("/m/compliance/check", data={"csrf_token": tok(), "phone": "3055550104", "campaign": "INSURE", "purpose": "telemarketing",
                                           "dial_mode": "auto", "at": "2026-11-30T15:00"})
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "BLOCKED" in html and "305***0104" in html
    r = c.post("/m/compliance/consent", data={"csrf_token": tok(), "phone": "3055550104", "event": "revoke", "seller": "brightpath_insurance",
                                              "purpose": "telemarketing", "channel": "web_form"}, follow_redirects=True)
    assert "Recorded revoke" in r.get_data(as_text=True)
    r = c.post("/m/compliance/audit", data={"csrf_token": tok(), "mask": "1"}, follow_redirects=True)
    assert "Built audit-pack" in r.get_data(as_text=True) and ".zip" in r.get_data(as_text=True)
    zipname = __import__("re").search(r'href="(/m/compliance/audit/[^"]+\.zip)"', r.get_data(as_text=True)).group(1)
    assert c.get(zipname).status_code == 200
    r = c.post("/m/compliance/preflight", data={"csrf_token": tok(), "campaign": "TESTCAMP"})
    assert r.status_code == 200 and "Hopper sweep" in r.get_data(as_text=True) and "national_dnc" in r.get_data(as_text=True)
    r = c.post("/m/compliance/scrub", data={"csrf_token": tok(), "campaign": "INSURE", "list_type": "purchased"})
    assert r.status_code == 200 and "rows in" in r.get_data(as_text=True)
    r = c.post("/m/compliance/abandon", data={"csrf_token": tok(), "do": "simulate", "campaign": "WEBCAMP", "limit": "50", "rate": "1"},
               follow_redirects=True)
    assert "Stub dialer ran" in r.get_data(as_text=True)
    # a read-only viewer cannot write
    v = app.test_client()
    login(v, "demo-viewer")
    assert v.get("/m/compliance/").status_code == 200
    tokv = __import__("re").search(r'name="csrf_token" value="([^"]+)"', v.get("/m/compliance/check").get_data(as_text=True)).group(1)
    assert v.post("/m/compliance/consent", data={"csrf_token": tokv, "phone": "3055550105", "event": "revoke"}).status_code == 403
    assert v.post("/m/compliance/lists", data={"csrf_token": tokv, "do": "seed"}).status_code == 403


def test_mcp_registers_compliance_tools(server, tmp_path):
    pytest.importorskip("mcp")
    from tests.test_mcp import CLIENTS, _call, make_gw
    from vicikit.mcp_server import build_mcp
    gw = make_gw(server, tmp_path, allow_writes=True)
    gw.platform = PlatformContext(state_dir=tmp_path / "p", modules={"compliance": {}})
    srv = build_mcp(gw, stdio_client=CLIENTS["sales"])
    out = _call(srv, "compliance_check_number", {"phone": "3055550104", "campaign": "SIMSALES"})
    assert out["allowed"] is False and out["phone"] == "305***0104"
    assert _call(srv, "compliance_verify")["ok"]
    mods = _call(srv, "platform_modules")
    assert mods["modules"][0]["name"] == "compliance" and "predial" in mods["gates"]


def test_templates_have_no_inline_styles():
    """The dashboard sends CSP `style-src 'self'`: inline style attributes are silently dropped, so none may be used."""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / "vicikit" / "modules" / "compliance" / "templates"
    bad = [f.name for f in root.rglob("*.html") if re.search(r'\sstyle="', f.read_text(encoding="utf-8"))]
    assert not bad, bad


def test_vicidial_preflight_and_hopper_sweep(server, tmp_path):
    from vicikit.api import ApiBackend
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    from vicikit.modules.compliance.vicidial import apply_sweep, preflight, sweep
    seed_demo(server.state.db)
    b = ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest")
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"compliance": {}}, backend=b)
    s = get_service(ctx)
    hop = b.hopper("TESTCAMP")
    assert hop
    pre = preflight(s, b, "TESTCAMP")
    assert not pre["ready"] and any(c["check"] == "national_dnc" and c["result"] == "block" for c in pre["checks"])   # no list yet
    s.store.load_list("federal", "US", ["3055559999"], as_of=datetime.now(timezone.utc).date().isoformat())
    s.store.add_internal_dnc(hop[0].phone_number, scope="*", reason="request")
    rep = sweep(s, b, "TESTCAMP")
    n_same = sum(1 for h in hop if h.phone_number == hop[0].phone_number)
    assert rep["hopper"] == len(hop) and rep["by_permanent_reason"].get("INTERNAL_DNC") == n_same
    assert rep["needs_consent"].get("NO_CONSENT") == len(hop)
    assert rep["leads"][0]["phone"].count("*") == 3
    assert "hopper_sample" in {c["check"] for c in preflight(s, b, "TESTCAMP")["checks"]}
    out = apply_sweep(s, b, "TESTCAMP", actor=Actor("t", role="admin", kind="cli"))
    assert out["updated"] == n_same and not out["failed"]
    assert b.get_lead(str(hop[0].lead_id)).status == "DNCL"
    assert ctx.audit.read(action="compliance.hopper_sweep_apply")
    # MCP two-step
    tools = {t.name: t for t in MODULE.mcp_tools(ctx)}
    a = Actor("desk", role="admin", kind="mcp")
    p = tools["hopper_apply"].fn(a, "TESTCAMP")
    assert p["preview"] and p["would_update"] >= 0 and p["confirm_token"]
    assert tools["preflight"].fn(a, "TESTCAMP")["checks"]
