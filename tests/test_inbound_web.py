"""Inbound: dashboard pages, auth/CSRF, recording access, MCP tools, CLI, module registration."""
from __future__ import annotations

import json
import re
import wave

import pytest

pytest.importorskip("flask")

from vicikit.modules.inbound.sim import OfflineSim
from vicikit.platform import Event, PlatformContext

pytestmark = pytest.mark.inbound


def _last_weekday_5pm() -> float:
    import datetime as dt
    from zoneinfo import ZoneInfo
    d = dt.datetime.now(ZoneInfo("America/New_York")).replace(hour=17, minute=0, second=0, microsecond=0)
    while d.weekday() >= 5 or d.timestamp() > dt.datetime.now(ZoneInfo("America/New_York")).timestamp():
        d -= dt.timedelta(days=1)
    return d.timestamp()



@pytest.fixture
def dash(server, tmp_path):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    rec = tmp_path / "rec"
    (rec / "clinic").mkdir(parents=True)
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"inbound": {"recordings_dir": str(rec)}})
    # Pin the generated day to the latest weekday at 17:00 ET. On a weekend the sim's hour weights are so low that
    # days=1 can produce no answered calls, which made test_call_detail_timeline_and_search fail on Sat/Sun only.
    OfflineSim(ctx, seed=5).generate(days=1, end=_last_weekday_5pm())
    # one call with a real recording file, one pointing outside the recordings dir
    with wave.open(str(rec / "clinic" / "r1.wav"), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\0\0" * 8000)
    for cid, uri in (("asterisk:r1", f"file://{rec}/clinic/r1.wav"), ("asterisk:r2", "file:///etc/passwd")):
        ctx.bus.publish(Event(type="call.offered", source="inbound", call_id=cid, system="asterisk", direction="inbound",
                              tenant="clinic", ani="3125550101", dnis="3125550110", data={"did": "3125550110"}))
        ctx.bus.publish(Event(type="call.recording.ready", source="inbound", call_id=cid, system="asterisk", direction="inbound",
                              tenant="clinic", data={"uri": uri, "format": "wav", "seconds": 1.0}))
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path), env=ENV,
                     testing=True, platform=ctx)
    return app, ctx, login


def test_pages_render_and_require_login(dash):
    app, ctx, login = dash
    c = app.test_client()
    for p in ("/m/inbound/", "/m/inbound/calls", "/m/inbound/ivr", "/m/inbound/agents", "/m/inbound/settings", "/m/inbound/_live"):
        assert c.get(p).status_code == 302, p
    login(c)
    html = c.get("/m/inbound/?window=all").get_data(as_text=True)
    assert "Inbound wallboard" in html and "Service level" in html and "data-refresh-url" in html
    assert "style=" not in re.sub(r'<svg.*?</svg>', "", html, flags=re.S), "CSP is style-src 'self': no inline style attributes"
    assert 'href="/m/inbound/calls"' in html
    assert "Appointments" in c.get("/m/inbound/_live?window=all&tenant=clinic").get_data(as_text=True)
    assert "clinic-main" in c.get("/m/inbound/ivr?window=all").get_data(as_text=True)
    assert "Alicia Moreno" in c.get("/m/inbound/agents?window=all").get_data(as_text=True)
    calls = c.get("/m/inbound/calls?window=all&status=abandoned&tenant=utility").get_data(as_text=True)
    assert "abandoned" in calls
    assert c.get("/m/inbound/call/asterisk:nope").status_code == 404
    csp = c.get("/m/inbound/").headers["Content-Security-Policy"]
    assert "script-src 'self'" in csp


def test_call_detail_timeline_and_search(dash):
    app, ctx, login = dash
    c = app.test_client(); login(c)
    row = ctx.bus.read(types=["call.answered"], limit=1)[0]
    page = c.get(f"/m/inbound/call/{row.call_id}").get_data(as_text=True)
    assert "Event timeline" in page and "call.answered" in page and "call.ended" in page
    q = c.get(f"/m/inbound/calls?window=all&q={row.ani}").get_data(as_text=True)
    assert row.call_id in q


