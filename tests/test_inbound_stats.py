"""Inbound: facts store, stats and the offline simulator (event log is the source of truth)."""
from __future__ import annotations

import json
import time

import pytest

from vicikit.modules.inbound import tenants as T
from vicikit.modules.inbound.sim import OfflineSim, Persona, pick_persona
from vicikit.modules.inbound.stats import Stats
from vicikit.modules.inbound.store import InboundStore
from vicikit.platform import Event, PlatformContext

pytestmark = pytest.mark.inbound
NOW = 1_796_300_000.0       # a fixed "now" so window maths is deterministic


@pytest.fixture
def ctx(tmp_path):
    return PlatformContext(state_dir=tmp_path, modules={"inbound": {}})


def e(t, cid="x:1", ts=0.0, **kw):
    kw.setdefault("source", "inbound"); kw.setdefault("direction", "inbound"); kw.setdefault("tenant", "clinic")
    return Event(type=t, call_id=cid, system="x", ts=NOW + ts, **kw)


def scripted(ctx):
    """Three hand-made calls: answered after 5 s (SLA ok), answered after 40 s (SLA miss), abandoned after 30 s; one 2 s abandon."""
    q = "clinic-appts"
    evs = []
    for i, (wait, talk) in enumerate([(5, 60), (40, 100)]):
        c, t0 = f"x:{i}", i * 200
        evs += [e("call.offered", c, t0, ani=f"31255501{i:02d}", dnis="3125550110"),
                e("call.ivr.enter", c, t0 + 1, data={"ivr": "clinic-main", "node": "clinic-main"}),
                e("call.ivr.step", c, t0 + 3, data={"ivr": "clinic-main", "node": "appointments", "digit": "1", "next": q}),
                e("call.ivr.exit", c, t0 + 3, data={"ivr": "clinic-main", "outcome": "queue", "to": q, "path": ["appointments=1"]}),
                e("call.queued", c, t0 + 4, queue=q, data={"queue": q}),
                e("call.answered", c, t0 + 4 + wait, queue=q, agent="1001", data={"queue": q, "agent": "1001", "wait": wait}),
                e("call.dispositioned", c, t0 + 4 + wait + talk, queue=q, agent="1001", data={"disposition": "booked"}),
                e("call.ended", c, t0 + 5 + wait + talk, queue=q, data={"wait": wait, "talk": talk, "result": "answered"})]
    for c, w in (("x:2", 30), ("x:3", 2)):
        evs += [e("call.offered", c, 500, ani="3125550133"), e("call.queued", c, 501, queue=q, data={"queue": q}),
                e("call.abandoned", c, 501 + w, queue=q, data={"queue": q, "wait": w, "reason": "caller-hangup"}),
                e("call.ended", c, 502 + w, queue=q, data={"wait": w, "talk": 0, "result": "abandoned"})]
    evs += [e("agent.state", None, 0, direction="none", agent="1001", data={"state": "ready", "name": "Alicia Moreno"}, tenant="clinic")]
    ctx.bus.publish_many(evs)
    return evs


def test_store_sla_abandon_asa(ctx):
    scripted(ctx)
    st = InboundStore(ctx)
    assert st.sync() > 0 and st.sync() == 0                                   # incremental, nothing new
    s = Stats(st)
    q = next(x for x in s.queue_stats(0, now=NOW + 1000) if x["queue"] == "clinic-appts")
    assert (q["offered"], q["answered"], q["abandoned"]) == (4, 2, 2)
    # 2 s abandon is below the 5 s threshold: excluded from abandon rate and SLA denominator
    assert q["abandoned_long"] == 1 and q["abandon_pct"] == round(100 / 3, 1)
    assert q["sla_pct"] == round(100 / 3, 1)                                   # 1 of (2 answered + 1 long abandon) within 20 s
    assert q["asa"] == 22.5 and q["aht"] == 80.0 and q["max_wait"] == 40.0
    assert s.agents(0)[0]["state"] == "ready" and s.agents(0)[0]["handled"] == 2
    c = s.call("x:0")
    assert c["path"] == ["appointments=1"] and c["disposition"] == "booked" and [x["kind"] for x in c["steps"]] == ["enter", "step", "exit"]
    assert [r["call_id"] for r in s.calls(0, status="abandoned")] == ["x:3", "x:2"] or {r["call_id"] for r in s.calls(0, status="abandoned")} == {"x:2", "x:3"}


