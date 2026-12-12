"""v0.4 opt-in live-lab tests: read-only DB collector, per-campaign logins with real user groups,
user management through the core, and the MCP HTTP server as a subprocess.

Skipped unless VICI_LIVE=1. Localhost lab only. Everything created is synthetic and removed afterwards.

    VICI_LIVE=1 VICI_LIVE_CREDENTIALS=/workspace/vicidial-lab/credentials.env pytest -m live tests/test_live_v04.py -v
Extra variables (lab credentials.env has them):
    VICI_LAB_RO_DB_USER/PASS    read-only MySQL user (SELECT on reporting tables only)
    VICI_LAB_DB_USER/PASS       a MySQL user that can write (to prove the collector refuses it)
"""
from __future__ import annotations

import json
import os
import random
import secrets
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta
from urllib.parse import urlparse

import pytest
import yaml

pytestmark = pytest.mark.live

if os.environ.get("VICI_LIVE") != "1":
    pytest.skip("live lab tests are opt-in: set VICI_LIVE=1", allow_module_level=True)


def _load_env():
    env = dict(os.environ)
    path = os.environ.get("VICI_LIVE_CREDENTIALS")
    if path:
        for line in open(path):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env.setdefault(k.strip(), v.strip().strip("'\""))
    return env


ENV = _load_env()
URL = ENV.get("VICI_LAB_URL", "")
if not URL or urlparse(URL).hostname not in ("127.0.0.1", "localhost", "::1"):
    pytest.skip("live v0.4 tests need a localhost lab (VICI_LAB_URL)", allow_module_level=True)
for k in ("VICI_LAB_USER", "VICI_LAB_PASS", "VICI_LAB_AGENT_USER", "VICI_LAB_ADMIN_USER", "VICI_LAB_ADMIN_PASS",
          "VICI_LAB_RO_DB_USER", "VICI_LAB_RO_DB_PASS", "VICI_LAB_DB_USER", "VICI_LAB_DB_PASS"):
    os.environ.setdefault(k, ENV.get(k, ""))

from vicikit.config import load_config, make_backend  # noqa: E402
from vicikit.errors import LoginPermissionError  # noqa: E402

RUN = random.randint(100, 899)


def cfg(tmp_path, extra=None, backend="api", cred=("VICI_LAB_USER", "VICI_LAB_PASS")):
    p = tmp_path / f"c{random.randint(0, 10**9)}.yaml"
    p.write_text(yaml.safe_dump({"client": "lab", "server": {"base_url": URL}, "backend": backend,
                                 "credentials": {"user_env": cred[0], "pass_env": cred[1]},
                                 "selenium": {"headless": True, "timeout": 15, "artifacts_dir": str(tmp_path)},
                                 "defaults": {"state_dir": str(tmp_path / "state")}, **(extra or {})}))
    return load_config(p)


# ------------------------------------------------------------------ collector
def _db():
    from vicikit.analytics.collectors import DbSource
    return DbSource("127.0.0.1", ENV["VICI_LAB_RO_DB_USER"], ENV["VICI_LAB_RO_DB_PASS"])


