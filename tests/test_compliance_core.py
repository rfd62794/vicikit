"""Compliance module: rules, ledger, gate, RND, windows, scrub, evidence chain."""
from __future__ import annotations

import csv
import re
import sqlite3
from datetime import datetime, timezone

import pytest

from vicikit.compliance import CompliancePlane, DialRequest, RulePack
from vicikit.compliance.consent import business_days_between
from vicikit.compliance.npa import zones_for
from vicikit.compliance.rules import us_holidays
from vicikit.compliance.scrub import scrub
from vicikit.compliance.synthetic import SELLERS, generate

pytestmark = pytest.mark.compliance

MON_10ET = datetime(2026, 11, 30, 15, 0, tzinfo=timezone.utc)      # Mon Nov 30 2026 10:00 ET
SUN_10ET = datetime(2026, 11, 29, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def plane(tmp_path):
    p = CompliancePlane(str(tmp_path), {"sellers": {"C1": "acme", "CLINIC": "clinic"}})
    p.store.load_list("federal", "US", ["3055550100", "3055550101", "3055550109"], as_of="2026-11-20")
    p.store.load_list("state", "FL", ["3055550102"], as_of="2026-11-20")
    yield p
    p.close()


def chk(p, phone, **kw):
    kw.setdefault("campaign", "C1")
    kw.setdefault("at", MON_10ET)
    return p.gate.check(DialRequest(phone=phone, **kw))


def test_invalid_and_no_consent(plane):
    assert chk(plane, "12345").reasons == ["INVALID_NUMBER"]
    d = chk(plane, "3055550104")
    assert not d.allowed and d.reasons == ["NO_CONSENT"]
    assert chk(plane, "3055550104", dial_mode="manual").allowed            # manual live call, not on DNC
    assert chk(plane, "3055550104", line_type="landline").allowed          # auto to landline, live agent


def test_national_and_state_dnc_with_exemptions(plane):
    assert "NATIONAL_DNC" in chk(plane, "3055550100", dial_mode="manual").reasons
    assert chk(plane, "3055550102", dial_mode="manual").reasons == ["STATE_DNC:FL"]
    plane.ledger.record("3055550100", event="grant", seller="acme", consent_type="pewc", channel="web_form",
                        occurred_at="2026-10-01")
    d = chk(plane, "3055550100")
    assert d.allowed, d.reasons
    assert any(c["check"] == "national_dnc" and c["result"] == "exempt" for c in d.checks)
    plane.ledger.record("3055550109", event="grant", seller="acme", consent_type="ebr_purchase", channel="import",
                        occurred_at="2026-01-05")
    assert chk(plane, "3055550109", dial_mode="manual").allowed               # EBR exempts manual DNC call
    assert chk(plane, "3055550109").reasons == ["NO_CONSENT"]                 # but not autodialed to wireless
    assert chk(plane, "3055550100", purpose="informational", campaign="CLINIC", dial_mode="manual").allowed


def test_ebr_expiry(plane):
    plane.ledger.record("3055550109", event="grant", seller="acme", consent_type="ebr_inquiry", channel="inbound_call",
                        occurred_at="2026-06-01")                             # 90 days -> expired by Nov 30
    d = chk(plane, "3055550109", dial_mode="manual")
    assert "NATIONAL_DNC" in d.reasons and "EBR_EXPIRED" in d.warnings


def test_national_list_missing_and_stale(tmp_path):
    p = CompliancePlane(str(tmp_path / "x"))
    assert "NATIONAL_DNC_MISSING" in p.gate.check(DialRequest(phone="3055550104", dial_mode="manual", at=MON_10ET)).reasons
    p.store.load_list("federal", "US", ["3055550100"], as_of="2026-10-01")
    d = p.gate.check(DialRequest(phone="3055550104", dial_mode="manual", at=MON_10ET))
    assert d.reasons == ["NATIONAL_DNC_STALE"]
    assert p.gate.check(DialRequest(phone="3055550104", dial_mode="manual", purpose="informational", at=MON_10ET)).allowed
    p.close()


def test_revocation_scopes_fcc_26_67(plane):
    ph = "2125550150"
    for cat in ("appointment", "billing"):
        plane.ledger.record(ph, event="grant", seller="clinic", consent_type="pec", purpose="informational",
                            category=cat, channel="agent", occurred_at="2026-09-01")
    plane.ledger.record(ph, event="revoke", seller="clinic", purpose="informational", category="billing",
                        channel="sms_reply", occurred_at="2026-11-01")
    ok = chk(plane, ph, campaign="CLINIC", purpose="informational", category="appointment")
    no = chk(plane, ph, campaign="CLINIC", purpose="informational", category="billing")
    assert ok.allowed, ok.reasons
    assert no.reasons[0] == "CONSENT_REVOKED" and not no.allowed
    # telemarketing revocation stops all telemarketing from that seller and lands on its internal DNC
    plane.ledger.record(ph, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    assert chk(plane, ph).allowed
    plane.ledger.record(ph, event="revoke", seller="acme", purpose="telemarketing", channel="agent", occurred_at="2026-11-10")
    d = chk(plane, ph)
    assert "CONSENT_REVOKED" in d.reasons and "INTERNAL_DNC" in d.reasons
    assert chk(plane, ph, campaign="CLINIC", purpose="informational", category="appointment").allowed  # other seller


def test_non_written_consent_does_not_cover_telemarketing(plane):
    plane.ledger.record("2125550151", event="grant", seller="acme", consent_type="pec", purpose="telemarketing",
                        channel="agent", occurred_at="2026-09-01")
    d = chk(plane, "2125550151")
    assert d.reasons == ["NO_CONSENT"]
    assert "non-written" in next(c["detail"] for c in d.checks if c["check"] == "consent_for_dial_type")


def test_reassigned_number_blocks(plane):
    plane.store.load_rnd([("3055550103", "2026-09-01"), ("3055550105", "2020-01-01")])
    for ph in ("3055550103", "3055550105"):
        plane.ledger.record(ph, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-03-01")
    assert chk(plane, "3055550103").reasons == ["REASSIGNED_NUMBER"]
    assert chk(plane, "3055550105").allowed           # disconnected before consent: same subscriber since
    assert plane.store.last_rnd_query("3055550103")["result"] == "yes"


def test_calling_windows_states_and_holidays(plane):
    p = "2125550160"
    plane.ledger.record(p, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    assert chk(plane, p).allowed
    d = chk(plane, p, at=datetime(2026, 12, 1, 2, 30, tzinfo=timezone.utc))     # 21:30 ET
    assert d.reasons == ["OUTSIDE_CALLING_WINDOW"] and d.next_allowed_at == "2026-12-01T13:00:00+00:00"
    fl = "3055550170"                                                           # FL: 8 pm end
    plane.ledger.record(fl, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    assert chk(plane, fl, at=datetime(2026, 12, 1, 1, 30, tzinfo=timezone.utc)).reasons == ["OUTSIDE_CALLING_WINDOW"]
    tx = "2145550171"                                                           # TX Sunday: noon
    plane.ledger.record(tx, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    assert "OUTSIDE_CALLING_WINDOW" in chk(plane, tx, at=SUN_10ET).reasons     # 9:00 CT Sunday
    assert chk(plane, tx, at=datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc)).allowed   # 13:00 CT
    al = "2055550172"                                                           # AL: no Sundays, no holidays
    plane.ledger.record(al, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    assert "OUTSIDE_CALLING_WINDOW" in chk(plane, al, at=datetime(2026, 11, 29, 19, 0, tzinfo=timezone.utc)).reasons
    assert "OUTSIDE_CALLING_WINDOW" in chk(plane, al, at=datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)).reasons  # Thanksgiving
    # address in Hawaii + NY area code: both zones apply -> 8 am HST = 13:00 ET
    d = chk(plane, p, lead_state="HI")
    assert "OUTSIDE_CALLING_WINDOW" in d.reasons and "CROSS_STATE" in d.warnings
    assert d.next_allowed_at == "2026-11-30T18:00:00+00:00"


def test_split_zone_area_code():
    z = zones_for("8505550100")
    assert set(z["zones"]) == {"America/New_York", "America/Chicago"}
    assert zones_for("9995550100")["basis"].startswith("unknown area code")


def test_attempt_cap_florida(plane):
    fl = "3055550180"
    plane.ledger.record(fl, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    res = [chk(plane, fl).allowed for _ in range(4)]
    assert res == [True, True, True, False]
    assert chk(plane, fl).reasons == ["ATTEMPT_CAP"]


def test_abandon_guard(plane):
    ph = "2125550190"
    plane.ledger.record(ph, event="grant", seller="acme", consent_type="pewc", channel="web_form", occurred_at="2026-09-01")
    plane.abandon.set_rates("C1", 2.7)
    d = chk(plane, ph)
    assert d.allowed and "ABANDON_WATCH" in d.warnings
    plane.abandon.set_rates("C1", 3.0)
    assert chk(plane, ph).reasons == ["ABANDON_HOLD"]
    assert chk(plane, ph, dial_mode="manual").allowed
    plane.abandon.set_rates("C1", 2.0, drop_recent=4.0, answered_recent=500)   # bad recent hours count too
    assert chk(plane, ph).reasons == ["ABANDON_HOLD"]
    adv = plane.abandon.pacing_advice("C1", 2.5, "RATIO")
    assert adv["recommended"] < 2.5 and not adv["allow_increase"]


def test_rulepack_tighten_only():
    r = RulePack({"federal": {"abandon_ceiling_pct": 5.0, "window": {"start": "07:00", "end": "22:00"}}})
    assert r.abandon_ceiling == 3.0 and r.federal["window"] == {"start": "08:00", "end": "21:00"}
    r2 = RulePack({"federal": {"abandon_ceiling_pct": 2.0}, "internal": {"window": "09:00-20:00"}})
    assert r2.abandon_ceiling == 2.0 and r2.sha256 != r.sha256
    assert len(us_holidays(2026)) == 11


def test_shadow_mode_logs_but_allows(plane):
    plane.gate.campaign_modes["SANDBOX"] = "shadow"
    d = chk(plane, "3055550100", campaign="SANDBOX")
    assert d.allowed and not d.would_allow and d.mode == "shadow"
    rows = plane.store.decisions(campaign="SANDBOX")
    assert rows[0]["allowed"] == 0 and rows[0]["mode"] == "shadow"


def test_evidence_and_ledger_are_append_only(plane):
    chk(plane, "3055550104")
    plane.ledger.record("3055550104", event="dnc_request", seller="acme", channel="agent")
    assert plane.store.verify_chain("decisions")["ok"] and plane.store.verify_chain("consent_events")["ok"]
    with pytest.raises(sqlite3.DatabaseError):
        plane.store._db.execute("UPDATE decisions SET allowed=1")
    with pytest.raises(sqlite3.DatabaseError):
        plane.store._db.execute("DELETE FROM consent_events")
    # tamper behind the triggers' back -> chain verification catches it
    plane.store._db.execute("DROP TRIGGER decisions_no_update")
    plane.store._db.execute("UPDATE decisions SET reasons='[]' WHERE id=1")
    v = plane.store.verify_chain("decisions")
    assert not v["ok"] and v["broken_at_id"] == 1


def test_ledger_validation(plane):
    with pytest.raises(ValueError):
        plane.ledger.record("3055550104", event="grant", consent_type="maybe")
    with pytest.raises(ValueError):
        plane.ledger.record("3055550104", event="grant", consent_type="pewc", occurred_at="2099-01-01")
    with pytest.raises(ValueError):
        plane.ledger.record("123", event="dnc_request")
    assert business_days_between(datetime(2026, 11, 27, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc)) == 3


def test_synthetic_and_scrub(tmp_path):
    p = CompliancePlane(str(tmp_path), {"sellers": SELLERS})
    s = generate(p.store, str(tmp_path / "leads"), leads=1500, federal_size=5000, now=MON_10ET)
    assert set(s["files"]) == {"web_pewc", "aged_pewc", "purchased", "customers", "callbacks", "patients"}
    res = {lt: scrub(p.gate, f, campaign="INSURE", at=MON_10ET) for lt, f in s["files"].items() if lt != "patients"}
    web, aged, bought = res["web_pewc"], res["aged_pewc"], res["purchased"]
    assert web["clean"] / web["rows"] > 0.85
    assert aged["by_reason"].get("REASSIGNED_NUMBER", 0) > 0
    assert bought["clean"] / bought["rows"] < 0.2 and bought["by_reason"].get("NATIONAL_DNC", 0) > 0
    assert all(r["by_reason"].get("DUPLICATE") for r in res.values())
    assert web["by_reason"].get("INVALID_NUMBER") or aged["by_reason"].get("INVALID_NUMBER")
    # customers/callbacks are dialed manually (EBR, no robocall consent)
    manual = scrub(p.gate, s["files"]["customers"], campaign="INSURE", dial_mode="manual", at=MON_10ET)
    assert manual["clean"] / manual["rows"] > 0.5
    pat = scrub(p.gate, s["files"]["patients"], campaign="REMIND", purpose="informational", category="appointment",
                at=MON_10ET)
    pat_bill = scrub(p.gate, s["files"]["patients"], campaign="REMIND", purpose="informational", category="billing",
                     at=MON_10ET, record=False)
    assert pat_bill["removed"] > pat["removed"]           # billing-only revocations
    assert len(p.store.scrub_runs()) == 7
    assert p.store.decisions() == []                      # scrubs are not dial decisions
    p.close()


def test_synthetic_uses_only_reserved_fictional_numbers(tmp_path, monkeypatch):
    p = CompliancePlane(str(tmp_path), {"sellers": SELLERS})
    loaded = {}
    real_load = p.store.load_list

    def capture(kind, scope, numbers, **kw):
        numbers = set(numbers)
        loaded[(kind, scope)] = numbers
        return real_load(kind, scope, numbers, **kw)

    monkeypatch.setattr(p.store, "load_list", capture)
    # default-sized run: more federal entries requested than the reserved range can hold, and it must still finish
    s = generate(p.store, str(tmp_path / "leads"), leads=3000, federal_size=10**6, now=MON_10ET)
    leads = []
    for f in s["files"].values():
        with open(f, newline="") as fh:
            leads += [r for r in csv.DictReader(fh)]
    good = [r["phone_number"] for r in leads if r["vendor_lead_code"] != "BADNUM"]
    bad = [r["phone_number"] for r in leads if r["vendor_lead_code"] == "BADNUM"]
    assert good and all(re.fullmatch(r"\d{3}55501\d\d", n) for n in good)
    assert bad and all(re.fullmatch(r"(1\d\d)?55501\d\d", n) for n in bad)   # deliberately invalid, still reserved
    listed = set().union(*loaded.values())
    assert listed and all(re.fullmatch(r"\d{3}55501\d\d", n) for n in listed)
    assert len(loaded[("federal", "US")] - set(good)) > 20000                 # filler still fills the list
    p.close()
