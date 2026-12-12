"""Inbound facts store: per-call rows, agent state and IVR steps, rebuilt from the platform event log.

The bridge, the simulators and any other module only *publish* ``vicikit.event/1`` events. This store *consumes* them
(own durable cursor) into a small SQLite database so the dashboard, MCP tools and CLI answer questions
(wallboard, SLA, abandon rate, IVR funnel, agent time) without scanning the whole log. ``sync()`` is incremental and
safe to call from every request; ``rebuild()`` replays from seq 0 (the log is the source of truth).
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from ...platform.events import Event
from . import tenants as T

DDL = """
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS calls(
  call_id TEXT PRIMARY KEY, system TEXT, tenant TEXT, did TEXT, ani TEXT, contact_id TEXT, tier TEXT, ivr TEXT,
  queue TEXT, agent TEXT, offered REAL, ivr_exit REAL, queued REAL, answered REAL, ended REAL,
  wait REAL, talk REAL, status TEXT, result TEXT, outcome TEXT, abandon_reason TEXT, disposition TEXT,
  callback_offered INTEGER DEFAULT 0, callback_requested INTEGER DEFAULT 0, callback_placed INTEGER DEFAULT 0,
  callback_of TEXT, recording TEXT, rec_seconds REAL, path TEXT, blocked TEXT, transferred_to TEXT);
