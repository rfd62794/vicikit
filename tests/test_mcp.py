"""v0.4 MCP server: read-only default, per-client scope, preview -> confirm_token flow, typed deletes,
temp passwords kept off the wire, audit actor, bearer auth, and the real MCP protocol (in-process + HTTP)."""
from __future__ import annotations

import asyncio
import json
import socket
import threading
import time

import pytest

pytest.importorskip("mcp")

from mcp import Client

from owner_only import assert_owner_only
from vicikit.core import AdminService, AuditLog
from vicikit.dashboard.demo import DEMO_DASHBOARD, DemoBackend, seed_analytics_demo, seed_demo
from vicikit.dashboard.settings import load_settings
from vicikit.errors import ConfigError, PrivateFileError
from vicikit.mcp_server import BearerAuth, McpClient, McpGateway, build_mcp, parse_clients
from vicikit.mock.server import DEMO_PASS, DEMO_USER

pytestmark = pytest.mark.mcp

TOKENS = {"T_DESK": "desk-token-0123456789abcdef", "T_SALES": "sales-token-0123456789abcdef",
          "T_VIEW": "view-token-0123456789abcdef", "T_SHORT": "short"}
CLIENTS = parse_clients({"clients": [
    {"name": "desk", "token_env": "T_DESK", "role": "admin", "allow_writes": True},
    {"name": "sales", "token_env": "T_SALES", "role": "admin", "allow_writes": True,
     "campaigns": ["SIMSALES"], "user_groups": ["TEAM_A", "TEAM_B"]},
    {"name": "analyst", "token_env": "T_VIEW", "role": "viewer"},
    {"name": "weak", "token_env": "T_SHORT", "role": "admin", "allow_writes": True}]})


def make_gw(server, tmp_path, allow_writes=True):
    seed_demo(server.state.db)
    seed_analytics_demo(server.state.db)
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    s.cache_seconds = 0
    svc = AdminService(DemoBackend(server.url, DEMO_USER, DEMO_PASS, mock=server), s,
                       audit=AuditLog(tmp_path / "audit.jsonl"), list_ids=s.lists)
    return McpGateway(svc, CLIENTS, allow_writes=allow_writes, env=TOKENS, state_dir=str(tmp_path))


@pytest.fixture
def gw(server, tmp_path):
    return make_gw(server, tmp_path)


def audit(gw):
    return [json.loads(x) for x in gw.svc.audit.path.read_text().splitlines()]


def test_inline_token_rejected_in_config():
    with pytest.raises(ConfigError, match="token_env"):
        parse_clients({"clients": [{"name": "x", "token": "abc"}]})


def test_token_lookup(gw):
    assert gw.client_for_token("Bearer " + TOKENS["T_DESK"]).name == "desk"
    assert gw.client_for_token(TOKENS["T_SALES"]).name == "sales"
    assert gw.client_for_token("Bearer wrong-token-0123456789") is None
    assert gw.client_for_token("short") is None             # tokens under 16 chars never authenticate
    assert gw.client_for_token("") is None


def test_read_only_by_default(server, tmp_path):
    gw = make_gw(server, tmp_path, allow_writes=False)
    with pytest.raises(PermissionError, match="read-only"):
        gw.propose_campaign_settings(CLIENTS["desk"], "SIMSALES", auto_dial_level=2.0)
    assert gw.live_status(CLIENTS["desk"])["campaigns"]


def test_viewer_client_cannot_write(gw):
    with pytest.raises(PermissionError, match="read-only"):
        gw.propose_user_add(CLIENTS["analyst"], "x1", "X", "TEAM_A")


def test_scope_on_reads_and_writes(gw):
    c = CLIENTS["sales"]
    assert {x["campaign_id"] for x in gw.live_status(c)["campaigns"]} == {"SIMSALES"}
    assert {u["team"] for u in gw.list_users(c)} <= {"TEAM_A", "TEAM_B"}
    r = gw.propose_campaign_settings(c, "SIMRETN", auto_dial_level=1.5)
    assert r["status"] == "refused" and "outside" in " ".join(r["problems"])
    r = gw.propose_user_update(c, "sim09", full_name="x")
    assert r["status"] == "refused"
    assert audit(gw)[-1]["action"] == "rejected" and audit(gw)[-1]["user"] == "mcp:sales"


