"""Platform core: event schema, durable bus + gates, warehouse, module registry, dashboard + MCP wiring."""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

from vicikit.platform import (Decision, Event, EventBus, ModuleManifest, ModuleRegistry, NavItem,
                              PlatformContext, ToolSpec, Warehouse, call_id)

pytestmark = pytest.mark.platform


def ev(t="call.answered", **kw):
    kw.setdefault("call_id", call_id("freepbx", "1.1"))
    return Event(type=t, source="inbound", direction="inbound", **kw)


def test_event_validation():
    assert ev().validate().schema == "vicikit.event/1"
    with pytest.raises(ValueError):
        Event(type="call.answered", source="x").validate()           # call.* needs call_id
    with pytest.raises(ValueError):
        Event(type="call.answered", source="x", call_id="nocolon").validate()
    with pytest.raises(ValueError):
        Event(type="nodot", source="x").validate()
    e = ev(data={"wait": 3.5})
    assert Event.from_dict(json.loads(e.to_json())).data == {"wait": 3.5}


def test_bus_pubsub_durable_cursor(tmp_path):
    bus = EventBus(tmp_path / "ev.sqlite")
    seen = []
    bus.subscribe("call.ivr.*", lambda e: seen.append(e.type))
    bus.subscribe("call.*", lambda e: 1 / 0)                         # broken subscriber never breaks publish
    bus.publish(ev("call.ivr.enter"))
    bus.publish(ev("call.answered"))
    e = ev("call.ended")
    assert bus.publish(e).seq == bus.publish(e).seq                  # idempotent on event_id
    assert seen == ["call.ivr.enter"]
    # second process view
    bus2 = EventBus(tmp_path / "ev.sqlite")
    got = [x.type for x in bus2.consume("qa", types=["call.ended", "call.answered"])]
    assert got == ["call.answered", "call.ended"]
    assert list(bus2.consume("qa", types=["call.*"])) == []
    bus.publish(ev("call.ended", call_id="freepbx:2"))
    assert [x.call_id for x in bus2.consume("qa", types=["call.ended"])] == ["freepbx:2"]
    assert len(bus2.read(call_id="freepbx:1.1")) == 3
    assert bus.publish_many([ev("call.offered", call_id=f"sim:{i}") for i in range(100)]) == 100


def test_gates(tmp_path):
    bus = EventBus(tmp_path / "ev.sqlite")
    assert bus.gate("predial", {"phone": "3125550101"}).reasons == ["no-gate"]
    bus.register_gate("predial", lambda p: Decision(p["phone"] != "3125550199", ["dnc"] if p["phone"] == "3125550199" else []),
                      name="dnc")
    assert bus.gate("predial", {"phone": "3125550101", "direction": "outbound"}).allowed
    d = bus.gate("predial", {"phone": "3125550199", "direction": "outbound"})
    assert not d.allowed and d.reasons == ["dnc"] and d.corr
    bus.register_gate("predial", lambda p: 1 / 0, name="broken")
    assert not bus.gate("predial", {"phone": "3125550101"}).allowed   # fail closed
    assert bus.log.count("compliance.decision") == 4


def test_warehouse(tmp_path):
    w = Warehouse(tmp_path / "wh")
    w.write("inbound_calls", [{"queue": "billing", "wait": 10.0}, {"queue": "billing", "wait": 30.0}], {"date": "2026-11-29"})
    w.write("inbound_calls", [{"queue": "rx", "wait": 5.0}], {"date": "2026-11-30"})
    rows = w.query("SELECT queue, avg(wait) a, count(*) n FROM inbound_calls GROUP BY queue ORDER BY queue")
    assert rows == [{"queue": "billing", "a": 20.0, "n": 2}, {"queue": "rx", "a": 5.0, "n": 1}]
    w.write("inbound_calls", [{"queue": "rx", "wait": 7.0}], {"date": "2026-11-30"}, replace=True)
    assert w.query("SELECT sum(wait) s FROM inbound_calls WHERE date='2026-11-30'")[0]["s"] == 7.0


def _demo_module():
    from flask import Blueprint, render_template_string
    hits = []

    def setup(ctx):
        ctx.bus.subscribe("call.*", lambda e: hits.append(e.type), name="demo")
        ctx.bus.register_gate("preroute", lambda p: Decision(True, ["ok"]), name="demo")
        ctx.extensions["demo"] = hits

    def blueprint(ctx):
        bp = Blueprint("demo", __name__)

        @bp.route("/")
        def home():
            return render_template_string("{% extends 'base.html' %}{% block body %}DEMO-HOME {{ n }}{% endblock %}",
                                          n=len(hits))
        return bp

    def count(actor, kind: str = "call") -> dict:
        return {"actor": actor.name, "kind": kind, "hits": len(hits)}

    def write(actor, value: int) -> dict:
        return {"set": value}

    return ModuleManifest(name="demo", title="Demo", kind="other", setup=setup, blueprint=blueprint,
                          nav=[NavItem("Home", "home")],
                          mcp_tools=lambda ctx: [ToolSpec("count", count, "count hits"),
                                                 ToolSpec("write", write, "write", write=True)],
                          health=lambda ctx: {"hits": len(hits)}, default_config={"x": 1})