CREATE INDEX IF NOT EXISTS ix_calls_offered ON calls(offered);
CREATE INDEX IF NOT EXISTS ix_calls_status ON calls(status);
CREATE INDEX IF NOT EXISTS ix_calls_queue ON calls(queue);
CREATE TABLE IF NOT EXISTS ivr_steps(
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, ts REAL, ivr TEXT, node TEXT, digit TEXT, next TEXT, kind TEXT, tenant TEXT);
CREATE INDEX IF NOT EXISTS ix_steps_call ON ivr_steps(call_id);
CREATE TABLE IF NOT EXISTS agents(
  agent TEXT PRIMARY KEY, name TEXT, tenant TEXT, state TEXT, reason TEXT, since REAL, logins INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS agent_log(id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, ts REAL, state TEXT, reason TEXT);
CREATE INDEX IF NOT EXISTS ix_alog ON agent_log(agent, ts);
"""

TYPES = ["call.*", "agent.state"]


class InboundStore:
    def __init__(self, ctx, name: str = "inbound-facts"):
        self.ctx, self.consumer = ctx, name
        self.path = Path(ctx.module_state("inbound")) / "facts.sqlite"
        self._lock = threading.RLock()
        self._c = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30, isolation_level=None)
        self._c.row_factory = sqlite3.Row
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.executescript(DDL)

    # ------------------------------------------------------------------ sync
    def cursor(self) -> int:
        r = self._c.execute("SELECT v FROM meta WHERE k='cursor'").fetchone()
        return int(r[0]) if r else 0

    def sync(self, limit: int = 20000) -> int:
        n = 0
        with self._lock:
            while n < limit:
                evs = self.ctx.bus.read(self.cursor(), types=TYPES, limit=2000)
                if not evs:
                    # nothing matching: still advance so the next poll is cheap
                    last = self.ctx.bus.log.last_seq() if self.ctx.bus.log else 0
                    if last > self.cursor():
                        self._c.execute("INSERT OR REPLACE INTO meta VALUES('cursor',?)", (str(last),))
                    break
                self._c.execute("BEGIN")
                try:
                    for e in evs:
                        self.apply(e)
                    self._c.execute("INSERT OR REPLACE INTO meta VALUES('cursor',?)", (str(evs[-1].seq),))
                    self._c.execute("COMMIT")
                except Exception:
                    self._c.execute("ROLLBACK")
                    raise
                n += len(evs)
        return n

    def rebuild(self) -> int:
        with self._lock:
            for t in ("calls", "ivr_steps", "agents", "agent_log"):
                self._c.execute(f"DELETE FROM {t}")
            self._c.execute("DELETE FROM meta WHERE k='cursor'")
            return self.sync(limit=10 ** 9)

    # ------------------------------------------------------------------ apply one event
    def _upd(self, call_id: str, **cols):
        sets = ", ".join(f"{k}=?" for k in cols)
        self._c.execute(f"UPDATE calls SET {sets} WHERE call_id=?", [*cols.values(), call_id])

    def apply(self, e: Event) -> None:
        t, d, cid = e.type, e.data or {}, e.call_id
        if t == "agent.state":
            self._agent(e)
            return
        if not cid or e.direction not in ("inbound", "internal"):
            return
        if t == "call.offered":
            self._c.execute(
                "INSERT OR IGNORE INTO calls(call_id, system, tenant, did, ani, contact_id, offered, status, callback_of) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (cid, e.system, e.tenant, e.dnis or d.get("did"), e.ani, e.contact_id, e.ts, "ivr", d.get("callback_of")))
            return
        row = self._c.execute("SELECT * FROM calls WHERE call_id=?", (cid,)).fetchone()
        if row is None:       # events for a call we never saw offered (started mid-stream): create a stub
            self._c.execute("INSERT INTO calls(call_id, system, tenant, did, ani, offered, status) VALUES (?,?,?,?,?,?,?)",
                            (cid, e.system, e.tenant, e.dnis, e.ani, e.ts, "ivr"))
        if e.contact_id:
            self._upd(cid, contact_id=e.contact_id)
        if t in ("call.ivr.enter", "call.ivr.step", "call.ivr.exit"):
            ivr = d.get("ivr")
            if t == "call.ivr.enter":
                self._c.execute("INSERT INTO ivr_steps(call_id, ts, ivr, node, kind, tenant) VALUES (?,?,?,?,?,?)",
                                (cid, e.ts, ivr, d.get("node"), "enter", e.tenant))
                self._upd(cid, ivr=ivr)
            elif t == "call.ivr.step":
                self._c.execute("INSERT INTO ivr_steps(call_id, ts, ivr, node, digit, next, kind, tenant) VALUES (?,?,?,?,?,?,?,?)",
                                (cid, e.ts, ivr, d.get("node"), d.get("digit"), d.get("next"), "step", e.tenant))
            else:
                self._c.execute("INSERT INTO ivr_steps(call_id, ts, ivr, node, next, kind, tenant) VALUES (?,?,?,?,?,?,?)",
                                (cid, e.ts, ivr, d.get("outcome"), d.get("to"), "exit", e.tenant))
                cols = {"ivr_exit": e.ts, "outcome": d.get("outcome"), "path": json.dumps(d.get("path") or [])}
                if d.get("to") in T.QUEUES:
                    cols["queue"] = d["to"]
                self._upd(cid, **cols)
        elif t == "call.queued":
            self._upd(cid, queue=d.get("queue") or e.queue, queued=e.ts, status="queued", tier=d.get("tier"))
        elif t == "call.callback.offered":
            self._upd(cid, callback_offered=1, queue=e.queue or d.get("queue"))
        elif t == "call.callback.requested":
            self._upd(cid, callback_requested=1, queue=e.queue or d.get("queue"), status="callback")
        elif t == "call.callback.placed":
            self._upd(cid, callback_placed=1)
        elif t == "call.answered":
            self._upd(cid, answered=e.ts, agent=d.get("agent") or e.agent, queue=d.get("queue") or e.queue,
                      wait=d.get("wait"), status="answered")
        elif t == "call.abandoned":
            self._upd(cid, status="abandoned", wait=d.get("wait"), abandon_reason=d.get("reason"),
                      queue=d.get("queue") or e.queue)
        elif t == "call.transferred":
            self._upd(cid, transferred_to=str(d.get("to")))
        elif t == "call.dispositioned":
            self._upd(cid, disposition=d.get("disposition"))
            if e.agent:
                self._upd(cid, agent=e.agent)
        elif t == "call.recording.ready":
            self._upd(cid, recording=d.get("uri"), rec_seconds=d.get("seconds"))
        elif t == "call.ended":
            cur = self._c.execute("SELECT status, wait FROM calls WHERE call_id=?", (cid,)).fetchone()
            res = d.get("result") or cur["status"]
            cols = dict(ended=e.ts, talk=d.get("talk"), result=res, blocked=d.get("blocked"), status="ended")
            if cur["wait"] is None and d.get("wait") is not None:
                cols["wait"] = d.get("wait")
            self._upd(cid, **cols)

    def _agent(self, e: Event) -> None:
        a = T.agent_by_id(e.agent) or {}
        st, reason = (e.data or {}).get("state"), (e.data or {}).get("reason")
        cur = self._c.execute("SELECT state, reason FROM agents WHERE agent=?", (e.agent,)).fetchone()
        if cur is None:
            self._c.execute("INSERT INTO agents(agent, name, tenant, state, reason, since) VALUES (?,?,?,?,?,?)",
                            (e.agent, (e.data or {}).get("name") or a.get("name"), e.tenant or a.get("tenant"), st, reason, e.ts))
        elif (cur["state"], cur["reason"]) == (st, reason):
            return
        else:
            self._c.execute("UPDATE agents SET state=?, reason=?, since=? WHERE agent=?", (st, reason, e.ts, e.agent))
        self._c.execute("INSERT INTO agent_log(agent, ts, state, reason) VALUES (?,?,?,?)", (e.agent, e.ts, st, reason))

    # ------------------------------------------------------------------ query helper
    def q(self, sql: str, args: Iterable = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._c.execute(sql, list(args)).fetchall()]

    def q1(self, sql: str, args: Iterable = ()) -> Dict[str, Any]:
        r = self.q(sql, args)
        return r[0] if r else {}
