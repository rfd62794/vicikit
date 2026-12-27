"""Inbound: AMI -> vicikit.event/1 mapper, config generator, FastAGI hooks (no telephony needed)."""
from __future__ import annotations

import asyncio
import json
import os
import re
import stat

import pytest

from vicikit.modules.inbound import labgen, synthetic, tenants as T
from vicikit.modules.inbound.mapper import AmiMapper, agent_from

pytestmark = pytest.mark.inbound
LID = "1796215060.1"


def vk(ts, typ, a="", b="", c="", tenant="clinic", queue="", did="3125550110", ani="3125550177", ivr="clinic-main", lid=LID):
    return {"Event": "UserEvent", "UserEvent": "VK", "Timestamp": str(ts), "Linkedid": lid, "Uniqueid": lid, "Type": typ,
            "Tenant": tenant, "Ivr": ivr, "Queue": queue, "A": a, "B": b, "C": c, "Did": did, "Ani": ani}


def answered_call(m):
    out = []
    for msg in [vk(100, "offered"), vk(100.5, "contact", "crm:clinic:3", "vip"), vk(101, "ivr.enter", "clinic-main"),
                vk(103, "ivr.step", "appointments", "1", "clinic-appts"), vk(103.1, "ivr.exit", "queue", "clinic-appts"),
                {"Event": "QueueCallerJoin", "Timestamp": "103.2", "Linkedid": LID, "Uniqueid": LID, "Queue": "clinic-appts",
                 "Position": "1", "Count": "1"},
                {"Event": "AgentConnect", "Timestamp": "108", "Linkedid": LID, "Uniqueid": LID, "Queue": "clinic-appts",
                 "Interface": "Local/1002@agent-sim/n", "MemberName": "Brandon Tate", "HoldTime": "5", "RingTime": "2"},
                {"Event": "AgentComplete", "Timestamp": "128", "Linkedid": LID, "Uniqueid": LID, "Queue": "clinic-appts",
                 "Interface": "Local/1002@agent-sim/n", "HoldTime": "5", "TalkTime": "20"},
                vk(128.1, "disposition", "booked", "1002", queue="clinic-appts"),
                {"Event": "Hangup", "Timestamp": "128.2", "Uniqueid": LID, "Linkedid": LID, "Cause": "16", "Cause-txt": "Normal Clearing"}]:
        out += m.feed(msg)
    return out


def test_answered_call_events():
    evs = answered_call(AmiMapper(clock=lambda: 0))
    assert [e.type for e in evs] == ["call.offered", "call.ivr.enter", "call.ivr.step", "call.ivr.exit", "call.queued",
                                     "call.answered", "call.dispositioned", "call.ended"]
    assert all(e.call_id == f"asterisk:{LID}" and e.system == "asterisk" and e.direction == "inbound" for e in evs)
    for e in evs:
        e.validate()
    ans, end = evs[5], evs[7]
    assert ans.agent == "1002" and ans.data["wait"] == 5.0 and ans.queue == "clinic-appts"
    assert evs[-1].contact_id == "crm:clinic:3" and evs[4].data["tier"] == "vip"
    assert end.data["talk"] == 20.0 and end.data["result"] == "answered" and end.data["cause"] == "Normal Clearing"
    assert evs[3].data["path"] == ["enter:clinic-main", "appointments=1"]
    assert evs[0].dnis == "3125550110" and evs[0].ani == "3125550177" and evs[0].ts == 100.0


