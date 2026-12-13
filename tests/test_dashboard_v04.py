"""v0.4 dashboard: unified nav + campaign switcher, analytics pages, users/teams flows, balancer preview, scoping."""
from __future__ import annotations

import io
import json
import re

import pytest

pytest.importorskip("flask")

from vicikit.dashboard.demo import build_demo

pytestmark = pytest.mark.dashboard

ENV = {"VICI_DASH_DEMO_ADMIN_PASS": "admin-pw-test", "VICI_DASH_DEMO_VIEWER_PASS": "viewer-pw-test",
       "VICI_DASH_DEMO_SALES_PASS": "sales-pw-test", "VICI_DASH_SECRET": "test-secret"}
PW = {"demo-admin": ENV["VICI_DASH_DEMO_ADMIN_PASS"], "demo-viewer": ENV["VICI_DASH_DEMO_VIEWER_PASS"],
      "demo-sales": ENV["VICI_DASH_DEMO_SALES_PASS"]}


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    app, mock, _ = build_demo(state_dir=str(tmp_path_factory.mktemp("demo")), env=ENV, seed_history=False)
    app.config["TESTING"] = True
    yield app, mock
    mock.__exit__(None, None, None)


def _tok(c, url):
    m = re.search(r'name="csrf_token" value="([^"]+)"', c.get(url).get_data(as_text=True))
    assert m, url
    return m.group(1)


def client(app, user):
    c = app.test_client()
    r = c.post("/login", data={"csrf_token": _tok(c, "/login"), "username": user, "password": PW[user], "next": "/"})
    assert r.status_code == 302
    c.tok = _tok(c, "/")
    return c


def go(c, url, data, files=None, typed=""):
    """preview -> plan page -> apply; returns (apply response, plan page html)."""
    payload = {"csrf_token": c.tok, **data}
    if files:
        payload.update(files)
    r = c.post(url, data=payload, content_type="multipart/form-data" if files else None)
    assert r.status_code == 302, r.get_data(as_text=True)[:1500]
    plan_url = r.headers["Location"]
    page = c.get(plan_url).get_data(as_text=True)
    resp = c.post(plan_url + "/apply", data={"csrf_token": c.tok, "confirm": "yes", "typed_confirm": typed})
    return resp, page, plan_url


PAGES = ["/analytics/lists", "/analytics/agents", "/analytics/heatmap", "/analytics/trends", "/balancer",
         "/users", "/teams", "/audit", "/", "/settings", "/strategy", "/jobs"]


@pytest.mark.parametrize("user", ["demo-admin", "demo-viewer", "demo-sales"])
def test_all_pages_render_for_every_role(demo, user):
    c = client(demo[0], user)
    for url in PAGES:
        r = c.get(url)
        assert r.status_code == 200, (url, r.get_data(as_text=True)[:400])
        html = r.get_data(as_text=True)
        assert "<script>" not in html and " style=" not in html
        for section in ("Operate", "Analytics", "People", "Audit"):
            assert section in html


def test_analytics_content(demo):
    c = client(demo[0], "demo-admin")
    lists = c.get("/analytics/lists").get_data(as_text=True)
    for needle in ("5001", "6002", "Contact", "Penetration", "Dialable left"):
        assert needle in lists, needle
    heat = c.get("/analytics/heatmap?metric=contact_rate").get_data(as_text=True)
    assert re.search(r'class="[^"]*\bh[0-9]\b', heat)
    trends = c.get("/analytics/trends").get_data(as_text=True)
    assert "<svg" in trends
    agents = c.get("/analytics/agents").get_data(as_text=True)
    assert "sim01" in agents and "TEAM_A" in agents
    csv = c.get("/analytics/export/lists.csv")
    assert csv.status_code == 200 and csv.mimetype == "text/csv" and csv.get_data(as_text=True).startswith("campaign_id,list_id")
    rows = demo[0].extensions["vicikit"]["audit"].read(limit=50, action="export")
    assert rows and rows[0]["user"] == "demo-admin"


def test_scoped_user_sees_only_their_campaign_and_teams(demo):
    c = client(demo[0], "demo-sales")
    lists = c.get("/analytics/lists").get_data(as_text=True)
    assert "5001" in lists and "6001" not in lists
    users = c.get("/users").get_data(as_text=True)
    assert "sim01" in users and "sim09" not in users          # sim09 is TEAM_R
    assert c.get("/users/sim09").status_code == 404
    assert c.get("/teams/TEAM_R").status_code == 404
    assert c.get("/analytics/lists?campaign=SIMRETN").get_data(as_text=True).count("6001") == 0
    html = c.get("/").get_data(as_text=True)
    assert "SIMRETN" not in html and "EVENING" not in html


