"""Report builder: dimensions (incl. list type), metrics, compare, drill-down, saved views, scope, export, speed."""
from __future__ import annotations

import io
import json
import re
from datetime import datetime, timedelta

import pytest

from vicikit.analytics.reports import ListTypes, SavedViews, drill, run, validate
from vicikit.analytics.store import AnalyticsStore
from vicikit.analytics.synthetic import Generator

pytestmark = pytest.mark.analytics
AS_OF = datetime(2026, 11, 29)
LT = ListTypes({"Web": ["5004"]}, [{"match": "(?i)aged|lapsed", "type": "Aged"}])


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    s = AnalyticsStore(str(tmp_path_factory.mktemp("r") / "a.sqlite"))
    g = Generator(seed=9)
    l, a = g.hourly(AS_OF - timedelta(days=70), AS_OF)
    s.ingest_hourly(l, a)
    s.snapshot_inventory(g.inventory())
    return s


def test_totals_match_store(store):
    r = run(store, {"by": ["campaign"], "metrics": ["dials", "appts", "sales"], "since": "2026-11-01",
                    "until": "2026-11-28"})
    raw = store.query("SELECT SUM(dials) d, SUM(appts) a, SUM(sales) s FROM list_daily WHERE day BETWEEN "
                      "'2026-11-01' AND '2026-11-28'")[0]
    assert sum(x["dials"] for x in r["rows"]) == raw["d"] == r["totals"]["dials"]
    assert sum(x["appts"] for x in r["rows"]) == raw["a"] and r["totals"]["sales"] == raw["s"]


def test_list_types_from_ids_and_rules(store):
    r = run(store, {"by": ["list_type"], "metrics": ["dials"], "since": "2026-11-01", "until": "2026-11-28"}, LT)
    types = {x["list_type"] for x in r["rows"]}
    assert {"Web", "Aged", "unclassified"} <= types
    aged = run(store, {"by": ["list"], "metrics": ["dials"], "filters": {"list_type": ["Aged"]},
                       "since": "2026-11-01", "until": "2026-11-28"}, LT)
    assert {x["list"] for x in aged["rows"]} == {"5003", "6002"}


@pytest.mark.parametrize("dim", ["hour", "dow", "dom", "day", "week", "month"])
def test_time_dimensions_add_up(store, dim):
    r = run(store, {"by": [dim], "metrics": ["dials"], "since": "2026-10-01", "until": "2026-11-28"})
    t = run(store, {"by": ["campaign"], "metrics": ["dials"], "since": "2026-10-01", "until": "2026-11-28"})
    assert sum(x["dials"] for x in r["rows"]) == sum(x["dials"] for x in t["rows"])


def test_hour_filter_uses_hourly_table(store):
    r = run(store, {"by": ["list"], "metrics": ["dials", "contact_rate"], "filters": {"hour": [18, 19]},
                    "since": "2026-11-01", "until": "2026-11-28"})
    h = store.query("SELECT SUM(dials) d FROM list_hourly WHERE hod IN (18, 19) AND day BETWEEN '2026-11-01' AND "
                    "'2026-11-28'")[0]["d"]
    assert r["totals"]["dials"] == h


def test_compare_previous_period(store):
    r = run(store, {"by": ["list"], "metrics": ["dials", "contact_rate"], "since": "2026-11-15", "until": "2026-11-28",
                    "compare": "previous"})
    assert r["compare_range"] == {"since": "2026-11-01", "until": "2026-11-14"}
    row = r["rows"][0]
    assert row["dials_delta"] == row["dials"] - row["dials_prev"]
    assert r["totals_prev"]["dials"] > 0


def test_agent_reports_and_team_filter(store):
    r = run(store, {"level": "agent", "by": ["team"], "since": "2026-11-01", "until": "2026-11-28"})
    assert {x["team"] for x in r["rows"]} == {"TEAM_A", "TEAM_B", "TEAM_C", "TEAM_R"}
    assert all(0 <= x["utilization"] <= 100 for x in r["rows"])
    a = run(store, {"level": "agent", "by": ["agent"], "filters": {"team": ["TEAM_R"]},
                    "metrics": ["appts", "appt_rate"], "sort": "-appt_rate", "since": "2026-11-01", "until": "2026-11-28"})
    rates = [x["appt_rate"] for x in a["rows"]]
    assert rates == sorted(rates, reverse=True) and len(rates) == 4


def test_drill_down_path(store):
    s = {"by": ["campaign"], "metrics": ["dials"], "since": "2026-11-01", "until": "2026-11-28"}
    r = run(store, s, LT)
    assert r["drill_next"] == "list_type"
    d1 = drill(r["spec"], r["rows"][0])
    assert d1["by"] == ["list_type"] and d1["filters"]["campaign"] == [r["rows"][0]["campaign"]]
    r2 = run(store, d1, LT)
    d2 = drill(r2["spec"], r2["rows"][0])
    assert d2["by"] == ["list"] and "list_type" in d2["filters"]
    d3 = drill(run(store, d2, LT)["spec"], run(store, d2, LT)["rows"][0])
    assert d3["by"] == ["hour"]
    assert run(store, d3, LT)["drill_next"] is None


