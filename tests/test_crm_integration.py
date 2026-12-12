"""CRM x compliance module, both enabled in one platform (skipped unless the compliance module is installed).

Uses the real predial gate: federal DNC list, internal DNC, state calling windows (clock pinned), consent ledger."""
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
NOON_ET = datetime(2026, 12, 2, 17, 0, tzinfo=timezone.utc)        # 12:00 in New York / 11:00 Chicago
NIGHT_ET = datetime(2026, 12, 3, 4, 30, tzinfo=timezone.utc)       # 23:30 in New York


@pytest.fixture
def both(tmp_path, monkeypatch):
    import vicikit.compliance.gate as g
    now = {"t": NOON_ET}
    monkeypatch.setattr(g, "utcnow", lambda: now["t"])
    ctx = PlatformContext(state_dir=tmp_path, modules={"compliance": {}, "crm": {"presets_dir": [FIX], "catch_up": False}})
    assert not ctx.registry.errors, ctx.registry.errors
    comp, crm = ctx.extensions["compliance"], ctx.extensions["crm"]
    comp.store.load_list("federal", "US", ["2125550999"], as_of="2026-12-01", loaded_at=NOON_ET)
    crm._now = now
    return ctx, comp, crm


def lead(crm, phone, state="NY", **kw):
    kw = {"consent_type": "pewc", **kw}
    return crm.create_lead(ADMIN, industry="solar_demo", campaign="ISOLT", tenant="acme",
                           contact=dict(first_name="Avery", last_name="Testwood", phones=[phone], state=state), **kw)


def test_crm_dial_runs_through_real_predial_gate(both):
    ctx, comp, crm = both
    assert crm.health()["compliance_gated"] is True
    comp.consent("2125550101", event="grant", consent_type="pewc", channel="web_form", evidence="synthetic form")
    ok = lead(crm, "2125550101")
    r = crm.click_to_dial(ADMIN, ok["id"], agent="a1")
    assert r["allowed"] is True and r["no_gate"] is False and r["decision"]
    assert ctx.bus.read(types=["crm.click_to_dial"])[0].corr == r["decision"]       # evidence trail ties dial to the decision
    dec = [e for e in ctx.bus.read(types=["compliance.decision"])]
    assert dec and dec[-1].event_id == r["decision"]
    # federal DNC number with no written consent: blocked, no click_to_dial event
    bad = lead(crm, "2125550999", consent_type=None)
    r = crm.click_to_dial(ADMIN, bad["id"], agent="a1")
    assert r["allowed"] is False and any(x.startswith("NATIONAL_DNC") or x == "NO_CONSENT" for x in r["reasons"]), r
    assert len(ctx.bus.read(types=["crm.click_to_dial"])) == 1
    assert crm.timeline(lead_id=bad["id"])[0]["kind"] == "compliance.blocked"


def test_calling_window_blocks_and_callback_stays_pending(both):
    ctx, comp, crm = both
    comp.consent("2125550102", event="grant", consent_type="pewc", channel="web_form", evidence="synthetic")
    l = lead(crm, "2125550102")
    cb = crm.schedule_callback(ADMIN, l["id"], crm.now() + 60, owner="a1")
    crm._now["t"] = NIGHT_ET
    r = crm.place_callback(ADMIN, cb["id"])
    assert r["allowed"] is False and "OUTSIDE_CALLING_WINDOW" in r["reasons"]
    assert crm.callback(cb["id"])["status"] == "pending"
    crm._now["t"] = NOON_ET
    assert crm.place_callback(ADMIN, cb["id"])["allowed"] is True
    assert crm.callback(cb["id"])["status"] == "done"


def test_dnc_disposition_updates_compliance_ledger_and_blocks_everywhere(both):
    ctx, comp, crm = both
    comp.consent("2125550103", event="grant", consent_type="pewc", channel="web_form", evidence="synthetic")
    l = lead(crm, "2125550103")
    assert crm.precheck(ADMIN, l["id"])["allowed"] is True
    crm.disposition(ADMIN, l["id"], "OPTOUT")
    kinds = [a["kind"] for a in crm.timeline(lead_id=l["id"])]
    assert "compliance.dnc_recorded" in kinds
    assert comp.store.internal_dnc("2125550103", ("*", comp.plane.gate.seller_for("ISOLT")))     # compliance learned it
    # and a *different* CRM lead for the same phone is refused by compliance's own gate (not just the CRM flag)
    c2 = crm.create_lead(ADMIN, industry="generic", campaign="ISOLT", contact_id=l["contact_id"], consent_type="pewc")
    crm.store.update("leads", c2["id"], {"dnc": 0, "status": "open"})
    r = crm.precheck(ADMIN, c2["id"])
    assert r["allowed"] is False and "INTERNAL_DNC" in r["reasons"]


def test_inbound_callback_request_flows_between_modules(both):
    ctx, comp, crm = both
    l = lead(crm, "2125550104")
    ctx.bus.publish(Event(type="call.callback.requested", source="inbound", call_id="freepbx:9", direction="inbound",
                          ani="2125550104", campaign="ISOLT", data={"callback_number": "2125550104", "est_wait": 300}))
    comp.sync_events(force=True)
    assert crm.callbacks()[0]["kind"] == "virtual_hold"                 # CRM scheduled it
    st = comp.plane.ledger.state("2125550104", comp.plane.gate.seller_for("ISOLT"), "telemarketing")
    assert st.ebr is not None                                            # compliance recorded EBR-inquiry consent
    cb = crm.callbacks()[0]
    assert crm.place_callback(ADMIN, cb["id"])["allowed"] is True


def test_preroute_flags_available_for_inbound(both):
    ctx, comp, crm = both
    d = ctx.bus.gate("preroute", {"ani": "2125550105", "campaign": "ISOLT"})
    assert d.allowed and "compliance" in d.data