def test_live_state_and_replay_equivalence(ctx):
    q = "clinic-appts"
    ctx.bus.publish_many([e("call.offered", "x:9", -30, ani="3125550101"), e("call.queued", "x:9", -25, queue=q, data={"queue": q}),
                          e("call.offered", "x:8", -20), e("call.queued", "x:8", -15, queue=q, data={"queue": q}),
                          e("call.answered", "x:8", -10, queue=q, agent="1002", data={"agent": "1002", "wait": 5})])
    st = InboundStore(ctx); st.sync()
    s = Stats(st)
    qq = next(x for x in s.queue_stats(0, now=NOW) if x["queue"] == q)
    assert qq["waiting"] == 1 and qq["longest_wait"] == 25.0 and qq["in_call"] == 1
    assert {c["call_id"] for c in s.calls(0, status="live")} == {"x:9", "x:8"}
    before = st.q("SELECT call_id, status, wait, agent FROM calls ORDER BY call_id")
    st.rebuild()
    assert st.q("SELECT call_id, status, wait, agent FROM calls ORDER BY call_id") == before


def test_events_for_unseen_call_do_not_crash(ctx):
    ctx.bus.publish(e("call.answered", "x:77", 0, queue="clinic-es", agent="1003", data={"agent": "1003", "wait": 3}))
    st = InboundStore(ctx); assert st.sync() >= 1
    assert st.q1("SELECT status FROM calls WHERE call_id='x:77'")["status"] == "answered"


def test_offline_sim_is_plausible_and_deterministic(ctx, tmp_path):
    evs = OfflineSim(ctx, seed=3).generate(days=2, end=NOW)
    ctx2 = PlatformContext(state_dir=tmp_path / "b", modules={"inbound": {}})
    evs2 = OfflineSim(ctx2, seed=3).generate(days=2, end=NOW)
    assert [(x.type, round(x.ts, 3)) for x in evs] == [(x.type, round(x.ts, 3)) for x in evs2]
    assert all(x.ts <= NOW and x.system == "sim" for x in evs)
    types = {x.type for x in evs}
    assert {"call.offered", "call.ivr.step", "call.queued", "call.answered", "call.abandoned", "call.ended", "call.dispositioned",
            "call.callback.requested", "call.callback.placed", "call.recording.ready", "agent.state"} <= types
    st = InboundStore(ctx); st.sync()
    s = Stats(st)
    w = s.wallboard("all", now=NOW)
    t = w["totals"]
    assert t["offered"] > 300 and t["answered"] > 100
    assert 0 < t["abandon_pct"] < 30 and 40 < t["sla_pct"] <= 100 and 20 < t["aht"] < 600
    # accounting identity: every offered call is in exactly one terminal bucket (or still in progress)
    r = st.q1("""SELECT COUNT(*) n,
        SUM(answered IS NOT NULL) a, SUM(abandon_reason IS NOT NULL) ab, SUM(blocked IS NOT NULL) bl,
        SUM(callback_requested=1) cb, SUM(outcome IN ('self-service','after-hours')) ss FROM calls WHERE tenant IS NOT NULL""")
    assert r["a"] + r["ab"] + r["bl"] + r["cb"] + r["ss"] <= r["n"] + 5
    f = s.ivr_funnel(0)
    assert {x["ivr"] for x in f} == set(T.IVRS) and all(x["entered"] > 0 for x in f)
    assert sum(len(s.hourly(0)) for _ in [0]) >= 24
    # never a real number
    assert all(x.ani is None or x.ani[3:7] == "5550" for x in evs)


def test_personas_cover_ivr_and_use_valid_digits():
    import random
    rnd = random.Random(1)
    labels = set()
    for _ in range(2000):
        for tn in T.TENANTS:
            p = pick_persona(tn, rnd)
            labels.add(p.label)
            assert p.did in T.TENANTS[tn]["dids"] or p.label == "outage-storm" or p.did == "3125550121"
            assert p.ani[3:7] == "5550"
            assert all(d >= 0 and x.isdigit() for d, x in p.script)
    assert {"appointments", "billing", "espanol", "pharmacy-refill", "outage-report", "balance-self-service", "blocked-ani",
            "after-hours-voicemail", "no-input"} <= labels
