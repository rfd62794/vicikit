"""State hours come from tcpa-hours. The expected values here are written out by hand from each state's own source."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
import tcpa_hours

from vicikit.compliance import CompliancePlane, DialRequest, RulePack
from vicikit.compliance.npa import zones_for
from vicikit.compliance.rules import STATE_CAPS
from vicikit.compliance.windows import evaluate, next_open
from vicikit.core.actor import Actor
from vicikit.modules.crm import dispositions
from vicikit.platform import Event, PlatformContext

pytestmark = pytest.mark.compliance
MONDAY = date(2027, 2, 1)       # a week with no holiday in any state

# state: (area code, zone, mon-fri, sat, sun) in local time; None = no calls that day
ANY = {
    "PA": ("215", "America/New_York", (9, 19), (9, 19), None),       # Act 47 of 2026
    "KY": ("502", "America/Kentucky/Louisville", (10, 21), (10, 21), (10, 21)),
    "MI": ("313", "America/Detroit", (9, 21), (9, 21), (9, 21)),
    "MN": ("612", "America/Chicago", (9, 21), (9, 21), (9, 21)),
    "NM": ("505", "America/Denver", (9, 21), (9, 21), (9, 21)),
    "NV": ("702", "America/Los_Angeles", (9, 20), (9, 20), (9, 20)),
    "OR": ("503", "America/Los_Angeles", (8, 20), (8, 20), (8, 20)),
    "PR": ("787", "America/Puerto_Rico", (9, 21), (9, 21), (9, 21)),
    "WY": ("307", "America/Denver", (8, 20), (8, 20), (8, 20)),
}
AUTODIALED = {
    "CA": ("213", "America/Los_Angeles", (9, 21), (9, 21), (9, 21)),
    "IL": ("312", "America/Chicago", (9, 21), (9, 21), (9, 21)),
    "IN": ("317", "America/Indiana/Indianapolis", (9, 20), (9, 20), (9, 20)),
    "ME": ("207", "America/New_York", (9, 17), None, None),
    "NE": ("402", "America/Chicago", (8, 21), (8, 21), (13, 21)),
    "OK": ("405", "America/Chicago", (9, 20), (9, 20), (9, 20)),
    "SD": ("605", "America/Chicago", (9, 21), None, None),
}


def open_at(state, spec, day, at, autodialed):
    when = datetime.combine(MONDAY + timedelta(day), at, tzinfo=ZoneInfo(spec[1]))
    return evaluate(RulePack(), spec[0] + "5550100", when, autodialed=autodialed)["ok"]


@pytest.mark.parametrize("state", [*ANY, *AUTODIALED])
def test_the_sixteen_places_that_used_to_be_too_loose(state):
    spec = ANY.get(state) or AUTODIALED[state]
    one_zone = len(zones_for(spec[0] + "5550100")["zones"]) == 1
    for day in range(7):
        hours = spec[2] if day < 5 else spec[day - 2]
        if hours is None:
            assert not any(open_at(state, spec, day, time(h), True) for h in range(24)), day
            continue
        start, end = hours
        assert not open_at(state, spec, day, time(start - 1, 59), True)
        assert not open_at(state, spec, day, time(end), True)
        assert open_at(state, spec, day, time(start + (0 if one_zone else 2)), True)
        assert open_at(state, spec, day, time(end - (1 if one_zone else 2), 59), True)
    if state in AUTODIALED:         # an agent dialing by hand has longer hours there
        assert open_at(state, spec, 0, time(8 if one_zone else 9), False)
        assert not open_at(state, spec, 0, time(21), False)


def test_same_answer_as_the_library_everywhere(monkeypatch):
    """Each state in one of its own zones, every half hour of a week with New Year's Day in it."""
    rules, start = RulePack(), datetime(2026, 12, 28, tzinfo=timezone.utc)
    for state in tcpa_hours.state_records():
        zone = sorted(tcpa_hours.location.state_zones()[state])[0]
        monkeypatch.setattr("vicikit.compliance.windows.zones_for", lambda *a, z=zone: {"zones": [z], "basis": "test"})
        monkeypatch.setattr("vicikit.compliance.windows.states_for", lambda *a, s=state: [s])
        for autodialed in (True, False):
            for half in range(7 * 48):
                at = start + timedelta(minutes=30 * half)
                want = tcpa_hours.can_call(at, state=state, timezone=zone, autodialed=autodialed, find_next=False)
                assert evaluate(rules, "", at, autodialed=autodialed)["ok"] is want.allowed, (state, at, autodialed)


