"""Asterisk AMI events -> ``vicikit.event/1`` (pure, stateful, unit-testable with recorded AMI dicts).

Two sources are merged per call, keyed by the caller channel's Linkedid:
  * dialplan ``UserEvent(VK, Type: ...)`` for things only the dialplan knows (IVR nodes, callbacks, dispositions)
  * native app_queue / channel events (QueueCallerJoin, AgentConnect, AgentComplete, QueueCallerAbandon, Hangup,
    MixMonitorStop, QueueMember*) for the ACD facts.
The mapper never talks to Asterisk or the bus; ``feed(msg)`` returns the events to publish.
"""
from __future__ import annotations

import os
import re
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ...platform.events import Event
from . import tenants as T

QUEUE_FAIL = {"TIMEOUT", "FULL", "JOINEMPTY", "LEAVEEMPTY", "JOINUNAVAIL", "LEAVEUNAVAIL", "CONTINUE"}
MEMBER_STATE = {"1": "ready", "2": "on_call", "3": "on_call", "5": "unavailable", "6": "ringing", "7": "on_call", "8": "on_hold"}
_agent_re = re.compile(r"Local/(\d+)@")


def agent_from(msg: Dict[str, str]) -> Optional[str]:
    for k in ("Interface", "Location", "MemberName", "StateInterface"):
        m = _agent_re.search(msg.get(k, ""))
        if m:
            return m.group(1)
    mn = msg.get("MemberName", "")
    return mn if mn.isdigit() else None


@dataclass
class CallState:
    call_id: str
    tenant: Optional[str] = None
    did: Optional[str] = None
    ani: Optional[str] = None
    ivr: Optional[str] = None
    queue: Optional[str] = None
    agent: Optional[str] = None
    offered: float = 0.0
    queued: Optional[float] = None
    answered: Optional[float] = None
    wait: Optional[float] = None
    talk: Optional[float] = None
    path: List[str] = field(default_factory=list)
    outcome: Optional[str] = None
    blocked: Optional[str] = None
    abandoned: bool = False
    callback_of: Optional[str] = None
    contact_id: Optional[str] = None
    disposition: Optional[str] = None
    ended: bool = False
    tier: Optional[str] = None
    ended_ts: float = 0.0


