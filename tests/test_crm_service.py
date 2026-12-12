"""Built-in CRM module: store, dispositions, pipelines, callbacks, history from events, screen-pop, compliance gating."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from vicikit.core.actor import Actor
from vicikit.platform import Decision, Event, PlatformContext
from vicikit.modules.crm import CrmError, CrmService

pytestmark = pytest.mark.crm

FIX = str(Path(__file__).parent / "crm_fixtures")
ADMIN = Actor(name="rob", role="admin", kind="cli")


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t

    def adv(self, s):
        self.t += s


@pytest.fixture
def ctx(tmp_path):
    return PlatformContext(state_dir=tmp_path / "plat", modules={"crm": {"presets_dir": [FIX], "catch_up": False}})


@pytest.fixture
def crm(ctx):
    s = ctx.extensions["crm"]
    s.clock = Clock()
    return s


def mk(crm, industry="solar_demo", phone="3125550101", **kw):
    return crm.create_lead(ADMIN, industry=industry, campaign="ISOLT", tenant="acme",
                           contact=dict(first_name="Avery", last_name="Testwood", phones=[phone], state="IL"), **kw)


def ev(t, **kw):
    kw.setdefault("call_id", "sim:1")
    kw.setdefault("system", "sim")
    kw.setdefault("ts", 1_800_000_100.0)
    return Event(type=t, source="inbound", **kw)


def test_module_loads_and_presets(ctx, crm):
    assert "crm" in ctx.registry and "crm" not in ctx.registry.errors
    names = {i["name"] for i in crm.industries()}
    assert {"generic", "solar_demo"} <= names
    pl = crm.pipeline("solar_demo")
    assert pl["stages"][0] == "New lead" and pl["stages"][pl["won_index"]] == "Contract signed"
    assert ctx.registry.health(ctx)["crm"]["ok"] is True


def test_contacts_dedupe_and_search(crm):
    a = crm.create_contact(ADMIN, first_name="A", last_name="One", phones=["(312) 555-0101"])
    b = crm.create_contact(ADMIN, first_name="Dup", last_name="Two", phones=["+1 312 555 0101"])
    assert a["id"] == b["id"] and a["phones"][0]["phone"] == "3125550101"
    assert crm.search_contacts("555-0101")[0]["id"] == a["id"]
    assert crm.search_contacts("One")[0]["id"] == a["id"]
    acct = crm.create_account(ADMIN, "Testwood household", industry="solar_demo")
    c = crm.create_contact(ADMIN, first_name="B", phones=["3125550177"], account_id=acct["id"])
    assert crm.account(acct["id"])["contacts"][0]["id"] == c["id"]
    with pytest.raises(CrmError):
        crm.create_contact(ADMIN)


def test_disposition_categories_and_pipeline(crm):
    d = {x["code"]: x for x in crm.dispositions("solar_demo")}
    assert d["INSTAL"]["category"] == "sale" and d["OPTOUT"]["category"] == "dnc" and d["BADNUM"]["category"] == "bad_number"
    assert d["SOLCB"]["category"] == "callback" and d["PROPOS"]["category"] == "qualified" and d["NA"]["origin"] == "generic"
    l = mk(crm)
    assert l["stage"] == "New lead" and l["status"] == "open"
    l = crm.disposition(ADMIN, l["id"], "PROPOS")
    assert l["stage"] == "Qualified" and l["status"] == "open" and l["contacts_made"] == 1
    l = crm.disposition(ADMIN, l["id"], "APPTSET")
    assert l["stage"] == "Survey booked"          # moves forward only
    l = crm.disposition(ADMIN, l["id"], "INSTAL", value=18500)
    assert l["status"] == "won" and l["stage"] == "Contract signed" and l["value"] == 18500
    hist = crm.stage_history(l["id"])
    assert [h["to_stage"] for h in hist] == ["New lead", "Qualified", "Survey booked", "Contract signed"]
    with pytest.raises(CrmError):
        crm.disposition(ADMIN, l["id"], "NOPE")
    # manual move
    l2 = mk(crm, phone="3125550102")
    assert crm.move_stage(ADMIN, l2["id"], "proposal")["stage"] == "Proposal"
    with pytest.raises(CrmError):
        crm.move_stage(ADMIN, l2["id"], "Nowhere")


def test_lost_bad_dnc_and_retries(crm):
    l = mk(crm)
    l = crm.disposition(ADMIN, l["id"], "NA")
    assert l["status"] == "open" and l["next_action_at"] == crm.clock.t + 120 * 60   # preset retry rule
    bad = crm.disposition(ADMIN, mk(crm, phone="3125550103")["id"], "BADNUM")
    assert bad["status"] == "bad" and bad["stage"] == "Bad data"
    lost = crm.disposition(ADMIN, mk(crm, phone="3125550104")["id"], "RENTER")
    assert lost["status"] == "lost" and lost["stage"] == "Lost"
    d = mk(crm, phone="3125550105")
    crm.schedule_callback(ADMIN, d["id"], crm.clock.t + 3600)
    d = crm.disposition(ADMIN, d["id"], "OPTOUT")
    assert d["status"] == "dnc" and d["dnc"] == 1 and d["next_action_at"] is None
    assert crm.callbacks(status="pending") == []                     # callbacks canceled with the lead
    with pytest.raises(CrmError):
        crm.schedule_callback(ADMIN, d["id"], crm.clock.t + 60)      # no callbacks for DNC
    kinds = [a["kind"] for a in crm.timeline(lead_id=d["id"])]
    assert "compliance.dnc_request" in kinds
    # DNC announced on the bus for compliance
    evs = crm.ctx.bus.read(types=["crm.activity"])
    assert any(e.data.get("kind") == "dnc_request" and e.data["phones"] == ["3125550105"] for e in evs)
    # a later positive disposition can't reopen a DNC lead
    assert crm.disposition(ADMIN, d["id"], "PROPOS")["status"] == "dnc"


def test_max_attempts_closes_lead(crm):
    l = mk(crm)
    for _ in range(4):
        crm.store.exec("UPDATE leads SET attempts=attempts+1 WHERE id=?", [l["id"]])
    assert crm.disposition(ADMIN, l["id"], "NA")["status"] == "lost"   # preset max_attempts: 4


def test_callbacks_lifecycle(crm):
    l = mk(crm)
    due = crm.clock.t + 3600
    cb = crm.schedule_callback(ADMIN, l["id"], due, owner="agent7", personal=True, note="after work")
    assert cb["status"] == "pending" and crm.lead(l["id"])["next_action_at"] == due
    assert crm.callbacks(owner="agent7")[0]["id"] == cb["id"]
    assert crm.callbacks(owner="agent9") == []                       # personal callbacks stay with their owner
    assert crm.callbacks(due_before=crm.clock.t) == []
    crm.clock.adv(3700)
    assert crm.callbacks(due_before=crm.clock.t)[0]["overdue"] is True
    assert crm.stats()["callbacks_due"] == 1
    done = crm.complete_callback(ADMIN, cb["id"], "left voicemail")
    assert done["status"] == "done"
    with pytest.raises(CrmError):
        crm.complete_callback(ADMIN, cb["id"])
    with pytest.raises(CrmError):
        crm.schedule_callback(ADMIN, l["id"], crm.clock.t - 7200)
    old = crm.schedule_callback(ADMIN, l["id"], crm.clock.t + 120)
    crm.clock.adv(3 * 3600)
    assert crm.sweep_callbacks() == 1 and crm.callback(old["id"])["status"] == "missed"
    # disposition CALLBK with a time creates the callback
    l2 = mk(crm, phone="3125550102")
    crm.disposition(ADMIN, l2["id"], "SOLCB", callback_at=crm.clock.t + 1800, note="try 3pm")
    assert crm.callbacks(status="pending")[0]["lead_id"] == l2["id"]


def test_history_from_call_events(ctx, crm):
    l = mk(crm)
    cid = f"crm:lead:{l['id']}"
    ctx.bus.publish(ev("call.offered", direction="outbound", contact_id=cid, dnis="3125550101", ts=1_800_000_010))
    ctx.bus.publish(ev("call.answered", direction="outbound", contact_id=cid, agent="a1", data={"wait": 4},
                       ts=1_800_000_020))
    ctx.bus.publish(ev("call.ended", direction="outbound", contact_id=cid, data={"talk": 95}, ts=1_800_000_120))
    ctx.bus.publish(ev("call.recording.ready", direction="outbound", contact_id=cid, data={"uri": "file:///r/1.wav"},
                       ts=1_800_000_125))
    ctx.bus.publish(ev("call.dispositioned", direction="outbound", contact_id=cid, agent="a1",
                       data={"disposition": "PROPOS"}, ts=1_800_000_130))
    ctx.bus.publish(Event(type="qa.scored", source="qa", call_id="sim:1", data={"score": 91, "form": "std"}, ts=1_800_000_200))
    l2 = crm.lead(l["id"])
    assert l2["attempts"] == 1 and l2["first_attempt_at"] == 1_800_000_010 and l2["stage"] == "Qualified"
    assert l2["status"] == "open" and l2["disposition"] == "PROPOS"
    calls = crm.call_history(l["id"])
    assert len(calls) == 1
    c = calls[0]
    assert (c["outcome"], c["wait"], c["talk"], c["disposition"], c["recording"], c["qa_score"]) == \
           ("answered", 4, 95, "PROPOS", "file:///r/1.wav", 91)
    kinds = [a["kind"] for a in crm.timeline(lead_id=l["id"])]
    assert {"call.offered", "call.answered", "call.ended", "disposition", "qa.scored", "stage"} <= set(kinds)
    # idempotent: replaying the same events changes nothing
    before = crm.store.counts()["activities"]
    for e in ctx.bus.read():
        crm.handle_event(e)
    assert crm.store.counts()["activities"] == before and crm.lead(l["id"])["attempts"] == 1


def test_events_match_by_phone_and_create_inbound_stub(ctx, crm):
    l = mk(crm)
    # inbound call from a known number -> matched by ANI; agent answer produces a screen-pop
    ctx.bus.publish(ev("call.offered", direction="inbound", ani="312-555-0101", dnis="8005550100", call_id="freepbx:1",
                       tenant="acme"))
    ctx.bus.publish(ev("call.answered", direction="inbound", ani="3125550101", agent="a9", call_id="freepbx:1",
                       data={"wait": 7}))
    assert crm.call_history(l["id"])[0]["call_id"] == "freepbx:1"
    pops = crm.pending_pops("a9")
    assert len(pops) == 1 and pops[0]["lead_id"] == l["id"] and pops[0]["matched"] == 1
    assert crm.pending_pops("a9") == []
    assert any(e.type == "crm.screenpop" for e in ctx.bus.read(types=["crm.screenpop"]))
    # unknown inbound caller -> stub lead, tied to the tenant/industry mapping
    ctx.bus.publish(ev("call.offered", direction="inbound", ani="9735550142", call_id="freepbx:2", campaign="ISOLT"))
    stub = crm.list_leads(q="9735550142")["leads"][0]
    assert stub["industry"] == "solar_demo" and stub["source"] == "inbound_call" and stub["direction"] == "inbound"
    # unknown caller answered by an agent still produces an unmatched pop (not a crash)
    ctx.bus.publish(ev("call.answered", direction="inbound", ani="9735550999", agent="a9", call_id="freepbx:3"))
    # (answered creates a stub too, so it is matched)
    assert crm.pending_pops("a9")[0]["matched"] == 1


def test_abandoned_and_virtual_hold_callbacks(ctx, crm):
    l = mk(crm)
    ctx.bus.publish(ev("call.abandoned", direction="inbound", ani="3125550101", call_id="freepbx:5", data={"wait": 31}))
    ctx.bus.publish(ev("call.callback.requested", direction="inbound", ani="3125550101", call_id="freepbx:6",
                       data={"callback_number": "3125550101", "est_wait": 600}))
    cbs = {c["kind"]: c for c in crm.callbacks()}
    assert cbs["abandoned"]["due_at"] == pytest.approx(1_800_000_100 + 600)
    assert cbs["virtual_hold"]["lead_id"] == l["id"]
    # replay doesn't duplicate
    for e in ctx.bus.read():
        crm.handle_event(e)
    assert len(crm.callbacks()) == 2


def test_durable_catch_up(tmp_path):
    state = tmp_path / "p"
    c1 = PlatformContext(state_dir=state, modules={"crm": {"presets_dir": [FIX], "catch_up": False}})
    s1 = c1.extensions["crm"]
    l = s1.create_lead(ADMIN, industry="solar_demo", contact=dict(first_name="X", phones=["3125550111"]))
    # a producer in another process writes events while CRM is "down": use a raw bus without the crm subscriber
    from vicikit.platform import EventBus
    raw = EventBus(state / "events.sqlite")
    raw.publish(Event(type="call.offered", source="dialer", call_id="vicidial:9", direction="outbound",
                      dnis="3125550111", ts=1.0))
    assert s1.store.counts()["activities"] == 1
    assert s1.sync_events() == 1
    assert s1.lead(l["id"])["attempts"] == 1
    assert s1.sync_events() == 0


def test_screenpop_record(ctx, crm):
    l = mk(crm, consent_type="pewc", fields={"roof": "shingle"})
    crm.disposition(ADMIN, l["id"], "PROPOS", note="wants quote")
    sp = crm.screenpop(phone="(312) 555-0101", agent="a1", record=False)
    assert sp["matched"] and sp["contact"]["name"] == "Avery Testwood" and sp["lead"]["id"] == l["id"]
    assert sp["pipeline"]["stages"][sp["pipeline"]["current"]] == "Qualified"
    assert sp["history"]["timeline"][0]["kind"] in ("stage", "disposition")
    assert sp["compliance"]["dial_ok"] and sp["lead"]["fields"] == {"roof": "shingle"}
    assert "INSTAL" in {d["code"] for d in sp["dispositions"]}
    assert sp["script_hints"] == ["Confirm roof type and utility bill before the site survey"]
    unk = crm.screenpop(phone="9995550000", agent="a1", record=False)
    assert unk["matched"] is False and unk["lead"] is None
    dnc = mk(crm, phone="3125550150", dnc=True)
    sp = crm.screenpop(lead_id=dnc["id"], record=False)
    assert sp["compliance"]["dial_ok"] is False and sp["compliance"]["flags"][0]["level"] == "stop"


def test_click_to_dial_is_gated_and_fails_closed(ctx, crm):
    l = mk(crm)
    seen = []

    def gate(p):
        seen.append(p)
        if p["phone"] == "3125550199":
            return Decision(False, ["INTERNAL_DNC"])
        return Decision(True, [])
    ctx.bus.register_gate("predial", gate, name="fake-compliance")
    ok = crm.click_to_dial(ADMIN, l["id"], agent="a1")
    assert ok["allowed"] and ok["reasons"] == [] and ok["decision"]
    p = seen[0]
    assert p["phone"] == "3125550101" and p["flow"] == "preview" and p["dial_mode"] == "manual"
    assert p["caller"] == "crm" and p["campaign"] == "ISOLT" and p["lead_state"] == "IL" and p["lead_id"] == str(l["id"])
    out = ctx.bus.read(types=["crm.click_to_dial"])
    assert len(out) == 1 and out[0].dnis == "3125550101" and out[0].corr == ok["decision"]
    assert crm.lead(l["id"])["attempts"] == 1
    # denied number: no event, blocked activity logged
    b = mk(crm, phone="3125550199")
    blocked = crm.click_to_dial(ADMIN, b["id"], agent="a1")
    assert blocked["allowed"] is False and blocked["reasons"] == ["INTERNAL_DNC"]
    assert len(ctx.bus.read(types=["crm.click_to_dial"])) == 1
    assert "compliance.blocked" in [a["kind"] for a in crm.timeline(lead_id=b["id"])]
    assert crm.stats()["dials_blocked_today"] >= 0
    # numbers the contact does not hold are never dialed
    assert crm.click_to_dial(ADMIN, l["id"], phone="3125550177")["reasons"] == ["PHONE_NOT_ON_CONTACT"]
    # a broken gate fails closed
    ctx.bus.register_gate("predial", lambda p: 1 / 0, name="broken")
    assert crm.click_to_dial(ADMIN, l["id"])["allowed"] is False
    # DNC lead never reaches the gate
    d = mk(crm, phone="3125550160", dnc=True)
    n = len(seen)
    assert crm.precheck(ADMIN, d["id"])["reasons"] == ["CRM_DNC"] and len(seen) == n


def test_callback_placement_uses_callback_flow_and_gate(ctx, crm):
    l = mk(crm)
    got = []
    ctx.bus.register_gate("predial", lambda p: (got.append(p["flow"]), Decision(True, []))[1], name="g")
    cb = crm.schedule_callback(ADMIN, l["id"], crm.clock.t + 60, owner="a1")
    r = crm.place_callback(ADMIN, cb["id"])
    assert r["allowed"] and got == ["callback"] and crm.callback(cb["id"])["status"] == "done"
    ctx.bus.register_gate("predial", lambda p: Decision(False, ["OUTSIDE_CALLING_WINDOW"]), name="window")
    cb2 = crm.schedule_callback(ADMIN, l["id"], crm.clock.t + 60, kind="abandoned")
    r2 = crm.place_callback(ADMIN, cb2["id"])
    assert not r2["allowed"] and crm.callback(cb2["id"])["status"] == "pending"   # stays pending, will retry
    assert r2["flow"] == "inbound_callback"


def test_dial_without_gate_is_flagged(ctx, crm):
    l = mk(crm)
    r = crm.click_to_dial(ADMIN, l["id"])
    assert r["allowed"] and r["no_gate"] is True                       # allowed by the platform default, but flagged
    assert crm.health()["compliance_gated"] is False


def test_scope_enforced(crm):
    l = mk(crm)
    other = Actor(name="x", role="viewer", campaigns=["OTHER"])
    assert crm.list_leads(other)["total"] == 0
    with pytest.raises(PermissionError):
        crm.lead(l["id"], actor=other)
    with pytest.raises(PermissionError):
        crm.timeline(lead_id=l["id"], actor=other)
    ok = Actor(name="y", role="viewer", campaigns=["ISOLT"])
    assert crm.list_leads(ok)["total"] == 1 and crm.stats(ok)["leads"] == 1
    assert crm.stats(other)["leads"] == 0


def test_seed_import_and_board(crm):
    r = crm.seed_synthetic(ADMIN, "solar_demo", 120, seed=7)
    assert r["imported"] == 120 and r["generator"] in ("builtin", "industries")
    assert crm.seed_synthetic(ADMIN, "solar_demo", 120, seed=7)["duplicates"] == 120    # idempotent
    st = crm.stats()
    assert st["leads"] == 120 and st["by_industry"][0]["industry"] == "solar_demo"
    rows = crm.list_leads(industry="solar_demo", limit=5, sort="score")["leads"]
    assert all(x["phone"].endswith("0100") or "5550" in x["phone"] for x in rows)   # 555-01xx synthetic only
    assert all((x["fields"] or {}) is not None for x in rows)
    b = crm.board("solar_demo")
    assert b["columns"][0]["stage"] == "New lead" and b["columns"][0]["n"] + sum(b["closed"].values()) == 120
    q = crm.next_leads(limit=3)
    assert len(q) <= 3
    crm.assign(ADMIN, [rows[0]["id"]], "agent3")
    assert crm.list_leads(owner="agent3")["total"] == 1
    with pytest.raises(CrmError):
        crm.update_lead(ADMIN, rows[0]["id"], status="won")           # status is not directly editable


def test_generic_industry_and_custom_disposition(crm):
    l = crm.create_lead(ADMIN, contact=dict(first_name="G", phones=["2125550100"]))
    assert l["industry"] == "generic" and l["stage"] == "New"
    crm.add_disposition(ADMIN, "VIP", "VIP follow up", "qualified", industry="*")
    l = crm.disposition(ADMIN, l["id"], "VIP")
    assert l["category"] == "qualified" and l["stage"] == "Qualified"
    with pytest.raises(CrmError):
        crm.add_disposition(ADMIN, "X", "x", "bogus")
    with pytest.raises(CrmError):
        crm.create_lead(ADMIN, industry="nope", contact=dict(first_name="G"))