def test_abandon_callback_blocked_and_unknown():
    m = AmiMapper()
    m.feed(vk(1, "offered")); m.feed(vk(2, "ivr.exit", "queue", "clinic-billing"))
    m.feed({"Event": "QueueCallerJoin", "Timestamp": "3", "Linkedid": LID, "Uniqueid": LID, "Queue": "clinic-billing", "Position": "2", "Count": "2"})
    ab = m.feed({"Event": "QueueCallerAbandon", "Timestamp": "20", "Linkedid": LID, "Uniqueid": LID, "Queue": "clinic-billing",
                 "Position": "2", "OriginalPosition": "2", "HoldTime": "17"})
    assert ab[0].type == "call.abandoned" and ab[0].data["wait"] == 17.0 and ab[0].data["reason"] == "caller-hangup"
    end = m.feed({"Event": "Hangup", "Timestamp": "20.1", "Uniqueid": LID, "Cause-txt": "Normal Clearing"})
    assert end[0].data["result"] == "abandoned" and end[0].data["wait"] == 17.0
    assert m.feed({"Event": "Hangup", "Timestamp": "21", "Uniqueid": LID}) == []        # a call ends once

    # queue timeout reported by the dialplan is also an abandon, not a second one
    m2 = AmiMapper()
    m2.feed(vk(1, "offered", lid="9.1")); m2.feed({"Event": "QueueCallerJoin", "Timestamp": "2", "Linkedid": "9.1", "Uniqueid": "9.1", "Queue": "clinic-appts"})
    t = m2.feed(vk(32, "queue.result", "TIMEOUT", lid="9.1"))
    assert t[0].type == "call.abandoned" and t[0].data["reason"] == "timeout" and t[0].data["wait"] == 30.0

    # callback request queues work for the runtime
    m3 = AmiMapper()
    m3.feed(vk(1, "offered", lid="8.1"))
    m3.feed(vk(2, "callback.offered", "5", queue="clinic-appts", lid="8.1"))
    r = m3.feed(vk(5, "callback.requested", "3125550177", "clinic-appts", lid="8.1"))
    assert r[0].type == "call.callback.requested" and r[0].data["callback_number"] == "3125550177"
    assert m3.callbacks[0]["queue"] == "clinic-appts" and m3.callbacks[0]["linkedid"] == "8.1"
    assert m3.feed({"Event": "Hangup", "Uniqueid": "8.1", "Timestamp": "6"})[0].data["result"] == "callback"

    # blocked by the preroute gate
    m4 = AmiMapper()
    m4.feed(vk(1, "offered", lid="7.1")); m4.feed(vk(1.5, "blocked", "inbound-blocklist", lid="7.1"))
    e = m4.feed({"Event": "Hangup", "Uniqueid": "7.1", "Timestamp": "2", "Cause-txt": "Call Rejected"})
    assert e[0].data["result"] == "blocked" and e[0].data["blocked"] == "inbound-blocklist"

    # noise: unknown calls / events never raise or publish
    assert m.feed({"Event": "VarSet"}) == [] and m.feed(vk(1, "ivr.step", "x", lid="nope.1")) == []
    assert m.feed({"Event": "AgentConnect", "Linkedid": "nope", "Uniqueid": "nope"}) == []


def test_agent_states_dedup(tmp_path):
    m = AmiMapper()
    add = {"Event": "QueueMemberAdded", "Timestamp": "1", "Queue": "clinic-appts", "Interface": "Local/1001@agent-sim/n",
           "MemberName": "Alicia Moreno", "Paused": "0"}
    assert m.feed(add)[0].data["state"] == "ready"
    assert m.feed(dict(add, Queue="clinic-es")) == []                      # same agent, other queue: no duplicate
    p = m.feed({"Event": "QueueMemberPause", "Queue": "clinic-es", "Interface": "Local/1001@agent-sim/n", "Paused": "1", "Reason": "Lunch"})
    assert p[0].data == {"state": "paused", "reason": "Lunch", "name": "Alicia Moreno"} and p[0].tenant == "clinic"
    assert m.feed({"Event": "QueueMemberStatus", "Interface": "Local/1001@agent-sim/n", "Status": "2", "Paused": "1"}) == []
    assert m.feed({"Event": "QueueMemberPause", "Interface": "Local/1001@agent-sim/n", "Paused": "0"})[0].data["state"] == "ready"
    assert m.feed({"Event": "QueueMemberStatus", "Interface": "Local/1001@agent-sim/n", "Status": "2", "Paused": "0"})[0].data["state"] == "on_call"
    assert agent_from({"Location": "Local/1105@agent-sim/n"}) == "1105" and agent_from({"MemberName": "1001"}) == "1001"