class AmiMapper:
    def __init__(self, system: str = "asterisk", source: str = "inbound", clock=time.time, rec_dir: str = "/opt/ivrlab/recordings"):
        self.system, self.source, self.clock, self.rec_dir = system, source, clock, rec_dir
        self.calls: Dict[str, CallState] = {}        # linkedid -> state
        self.agents: Dict[str, tuple] = {}           # agent -> (state, reason)
        self.callbacks: List[Dict[str, Any]] = []    # requests the runtime must place later
        self.recordings: List[Dict[str, Any]] = []   # recordings to announce once the file is complete
        self.stats = {"events_in": 0, "events_out": 0, "ignored": 0}

    # ------------------------------------------------------------------ helpers
    def _ts(self, msg) -> float:
        try:
            return float(msg["Timestamp"])
        except (KeyError, ValueError):
            return self.clock()

    def _ev(self, typ: str, st: CallState, ts: float, data: Optional[dict] = None, **kw) -> Event:
        base = dict(type=typ, source=self.source, call_id=st.call_id, system=self.system, direction="inbound", ts=ts,
                    tenant=st.tenant, queue=kw.pop("queue", st.queue), agent=kw.pop("agent", st.agent),
                    ani=st.ani, dnis=st.did, contact_id=st.contact_id, data=data or {})
        base.update(kw)
        return Event(**base)

    def _state(self, linkedid: str, create: bool = False) -> Optional[CallState]:
        st = self.calls.get(linkedid)
        if st is None and create:
            st = self.calls[linkedid] = CallState(call_id=f"{self.system}:{linkedid}")
        return st

    # ------------------------------------------------------------------ entry point
    def feed(self, msg: Dict[str, str]) -> List[Event]:
        self.stats["events_in"] += 1
        if len(self.calls) > 400:      # forget finished calls (keep a tail for late MixMonitorStop)
            cutoff = self.clock() - 300
            for k in [k for k, v in self.calls.items() if v.ended and v.ended_ts < cutoff]:
                del self.calls[k]
        name = msg.get("Event", "")
        fn = getattr(self, "_on_" + name, None)
        if name == "UserEvent":
            fn = self._on_vk if msg.get("UserEvent") == "VK" else None
        if fn is None:
            self.stats["ignored"] += 1
            return []
        out = fn(msg, self._ts(msg)) or []
        self.stats["events_out"] += len(out)
        return out

    # ------------------------------------------------------------------ dialplan events
    def _on_vk(self, m, ts):
        lid = m.get("Linkedid") or m.get("Uniqueid")
        typ, a, b, c = m.get("Type", ""), m.get("A", ""), m.get("B", ""), m.get("C", "")
        if typ == "offered":
            st = self._state(lid, create=True)
            st.offered, st.tenant, st.did = ts, m.get("Tenant") or None, m.get("Did") or None
            st.ani = m.get("Ani") or None
            if a == "callback-of":
                st.callback_of = f"{self.system}:{b}"
            return [self._ev("call.offered", st, ts, {"did": st.did, "trunk": "labpstn",
                                                      **({"callback_of": st.callback_of} if st.callback_of else {})})]
        st = self._state(lid)
        if st is None:
            return []
        st.ivr = m.get("Ivr") or st.ivr
        qn = m.get("Queue") or None
        if typ == "rec":
            self.recordings.append({"linkedid": lid, "file": a})
            return []
        if typ == "contact":
            st.contact_id, st.tier = a or None, b or None
            return []
        if typ == "ivr.enter":
            st.path.append(f"enter:{a}")
            return [self._ev("call.ivr.enter", st, ts, {"ivr": st.ivr, "node": a})]
        if typ == "ivr.step":
            st.path.append(f"{a}" + (f"={b}" if b else ""))
            return [self._ev("call.ivr.step", st, ts, {"ivr": st.ivr, "node": a, "digit": b or None, "next": c or None})]
        if typ == "ivr.exit":
            st.outcome = a
            if a in ("queue", "default-route", "self-service-failed", "callback", "after-hours") and b in T.QUEUES:
                st.queue = b
            return [self._ev("call.ivr.exit", st, ts, {"ivr": st.ivr, "outcome": a, "to": b or None, "path": list(st.path)})]
        if typ == "blocked":
            st.blocked = a or "blocked"
            return []
        if typ == "callback.offered":
            st.queue = qn or st.queue
            return [self._ev("call.callback.offered", st, ts, {"queue": st.queue, "waiting": _int(a)})]
        if typ == "callback.requested":
            st.queue = b or qn or st.queue
            st.outcome = "callback"
            self.callbacks.append({"call_id": st.call_id, "linkedid": lid, "number": a, "queue": st.queue,
                                   "tenant": st.tenant, "did": st.did, "ts": ts})
            return [self._ev("call.callback.requested", st, ts, {"queue": st.queue, "callback_number": a})]
        if typ == "queue.result":
            if a in QUEUE_FAIL and not st.abandoned and st.answered is None:
                st.abandoned = True
                w = (ts - st.queued) if st.queued else 0.0
                st.wait = w
                return [self._ev("call.abandoned", st, ts, {"queue": st.queue, "wait": round(w, 2), "reason": a.lower()})]
            return []
        if typ == "disposition":
            st.disposition = a
            ag = b or st.agent
            return [self._ev("call.dispositioned", st, ts, {"disposition": a}, agent=ag,
                             queue=qn or st.queue)]
        return []

    # ------------------------------------------------------------------ native queue events
    def _on_QueueCallerJoin(self, m, ts):
        st = self._state(m.get("Linkedid") or m.get("Uniqueid"))
        if st is None:
            return []
        st.queue, st.queued = m.get("Queue"), ts
        return [self._ev("call.queued", st, ts, {"queue": st.queue, "position": _int(m.get("Position")),
                                                 "count": _int(m.get("Count")), "tier": st.tier})]

    def _on_AgentConnect(self, m, ts):
        st = self._state(m.get("Linkedid") or m.get("Uniqueid"))
        if st is None:
            return []
        st.queue, st.agent, st.answered = m.get("Queue") or st.queue, agent_from(m), ts
        st.wait = _float(m.get("HoldTime"), (ts - st.queued) if st.queued else 0.0)
        return [self._ev("call.answered", st, ts, {"queue": st.queue, "agent": st.agent, "wait": st.wait,
                                                   "ring": _float(m.get("RingTime"), 0.0)})]

    def _on_AgentComplete(self, m, ts):
        st = self._state(m.get("Linkedid") or m.get("Uniqueid"))
        if st is not None:
            st.talk = _float(m.get("TalkTime"), 0.0)
        return []

    def _on_QueueCallerAbandon(self, m, ts):
        st = self._state(m.get("Linkedid") or m.get("Uniqueid"))
        if st is None or st.abandoned:
            return []
        st.abandoned, st.queue = True, m.get("Queue") or st.queue
        st.wait = _float(m.get("HoldTime"), 0.0)
        return [self._ev("call.abandoned", st, ts, {"queue": st.queue, "wait": st.wait,
                                                    "position": _int(m.get("Position")),
                                                    "original_position": _int(m.get("OriginalPosition")),
                                                    "reason": "caller-hangup"})]

    def _on_Hangup(self, m, ts):
        uid = m.get("Uniqueid")
        st = self.calls.get(uid)
        if st is None or st.ended:        # only the caller leg (Uniqueid == Linkedid) ends a call
            return []
        st.ended, st.ended_ts = True, ts
        total = ts - st.offered if st.offered else 0.0
        wait = st.wait if st.wait is not None else 0.0
        talk = st.talk if st.talk is not None else (ts - st.answered if st.answered else 0.0)
        cause = m.get("Cause-txt") or m.get("Cause") or ""
        reason = ("blocked" if st.blocked else "abandoned" if st.abandoned else "answered" if st.answered
                  else "callback" if st.outcome == "callback" else st.outcome or "ivr")
        ev = self._ev("call.ended", st, ts, {"wait": round(wait, 2), "talk": round(talk, 2), "hold": 0.0, "wrap": 0.0,
                                            "total": round(total, 2), "cause": cause, "result": reason,
                                            "outcome": st.outcome, **({"blocked": st.blocked} if st.blocked else {})})
        # keep a short tail so late MixMonitorStop can still be attributed, then forget
        return [ev]

    def recording_event(self, linkedid: str, f: Optional[str] = None) -> Optional[Event]:
        """``call.recording.ready`` for a finished recording; None unless the file really exists and has audio."""
        st = self.calls.get(linkedid)
        if st is None:
            return None
        f = f or f"{self.rec_dir}/{st.tenant}/{linkedid}.wav"
        if not os.path.exists(f) or os.path.getsize(f) <= 44:
            return None
        return self._ev("call.recording.ready", st, self.clock(), {"uri": "file://" + f, "format": f.rsplit(".", 1)[-1],
                                                                     "seconds": wav_seconds(f)})

    # ------------------------------------------------------------------ agent events
    def _agent_event(self, agent, state, reason, ts, queue=None):
        if not agent or self.agents.get(agent) == (state, reason):
            return []
        self.agents[agent] = (state, reason)
        a = T.agent_by_id(agent)
        return [Event(type="agent.state", source=self.source, system=self.system, direction="none", ts=ts, agent=agent,
                      tenant=a["tenant"] if a else None,
                      data={"state": state, "reason": reason, "name": a["name"] if a else None})]

    def _on_QueueMemberAdded(self, m, ts):
        ag = agent_from(m)
        return self._agent_event(ag, "paused" if m.get("Paused") == "1" else "ready", m.get("PausedReason") or None, ts,
                                 m.get("Queue"))

    def _on_QueueMemberRemoved(self, m, ts):
        return self._agent_event(agent_from(m), "logged_out", None, ts, m.get("Queue"))

    def _on_QueueMemberPause(self, m, ts):
        ag = agent_from(m)
        if m.get("Paused") == "1":
            return self._agent_event(ag, "paused", m.get("Reason") or "pause", ts, m.get("Queue"))
        return self._agent_event(ag, "ready", None, ts, m.get("Queue"))

    def _on_QueueMemberStatus(self, m, ts):
        ag = agent_from(m)
        if m.get("Paused") == "1":
            return []
        st = MEMBER_STATE.get(m.get("Status", ""))
        if not st or st == "unavailable":
            return []
        return self._agent_event(ag, st, None, ts, m.get("Queue"))


def _int(v, d=None):
    try:
        return int(v)
    except (TypeError, ValueError):
        return d


def _float(v, d=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def wav_seconds(path: str) -> Optional[float]:
    try:
        with wave.open(path, "rb") as w:
            return round(w.getnframes() / float(w.getframerate()), 2)
    except (OSError, EOFError, RuntimeError, wave.Error, ZeroDivisionError):   # missing, damaged or not a WAV
        return None
