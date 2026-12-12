"""The core promise: one script, either backend. The same function runs
against the API backend and the Selenium backend and must see the same
results on the mock server."""
import pytest

from tests.conftest import CHROME
from vicikit.models import Lead


def nightly_prep(vici, campaign_id="TESTCAMP"):
    """Example client script, written only against the core interface."""
    out = {}
    out["level_before"] = vici.get_campaign(campaign_id).dial_level
    vici.set_dial_level(campaign_id, 1.5)
    out["level_after"] = vici.get_campaign(campaign_id).dial_level
    out["hopper"] = vici.hopper_count(campaign_id)
    r = vici.add_lead(Lead(phone_number="3125550123", list_id="102", first_name="Par"))
    out["lead_found"] = vici.find_lead_ids("3125550123") == [r.id]
    vici.set_list_active("102", True)
    out["list_102_active"] = vici.list_info("102").is_active
    out["paused_agents"] = sorted(a.user for a in vici.logged_in_agents() if a.status == "PAUSED")
    vici.add_dnc("7275554444")
    return out


backends = ["api", pytest.param("web", marks=[pytest.mark.selenium,
                                             pytest.mark.skipif(not CHROME, reason="no Chrome")])]


@pytest.mark.parametrize("backend", backends)
def test_same_script_both_backends(backend, request, server):
    vici = request.getfixturevalue(backend)
    out = nightly_prep(vici)
    assert out == {"level_before": 1.0, "level_after": 1.5, "hopper": 2, "lead_found": True,
                   "list_102_active": True, "paused_agents": ["1002"]}
    assert "7275554444" in server.state.db["dnc"]["SYSTEM_INTERNAL"]