@pytest.mark.skipif(not ENV.get("VICI_LAB_RO_DB_USER"), reason="no read-only DB user")
def test_db_collector_reads_live_lab(tmp_path):
    from vicikit.analytics.collectors import Collector
    from vicikit.analytics.statuses import StatusMap
    from vicikit.analytics.store import AnalyticsStore
    src = _db()
    flags = src.statuses()
    assert any(r["status"] == "SALE" and r["sale"] == "Y" for r in flags)
    st = AnalyticsStore(str(tmp_path / "a.sqlite"), statuses=StatusMap.from_config({}, flags))
    end = datetime.now() + timedelta(hours=1)
    r1 = Collector(st, src).backfill(end - timedelta(days=3), end)
    r2 = Collector(st, src).backfill(end - timedelta(days=3), end)          # idempotent
    assert st.counts()["raw_calls"] == r1["calls"] == r2["calls"]
    inv = src.inventory()
    assert inv and all(isinstance(x["dialable_count"], int) for x in inv)
    if r1["calls"]:
        from vicikit.analytics.queries import list_performance
        rows = list_performance(st, (end - timedelta(days=3)).strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"))
        assert sum(x["dials"] for x in rows) > 0


@pytest.mark.skipif(not ENV.get("VICI_LAB_RO_DB_USER"), reason="no read-only DB user")
def test_db_session_is_read_only_and_dnc_lookup():
    import pymysql
    src = _db()
    assert src.write_privileges() == [] if src.conn else False
    with pytest.raises(pymysql.err.MySQLError):
        with src.conn.cursor() as c:
            c.execute("INSERT INTO vicidial_dnc (phone_number) VALUES ('3125550199')")
    r = src.dnc_lookup(["3125550199", "3125550198"], "LABCAMP")
    assert set(r) == {"system", "campaign"}


@pytest.mark.skipif(not ENV.get("VICI_LAB_DB_USER"), reason="no writer DB user")
def test_db_collector_refuses_a_writer_account():
    from vicikit.analytics.collectors import DbSource
    src = DbSource("127.0.0.1", ENV["VICI_LAB_DB_USER"], ENV["VICI_LAB_DB_PASS"])
    with pytest.raises(PermissionError, match="can write"):
        src.conn


def test_api_collector_fallback(tmp_path):
    from vicikit.analytics.collectors import ApiSource, Collector
    from vicikit.analytics.store import AnalyticsStore
    b = make_backend(cfg(tmp_path))
    st = AnalyticsStore(str(tmp_path / "api.sqlite"))
    now = datetime.now().replace(minute=0, second=0, microsecond=0)
    r = Collector(st, ApiSource(b)).backfill(now - timedelta(hours=2), now + timedelta(hours=1), chunk_hours=1)
    assert r["source"] == "api" and r["chunks"] >= 1


# ----------------------------------------------------- logins x user groups
@pytest.fixture(scope="module")
def scoped_logins(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("logins")
    ui = make_backend(cfg(tmp, backend="selenium", cred=("VICI_LAB_ADMIN_USER", "VICI_LAB_ADMIN_PASS")))
    api = make_backend(cfg(tmp))
    ga, gb, ua, ub = f"VKA{RUN}", f"VKB{RUN}", f"vka{RUN}", f"vkb{RUN}"
    os.environ.update(VKA_U=ua, VKA_P=secrets.token_urlsafe(10), VKB_U=ub, VKB_P=secrets.token_urlsafe(10))
    try:
        ui.add_user_group(ga, "vicikit test A", ["LABCAMP"])
        ui.add_user_group(gb, "vicikit test B", ["LABCAMP2"])
        assert ui.get_user_group(ga).allowed_campaigns == ["LABCAMP"]
        for u, g, pw in ((ua, ga, os.environ["VKA_P"]), (ub, gb, os.environ["VKB_P"])):
            assert api.copy_user(u, ENV["VICI_LAB_USER"], f"vicikit test {g}", pw).ok
            assert api.update_user(u, user_group=g).ok
        yield tmp
    finally:
        for u in (ua, ub):
            try:
                api.delete_user(u)
            except Exception:  # noqa: BLE001
                pass
        for g in (ga, gb):
            try:
                ui.delete_user_group(g)
            except Exception:  # noqa: BLE001
                pass
        ui.close()


EAST = {"name": "east", "user_env": "VKA_U", "pass_env": "VKA_P", "campaigns": ["LABCAMP"]}
WEST = {"name": "west", "user_env": "VKB_U", "pass_env": "VKB_P", "campaigns": ["LABCAMP2"]}


def test_live_routing_and_isolation(scoped_logins):
    rb = make_backend(cfg(scoped_logins, {"logins": [EAST, WEST]}))
    assert {c.campaign_id: c.extra.get("login") for c in rb.campaigns()} == {"LABCAMP": "east", "LABCAMP2": "west"}
    assert [c.campaign_id for c in rb.mgr.backend(rb.mgr.get("east")).campaigns()] == ["LABCAMP"]
    lvl = rb.campaigns("LABCAMP")[0].dial_level
    assert rb.update_campaign("LABCAMP", auto_dial_level=str(lvl)).ok and rb.last_login == "east"
    lvl2 = rb.campaigns("LABCAMP2")[0].dial_level
    assert rb.update_campaign("LABCAMP2", auto_dial_level=str(lvl2)).ok and rb.last_login == "west"
    with pytest.raises(LoginPermissionError, match="no admin login"):
        rb.update_campaign("TELCAMP", auto_dial_level="1")


def test_live_misconfigured_login_gets_clear_error(scoped_logins):
    rb = make_backend(cfg(scoped_logins, {"logins": [dict(EAST, campaigns=["LABCAMP", "LABCAMP2"])]}))
    lvl2 = make_backend(cfg(scoped_logins)).campaigns("LABCAMP2")[0].dial_level
    with pytest.raises(LoginPermissionError) as e:
        rb.update_campaign("LABCAMP2", auto_dial_level=str(lvl2))
    assert e.value.login == "east" and "LABCAMP2" in str(e.value)


def test_live_audit_records_login(scoped_logins):
    from vicikit.core import Actor, AdminService, AuditLog
    from vicikit.dashboard.settings import load_settings
    rb = make_backend(cfg(scoped_logins, {"logins": [EAST, WEST]}))
    s = load_settings({"users": [{"user": "a", "role": "admin", "pass_env": "X"}], "lists": ["1001", "1003"]})
    s.cache_seconds = 0
    svc = AdminService(rb, s, audit=AuditLog(scoped_logins / "audit.jsonl"), list_ids=s.lists)
    snap = svc.snapshot(force=True)
    cur = {c.campaign_id: c.dial_level for c in snap.campaigns}
    ch = svc.campaign_changes(snap, "LABCAMP2", {"auto_dial_level": cur["LABCAMP2"] + 0.5})
    p = svc.make_plan(Actor("live-test", role="admin", kind="cli"), "live", ch)
    svc.apply(p)
    back = svc.campaign_changes(svc.snapshot(force=True), "LABCAMP2", {"auto_dial_level": cur["LABCAMP2"]})
    svc.apply(svc.make_plan(Actor("live-test", role="admin", kind="cli"), "live", back))
    rows = [json.loads(x) for x in (scoped_logins / "audit.jsonl").read_text().splitlines()]
    assert {r.get("login") for r in rows if r.get("action") == "change"} == {"west"}


# -------------------------------------------------------- users via the core
def test_live_user_lifecycle_through_core(tmp_path):
    from vicikit.core import Actor, AdminService, AuditLog, GuardrailViolation
    from vicikit.dashboard.settings import load_settings
    b = make_backend(cfg(tmp_path))
    s = load_settings({"users": [{"user": "a", "role": "admin", "pass_env": "X"}],
                       "guardrails": {"protected_users": [ENV["VICI_LAB_USER"]]}})
    svc = AdminService(b, s, audit=AuditLog(tmp_path / "audit.jsonl"))
    me = Actor("live-test", role="admin", kind="cli")
    u = f"vkt{RUN}"
    try:
        p = svc.make_plan(me, "live", [svc.copy_user_change(u, ENV["VICI_LAB_AGENT_USER"], "vicikit live test")])
        svc.apply(p)
        assert p.secrets[u] and u in {x.user for x in svc.users(force=True)}
        p = svc.make_plan(me, "live", svc.user_changes(u, {"reset_password": True}))
        svc.apply(p)
        assert p.secrets[u] not in (tmp_path / "audit.jsonl").read_text()
        svc.apply(svc.make_plan(me, "live", svc.user_changes(u, {"active": "N"})))
        assert next(x for x in svc.users(force=True) if x.user == u).active == "N"
        with pytest.raises(GuardrailViolation, match="protected"):
            svc.make_plan(me, "live", svc.user_changes(ENV["VICI_LAB_USER"], {"active": "N"}))
        p = svc.make_plan(me, "live", [svc.delete_user_change(u)])
        svc.apply(p, typed_confirm=p.typed_confirm)
        assert u not in {x.user for x in svc.users(force=True)}
    finally:
        try:
            b.delete_user(u)
        except Exception:  # noqa: BLE001
            pass


# ------------------------------------------------------------ MCP over HTTP
def test_live_mcp_http_subprocess(tmp_path):
    httpx2 = pytest.importorskip("httpx2")
    import asyncio
    import requests
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client
    c = cfg(tmp_path, {"mcp": {"allow_writes": False, "clients": [
        {"name": "analyst", "token_env": "VKT_MCP_TOKEN", "role": "viewer"}]}})
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    token = secrets.token_urlsafe(24)
    env = {**os.environ, "VKT_MCP_TOKEN": token}
    proc = subprocess.Popen([sys.executable, "-m", "vicikit", "-c", str(c.path), "mcp", "--transport", "http",
                             "--port", str(port)], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}/mcp"
    try:
        for _ in range(100):
            try:
                if requests.post(url, json={}, timeout=1).status_code == 401:
                    break
            except requests.ConnectionError:
                time.sleep(0.1)
        else:
            pytest.fail("MCP server did not start: " + proc.stdout.read1().decode(errors="replace"))

        async def go(tool, args=None):
            async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as hc:
                async with Client(streamable_http_client(url, http_client=hc)) as cl:
                    r = await cl.call_tool(tool, args or {})
                    return json.loads(r.content[0].text)
        assert asyncio.run(go("whoami"))["client"] == "analyst"
        live = asyncio.run(go("live_status"))
        assert "LABCAMP" in {x["campaign_id"] for x in live["campaigns"]}
        r = asyncio.run(go("propose_list_active", {"list_id": "1002", "active": True}))
        assert r["status"] == "error" and "read-only" in r["error"]
    finally:
        proc.terminate()
        proc.wait(10)