@pytest.fixture
def demo_mod(monkeypatch):
    m = types.ModuleType("vk_demo_mod")
    m.MODULE = _demo_module()
    monkeypatch.setitem(sys.modules, "vk_demo_mod", m)
    return "vk_demo_mod:MODULE"


def test_registry_and_context(tmp_path, demo_mod):
    ctx = PlatformContext(state_dir=tmp_path, modules={"demo": {"path": demo_mod, "x": 2}, "ghost": {}})
    assert "demo" in ctx.registry and "ghost" in ctx.registry.errors
    assert ctx.module_config("demo")["x"] == 2
    ctx.publish(ev("call.offered"))
    assert ctx.extensions["demo"] == ["call.offered"]
    assert ctx.registry.health(ctx)["demo"] == {"ok": True, "error": None, "hits": 1}
    assert ctx.bus.gate("preroute", {}).allowed
    off = PlatformContext(state_dir=tmp_path / "b", modules={"demo": {"path": demo_mod, "enabled": False}})
    assert "demo" not in off.registry
    with pytest.raises(ValueError):
        ModuleRegistry().add(ModuleManifest(name="Bad Name", title="x"))


def test_dashboard_mounts_module(server, tmp_path, demo_mod):
    from tests.test_dashboard import DEMO_DASHBOARD, ENV, login
    from vicikit.api import ApiBackend
    from vicikit.dashboard import create_app, load_settings
    from vicikit.dashboard.demo import seed_demo
    from vicikit.mock.server import DEMO_PASS, DEMO_USER
    seed_demo(server.state.db)
    ctx = PlatformContext(state_dir=tmp_path / "p", modules={"demo": {"path": demo_mod}})
    s = load_settings(json.loads(json.dumps(DEMO_DASHBOARD)))
    app = create_app(ApiBackend(server.url, DEMO_USER, DEMO_PASS, source="pytest"), s, state_dir=str(tmp_path),
                     env=ENV, testing=True, platform=ctx)
    c = app.test_client()
    assert c.get("/m/demo/").status_code == 302                       # module pages sit behind the core login
    login(c)
    html = c.get("/m/demo/").get_data(as_text=True)
    assert "DEMO-HOME" in html and 'href="/m/demo/"' in html          # module tab + subnav rendered by base.html
    assert 'href="/m/demo/"' in c.get("/").get_data(as_text=True)     # tab visible on core pages too


def test_mcp_registers_module_tools(server, tmp_path, demo_mod):
    pytest.importorskip("mcp")
    from tests.test_mcp import CLIENTS, _call, make_gw
    from vicikit.mcp_server import build_mcp
    gw = make_gw(server, tmp_path, allow_writes=False)
    gw.platform = PlatformContext(state_dir=tmp_path / "p", modules={"demo": {"path": demo_mod}})
    srv = build_mcp(gw, stdio_client=CLIENTS["sales"])
    out = _call(srv, "demo_count", {"kind": "x"})
    assert out == {"actor": "mcp:sales", "kind": "x", "hits": 0}
    mods = _call(srv, "platform_modules")
    assert mods["modules"][0]["name"] == "demo" and mods["gates"] == {"preroute": ["demo"]}
    assert "error" in _call(srv, "demo_write", {"value": 3})          # read-only server/client: refused


def test_read_finds_sparse_types_beyond_the_first_pages(tmp_path):
    """Regression: a typed read/consume must not stop (or skip ahead) after scanning one page of unrelated rows."""
    bus = EventBus(tmp_path / "ev.sqlite")
    bus.publish_many([ev("call.offered", call_id=f"sim:{i}") for i in range(6000)])
    bus.publish(ev("call.recording.ready", call_id="sim:rare"))
    bus.publish_many([ev("call.offered", call_id=f"sim:z{i}") for i in range(10)])
    got = bus.read(types=["call.recording.ready"], limit=1)
    assert [e.call_id for e in got] == ["sim:rare"]
    assert [e.call_id for e in bus.consume("qa", types=["call.recording.ready"], batch=5)] == ["sim:rare"]
    assert bus.log.cursor("qa") == bus.log.last_seq()
