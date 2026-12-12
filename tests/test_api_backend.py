import pytest

from vicikit.errors import ApiError, TransportError
from vicikit.models import Lead


def last_call(server, fn):
    return [c for c in server.state.calls if c[1] == fn][-1][2]


def test_version(api):
    v = api.version()
    assert v["version"].startswith("2.14")


def test_bad_credentials(server):
    from vicikit.api import ApiBackend
    b = ApiBackend(server.url, "6666", "wrong")
    with pytest.raises(ApiError) as ei:
        b.campaigns()
    assert "Invalid Username/Password" in str(ei.value)


def test_add_get_update_delete_lead(api, server):
    r = api.add_lead(Lead(phone_number="3125550000", list_id="101", first_name="Zed"), add_to_hopper=True)
    assert r.ok and r.id and r.notices  # hopper notice
    params = last_call(server, "add_lead")
    assert params["source"] == "pytest" and params["phone_code"] == "1" and params["add_to_hopper"] == "Y"
    lead = api.get_lead(r.id)
    assert lead.first_name == "Zed" and lead.list_id == "101"
    assert api.update_lead(r.id, {"status": "SALE", "comments": "closed"}).ok
    assert api.get_lead(r.id).status == "SALE"
    assert api.delete_lead(r.id).ok
    assert api.get_lead(r.id) is None


def test_duplicate_check_raises(api):
    with pytest.raises(ApiError) as ei:
        api.add_lead(Lead(phone_number="7275551001", list_id="101"), duplicate_check="DUPLIST")
    assert "DUPLICATE" in ei.value.message


def test_custom_fields_flag(api, server):
    r = api.add_lead(Lead(phone_number="3125550001", list_id="101"), custom_fields={"favorite_color": "blue"})
    p = last_call(server, "add_lead")
    assert p["custom_fields"] == "Y" and p["favorite_color"] == "blue"
    api.update_lead(r.id, {"favorite_color": "red"})
    assert last_call(server, "update_lead")["custom_fields"] == "Y"


def test_search_leads(api):
    res = api.search_leads(["7275551001", "9999999999"])
    assert res[0].lead_ids == ["1001"] and not res[1].found
    assert api.search_leads(["0000000000"])[0].lead_ids == []


def test_lists(api):
    assert api.add_list("103", "API List", "TESTCAMP", active=True).ok
    info = api.list_info("103")
    assert info.is_active and info.all_leads_count == 0
    assert api.set_list_active("103", False).ok
    assert not api.list_info("103").is_active
    assert api.reset_list("103").notices
    assert api.list_info("999") is None
    info = api.list_info("101")
    assert info.all_leads_count == 2 and info.new_leads_count == 1 and info.dialable_count == 2


def test_campaigns_and_dial_level(api, server):
    camps = {c.campaign_id: c for c in api.campaigns()}
    assert camps["TESTCAMP"].dial_level == 1.0 and camps["TESTCAMP"].is_active
    assert camps["TESTCAMP"].dial_statuses == ["NEW", "NA", "B"]
    assert api.set_dial_level("TESTCAMP", 2.5).ok
    assert last_call(server, "update_campaign")["auto_dial_level"] == "2.5"
    assert api.get_campaign("TESTCAMP").dial_level == 2.5
    api.set_dial_level("TESTCAMP", 3)
    assert last_call(server, "update_campaign")["auto_dial_level"] == "3.0"
    with pytest.raises(ValueError):
        api.set_dial_level("TESTCAMP", 25)
    assert api.set_campaign_active("SALES2", True).ok
    assert api.get_campaign("SALES2").is_active
    with pytest.raises(ApiError):
        api.update_campaign("TESTCAMP", dial_method="BOGUS")
    assert api.get_campaign("NOPE") is None


def test_hopper(api):
    assert api.hopper_count("TESTCAMP") == 2
    assert api.hopper("TESTCAMP")[0].lead_id == "1001"
    r = api.reset_hopper("TESTCAMP")
    assert any("HOPPER HAS BEEN RESET" in n for n in r.notices)
    assert api.hopper_count("TESTCAMP") == 0   # "no leads" error mapped to empty


def test_agents(api, server):
    agents = {a.user: a for a in api.logged_in_agents()}
    assert agents["1002"].status == "PAUSED" and agents["1002"].pause_code == "BREAK"
    assert api.agent_status("1000").status == "READY"
    assert api.agent_status("9999") is None
    assert api.pause_agent("1000").ok
    assert api.agent_status("1000").status == "PAUSED"
    assert api.set_pause_code("1000", "LUNCH").ok
    assert api.resume_agent("1000").ok
    p = last_call(server, "external_pause")
    assert p["agent_user"] == "1000" and p["value"] == "RESUME"
    with pytest.raises(ApiError):
        api.set_pause_code("1000", "LUNCH")   # not paused
    assert api.logout_agent("1001").ok
    assert api.agent_status("1001") is None
    with pytest.raises(ApiError) as ei:
        api.pause_agent("4242")
    assert "not logged in" in ei.value.message


def test_recordings_and_call_log(api):
    recs = api.recordings(lead_id="1002")
    assert recs[0].recording_id == "534820" and recs[0].duration == 63 and recs[0].location.endswith(".wav")
    assert api.recordings(lead_id="1001") == []
    log = api.call_log("7275551002")
    assert log[0].status == "NA" and log[0].length_in_sec == 63


def test_dnc_idempotent(api):
    assert api.add_dnc("7275559999").ok
    assert api.add_dnc("7275559999").ok          # ALREADY EXISTS treated as ok
    assert api.delete_dnc("7275559999").ok
    with pytest.raises(ApiError):
        api.delete_dnc("7275559999")


def test_upload_leads_counts(api):
    leads = [Lead(phone_number="3125551111"), Lead(phone_number="7275551001"), Lead(phone_number="12")]
    res = api.upload_leads(leads, list_id="101", duplicate_check="DUPLIST")
    assert (res.added, res.skipped, res.failed) == (1, 1, 1)


def test_raw_escape_hatch(api):
    assert "TESTCAMP" in api.non_agent("campaigns_list", stage="pipe")


def test_transport_error():
    from vicikit.api import ApiBackend
    b = ApiBackend("http://127.0.0.1:9", "u", "p", retries=0, timeout=1)
    with pytest.raises(TransportError):
        b.version()


def test_password_not_logged(api, caplog):
    import logging
    caplog.set_level(logging.DEBUG, logger="vicikit.api.backend")
    api.campaigns()
    ours = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("vicikit"))
    assert "1234" not in ours and "***" in ours


def test_post_mode_keeps_password_out_of_url(server):
    from vicikit.api import ApiBackend
    b = ApiBackend(server.url, "6666", "1234", method="POST")
    assert b.get_campaign("TESTCAMP").campaign_name == "Test Campaign"
    assert b.pause_agent("1000").ok


def test_delete_list_notice_only(api, server):
    r = api.delete_list("102")
    assert r.ok and "102" not in server.state.db["lists"]
    from vicikit.errors import ApiError
    with pytest.raises(ApiError):               # LIST DOES NOT EXIST
        api.delete_list("102")
