"""v0.4 core admin service: users & teams (preview/confirm/audit, temp passwords, typed delete), guardrails
(last admin, protected users, levels, drop ceiling), RBAC scope, and per-campaign login routing on the mock."""
from __future__ import annotations

import json

import pytest

from vicikit.api import ApiBackend
from vicikit.config import load_config, make_backend
from vicikit.core import Actor, AdminService, AuditLog, GuardrailViolation
from vicikit.core.service import Change
from vicikit.dashboard.demo import DEMO_DASHBOARD, DemoBackend, seed_analytics_demo, seed_demo
from vicikit.dashboard.settings import load_settings
from vicikit.errors import LoginPermissionError
from vicikit.models import Lead
from vicikit.mock.server import DEMO_PASS, DEMO_USER

pytestmark = pytest.mark.admin

ADMIN = Actor("boss", role="admin", kind="cli")
SALES = Actor("sales-admin", role="admin", kind="web", campaigns=["SIMSALES"], user_groups=["TEAM_A", "TEAM_B"])
VIEWER = Actor("look", role="viewer")


@pytest.fixture
def svc(server, tmp_path):
    seed_demo(server.state.db)
    seed_analytics_demo(server.state.db)
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    s.cache_seconds = 0
    b = DemoBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest", mock=server)
    return AdminService(b, s, audit=AuditLog(tmp_path / "audit.jsonl"), list_ids=s.lists)


def audit(svc):
    return [json.loads(x) for x in svc.audit.path.read_text().splitlines()] if svc.audit.path.exists() else []


def apply(svc, actor, changes, typed=""):
    p = svc.make_plan(actor, "test", changes)
    svc.apply(p, typed_confirm=typed)
    return p


def test_add_user_generates_temp_password_shown_once(svc, server):
    p = apply(svc, ADMIN, [svc.new_user_change("newagent", "New Agent", 1, "TEAM_A")])
    assert p.status == "applied"
    pw = p.secrets["newagent"]
    assert len(pw) >= 10 and server.state.db["users"]["newagent"]["pass"] == pw
    raw = svc.audit.path.read_text()
    assert pw not in raw and '"login"' in raw
    row = [r for r in audit(svc) if r.get("target") == "newagent"][0]
    assert row["actor_kind"] == "cli" and row["login"]


def test_reset_password_and_deactivate(svc, server):
    old = server.state.db["users"]["sim03"]["pass"]
    p = apply(svc, ADMIN, svc.user_changes("sim03", {"reset_password": True}))
    assert server.state.db["users"]["sim03"]["pass"] == p.secrets["sim03"] != old
    assert p.secrets["sim03"] not in svc.audit.path.read_text()
    apply(svc, ADMIN, svc.user_changes("sim03", {"active": "N"}))
    assert server.state.db["users"]["sim03"]["active"] == "N"


def test_delete_needs_typed_confirmation(svc, server):
    p = svc.make_plan(ADMIN, "test", [svc.delete_user_change("sim04")])
    assert p.typed_confirm == "DELETE 1"
    with pytest.raises(GuardrailViolation, match="type 'DELETE 1'"):
        svc.apply(p, typed_confirm="delete")
    assert "sim04" in server.state.db["users"]
    svc.apply(p, typed_confirm="DELETE 1")
    assert "sim04" not in server.state.db["users"]


def test_last_active_admin_cannot_be_removed(svc, server):
    with pytest.raises(GuardrailViolation, match="admin"):
        svc.make_plan(ADMIN, "test", Change("user", "6666", "active", "Y", "N") and
                      [Change("user", "6666", "user_level", 9, 1)])
    svc.settings.guardrails["protected_users"] = []
    with pytest.raises(GuardrailViolation, match="active admin"):
        svc.make_plan(ADMIN, "test", svc.user_changes("6666", {"active": "N"}))


def test_protected_user_refused(svc):
    svc.settings.guardrails["protected_users"] = ["sim01"]
    with pytest.raises(GuardrailViolation, match="protected"):
        svc.make_plan(ADMIN, "test", svc.user_changes("sim01", {"full_name": "X"}))