def test_campaign_switcher(demo):
    c = client(demo[0], "demo-admin")
    r = c.get("/switch?campaign=SIMRETN&next=/analytics/lists")
    assert r.status_code == 302 and r.headers["Location"].endswith("/analytics/lists")
    html = c.get("/analytics/lists").get_data(as_text=True)
    assert "6001" in html and ">5001<" not in html
    c.get("/switch?campaign=&next=/")
    assert "5001" in c.get("/analytics/lists").get_data(as_text=True)
    assert c.get("/switch?next=//evil.example").headers["Location"] == "/"
    s = client(demo[0], "demo-sales")
    s.get("/switch?campaign=SIMRETN")                       # not allowed -> ignored
    assert "6001" not in s.get("/analytics/lists").get_data(as_text=True)


def test_viewer_cannot_change_people(demo):
    c = client(demo[0], "demo-viewer")
    for url, data in [("/users/preview", {"action": "add", "user": "v1", "full_name": "V"}),
                      ("/teams/preview", {"action": "create", "group": "VG", "group_name": "V"}),
                      ("/balancer/preview", {"campaign": "SIMSALES"})]:
        assert c.post(url, data={"csrf_token": c.tok, **data}).status_code == 403


def test_add_user_shows_temp_password_once(demo):
    app, mock = demo
    c = client(app, "demo-admin")
    resp, page, plan_url = go(c, "/users/preview", {"action": "add", "user": "web01", "full_name": "Web One",
                                                    "user_level": "1", "user_group": "TEAM_A"})
    html = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "shown once" in html
    pw = re.search(r'<code class="pw">([^<]+)</code>', html).group(1)
    assert mock.state.db["users"]["web01"]["pass"] == pw
    assert pw not in page                                    # not on the preview
    assert c.get(plan_url).status_code == 404               # plan consumed; cannot be shown again
    path = app.extensions["vicikit"]["audit"].path
    assert pw not in path.read_text()


def test_bulk_csv_and_template(demo):
    app, mock = demo
    c = client(app, "demo-admin")
    t = c.get("/users/template.csv").get_data(as_text=True)
    assert t.startswith("user,full_name")
    data = b"user,full_name,user_level,user_group\nbulk01,Bulk One,1,TEAM_B\nbulk02,Bulk Two,1,TEAM_B\n"
    resp, page, _ = go(c, "/users/preview", {"action": "bulk"}, files={"csv_file": (io.BytesIO(data), "u.csv")})
    html = resp.get_data(as_text=True)
    assert html.count('class="pw"') == 2 and {"bulk01", "bulk02"} <= set(mock.state.db["users"])


def test_delete_requires_typed_phrase(demo):
    app, mock = demo
    c = client(app, "demo-admin")
    go(c, "/users/preview", {"action": "add", "user": "gone01", "full_name": "Gone", "user_level": "1",
                             "user_group": "TEAM_C"})
    resp, page, _ = go(c, "/users/preview", {"action": "delete", "user": "gone01"}, typed="nope")
    assert resp.status_code == 409 and "DELETE 1" in page and "gone01" in mock.state.db["users"]
    resp, _, _ = go(c, "/users/preview", {"action": "delete", "user": "gone01"}, typed="DELETE 1")
    assert resp.status_code == 200 and "gone01" not in mock.state.db["users"]


def test_protected_user_and_scope_refusals(demo):
    c = client(demo[0], "demo-admin")
    r = c.post("/users/preview", data={"csrf_token": c.tok, "action": "deactivate", "user": "6666"})
    assert r.status_code == 422 and "protected" in r.get_data(as_text=True)
    s = client(demo[0], "demo-sales")
    r = s.post("/users/preview", data={"csrf_token": s.tok, "action": "edit", "user": "sim01", "full_name": "x",
                                       "user_level": "1", "user_group": "TEAM_R", "active": "Y"})
    assert r.status_code == 422 and "outside" in r.get_data(as_text=True)