def test_recording_ready_only_for_real_file(tmp_path):
    import wave
    m = AmiMapper(rec_dir=str(tmp_path))
    m.feed(vk(1, "offered"))
    assert m.feed(vk(8, "rec", f"{tmp_path}/clinic/{LID}.wav")) == [] and m.recordings == [{"linkedid": LID, "file": f"{tmp_path}/clinic/{LID}.wav"}]
    assert m.recording_event(LID) is None                                   # nothing on disk yet (call never bridged)
    (tmp_path / "clinic").mkdir()
    f = tmp_path / "clinic" / f"{LID}.wav"
    f.write_bytes(b"RIFF" + b"\0" * 40)                                      # header only = no audio
    assert m.recording_event(LID) is None
    with wave.open(str(f), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(b"\0\0" * 16000)
    e = m.recording_event(LID)
    assert e.type == "call.recording.ready" and e.data["uri"].endswith(f"clinic/{LID}.wav") and e.data["seconds"] == 2.0
    e.validate()
    assert m.recording_event("unknown.1") is None


def test_topology_is_consistent():
    for iv, spec in T.IVRS.items():
        assert spec["tenant"] in T.TENANTS and T.TENANTS[spec["tenant"]]["ivr"] == iv
        for d, (node, (kind, arg)) in spec["menu"].items():
            assert kind in ("queue", "self") and (arg in T.QUEUES if kind == "queue" else arg in ("refill", "outage", "balance"))
    for a in T.AGENTS:
        assert all(q in T.QUEUES and T.QUEUES[q]["tenant"] == a["tenant"] for q in a["queues"])
    assert all(q in T.DISPOSITIONS for q in T.QUEUES)
    nums = [d for t in T.TENANTS.values() for d in t["dids"]] + synthetic.BLOCKED_ANI
    nums += [c["ani"] for t in T.TENANTS for c in synthetic.contacts(t)]
    assert all(re.fullmatch(r"\d{3}5550(1\d\d)", n) for n in nums), "every number must be a fictional NXX-555-01xx"
    assert len({c["ani"] for t in T.TENANTS for c in synthetic.contacts(t)}) == 240


def test_labgen_renders_without_leaking(tmp_path):
    env = {"IVR_AMI_USER": "amiuser", "IVR_AMI_SECRET": "s3cr3t-ami", "IVR_AGENT_SIP_PASS": "s3cr3t-sip"}
    files = labgen.render(tmp_path, env)
    assert files == ["extensions.conf", "manager.conf", "pjsip.conf", "queues.conf"]
    ext = (tmp_path / "extensions.conf").read_text()
    for t, c in T.TENANTS.items():
        for did in c["dids"]:
            assert f"exten => {did},1," in ext
    for q in T.QUEUES:
        assert f"[{q}](lab-queue)" in (tmp_path / "queues.conf").read_text() and f"CBAT_{q}=" in ext
    # every IVR digit has an extension, every extension a destination context that exists
    ctxs = set(re.findall(r"^\[([^\]]+)\]", ext, re.M))
    for g in re.findall(r"Goto\(([a-z0-9-]+),s,1\)", ext):
        assert g in ctxs, g
    assert (tmp_path / "manager.conf").read_text().count("permit = 127.0.0.1/255.255.255.255") == 1
    assert "bind = 127.0.0.1:5060" in (tmp_path / "pjsip.conf").read_text()
    if os.name == "posix":   # the lab is Linux-only; Windows chmod cannot express 0640
        assert stat.S_IMODE((tmp_path / "manager.conf").stat().st_mode) == 0o640
    assert "s3cr3t" not in ext and "s3cr3t" not in (tmp_path / "queues.conf").read_text()


# ------------------------------------------------------------------------------------------------ FastAGI
class FakeAsterisk:
    """Speaks the AGI protocol from Asterisk's side: sends the env, answers GET VARIABLE from a dict, records SETs."""

    def __init__(self, port, script, chan):
        self.port, self.script, self.chan, self.sets = port, script, dict(chan), {}

    async def run(self):
        r, w = await asyncio.open_connection("127.0.0.1", self.port)
        w.write(f"agi_request: agi://127.0.0.1:{self.port}/{self.script}\nagi_network_script: {self.script}\n"
                f"agi_callerid: {self.chan.get('ANI', '')}\nagi_uniqueid: 1.1\n\n".encode())
        await w.drain()
        while True:
            line = await r.readline()
            if not line:
                break
            cmd = line.decode().strip()
            if cmd.startswith("GET VARIABLE"):
                v = self.chan.get(cmd.split()[2])
                w.write((f"200 result=1 ({v})\n" if v is not None else "200 result=0\n").encode())
            elif cmd.startswith("SET VARIABLE"):
                _, _, name, val = cmd.split(" ", 3)
                self.sets[name] = val.strip('"')
                w.write(b"200 result=1\n")
            else:
                w.write(b"200 result=0\n")
            await w.drain()
        w.close()
        return self.sets


def run_agi(rt, script, **chan):
    async def go():
        await rt.agi.start()
        port = rt.agi._server.sockets[0].getsockname()[1]
        try:
            return await asyncio.wait_for(FakeAsterisk(port, script, chan).run(), 10)
        finally:
            await rt.agi.stop()
    return asyncio.run(go())


@pytest.fixture
def rt(tmp_path):
    from vicikit.platform import Decision, PlatformContext
    from vicikit.modules.inbound.runtime import InboundRuntime
    ctx = PlatformContext(state_dir=tmp_path, modules={"inbound": {"agi_port": 0, "blocked_ani": ["3125550166"]}}, env={})
    return InboundRuntime(ctx, env={})


def test_agi_preroute_gate_and_audit(rt):
    ok = run_agi(rt, "preroute", ANI="3125550150", DID="3125550110", TENANT="clinic", **{"CDR(linkedid)": "55.1"})
    assert ok == {"GATE": "allow", "GATE_REASON": ""}
    bad = run_agi(rt, "preroute", ANI="3125550166", DID="3125550110", TENANT="clinic", **{"CDR(linkedid)": "55.2"})
    assert bad["GATE"] == "deny" and "inbound-blocklist" in bad["GATE_REASON"]
    decisions = [e for e in rt.ctx.bus.read(types=["compliance.decision"])]
    assert [d.data["allowed"] for d in decisions] == [True, False]
    assert decisions[1].call_id == "asterisk:55.2" and decisions[1].source == "inbound" and decisions[1].tenant == "clinic"


def test_agi_prerecord_follows_compliance_gate(rt):
    from vicikit.platform import Decision
    assert run_agi(rt, "prerecord", ANI="3125550150", DID="3125550110", TENANT="clinic", **{"CDR(linkedid)": "1.1"})["REC_OK"] == "1"
    rt.ctx.bus.register_gate("prerecord", lambda p: Decision(False, ["two-party-consent"]), name="consent")
    assert run_agi(rt, "prerecord", ANI="3125550150", DID="3125550110", TENANT="clinic", **{"CDR(linkedid)": "1.2"})["REC_OK"] == "0"


def test_agi_lookup_and_self_service(rt):
    vip = next(c for c in synthetic.contacts("clinic") if c["tier"] == "vip")
    s = run_agi(rt, "lookup", ANI=vip["ani"])
    assert s["CUST_ID"] == vip["contact_id"] and s["CUST_TIER"] == "vip" and s["QUEUE_PRIO"] == "3"
    unk = run_agi(rt, "lookup", ANI="9995550100")
    assert unk["CUST_TIER"] == "unknown" and unk["CUST_ID"] == ""
    c = synthetic.contacts("utility")[0]
    assert run_agi(rt, "balance", ACCT=c["account"])["ACCT_OK"] == "1" and run_agi(rt, "balance", ACCT="000000")["ACCT_OK"] == "0"
    assert run_agi(rt, "outage", ZIP="60601")["OUTAGE_KNOWN"] == "1" and run_agi(rt, "outage", ZIP="99999")["OUTAGE_KNOWN"] == "0"
    r = synthetic.contacts("clinic")[0]["rx"]
    assert run_agi(rt, "rx", RX=r)["RX_OK"] == "1" and run_agi(rt, "rx", RX="000000")["RX_OK"] == "0"


def test_agi_prerecord_passes_announcement_to_gate(rt):
    """All-party-consent states: the compliance prerecord gate allows recording only after the IVR's disclosure."""
    from vicikit.platform import Decision
    seen = []
    rt.ctx.bus.register_gate("prerecord", lambda p: (seen.append(p.get("announced")),
                                                     Decision(bool(p.get("announced")), [] if p.get("announced") else ["RECORDING_CONSENT:IL"]))[1],
                             name="consent")
    base = dict(ANI="3125550150", DID="3125550110", TENANT="clinic")
    assert run_agi(rt, "prerecord", REC_ANNOUNCED="1", **base, **{"CDR(linkedid)": "2.1"})["REC_OK"] == "1"
    assert run_agi(rt, "prerecord", **base, **{"CDR(linkedid)": "2.2"})["REC_OK"] == "0"
    assert seen == [True, False]


def test_dialplan_announces_before_recording():
    from vicikit.modules.inbound import labgen
    import inspect
    src = inspect.getsource(labgen)
    # announced only when the prompt really played
    i_play, i_set, i_agi = (src.index("Playback(conf-now-recording)"),
                            src.index('"${{PLAYBACKSTATUS}}"="SUCCESS"]?Set(REC_ANNOUNCED=1)'),
                            src.index("AGI({AGI}/prerecord)"))
    assert i_play < i_set < i_agi