def test_level_limits(svc):
    svc.settings.guardrails["max_user_level"] = 7
    with pytest.raises(GuardrailViolation, match="1-7"):
        svc.make_plan(ADMIN, "test", svc.user_changes("sim01", {"user_level": 8}))


def test_scope_users(svc):
    assert {u.user_group for u in svc.users(actor=SALES)} <= {"TEAM_A", "TEAM_B"}
    with pytest.raises(GuardrailViolation, match="outside"):
        svc.make_plan(SALES, "t", svc.user_changes("sim09", {"full_name": "X"}))          # TEAM_R
    with pytest.raises(GuardrailViolation, match="outside"):
        svc.make_plan(SALES, "t", svc.move_user_changes(["sim01"], "TEAM_R"))
    with pytest.raises(GuardrailViolation, match="admin-level"):
        svc.make_plan(SALES, "t", [svc.copy_user_change("clone1", "6666", "Clone")])
    with pytest.raises(GuardrailViolation, match="8\\+"):
        svc.make_plan(SALES, "t", [svc.new_user_change("boss2", "B", 9, "TEAM_A")])
    with pytest.raises(GuardrailViolation, match="viewer|read-only|cannot"):
        svc.make_plan(VIEWER, "t", svc.user_changes("sim01", {"full_name": "X"}))
    p = apply(svc, SALES, svc.move_user_changes(["sim01"], "TEAM_B"))
    assert p.status == "applied"


def test_copy_user_from_template(svc, server):
    p = apply(svc, ADMIN, [svc.copy_user_change("sim99", "sim02", "Copy Of Two")])
    u = server.state.db["users"]["sim99"]
    assert p.status == "applied" and u["user_group"] == server.state.db["users"]["sim02"]["user_group"] and u["pass"] == p.secrets["sim99"]
    with pytest.raises(GuardrailViolation, match="already exists"):
        svc.make_plan(ADMIN, "t", [svc.copy_user_change("sim99", "sim02", "Again")])


def test_bulk_add(svc, server):
    rows = [{"user": "b1", "full_name": "B One", "user_level": "1", "user_group": "TEAM_A"},
            {"user": "b2", "full_name": "B Two", "copy_from": "sim02"}]
    p = apply(svc, ADMIN, svc.bulk_user_changes(rows))
    assert p.status == "applied" and set(p.secrets) == {"b1", "b2"}
    with pytest.raises(GuardrailViolation, match="twice"):
        svc.bulk_user_changes(rows + rows[:1])


def test_teams_create_edit_move_delete(svc, server):
    apply(svc, ADMIN, [svc.new_group_change("NIGHT", "Night shift", ["SIMSALES"])])
    assert server.state.db["user_groups"]["NIGHT"]["allowed_campaigns"] == "SIMSALES"
    apply(svc, ADMIN, svc.group_changes("NIGHT", allowed_campaigns=["SIMSALES", "SIMRETN"], group_name="Nights"))
    g = server.state.db["user_groups"]["NIGHT"]
    assert sorted(g["allowed_campaigns"].split()) == ["SIMRETN", "SIMSALES"] and g["group_name"] == "Nights"
    apply(svc, ADMIN, svc.move_user_changes(["sim05"], "NIGHT"))
    with pytest.raises(GuardrailViolation, match="move them first"):
        svc.delete_group_change("NIGHT")
    apply(svc, ADMIN, svc.move_user_changes(["sim05"], "TEAM_B"))
    p = svc.make_plan(ADMIN, "t", [svc.delete_group_change("NIGHT")])
    svc.apply(p, typed_confirm=p.typed_confirm)
    assert "NIGHT" not in server.state.db["user_groups"]


def test_team_guardrails_and_scope(svc):
    with pytest.raises(GuardrailViolation, match="do-not-touch"):
        svc.make_plan(ADMIN, "t", [svc.new_group_change("QAG", "QA", ["QA_HOLD"])])
    with pytest.raises(GuardrailViolation, match="may not grant campaign SIMRETN"):
        svc.make_plan(SALES, "t", svc.group_changes("TEAM_A", allowed_campaigns=["SIMSALES", "SIMRETN"]))
    with pytest.raises(GuardrailViolation, match="outside"):
        svc.make_plan(SALES, "t", svc.group_changes("TEAM_R", group_name="mine now"))
    svc.settings.guardrails["protected_user_groups"] = ["TEAM_C"]
    with pytest.raises(GuardrailViolation, match="protected"):
        svc.make_plan(ADMIN, "t", svc.group_changes("TEAM_C", group_name="x"))


