"""SeleniumBackend against the mock admin pages with real headless Chrome.

These prove the page-object / wait / retry / artifact mechanics. They do NOT
prove the default selectors match a live VICIdial install (see README).
"""
import os

import pytest

from tests.conftest import skip_no_chrome
from vicikit.errors import ApiError, NotSupported, UiError
from vicikit.models import Lead

pytestmark = [pytest.mark.selenium, skip_no_chrome]


def test_version_and_login(web):
    v = web.version()
    assert v["version"] == "2.14-917a" and v["build"] == "251205-1456"


def test_campaigns_read(web):
    camps = {c.campaign_id: c for c in web.campaigns()}
    assert set(camps) == {"TESTCAMP", "SALES2"}
    assert camps["TESTCAMP"].dial_level == 1.0 and camps["TESTCAMP"].dial_statuses == ["NEW", "NA", "B"]


def test_set_dial_level_submits_correct_form(web, server):
    assert web.set_dial_level("TESTCAMP", 2.5).ok
    assert server.state.db["campaigns"]["TESTCAMP"]["auto_dial_level"] == "2.5"   # decoy form not clicked
    web.update_campaign("TESTCAMP", list_order="UP COUNT", active="N")
    c = server.state.db["campaigns"]["TESTCAMP"]
    assert c["lead_order"] == "UP COUNT" and c["active"] == "N"


def test_bad_select_value_is_clear_error(web):
    with pytest.raises(UiError) as ei:
        web.set_dial_level("TESTCAMP", 17)      # valid for VICIdial, not offered by this UI's <select>
    assert "17.0" in str(ei.value) and "auto_dial_level" in str(ei.value)


def test_server_side_rejection_detected_with_artifacts(web):
    with pytest.raises(UiError) as ei:
        web.update_campaign("TESTCAMP", dial_timeout="500")
    assert "NOT MODIFIED" in str(ei.value)
    assert ei.value.artifacts and all(os.path.exists(p) for p in ei.value.artifacts)


def test_reset_hopper_and_hopper_table(web, server):
    hop = web.hopper("TESTCAMP")
    assert [h.lead_id for h in hop] == ["1001", "1002"] and hop[0].phone_number == "7275551001"
    web.reset_hopper("TESTCAMP")
    assert web.hopper_count("TESTCAMP") == 0


def test_lists(web, server):
    assert web.add_list("150", "UI Added List", "TESTCAMP", active=True).ok
    info = web.list_info("150")
    assert info.is_active and info.list_name == "UI Added List"
    web.set_list_active("150", False)
    assert server.state.db["lists"]["150"]["active"] == "N"
    web.reset_list("150")
    # at-least-once: SeleniumBackend retries a form submit once after a WebDriverException
    # (seen under heavy load), and the server may already have applied the first submit
    assert int(server.state.db["lists"]["150"]["resets_today"]) >= 1
    info = web.list_info("101")
    assert info.all_leads_count == 2
    with pytest.raises(UiError):
        web.add_list("150", "Dup List", "TESTCAMP")       # LIST NOT ADDED
    assert web.list_info("999") is None


def test_leads_crud(web, server):
    r = web.add_lead(Lead(phone_number="3125557777", list_id="101", first_name="Web", last_name="Lead"))
    assert r.ok and r.id
    lead = web.get_lead(r.id)
    assert lead.first_name == "Web" and lead.list_id == "101"
    web.update_lead(r.id, {"status": "SALE", "comments": "from selenium"})
    assert server.state.db["leads"][r.id]["comments"] == "from selenium"
    assert web.search_leads(["3125557777"])[0].lead_ids == [r.id]
    with pytest.raises(NotSupported):                   # stock 2.14 admin UI has no per-lead delete
        web.delete_lead(r.id)
    assert web.get_lead("424242") is None


def test_duplicate_emulation(web):
    with pytest.raises(ApiError):
        web.add_lead(Lead(phone_number="7275551001", list_id="101"), duplicate_check="DUPLIST")


def test_agents_ajax_table(web):
    agents = {a.user: a for a in web.logged_in_agents()}
    assert set(agents) == {"1000", "1001", "1002"}
    assert agents["1002"].status == "PAUSED" and agents["1002"].seconds_in_status == 21 * 60 + 40
    # the stock real-time grid has no pause-code column by default (verified on 2.14-969a)
    assert web.agent_status("1001").status == "INCALL"


def test_pause_not_supported(web):
    with pytest.raises(NotSupported):
        web.pause_agent("1000")


def test_emergency_logout(web, server):
    assert web.logout_agent("1000").ok
    assert "1000" not in server.state.db["agents"]


def test_recordings_and_call_log(web):
    recs = web.recordings(lead_id="1002")
    assert recs[0].recording_id == "534820" and recs[0].duration == 63 and recs[0].location.endswith(".wav")
    log = web.call_log("7275551002")
    assert log and log[0].status == "NA" and log[0].user == "1001"
    with pytest.raises(NotSupported):
        web.recordings(agent_user="1001")


def test_dnc(web, server):
    web.add_dnc("7275550000", "TESTCAMP")
    assert "7275550000" in server.state.db["dnc"]["TESTCAMP"]
    web.add_dnc_bulk(["1112223333", "4445556666"])
    assert {"1112223333", "4445556666"} <= server.state.db["dnc"]["SYSTEM_INTERNAL"]
    web.delete_dnc("7275550000", "TESTCAMP")
    assert "7275550000" not in server.state.db["dnc"]["TESTCAMP"]


def test_check_pages(web):
    rep = web.check_pages({"campaign_id": "TESTCAMP", "list_id": "101", "lead_id": "1001", "agent_user": "1000"})
    assert rep["campaign_modify"] == "ok" and rep["list_modify"] == "ok" and rep["dnc"] == "ok"
    assert "list_loader" not in rep        # disabled in profile


def test_profile_override_breaks_cleanly(server, tmp_path):
    """A wrong selector (simulating a different VICIdial skin) fails with a clear
    UiError + screenshot instead of a raw Selenium traceback."""
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    from vicikit.web import SeleniumBackend
    b = SeleniumBackend(server.url, DEMO_USER, DEMO_PASS, timeout=2, retries=0, artifacts_dir=str(tmp_path),
                        profile_overrides={"pages": {"campaign_modify": {"ready": "name:does_not_exist"}}})
    try:
        with pytest.raises(UiError) as ei:
            b.set_dial_level("TESTCAMP", 2.0)
        assert "update_campaign failed" in str(ei.value) and ei.value.artifacts
        assert any(p.endswith(".png") for p in ei.value.artifacts)
    finally:
        b.close()


def test_wrong_password_fails_login(server, tmp_path):
    from vicikit.web import SeleniumBackend
    b = SeleniumBackend(server.url, "6666", "nope", timeout=2, retries=0, artifacts_dir=str(tmp_path))
    try:
        with pytest.raises(UiError) as ei:
            b.version()
        assert "login failed" in str(ei.value)
    finally:
        b.close()


def test_download_recording_via_ui_location(web, tmp_path):
    rec = web.recordings(lead_id="1002")[0]
    path = web.download_recording(rec, str(tmp_path))
    assert open(path, "rb").read().startswith(b"RIFF")


def test_list_ids_from_lists_index(web):
    # the API cannot enumerate lists; the admin UI lists index (ADD=100) can
    assert web.list_ids() == ["101", "102"]