def test_validation():
    with pytest.raises(ValueError, match="dimension"):
        validate({"by": ["agent"]})                         # agent dims are not on list reports
    with pytest.raises(ValueError, match="metric"):
        validate({"by": ["list"], "metrics": ["utilization"]})
    with pytest.raises(ValueError, match="filter"):
        validate({"filters": {"phone": ["1"]}})


def test_saved_views_private_and_shared(tmp_path):
    v = SavedViews(str(tmp_path / "v.json"))
    v.save("Mine", {"by": ["list"]}, "alice")
    v.save("Team view", {"by": ["list_type", "hour"]}, "alice", shared=True)
    assert {x["name"] for x in v.list("alice")} == {"Mine", "Team view"}
    assert {x["name"] for x in v.list("bob")} == {"Team view"}
    assert v.get("Mine", "bob") is None
    with pytest.raises(PermissionError):
        v.save("Team view", {"by": ["list"]}, "bob")
    with pytest.raises(PermissionError):
        v.delete("Team view", "bob")
    with pytest.raises(ValueError):
        v.save("<script>", {"by": ["list"]}, "alice")
    assert v.delete("Mine", "alice") and not v.get("Mine", "alice")


def test_speed_on_a_year_of_hourly_rows(tmp_path):
    s = AnalyticsStore(str(tmp_path / "big.sqlite"))
    l, a = Generator(seed=1).hourly(AS_OF - timedelta(days=365), AS_OF)
    s.ingest_hourly(l, a)
    r = run(s, {"by": ["list", "hour"], "metrics": ["dials", "contact_rate", "appt_per_dial"], "compare": "previous",
                "since": "2026-06-01", "until": "2026-11-28"})
    assert r["rows"] and r["ms"] < 2000


# ------------------------------------------------- through the core + web + MCP
def test_scope_is_forced(server, tmp_path):
    from vicikit.core import Actor, AdminService, AuditLog
    from vicikit.dashboard.demo import DEMO_DASHBOARD, DemoBackend, seed_analytics_demo, seed_demo
    from vicikit.dashboard.settings import load_settings
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    seed_analytics_demo(server.state.db)
    st = AnalyticsStore(str(tmp_path / "a.sqlite"))
    l, a = Generator(seed=2).hourly(AS_OF - timedelta(days=20), AS_OF)
    st.ingest_hourly(l, a)
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    svc = AdminService(DemoBackend(server.url, DEMO_USER, DEMO_PASS, mock=server), s,
                       audit=AuditLog(tmp_path / "audit.jsonl"), analytics=st)
    sales = Actor("s", role="viewer", campaigns=["SIMSALES"], user_groups=["TEAM_A"])
    r = svc.report(sales, {"by": ["campaign"], "filters": {"campaign": ["SIMRETN", "SIMSALES"]}})
    assert {x["campaign"] for x in r["rows"]} == {"SIMSALES"}
    r = svc.report(sales, {"by": ["campaign"], "filters": {"campaign": ["SIMRETN"]}})
    assert r["rows"] == []
    t = svc.report(sales, {"level": "agent", "by": ["team"]})
    assert {x["team"] for x in t["rows"]} == {"TEAM_A"}


def test_web_report_builder(tmp_path):
    from test_dashboard_v04 import ENV, client
    from vicikit.dashboard.demo import build_demo
    app, mock, _ = build_demo(state_dir=str(tmp_path), env=ENV, seed_history=False)
    try:
        c = client(app, "demo-admin")
        html = c.get("/reports?level=list&by=list_type&compare=previous").get_data(as_text=True)
        assert "Aged" in html and "Web leads" in html and "by list ›" in html and "was " in html
        link = re.search(r'href="(/reports\?[^"]*f_list_type=Aged[^"]*)"', html).group(1).replace("&amp;", "&")
        drilled = c.get(link).get_data(as_text=True)
        assert "5003" in drilled and "5001" not in drilled
        r = c.post("/reports/views", data={"csrf_token": c.tok, "name": "Aged by hour", "level": "list",
                                           "by": "list_type,hour", "metrics": "dials,contact_rate", "shared": "1"})
        assert r.status_code == 302
        s = client(app, "demo-sales")
        page = s.get("/reports").get_data(as_text=True)
        assert "Aged by hour" in page                         # shared view visible
        v = s.get("/reports?view=Aged by hour").get_data(as_text=True)
        assert "SIMRETN" not in v                             # but still scoped to SIMSALES
        pq = c.get("/reports/export.parquet?level=list&by=list")
        import pyarrow.parquet as papq
        assert papq.read_table(io.BytesIO(pq.data)).num_rows >= 6
        rows = app.extensions["vicikit"]["audit"].read(limit=20)
        assert any(x.get("action") == "view_saved" for x in rows) and any(x.get("kind") == "report.parquet"
                                                                         for x in rows)
    finally:
        mock.__exit__(None, None, None)