def test_campaign_scope_and_drop_ceiling(svc):
    snap = svc.snapshot(force=True)
    with pytest.raises(GuardrailViolation, match="outside"):
        svc.make_plan(SALES, "t", svc.campaign_changes(snap, "SIMRETN", {"auto_dial_level": 1.5}))

    class Drops:
        def campaign_drop_pct(self, cid, days=30):
            return 3.4 if cid == "SIMSALES" else 1.0
    svc.analytics = Drops()
    snap = svc.snapshot(force=True)
    assert snap.drop_pct["SIMSALES"] == 3.4
    with pytest.raises(GuardrailViolation, match="drop"):
        svc.make_plan(ADMIN, "t", svc.campaign_changes(snap, "SIMSALES", {"auto_dial_level": 3.0}))
    p = svc.make_plan(ADMIN, "t", svc.campaign_changes(snap, "SIMSALES", {"auto_dial_level": 2.0}))   # down is fine
    assert p.changes[0].after == 2.0
    p2 = svc.make_plan(ADMIN, "t", svc.campaign_changes(snap, "SIMRETN", {"auto_dial_level": 2.5}))
    assert p2.changes


def test_scoped_snapshot_hides_other_campaigns(svc):
    snap = svc.snapshot(actor=SALES)
    assert {c.campaign_id for c in snap.campaigns} == {"SIMSALES"}
    assert {l.campaign_id for l in snap.lists} <= {"SIMSALES"}


def test_dnc_scrub_and_changes(svc):
    r = svc.dnc_scrub(ADMIN, ["(312) 555-0101", "13125550101", "12", "3125550102"])
    assert r["checked"] == 2 and r["invalid"] == ["12"] and r["duplicates"] == ["3125550101"]
    assert r["dnc_checked"] is False
    svc.dnc_lookup = lambda phones, camp: {"system": ["3125550102"], "campaign": []}
    r = svc.dnc_scrub(ADMIN, ["3125550101", "3125550102"])
    assert r["clean"] == ["3125550101"] and r["on_system_dnc"] == ["3125550102"]
    with pytest.raises(GuardrailViolation, match="outside"):
        svc.make_plan(SALES, "t", svc.dnc_changes(["3125550103"]))           # system DNC needs full scope
    p = apply(svc, ADMIN, svc.dnc_changes(["3125550103"]))
    assert p.status == "applied"


# ---------------------------------------------------------- per-campaign logins
def _routed_cfg(tmp_path, url, logins):
    import yaml
    p = tmp_path / "routed.yaml"
    p.write_text(yaml.safe_dump({"client": "r", "server": {"base_url": url}, "backend": "api",
                                 "credentials": {"user_env": "R_MAIN_U", "pass_env": "R_MAIN_P"},
                                 "defaults": {"state_dir": str(tmp_path / "state")}, "logins": logins}))
    return load_config(p)


@pytest.fixture
def routed_env(server, monkeypatch):
    seed_demo(server.state.db)
    db = server.state.db
    db["user_groups"]["EASTG"] = {"user_group": "EASTG", "group_name": "East", "allowed_campaigns": "TESTCAMP"}
    db["user_groups"]["EVEG"] = {"user_group": "EVEG", "group_name": "Evening", "allowed_campaigns": "EVENING"}
    db["users"]["east1"] = {"user": "east1", "pass": "eastpw", "full_name": "East API", "user_group": "EASTG",
                            "user_level": "8", "active": "Y", "email": "", "phone_login": ""}
    db["users"]["eve1"] = {"user": "eve1", "pass": "evepw", "full_name": "Eve API", "user_group": "EVEG",
                           "user_level": "8", "active": "Y", "email": "", "phone_login": ""}
    for k, v in {"R_MAIN_U": DEMO_USER, "R_MAIN_P": DEMO_PASS, "R_EAST_U": "east1", "R_EAST_P": "eastpw",
                 "R_EVE_U": "eve1", "R_EVE_P": "evepw"}.items():
        monkeypatch.setenv(k, v)
    return server