def test_preview_then_confirm(gw, server):
    c = CLIENTS["desk"]
    before = server.state.db["campaigns"]["SIMSALES"]["auto_dial_level"]
    p = gw.propose_campaign_settings(c, "SIMSALES", auto_dial_level=2.0)
    assert p["status"] == "preview" and p["confirm_token"] and p["changes"]
    assert server.state.db["campaigns"]["SIMSALES"]["auto_dial_level"] == before      # nothing applied yet
    bad = gw.confirm_change(c, p["plan_id"], "not-the-token")
    assert bad["status"] == "refused"
    other = gw.confirm_change(CLIENTS["sales"], p["plan_id"], p["confirm_token"])       # another client's plan
    assert other["status"] == "refused"
    ok = gw.confirm_change(c, p["plan_id"], p["confirm_token"])
    assert ok["status"] == "applied" and server.state.db["campaigns"]["SIMSALES"]["auto_dial_level"] == "2.0"
    again = gw.confirm_change(c, p["plan_id"], p["confirm_token"])
    assert again["status"] == "refused"                                                  # single use
    row = [r for r in audit(gw) if r.get("action") == "change"][-1]
    assert row["user"] == "mcp:desk" and row["actor_kind"] == "mcp" and row["login"]


def test_drop_ceiling_applies_to_mcp(gw):
    class Drops:
        def campaign_drop_pct(self, cid, days=30):
            return 3.2
    gw.svc.analytics = Drops()
    r = gw.propose_campaign_settings(CLIENTS["desk"], "SIMSALES", auto_dial_level=3.0)
    assert r["status"] == "refused" and "drop" in " ".join(r["problems"])


def test_delete_needs_typed_confirm(gw, server):
    c = CLIENTS["desk"]
    p = gw.propose_user_delete(c, "sim12")
    assert p["typed_confirm"] == "DELETE 1" and "typed_confirm" in p["next_step"]
    assert gw.confirm_change(c, p["plan_id"], p["confirm_token"])["status"] == "refused"
    assert "sim12" in server.state.db["users"]
    assert gw.confirm_change(c, p["plan_id"], p["confirm_token"], typed_confirm="DELETE 1")["status"] == "applied"
    assert "sim12" not in server.state.db["users"]


def test_temp_password_never_returned(gw, server):
    c = CLIENTS["desk"]
    p = gw.propose_password_reset(c, "sim07")
    r = gw.confirm_change(c, p["plan_id"], p["confirm_token"])
    pw = server.state.db["users"]["sim07"]["pass"]
    assert pw not in json.dumps(r) and pw not in json.dumps(p)
    path = r["temporary_passwords_file"]
    assert_owner_only(path)
    assert pw in open(path).read()
    assert pw not in gw.svc.audit.path.read_text()


def test_unprotectable_password_file_is_reported_not_leaked(gw, server, monkeypatch):
    def refuse(path, text):
        raise PrivateFileError("cannot make the file private")
    monkeypatch.setattr("vicikit.mcp_server.write_private", refuse)
    c = CLIENTS["desk"]
    p = gw.propose_password_reset(c, "sim07")
    plan = gw.svc.get_plan(p["plan_id"], gw.actor(c))
    r = gw.confirm_change(c, p["plan_id"], p["confirm_token"])
    pw = server.state.db["users"]["sim07"]["pass"]
    assert r["status"] == "applied" and "cannot make the file private" in r["temporary_passwords_error"]
    assert "temporary_passwords_file" not in r and "readable only" not in r["note"]
    assert not plan.secrets                                                     # discarded, not kept around
    assert pw not in json.dumps(r) and pw not in gw.svc.audit.path.read_text()


def test_cancel(gw):
    c = CLIENTS["desk"]
    p = gw.propose_team_create(c, "MCPT", "MCP team", ["SIMSALES"])
    assert gw.cancel_change(c, p["plan_id"])["status"] == "cancelled"
    assert gw.confirm_change(c, p["plan_id"], p["confirm_token"])["status"] == "refused"


