"""Per-campaign profiles: guardrails per campaign (drop ceiling only tighter), objective per campaign,
login routing from the profile, RBAC-scoped listing (core, CLI, MCP)."""
from __future__ import annotations

import json

import pytest

from vicikit.config import load_config, make_backend
from vicikit.core import Actor, AdminService, AuditLog, GuardrailViolation
from vicikit.core.profiles import Profiles
from vicikit.core.service import Change
from vicikit.dashboard.demo import DEMO_DASHBOARD, DemoBackend, seed_demo
from vicikit.dashboard.settings import load_settings
from vicikit.errors import ConfigError
from vicikit.mock.server import DEMO_PASS, DEMO_USER

pytestmark = pytest.mark.admin
ADMIN = Actor("boss", role="admin", kind="cli")
SALES = Actor("sales-admin", role="admin", kind="web", campaigns=["SIMSALES"], user_groups=["TEAM_A"])

PROFILES = {"SIMSALES": {"objective": "sale", "guardrails": {"max_dial_level": 2.0, "max_drop_pct": 9.0},
                         "balancer": {"max_active_lists": 2}},
            "SIMRETN": {"objective": "contact", "guardrails": {"max_drop_pct": 1.5, "protected_lists": ["4999"]}}}


def test_profile_merge_rules():
    p = Profiles(PROFILES)
    base = {"max_drop_pct": 3.0, "max_dial_level": 3.0, "protected_lists": ["1"]}
    g = p.guardrails("SIMSALES", base)
    assert g["max_dial_level"] == 2.0 and g["max_drop_pct"] == 3.0          # can't loosen the 3% ceiling
    g = p.guardrails("SIMRETN", base)
    assert g["max_drop_pct"] == 1.5 and g["protected_lists"] == ["1", "4999"]
    assert p.guardrails("OTHER", base) is base
    b = p.balancer("SIMSALES", {"objective": "appointment", "max_active_lists": 3, "dial_level": {"x": 1}})
    assert b["objective"] == "sale" and b["max_active_lists"] == 2 and b["dial_level"] == {"x": 1}
    with pytest.raises(ConfigError, match="unknown key"):
        Profiles({"X": {"max_dial": 3}})


@pytest.fixture
def svc(server, tmp_path):
    seed_demo(server.state.db)
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    s.cache_seconds = 0
    b = DemoBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest", mock=server)
    svc = AdminService(b, s, audit=AuditLog(tmp_path / "audit.jsonl"), list_ids=s.lists)
    svc.profiles = Profiles(PROFILES)
    return svc


def test_per_campaign_dial_cap_enforced(svc):
    with pytest.raises(GuardrailViolation, match="allowed range 0-2"):
        svc.apply(svc.make_plan(ADMIN, "t", [Change("campaign", "SIMSALES", "auto_dial_level", None, 2.6)]))
    svc.apply(svc.make_plan(ADMIN, "t", [Change("campaign", "SIMSALES", "auto_dial_level", None, 1.8)]))
    svc.apply(svc.make_plan(ADMIN, "t", [Change("campaign", "SIMRETN", "auto_dial_level", None, 2.6)]))   # global cap 3.0


def test_profiles_are_scoped(svc):
    assert set(svc.campaign_profiles(ADMIN)) == {"SIMSALES", "SIMRETN"}
    mine = svc.campaign_profiles(SALES)
    assert set(mine) == {"SIMSALES"}
    assert mine["SIMSALES"]["effective"] == {"max_drop_pct": 3.0, "max_dial_level": 2.0, "objective": "sale"}


def test_profile_login_routes_campaign(tmp_path, monkeypatch):
    monkeypatch.setenv("U1", "a"); monkeypatch.setenv("P1", "b")
    monkeypatch.setenv("U2", "c"); monkeypatch.setenv("P2", "d")
    (tmp_path / "c.yaml").write_text("""
client: t
server: {base_url: "http://127.0.0.1:9"}
logins:
  - {name: main, user_env: U1, pass_env: P1, campaigns: ["*", "SIMRETN"]}
  - {name: retention, user_env: U2, pass_env: P2, campaigns: [OTHER]}
campaigns:
  SIMRETN: {login: retention, objective: contact}
""")
    be = make_backend(load_config(str(tmp_path / "c.yaml")))
    assert be.mgr.for_campaign("SIMRETN").name == "retention"
    assert be.mgr.for_campaign("SIMSALES").name == "main"
    (tmp_path / "d.yaml").write_text((tmp_path / "c.yaml").read_text().replace("login: retention", "login: nope"))
    with pytest.raises(ConfigError, match="no login named"):
        make_backend(load_config(str(tmp_path / "d.yaml")))


def test_mcp_tool_lists_scoped_profiles(svc):
    from vicikit.mcp_server import McpClient, McpGateway
    c = McpClient("ro", role="viewer", campaigns=["SIMRETN"])
    gw = McpGateway(svc, {"ro": c})
    out = gw.campaign_profiles(c)
    assert set(out) == {"SIMRETN"} and out["SIMRETN"]["effective"]["max_drop_pct"] == 1.5