def test_pennsylvania_through_the_gate(tmp_path):
    plane = CompliancePlane(str(tmp_path))
    plane.store.load_list("federal", "US", ["3055550100"], as_of="2027-01-30")
    def ask(at):
        return plane.gate.check(DialRequest(phone="2155550142", dial_mode="manual", at=at), record_attempt=False)
    monday_8 = datetime(2027, 2, 1, 13, 0, tzinfo=timezone.utc)
    d = ask(monday_8)
    assert d.reasons == ["OUTSIDE_CALLING_WINDOW"] and d.next_allowed_at == "2027-02-01T14:00:00+00:00"
    assert ask(monday_8 + timedelta(hours=1)).allowed
    saturday_7pm = datetime(2027, 2, 7, 0, 0, tzinfo=timezone.utc)
    assert ask(saturday_7pm).next_allowed_at == "2027-02-08T14:00:00+00:00"          # not on Sunday
    good_friday = datetime(2027, 3, 26, 16, 0, tzinfo=timezone.utc)
    assert "OUTSIDE_CALLING_WINDOW" in ask(good_friday).reasons
    plane.close()


def test_client_rules_can_only_tighten():
    loose = RulePack({"states": {"PA": {"window": "06:00-22:00", "days": {"sun": "08:00-21:00"}}}})
    tight = RulePack({"states": {"PA": {"window": "10:00-18:00", "days": {"sat": None}, "no_holidays": True}}})
    at = lambda d, h: datetime(2027, 2, d, h, 0, tzinfo=ZoneInfo("America/New_York"))
    assert not evaluate(loose, "2155550142", at(1, 8))["ok"] and not evaluate(loose, "2155550142", at(7, 14))["ok"]
    assert evaluate(tight, "2155550142", at(1, 10))["ok"]
    assert evaluate(tight, "2155550142", at(1, 9))["blocking"]["rule"] == "client:PA"
    assert evaluate(tight, "2155550142", at(6, 12))["blocking"]["why"] == "client policy: no calls on Sat in PA"
    assert next_open(tight, "2155550142", at(5, 18)) == at(8, 10)
    assert loose.sha256 != tight.sha256 != RulePack().sha256


