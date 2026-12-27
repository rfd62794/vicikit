"""Slot loader: presets into the mock simulator by lab slot (and the guards around it), plus the presets dashboard pages."""
from __future__ import annotations

import json

import pytest

from vicikit.industries import loader, phones, registry
from vicikit.models import Lead

pytestmark = pytest.mark.industries


def test_slot_resolution_and_plan():
    p = loader.resolve(3)
    assert p["name"] == "solar" and loader.resolve("slot:3")["name"] == "solar" and loader.resolve("3")["name"] == "solar"
    assert loader.resolve("solar")["lab"]["slot"] == 3
    with pytest.raises(loader.LoadError):
        loader.by_slot(99)
    pl = loader.plan(p, leads=10)
    assert pl["campaign_id"] == "ISOLAR" and [x["list_id"] for x in pl["lists"]] == ["3032", "3033", "3034", "3035"]
    assert pl["synthetic_only"] and set(pl["settings"]) == {"dial_method", "auto_dial_level", "hopper_level", "dial_timeout"}


def test_every_slot_has_unique_lists():
    seen = set()
    for p in registry.presets().values():
        ids = set(registry.list_ids(p).values())
        assert not ids & seen, p["name"]
        seen |= ids


def test_dry_run_writes_nothing(server, api):
    rep = loader.load(api, "solar", leads=5, apply=False)
    assert rep["applied"] is False and api.list_info("3032", counts=False) is None
    assert "ISOLAR" not in server.state.db["campaigns"]


def test_load_into_mock_by_slot_is_idempotent(server, api):
    with pytest.raises(loader.LoadError, match="does not exist"):
        loader.load(api, 3, leads=5, apply=True)
    mk = loader.mock_campaign_factory(server.state.db)
    rep = loader.load(api, 3, leads=24, seed=7, apply=True, create_campaign=mk)
    assert rep["applied"] and rep["campaign_created"] and rep["settings_applied"]
    assert rep["created_lists"] == ["3032", "3033", "3034", "3035"] and rep["leads_added"] == 24 and rep["leads_failed"] == 0
    camp = api.get_campaign("ISOLAR")
    assert camp.dial_method == "ADAPT_TAPERED" and camp.dial_level == 2.5 and server.state.db["campaigns"]["ISOLAR"]["hopper_level"] == "200"
    leads = [l for l in server.state.db["leads"].values() if l["list_id"] in rep["created_lists"]]
    assert len(leads) == 24
    assert all(phones.is_safe_synthetic(l["phone_number"]) and l["comments"].startswith("synthetic solar/") for l in leads)
    assert {l["list_id"] for l in leads} <= set(rep["created_lists"])
    # a second load reuses the lists and (same seed) hits duplicates harmlessly
    rep2 = loader.load(api, "solar", leads=24, seed=7, apply=True)
    assert rep2["leads_skipped_duplicate"] == 24 and rep2["leads_added"] == 0
    assert rep2["created_lists"] == [] and sorted(rep2["existing_lists"]) == sorted(rep["created_lists"])
    assert len([l for l in server.state.db["leads"].values() if l["list_id"] in rep["created_lists"]]) == 24
    # two industries side by side do not collide
    rep3 = loader.load(api, 1, leads=8, apply=True, create_campaign=mk)
    assert not set(rep3["created_lists"]) & set(rep["created_lists"]) and rep3["leads_added"] == 8


def test_load_into_existing_campaign_override(server, api):
    rep = loader.load(api, "medicare_aca", leads=6, apply=True, campaign="TESTCAMP")
    assert rep["leads_added"] == 6 and rep["settings_applied"] is False
    assert api.get_campaign("TESTCAMP").dial_method == "RATIO"          # untouched when overriding the campaign
    assert all(server.state.db["lists"][i]["campaign_id"] == "TESTCAMP" for i in rep["created_lists"])


def test_unload_removes_only_the_slot(server, api):
    loader.load(api, "solar", leads=10, apply=True, create_campaign=loader.mock_campaign_factory(server.state.db))
    assert loader.unload(api, "solar")["applied"] is False and api.list_info("3032", counts=False)
    rep = loader.unload(api, "solar", apply=True)
    assert sorted(rep["deleted"]) == ["3032", "3033", "3034", "3035"]
    assert "ISOLAR" in server.state.db["campaigns"]
    assert not [l for l in server.state.db["leads"].values() if l["list_id"].startswith("303")]


def test_refuses_remote_and_unsafe_numbers(server, api, monkeypatch):
    api.base_url = "http://dialer.example.net"
    with pytest.raises(loader.LoadError, match="non-local"):
        loader.load(api, "solar", leads=1, apply=True)
    api.base_url = server.url
    import vicikit.industries.leadgen as lg
    real = lg.LeadGenerator.rows

    def bad(self, n, **kw):
        for r in real(self, n, **kw):
            yield dict(r, phone_number="3122125550")          # a dialable-looking number
            return
    monkeypatch.setattr(lg.LeadGenerator, "rows", bad)
    with pytest.raises(loader.LoadError, match="non-synthetic"):
        loader.load(api, "solar", leads=1, apply=True, create_campaign=loader.mock_campaign_factory(server.state.db))


def test_cli_dry_run_and_slots(tmp_path):
    from click.testing import CliRunner
    from vicikit.modules.industries import cli
    r = CliRunner().invoke(cli(), ["slots"])
    assert r.exit_code == 0 and "ISOLAR" in r.output and "3032" in r.output
    r = CliRunner().invoke(cli(), ["load", "3", "--leads", "4"], obj=None)
    assert r.exit_code == 0 and json.loads(r.output)["applied"] is False


def test_mcp_plan_and_slots_tools():
    from vicikit.modules import industries as m
    tools = {t.name: t for t in m.tools(None)}
    assert tools["load_plan"].fn(None, "solar")["campaign_id"] == "ISOLAR"
    assert len(tools["slots"].fn(None)) == len(registry.presets())


@pytest.fixture
def dash(server, tmp_path):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    from vicikit.platform import PlatformContext
    seed_demo(server.state.db)
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"industries": {}})
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path), env=ENV,
                     testing=True, platform=ctx)
    c = app.test_client()
    login(c)
    return c


def test_presets_pages(dash):
    r = dash.get("/m/industries/")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "Industry presets" in html and "Residential solar" in html and "ISOLAR" in html
    for name in registry.presets():
        d = dash.get(f"/m/industries/{name}")
        assert d.status_code == 200, name
        assert "Synthetic leads" in d.get_data(as_text=True) and "vici industries load" in d.get_data(as_text=True)
    assert dash.get("/m/industries/nope").status_code == 404
    assert dash.get("/m/industries/solar?n=3").status_code == 200


def test_list_names_fit_vicidial_limit():
    from vicikit.industries import loader, registry
    for p in registry.presets().values():
        for item in loader.plan(p)["lists"]:
            assert 2 <= len(item["name"]) <= loader.LIST_NAME_MAX, item
            assert "(" not in item["name"]
