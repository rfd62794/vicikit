import pytest

from vicikit.api import parser
from vicikit.errors import ApiError


def test_success_line_from_docs():
    s = parser.parse_status_line("SUCCESS: add_lead LEAD HAS BEEN ADDED - 7275551111|6666|999|193715|-4")
    assert (s.kind, s.function, s.message) == ("SUCCESS", "add_lead", "LEAD HAS BEEN ADDED")
    assert s.details == ["7275551111", "6666", "999", "193715", "-4"]


def test_error_line_and_raise():
    text = "ERROR: add_lead DUPLICATE PHONE NUMBER IN LIST - 7275551111|101|8765444"
    with pytest.raises(ApiError) as ei:
        parser.raise_for_error(text, "add_lead")
    assert ei.value.function == "add_lead"
    assert "DUPLICATE" in ei.value.message
    assert ei.value.details == ["7275551111", "101", "8765444"]


def test_error_without_function_token():
    s = parser.parse_status_line("ERROR: NO FUNCTION SPECIFIED")
    assert s.function == "" and s.message == "NO FUNCTION SPECIFIED"


def test_permission_and_not_found_flags():
    e = ApiError("add_lead", "USER DOES NOT HAVE PERMISSION TO ADD LEADS TO THE SYSTEM")
    assert e.is_permission_error and not e.is_not_found
    assert ApiError("hopper_list", "THERE ARE NO LEADS IN THE HOPPER FOR THIS CAMPAIGN").is_not_found


def test_table_with_header_pipe_and_trailing_pipe():
    text = ("list_id|list_name|campaign_id|active|list_changedate|list_lastcalldate|expiration_date|resets_today\n"
            "1101|performance list|TESTCAMP|Y|2019-09-02 08:52:50|2019-11-07 10:12:12|2099-12-31|0|\n")
    rows = parser.parse_table(text)
    assert rows == [{"list_id": "1101", "list_name": "performance list", "campaign_id": "TESTCAMP", "active": "Y",
                     "list_changedate": "2019-09-02 08:52:50", "list_lastcalldate": "2019-11-07 10:12:12",
                     "expiration_date": "2099-12-31", "resets_today": "0"}]


def test_table_csv_and_explicit_columns():
    rows = parser.parse_table("1000,TESTCAMP\n1001,SALES\n", "csv", ["user", "campaign_id"])
    assert rows[1] == {"user": "1001", "campaign_id": "SALES"}


def test_version_kv():
    d = parser.parse_kv_pipe("VERSION: 2.4-34|BUILD: 110424-0854|DATE: 2011-05-29 12:19:22|EPOCH: 1306685962|DST: 1|TZ: -5|TZNOW: -4| ")
    assert d["version"] == "2.4-34" and d["build"] == "110424-0854" and d["tz"] == "-5"


@pytest.mark.parametrize("line,func,msg,details", [
    # verbatim from a live VICIdial 2.14-969a / API 2.14-212 lab (2026-11-29)
    ("ERROR: campaigns_list THIS USER HAS NO VIEWABLE CAMPAIGNS: apiuser|", "campaigns_list",
     "THIS USER HAS NO VIEWABLE CAMPAIGNS", ["apiuser"]),
    ("ERROR: list_info LIST DOES NOT EXIST: |apiuser|9999", "list_info", "LIST DOES NOT EXIST", ["", "apiuser", "9999"]),
    ("ERROR: update_campaign DIAL METHOD IS NOT VALID, THIS IS AN OPTIONAL FIELD: |apiuser|BOGUS", "update_campaign",
     "DIAL METHOD IS NOT VALID, THIS IS AN OPTIONAL FIELD", ["", "apiuser", "BOGUS"]),
    ("ERROR: recording_lookup NO RECORDINGS FOUND - apiuser||1||", "recording_lookup", "NO RECORDINGS FOUND",
     ["apiuser", "", "1"]),
    ("ERROR: Invalid Username/Password: |x|", "", "Invalid Username/Password", ["", "x"]),
])
def test_live_error_formats(line, func, msg, details):
    s = parser.parse_status_line(line)
    assert (s.function, s.message, s.details) == (func, msg, details)


def test_notice_only_write_is_ok():
    from vicikit.api.backend import ApiBackend
    r = ApiBackend._op("NOTICE: update_campaign NO UPDATES DEFINED: |apiuser|\n"
                       "NOTICE: update_campaign HOPPER HAS BEEN RESET - apiuser|LABCAMP|0")
    assert r.ok and r.message == "update_campaign HOPPER HAS BEEN RESET"