def test_emergency_and_company_window():
    rules = RulePack({"internal": {"emergency_states": ["NY"], "window": "09:15-17:00"}})
    noon = datetime(2027, 2, 1, 17, 0, tzinfo=timezone.utc)
    assert evaluate(rules, "2125550160", noon)["blocking"]["rule"] == "state:NY"
    assert next_open(rules, "2125550160", noon) is None                      # nobody knows when an emergency ends
    assert next_open(rules, "2015550160", noon + timedelta(hours=6)) == datetime(2027, 2, 2, 14, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", ["NY", "la, ny,", ["ny"], [" NY "]])
def test_emergency_states_are_read_forgivingly(value):
    rules = RulePack({"internal": {"emergency_states": value}})
    assert not evaluate(rules, "2125550160", datetime(2027, 2, 1, 17, 0, tzinfo=timezone.utc))["ok"]


def test_a_mistyped_emergency_state_is_an_error():
    with pytest.raises(ValueError, match="NEW YORK"):
        RulePack({"internal": {"emergency_states": ["New York"]}})


def test_the_pack_hash_covers_the_library_rules(monkeypatch):
    before = RulePack().sha256
    monkeypatch.setattr("vicikit.compliance.rules.hours_library", lambda: "tcpa-hours 0.2.0#000000000000")
    assert RulePack().sha256 != before


def test_an_address_uses_every_zone_in_its_state():
    adak = datetime(2027, 7, 2, 16, 0, tzinfo=timezone.utc)                   # 8 am in Anchorage, 7 am in Adak
    assert not evaluate(RulePack(), "2025550142", adak, "AK")["ok"]
    assert "America/Adak" in zones_for("2025550142", "AK")["zones"]


@pytest.mark.parametrize("cfg", [{"path": "no.such.module:MODULE"}, {"mode": "bogus"},
                                 {"rules": {"internal": {"emergency_states": ["New York"]}}}])
def test_calls_are_refused_when_compliance_is_set_up_but_not_running(tmp_path, cfg):
    ctx = PlatformContext(state_dir=tmp_path, modules={"compliance": cfg})
    assert "compliance" in ctx.registry.errors
    for gate in ("predial", "export"):
        d = ctx.bus.gate(gate, {"phone": "2125550140", "campaign": "C1"})
        assert not d.allowed and d.reasons == ["COMPLIANCE_NOT_LOADED"]


def test_a_stop_everything_after_a_list_match_blocks_informational_calls(tmp_path):
    ctx = PlatformContext(state_dir=tmp_path, modules={"compliance": {}}, strict=True)
    comp = ctx.extensions["compliance"]
    ask = {"phone": "2125550140", "campaign": "C1", "purpose": "informational", "dial_mode": "manual"}
    comp.list_match("2125550140", "DNCL")
    assert "INTERNAL_DNC" not in ctx.bus.gate("predial", ask).reasons
    comp.consent("2125550140", event="revoke", purpose="all", seller="*")
    assert "INTERNAL_DNC" in ctx.bus.gate("predial", ask).reasons
    comp.list_match("2125550140", "DNCL")
    assert "INTERNAL_DNC" in ctx.bus.gate("predial", ask).reasons             # and a later match doesn't undo it


def test_a_campaign_list_match_counts_at_export(tmp_path):
    ctx = PlatformContext(state_dir=tmp_path, modules={"compliance": {}}, strict=True)
    ctx.extensions["compliance"].list_match("2125550140", "DNCC", campaign="C1")
    assert not ctx.bus.gate("export", {"phones": ["2125550140"], "campaign": "C1"}).allowed
    assert ctx.bus.gate("export", {"phones": ["2125550140"], "campaign": "C2"}).allowed


def test_every_cap_in_the_library_is_counted():
    listed = {s for s, r in tcpa_hours.state_records().items() if r.get("frequency_cap")}
    assert listed == set(STATE_CAPS)


@pytest.mark.parametrize("phone,state,hours,most", [("5035550142", "OR", 24, 3), ("2075550142", "ME", 8, 1)])
def test_new_attempt_caps(tmp_path, phone, state, hours, most):
    plane = CompliancePlane(str(tmp_path))
    plane.store.load_list("federal", "US", ["3055550100"], as_of="2027-01-30")
    first = datetime(2027, 2, 1, 17, 0, tzinfo=timezone.utc)
    mode = {"purpose": "informational", "line_type": "landline", "dial_mode": "auto"}
    ok = [plane.gate.check(DialRequest(phone=phone, at=first + timedelta(minutes=i), **mode)) for i in range(most + 1)]
    assert "ATTEMPT_CAP" in ok[-1].reasons and not any("ATTEMPT_CAP" in d.reasons for d in ok[:-1])
    later = plane.gate.check(DialRequest(phone=phone, at=first + timedelta(hours=hours, minutes=5), **mode))
    assert "ATTEMPT_CAP" not in later.reasons
    plane.close()


@pytest.mark.parametrize("code,needs", [
    ("364", {"America/Chicago", "America/Kentucky/Louisville"}), ("270", {"America/Chicago", "America/Kentucky/Louisville"}),
    ("448", {"America/New_York", "America/Chicago"}), ("689", {"America/New_York"}),
    ("930", {"America/Indiana/Indianapolis", "America/Chicago"}), ("458", {"America/Los_Angeles", "America/Boise"}),
    ("324", {"America/New_York"})])
def test_overlay_area_codes_cover_both_zones(code, needs):
    assert needs <= set(zones_for(code + "5550100")["zones"])


def test_a_list_match_is_not_a_request():
    table = {d["code"]: d for d in dispositions.build()}
    assert table["DNC"]["category"] == "dnc"
    for code in ("DNCL", "DNCC"):
        assert table[code]["category"] == "dnc_list" and table[code]["status"] == "dnc"


@pytest.mark.parametrize("code,asked", [("DNC", True), ("DNCL", False), ("DNCC", False)])
def test_only_a_request_is_logged_as_one(tmp_path, code, asked):
    ctx = PlatformContext(state_dir=tmp_path, modules={"compliance": {}, "crm": {"catch_up": False}}, strict=True)
    comp, crm, admin = ctx.extensions["compliance"], ctx.extensions["crm"], Actor(name="rob", role="admin", kind="cli")
    ctx.bus.publish(Event(type="call.dispositioned", source="sim", call_id="sim:1", direction="outbound", campaign="C1",
                          dnis="2125550140", data={"disposition": code}))
    comp.sync_events(force=True)
    requests = lambda phone: comp.store.query("SELECT * FROM consent_events WHERE phone=? AND event='dnc_request'", (phone,))
    blocked = lambda phone, camp: "INTERNAL_DNC" in ctx.bus.gate("predial", {"phone": phone, "campaign": camp,
                                                                             "dial_mode": "manual"}).reasons
    assert bool(requests("2125550140")) is asked
    assert blocked("2125550140", "C1") and blocked("2125550140", "OTHER") is (code != "DNCC")
    made = crm.create_lead(admin, industry=next(iter(crm.presets())), campaign="C1", tenant="acme",
                           contact={"first_name": "Avery", "last_name": "Testwood", "phones": ["2125550141"], "state": "NY"})
    after = crm.disposition(admin, made["id"], code)
    assert after["status"] == "dnc" and after["dnc"] == 1               # closed either way
    assert bool(requests("2125550141")) is asked and blocked("2125550141", "C1")