EAST = {"name": "east", "user_env": "R_EAST_U", "pass_env": "R_EAST_P", "campaigns": ["TESTCAMP"]}
EVE = {"name": "eve", "user_env": "R_EVE_U", "pass_env": "R_EVE_P", "campaigns": ["EVENING"]}
MAIN = {"name": "main", "user_env": "R_MAIN_U", "pass_env": "R_MAIN_P", "campaigns": ["*"]}


def test_routing_picks_login_per_campaign(routed_env, tmp_path):
    b = make_backend(_routed_cfg(tmp_path, routed_env.url, [MAIN, EAST, EVE]))
    camps = {c.campaign_id: c.extra.get("login") for c in b.campaigns()}
    assert camps["TESTCAMP"] == "east" and camps["EVENING"] == "eve" and camps["QA_HOLD"] == "main"
    b.update_campaign("TESTCAMP", auto_dial_level="1.5")
    assert b.last_login == "east"
    b.update_campaign("EVENING", auto_dial_level="1.5")
    assert b.last_login == "eve"
    b.set_list_active("201", False)                      # EVENING list -> eve login
    assert b.last_login == "eve" and routed_env.state.db["lists"]["201"]["active"] == "N"
    sessions = {name for name, _ in b.mgr.open_sessions()}
    assert {"east", "eve"} <= sessions


def test_login_isolation_on_the_server(routed_env, tmp_path):
    b = make_backend(_routed_cfg(tmp_path, routed_env.url, [MAIN, EAST, EVE]))
    east = b.mgr.backend(b.mgr.get("east"))
    assert {c.campaign_id for c in east.campaigns()} == {"TESTCAMP"}      # VICIdial itself hides the rest
    assert b.mgr.backend(b.mgr.get("east")) is east                        # pooled, not re-created
    assert b.mgr.backend(b.mgr.get("eve")) is not east                     # no cross-campaign reuse


def test_uncovered_campaign_is_refused(routed_env, tmp_path):
    b = make_backend(_routed_cfg(tmp_path, routed_env.url, [EAST]))
    with pytest.raises(LoginPermissionError, match="no admin login"):
        b.update_campaign("EVENING", auto_dial_level="1.5")
    before = len(routed_env.state.db["leads"])
    with pytest.raises(LoginPermissionError):
        b.add_lead(Lead(phone_number="3125550111", list_id="201"))         # VICIdial would accept this one
    assert len(routed_env.state.db["leads"]) == before


def test_login_lacking_permission_gets_clear_error(routed_env, tmp_path):
    wrong = dict(EAST, campaigns=["TESTCAMP", "EVENING"])                 # config claims more than the group allows
    b = make_backend(_routed_cfg(tmp_path, routed_env.url, [wrong]))
    with pytest.raises(LoginPermissionError) as e:
        b.update_campaign("EVENING", auto_dial_level="1.5")
    assert e.value.login == "east" and "EVENING" in str(e.value)


def test_audit_records_acting_login(routed_env, tmp_path):
    b = make_backend(_routed_cfg(tmp_path, routed_env.url, [MAIN, EAST, EVE]))
    s = load_settings({"users": [{"user": "a", "role": "admin", "pass_env": "X"}], "lists": ["101", "201"]})
    s.cache_seconds = 0
    svc = AdminService(b, s, audit=AuditLog(tmp_path / "audit.jsonl"), list_ids=s.lists)
    snap = svc.snapshot(force=True)
    p = svc.make_plan(ADMIN, "t", svc.campaign_changes(snap, "EVENING", {"auto_dial_level": 2.0}) +
                      svc.campaign_changes(snap, "TESTCAMP", {"auto_dial_level": 2.0}))
    svc.apply(p)
    rows = {r["target"]: r["login"] for r in audit(svc) if r.get("action") == "change"}
    assert rows == {"EVENING": "eve", "TESTCAMP": "east"}