def _call(client, tool, args=None):
    async def go():
        async with Client(client) as c:
            r = await c.call_tool(tool, args or {})
            return json.loads(r.content[0].text)
    return asyncio.run(go())


def test_protocol_in_process(gw):
    server = build_mcp(gw, stdio_client=CLIENTS["sales"])

    async def tools():
        async with Client(server) as c:
            return (await c.list_tools()).tools
    ts = {t.name: t for t in asyncio.run(tools())}
    assert len(ts) >= 26 and {"whoami", "live_status", "analytics", "confirm_change", "propose_user_add"} <= set(ts)
    assert ts["list_users"].annotations.read_only_hint is True
    assert ts["propose_user_delete"].annotations.destructive_hint is True
    who = _call(server, "whoami")
    assert who["client"] == "sales" and who["campaigns"] == ["SIMSALES"]
    users = _call(server, "list_users")
    assert users["count"] == len(users["rows"]) and all(u["team"] in ("TEAM_A", "TEAM_B") for u in users["rows"])
    p = _call(server, "propose_list_active", {"list_id": "5003", "active": True})
    assert p["status"] == "preview"
    done = _call(server, "confirm_change", {"plan_id": p["plan_id"], "confirm_token": p["confirm_token"]})
    assert done["status"] == "applied"
    refused = _call(server, "propose_list_active", {"list_id": "6001", "active": False})
    assert refused["status"] in ("refused", "error")


def test_protocol_over_http_with_bearer_auth(gw):
    uvicorn = pytest.importorskip("uvicorn")
    httpx2 = pytest.importorskip("httpx2")
    import requests
    from mcp.client.streamable_http import streamable_http_client
    app = BearerAuth(build_mcp(gw).streamable_http_app(host="127.0.0.1"), gw)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    t0 = time.time()
    while not srv.started and time.time() - t0 < 10:
        time.sleep(0.05)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        assert requests.post(url, json={}).status_code == 401
        assert requests.post(url, json={}, headers={"Authorization": "Bearer nope-nope-nope-nope"}).status_code == 401

        async def go(token, tool, args=None):
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as hc:
                async with Client(streamable_http_client(url, http_client=hc)) as c:
                    r = await c.call_tool(tool, args or {})
                    return json.loads(r.content[0].text)
        assert asyncio.run(go(TOKENS["T_SALES"], "whoami"))["client"] == "sales"
        assert asyncio.run(go(TOKENS["T_DESK"], "whoami"))["client"] == "desk"
        r = asyncio.run(go(TOKENS["T_VIEW"], "propose_user_add", {"user": "h1", "full_name": "H", "team": "TEAM_A"}))
        assert r["status"] == "error" and "read-only" in r["error"]
    finally:
        srv.should_exit = True
        th.join(5)


def test_report_tool_is_scoped(gw):
    from datetime import datetime, timedelta
    from vicikit.analytics.store import AnalyticsStore
    from vicikit.analytics.synthetic import Generator
    st = AnalyticsStore(str(gw.state_dir / "a.sqlite"))
    l, a = Generator(seed=4).hourly(datetime(2026, 11, 1), datetime(2026, 11, 20))
    st.ingest_hourly(l, a)
    gw.svc.analytics = st
    server = build_mcp(gw, stdio_client=CLIENTS["sales"])
    r = _call(server, "report", {"spec": {"by": ["campaign", "list"], "metrics": ["dials", "appts"]}})
    assert r["rows"] and {x["campaign"] for x in r["rows"]} == {"SIMSALES"}
    full = gw.report(CLIENTS["desk"], {"by": ["campaign"]})
    assert {x["campaign"] for x in full["rows"]} == {"SIMSALES", "SIMRETN"}


def test_propose_unknown_job_is_refused(gw):
    from vicikit.jobs.runner import JobRunner
    if gw.svc.runner is None:
        class _R:
            jobs = []
            get = JobRunner.get
        gw.svc.runner = _R()
    r = gw.propose_job(CLIENTS["desk"], "no-such-job", "enable")
    assert r["status"] == "refused" and "no job named" in r["problems"][0]