def test_viewer_cannot_open_lab_or_simulate_or_play(dash):
    app, ctx, login = dash
    v = app.test_client(); login(v, "demo-viewer")
    assert v.get("/m/inbound/settings").status_code in (302, 403)
    assert v.get("/m/inbound/recording/asterisk:r1").status_code in (302, 403)
    assert "Play" not in v.get("/m/inbound/call/asterisk:r1").get_data(as_text=True)
    assert "<audio" not in v.get("/m/inbound/call/asterisk:r1").get_data(as_text=True)
    assert v.post("/m/inbound/simulate", data={"days": "1"}).status_code in (302, 400, 403)


def test_admin_recording_playback_is_sandboxed_and_audited(dash):
    app, ctx, login = dash
    a = app.test_client(); login(a)
    page = a.get("/m/inbound/call/asterisk:r1").get_data(as_text=True)
    assert "<audio" in page
    r = a.get("/m/inbound/recording/asterisk:r1")
    assert r.status_code == 200 and r.mimetype == "audio/wav" and r.data[:4] == b"RIFF"
    assert a.get("/m/inbound/recording/asterisk:r2").status_code == 404            # file:///etc/passwd refused
    assert "<audio" not in a.get("/m/inbound/call/asterisk:r2").get_data(as_text=True)
    assert any(x.get("action") == "inbound.recording.play" for x in ctx.audit.read(50))


def test_simulate_requires_csrf_and_audits(dash):
    app, ctx, login = dash
    a = app.test_client(); login(a)
    assert a.post("/m/inbound/simulate", data={"days": "1"}).status_code in (400, 403)      # no CSRF token
    page = a.get("/m/inbound/settings").get_data(as_text=True)
    tok = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
    n0 = ctx.bus.log.count("call.")
    r = a.post("/m/inbound/simulate", data={"days": "1", "seed": "99", "csrf_token": tok})
    assert r.status_code == 302 and ctx.bus.log.count("call.") > n0
    assert any(x.get("action") == "inbound.simulate_history" for x in ctx.audit.read(50))


def test_mcp_tools_and_health(tmp_path):
    from vicikit.core.actor import Actor
    ctx = PlatformContext(state_dir=tmp_path, modules={"inbound": {}})
    OfflineSim(ctx, seed=2).generate(days=3)
    tools = {t.name: t for t in ctx.registry.get("inbound").mcp_tools(ctx)}
    assert set(tools) == {"wallboard", "calls", "call_detail", "ivr_funnel", "agents", "simulate_history"}
    assert tools["simulate_history"].write is True and not tools["wallboard"].write
    actor = Actor(name="t", role="admin") if hasattr(Actor, "__dataclass_fields__") else None
    w = tools["wallboard"].fn(actor, window="all")
    assert w["totals"]["offered"] > 50 and len(w["queues"]) == 6
    first = tools["calls"].fn(actor, window="all", limit=3)[0]["call_id"]
    d = tools["call_detail"].fn(actor, call_id=first)
    assert d["events"] and d["call_id"] == first
    assert tools["call_detail"].fn(actor, call_id="x:none") == {"error": "unknown call_id"}
    assert ctx.registry.health(ctx)["inbound"]["ok"] and ctx.registry.health(ctx)["inbound"]["bridge"] == "not running"


def test_cli_status_and_simulate(tmp_path):
    from click.testing import CliRunner
    from vicikit.cli import cli
    cfg = tmp_path / "c.yaml"
    cfg.write_text(f"client: t\nserver: {{base_url: http://127.0.0.1:1}}\ncredentials: {{user_env: A, pass_env: B}}\n"
                   f"defaults: {{state_dir: {tmp_path}/st}}\nmodules: {{inbound: {{}}}}\n")
    r = CliRunner()
    out = r.invoke(cli, ["-c", str(cfg), "inbound", "simulate-history", "--days", "1"])
    assert out.exit_code == 0 and "synthetic events" in out.output, out.output
    out = r.invoke(cli, ["-c", str(cfg), "inbound", "status", "--window", "all"])
    assert out.exit_code == 0 and "clinic-appts" in out.output and "offered=" in out.output, out.output
    out = r.invoke(cli, ["-c", str(cfg), "modules", "health"])
    assert '"inbound"' in out.output