def test_team_flow(demo):
    app, mock = demo
    c = client(app, "demo-admin")
    go(c, "/teams/preview", {"action": "create", "group": "WEBTEAM", "group_name": "Web team", "campaigns": "SIMSALES"})
    assert mock.state.db["user_groups"]["WEBTEAM"]["allowed_campaigns"] == "SIMSALES"
    go(c, "/teams/preview", {"action": "add_members", "group": "WEBTEAM", "add_users": "sim06"})
    assert mock.state.db["users"]["sim06"]["user_group"] == "WEBTEAM"
    page = c.get("/teams/WEBTEAM").get_data(as_text=True)
    assert "sim06" in page
    r = c.post("/teams/preview", data={"csrf_token": c.tok, "action": "delete", "group": "WEBTEAM"})
    assert r.status_code == 422 and "move them first" in r.get_data(as_text=True)
    teams = c.get("/teams").get_data(as_text=True)
    assert "TEAM_A" in teams and "Conv" in teams              # rollups present


def test_balancer_preview_has_explanations(demo):
    c = client(demo[0], "demo-admin")
    page = c.get("/balancer").get_data(as_text=True)
    assert "SIMSALES" in page and "naive" in page.lower()
    r = c.post("/balancer/preview", data={"csrf_token": c.tok, "campaign": "SIMSALES"})
    if r.status_code == 422:                                   # all recommendations already match current state
        assert "no change" in r.get_data(as_text=True).lower() or "nothing" in r.get_data(as_text=True).lower()
        return
    assert r.status_code == 302
    html = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Why" in html and "appts/100 dials expected (contact" in html and "rank 1/" in html


def test_agent_trend_page_and_export(demo):
    c = client(demo[0], "demo-admin")
    page = c.get("/analytics/trends?agent=sim01").get_data(as_text=True)
    assert "for agent sim01" in page and "Conversion %" in page and "<polyline" in page
    assert "By day of month" not in page          # list-level patterns are not an agent's
    csv = c.get("/analytics/export/trend.csv?agent=sim01&metric=sales_per_hour").get_data(as_text=True)
    assert csv.startswith("day,value,rolling_7d,rolling_28d,contacts,sales") and csv.count("\n") > 10
    assert "trends?agent=sim01" in c.get("/analytics/agents").get_data(as_text=True)


def test_agent_trend_is_scoped_to_the_callers_teams(demo):
    c = client(demo[0], "demo-sales")             # sim09 is TEAM_R, outside this login's scope
    csv = c.get("/analytics/export/trend.csv?agent=sim09").get_data(as_text=True)
    assert csv.strip() == ""


def test_balancer_why_and_predicted_vs_actual(demo):
    c = client(demo[0], "demo-admin")
    page = c.get("/balancer").get_data(as_text=True)
    for needle in ("Why, and how sure", "Likely range", "Predicted vs actual", "List (all weeks)", "Appts/100 dials"):
        assert needle in page, needle
    scoped = client(demo[0], "demo-sales").get("/balancer").get_data(as_text=True)
    assert "Predicted vs actual" in scoped and "6001" not in scoped


def test_value_objective_uses_and_names_the_balancers_main_target(demo, monkeypatch):
    svc = demo[0].extensions["vicikit"]["service"]
    monkeypatch.setattr(svc, "balancer_cfg", {**svc.balancer_cfg, "objective": "value",
                                              "value": {"appt": 0.0, "sale": 1.0}})
    page = client(demo[0], "demo-admin").get("/balancer?campaign=SIMSALES").get_data(as_text=True)
    weeks = svc.models.backtest_for(svc.models.index()["active"])["weeks"]
    cells = [w["sale"]["by_list"]["SIMSALES|5001"] for w in weeks]
    sales = 100 * sum(x["actual"] for x in cells) / sum(x["dials"] for x in cells)
    row = re.search(r'<tr><td><b>5001</b></td><td class="num">[\d,]+</td><td class="num">[\d.]+</td>'
                    r'<td class="num">([\d.]+)</td>', page)
    assert row and row.group(1) == f"{sales:.2f}"
    assert "Sales per 100 dials" in page and "Conversions" not in page
    assert "sales only, not the weighted score" in page
    assert "Weighted value/100 dials" in page


def test_trend_says_what_it_ignores_and_what_a_day_is(demo):
    c = client(demo[0], "demo-admin")
    agent = c.get("/analytics/trends?agent=sim01&list=5001").get_data(as_text=True)
    assert re.search(r'<select name="list"[^>]*\bdisabled\b', agent) and "not used for an agent" in agent
    lists = c.get("/analytics/trends").get_data(as_text=True)
    assert not re.search(r'<select name="list"[^>]*\bdisabled\b', lists)
    for page in (agent, lists):
        assert "days with data" in page and "7-day" not in page
