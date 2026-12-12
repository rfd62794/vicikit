"""crm.click_to_dial -> dialer adapter, re-gated by the compliance predial gate at dispatch time (mock + recording dialers)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from vicikit.core.actor import Actor
from vicikit.platform import Event, PlatformContext

pytestmark = pytest.mark.crm
pytest.importorskip("vicikit.modules.compliance")

FIX = str(Path(__file__).parent / "crm_fixtures")
ADMIN = Actor(name="rob", role="admin", kind="cli")
NOON_ET = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)
NIGHT_ET = datetime(2026, 12, 3, 4, 30, tzinfo=timezone.utc)


def build(tmp_path, monkeypatch, dialer, *, compliance=True, backend=None, **dkw):
    import vicikit.compliance.gate as g
    now = {"t": NOON_ET}
    monkeypatch.setattr(g, "utcnow", lambda: now["t"])
    mods = {"crm": {"presets_dir": [FIX], "catch_up": False, "dialer": {"mode": dialer, "live": False, **dkw}}}
    if compliance:
        mods = {"compliance": {}, **mods}
    ctx = PlatformContext(state_dir=tmp_path, modules=mods, backend=backend)
    assert not ctx.registry.errors, ctx.registry.errors
    crm = ctx.extensions["crm"]
    crm._now = now
    if compliance:
        ctx.extensions["compliance"].store.load_list("federal", "US", ["2125550999"], as_of="2026-12-01", loaded_at=NOON_ET)
    return ctx, crm, now


def new_lead(ctx, crm, phone, *, consent=True, state="NY"):
    if consent and "compliance" in ctx.extensions:
        ctx.extensions["compliance"].consent(phone, event="grant", consent_type="pewc", channel="web_form", evidence="synthetic form")
    return crm.create_lead(ADMIN, industry="solar_demo", campaign="ISOLT", tenant="acme",
                           contact=dict(first_name="Avery", last_name="Testwood", phones=[phone], state=state),
                           consent_type="pewc" if consent else None)


def results(ctx):
    return [e.data for e in ctx.bus.read(types=["crm.click_to_dial.result"])]


def test_off_by_default_nothing_dispatched(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "off")
    assert getattr(crm, "c2d", None) is None
    l = new_lead(ctx, crm, "2125550101")
    assert crm.click_to_dial(ADMIN, l["id"], agent="a1")["allowed"] is True
    assert results(ctx) == []


def test_dispatches_when_gate_allows_and_is_idempotent(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record", agents=["a1"])
    l = new_lead(ctx, crm, "2125550101")
    assert crm.click_to_dial(ADMIN, l["id"], agent="a1")["allowed"] is True
    out = crm.c2d.run_once()
    assert out == {"seen": 1, "dialed": 1, "refused": 0, "skipped": 0}
    assert crm.c2d.dialer.calls == [{"agent": "a1", "phone": "2125550101", "lead_id": l["id"], "campaign": "ISOLT", "flow": "preview"}]
    assert results(ctx)[0]["ok"] and results(ctx)[0]["dialer"] == "record"
    kinds = [a["kind"] for a in crm.timeline(lead_id=l["id"])]
    assert "dial.dispatched" in kinds and "dial.released" in kinds
    assert crm.c2d.run_once()["seen"] == 0                                  # cursor advanced
    ev = ctx.bus.read(types=["crm.click_to_dial"])[0]
    assert crm.c2d.handle(ev)["outcome"] == "duplicate" and len(crm.c2d.dialer.calls) == 1   # same event never dials twice


def test_gate_is_rechecked_at_dispatch_time(tmp_path, monkeypatch):
    ctx, crm, now = build(tmp_path, monkeypatch, "record")
    a = new_lead(ctx, crm, "2125550102")
    b = new_lead(ctx, crm, "2125550103")
    assert crm.click_to_dial(ADMIN, a["id"], agent="a1")["allowed"] and crm.click_to_dial(ADMIN, b["id"], agent="a1")["allowed"]
    # between request and dispatch lead b asks not to be called (OPTOUT disposition): a still dials, b is refused
    crm.disposition(ADMIN, b["id"], "OPTOUT")
    out = crm.c2d.run_once()
    assert out["dialed"] == 1 and out["refused"] == 1
    assert [c["lead_id"] for c in crm.c2d.dialer.calls] == [a["id"]]
    assert any(x.startswith(("CRM_DNC", "CONSENT_REVOKED", "INTERNAL_DNC")) for r in results(ctx) for x in r["reasons"]), results(ctx)
    assert "dial.not_dispatched" in [x["kind"] for x in crm.timeline(lead_id=b["id"])]
    # a request made at noon but dispatched after the calling window closed is refused too
    c = new_lead(ctx, crm, "2125550112")
    assert crm.click_to_dial(ADMIN, c["id"], agent="a1")["allowed"]
    now["t"] = NIGHT_ET
    assert crm.c2d.run_once() == {"seen": 1, "dialed": 0, "refused": 1, "skipped": 0}
    assert any(x.startswith("OUTSIDE_CALLING_WINDOW") for r in results(ctx) for x in r["reasons"])
    assert len(crm.c2d.dialer.calls) == 1 and len(ctx.audit.read(action="crm.c2d.refused")) == 2


def test_every_dispatch_has_a_fresh_gate_decision(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record")
    l = new_lead(ctx, crm, "2125550104")
    crm.click_to_dial(ADMIN, l["id"], agent="a1")
    before = len(ctx.bus.read(types=["compliance.decision"]))
    crm.c2d.run_once()
    assert len(ctx.bus.read(types=["compliance.decision"])) == before + 1


def test_fails_closed_without_a_predial_gate(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record", compliance=False)
    l = new_lead(ctx, crm, "2125550105", consent=False)
    assert crm.click_to_dial(ADMIN, l["id"], agent="a1")["no_gate"] is True
    out = crm.c2d.run_once()
    assert out["refused"] == 1 and results(ctx)[0]["reasons"] == ["NO_PREDIAL_GATE"] and crm.c2d.dialer.calls == []
    # explicit opt-out for a bare demo
    ctx2, crm2, _ = build(tmp_path / "b", monkeypatch, "record", compliance=False, require_gate=False)
    l2 = new_lead(ctx2, crm2, "2125550106", consent=False)
    crm2.click_to_dial(ADMIN, l2["id"], agent="a1")
    assert crm2.c2d.run_once()["dialed"] == 1


def test_dnc_lead_never_reaches_the_dialer(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record")
    l = new_lead(ctx, crm, "2125550999", consent=False)
    assert crm.click_to_dial(ADMIN, l["id"], agent="a1")["allowed"] is False      # blocked at the CRM already
    crm._publish(Event(type="crm.click_to_dial", source="crm", agent="a1", dnis="2125550999",       # a forged/stale request
                       data={"phone": "2125550999", "agent": "a1", "lead_id": l["id"], "flow": "preview"}))
    out = crm.c2d.run_once()
    assert out["refused"] == 1 and crm.c2d.dialer.calls == []


def test_bad_requests_are_refused(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record")
    crm._publish(Event(type="crm.click_to_dial", source="crm", data={"phone": "2125550107"}))
    crm._publish(Event(type="crm.click_to_dial", source="crm", data={"phone": "2125550107", "lead_id": 424242, "agent": "a1"}))
    out = crm.c2d.run_once()
    assert out["refused"] == 2 and crm.c2d.dialer.calls == []


def test_backend_dialer_against_the_mock_simulator(tmp_path, monkeypatch, server, api):
    ctx, crm, _ = build(tmp_path, monkeypatch, "backend", backend=api)
    ok = new_lead(ctx, crm, "2125550108")
    crm.click_to_dial(ADMIN, ok["id"], agent="1000")           # READY in the mock
    busy = new_lead(ctx, crm, "2125550109")
    crm.click_to_dial(ADMIN, busy["id"], agent="1001")         # INCALL
    gone = new_lead(ctx, crm, "2125550110")
    crm.click_to_dial(ADMIN, gone["id"], agent="9999")         # not logged in
    out = crm.c2d.run_once()
    assert out == {"seen": 3, "dialed": 1, "refused": 2, "skipped": 0}
    sent = server.state.db["external_dials"]
    assert len(sent) == 1 and sent[0]["agent_user"] == "1000" and sent[0]["phone_number"] == "2125550108"
    why = {r["reasons"][0].split(" ")[0] for r in results(ctx) if not r["ok"]}
    assert why == {"AGENT_BUSY", "AGENT_NOT_LOGGED_IN"}, why
    assert any(r["ok"] and r["dialer"] == "backend" for r in results(ctx))


def test_live_subscription_dispatches_inside_click_to_dial(tmp_path, monkeypatch):
    ctx, crm, _ = build(tmp_path, monkeypatch, "record", live=True)
    l = new_lead(ctx, crm, "2125550111")
    r = crm.click_to_dial(ADMIN, l["id"], agent="a1")
    assert r["allowed"] and len(crm.c2d.dialer.calls) == 1 and results(ctx)[0]["ok"]
    assert crm.c2d.run_once()["skipped"] == 1                 # the durable path sees it too and skips it


def test_cli_c2d_commands(tmp_path, monkeypatch):
    import json
    from click.testing import CliRunner
    import yaml
    from vicikit.cli import cli
    cfg = tmp_path / "c.yaml"
    cfg.write_text(yaml.safe_dump({"client": "t", "server": {"base_url": "http://127.0.0.1:1"}, "backend": "api",
                                   "credentials": {"user_env": "U", "pass_env": "P"},
                                   "defaults": {"state_dir": str(tmp_path / "s")},
                                   "platform": {"state_dir": str(tmp_path / "p")},
                                   "modules": {"crm": {"presets_dir": [FIX], "catch_up": False,
                                                       "dialer": {"mode": "record", "live": False}}}}))
    monkeypatch.setenv("U", "x"); monkeypatch.setenv("P", "y")
    r = CliRunner().invoke(cli, ["-c", str(cfg), "crm", "c2d-status"])
    assert r.exit_code == 0, r.output
    assert json.loads(r.output)["dialer"] == "record"
    r = CliRunner().invoke(cli, ["-c", str(cfg), "crm", "c2d-run"])
    assert r.exit_code == 0 and json.loads(r.output)["seen"] == 0
