"""Platform event bus: in-process pub/sub + a durable, multi-process event log + synchronous gates.

* ``publish(event)``: validates, appends to the durable log (SQLite WAL, safe for several processes), then calls
  in-process subscribers whose pattern matches (fnmatch: ``call.*``, ``call.ivr.*``, ``*``). A failing
  subscriber is logged and never breaks the publisher.
* ``read(after_seq, types=..., limit=...)`` / ``consume(consumer, ...)``: other processes (a compliance worker,
  the QA transcriber, a CRM sync job) poll the log with their own stored cursor, so nothing is lost across
  restarts and modules stay decoupled.
* ``gate(name, payload)``: request/response for decisions that must happen *before* an action, e.g.
  ``predial`` (outbound) or ``preroute`` (inbound). Every registered gate handler is asked; the call is allowed
  only if all allow. No handler -> allowed with reason ``no-gate``. Each decision is published as
  ``compliance.decision`` so it is auditable. This is the hook the compliance module implements.
"""
from __future__ import annotations

import fnmatch
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional

from .events import Event

log = logging.getLogger(__name__)

Handler = Callable[[Event], None]


@dataclass
class Decision:
    allowed: bool
    reasons: List[str] = field(default_factory=list)
    by: List[str] = field(default_factory=list)          # gate handler names that were consulted
    data: Dict[str, Any] = field(default_factory=dict)
    corr: Optional[str] = None                           # event_id of the published compliance.decision

    def to_dict(self):
        return {"allowed": self.allowed, "reasons": self.reasons, "by": self.by, "data": self.data, "corr": self.corr}


GateHandler = Callable[[Dict[str, Any]], "Decision"]

_DDL = """
CREATE TABLE IF NOT EXISTS events (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  event_id TEXT UNIQUE NOT NULL,
  ts REAL NOT NULL, type TEXT NOT NULL, source TEXT NOT NULL,
  call_id TEXT, tenant TEXT, queue TEXT, agent TEXT,
  body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_events_type_seq ON events(type, seq);
CREATE INDEX IF NOT EXISTS ix_events_call ON events(call_id);
CREATE INDEX IF NOT EXISTS ix_events_ts ON events(ts);
CREATE TABLE IF NOT EXISTS cursors (consumer TEXT PRIMARY KEY, seq INTEGER NOT NULL, updated REAL);
"""


class EventLog:
    """Durable append-only log (SQLite WAL). Thread-safe; several processes may append and read."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self._conn() as c:
            c.executescript(_DDL)

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=30, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.c = c
        return c

    def append(self, ev: Event) -> int:
        body = ev.to_json()
        cur = self._conn().execute(
            "INSERT OR IGNORE INTO events(event_id, ts, type, source, call_id, tenant, queue, agent, body) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (ev.event_id, ev.ts, ev.type, ev.source, ev.call_id, ev.tenant, ev.queue, ev.agent, body))
        if cur.rowcount == 0:   # duplicate event_id: idempotent publish
            row = self._conn().execute("SELECT seq FROM events WHERE event_id=?", (ev.event_id,)).fetchone()
            return int(row[0])
        return int(cur.lastrowid)

    def append_many(self, evs: Iterable[Event]) -> int:
        c = self._conn()
        rows = [(e.event_id, e.ts, e.type, e.source, e.call_id, e.tenant, e.queue, e.agent, e.to_json()) for e in evs]
        c.execute("BEGIN")
        try:
            c.executemany("INSERT OR IGNORE INTO events(event_id, ts, type, source, call_id, tenant, queue, agent, body) "
                          "VALUES (?,?,?,?,?,?,?,?,?)", rows)
            c.execute("COMMIT")
        except Exception:
            c.execute("ROLLBACK")
            raise
        return len(rows)

    def read(self, after_seq: int = 0, types: Optional[List[str]] = None, limit: int = 1000,
             call_id: Optional[str] = None) -> List[Event]:
        q, args = "SELECT seq, body FROM events WHERE seq > ?", [after_seq]
        if call_id:
            q += " AND call_id = ?"
            args.append(call_id)
        q += " ORDER BY seq LIMIT ?"
        out: List[Event] = []
        # Type filter in Python so glob patterns work. Page through the log until `limit` matches or the log ends, so a
        # sparse type (e.g. call.recording.ready among millions of rows) is never missed.
        page, cursor = max(limit, 500) if not types else max(limit * 20, 2000), after_seq
        while len(out) < limit:
            rows = self._conn().execute(q, [cursor] + args[1:] + [page]).fetchall()
            for seq, body in rows:
                cursor = seq
                ev = Event.from_dict(json.loads(body))
                ev.seq = seq
                if types and not any(fnmatch.fnmatchcase(ev.type, p) for p in types):
                    continue
                out.append(ev)
                if len(out) >= limit:
                    return out
            if len(rows) < page or not types:
                break
        return out

    def last_seq(self) -> int:
        r = self._conn().execute("SELECT COALESCE(MAX(seq),0) FROM events").fetchone()
        return int(r[0])

    def cursor(self, consumer: str) -> int:
        r = self._conn().execute("SELECT seq FROM cursors WHERE consumer=?", (consumer,)).fetchone()
        return int(r[0]) if r else 0

    def set_cursor(self, consumer: str, seq: int) -> None:
        self._conn().execute("INSERT INTO cursors(consumer, seq, updated) VALUES (?,?,?) "
                             "ON CONFLICT(consumer) DO UPDATE SET seq=excluded.seq, updated=excluded.updated",
                             (consumer, seq, time.time()))

    def count(self, type_prefix: str = "") -> int:
        r = self._conn().execute("SELECT COUNT(*) FROM events WHERE type LIKE ?", (type_prefix + "%",)).fetchone()
        return int(r[0])


class EventBus:
    def __init__(self, log_path=None, *, durable: bool = True):
        self.log = EventLog(log_path) if (durable and log_path) else None
        self._subs: List[tuple] = []        # (pattern, handler, name)
        self._gates: Dict[str, List[tuple]] = {}
        self._lock = threading.Lock()

    # ----------------------------------------------------------- pub/sub
    def subscribe(self, pattern: str, handler: Handler, name: str = "") -> None:
        with self._lock:
            self._subs.append((pattern, handler, name or getattr(handler, "__name__", "handler")))

    def publish(self, ev: Event) -> Event:
        ev.validate()
        if self.log is not None:
            ev.seq = self.log.append(ev)
        for pattern, handler, name in list(self._subs):
            if fnmatch.fnmatchcase(ev.type, pattern):
                try:
                    handler(ev)
                except Exception:  # a subscriber must never break the publisher
                    log.exception("event subscriber %s failed on %s", name, ev.type)
        return ev

    def publish_many(self, evs: List[Event], *, notify: bool = False) -> int:
        """Bulk append (simulators, backfills). Subscribers are not called unless notify=True."""
        for e in evs:
            e.validate()
        n = self.log.append_many(evs) if self.log is not None else len(evs)
        if notify:
            for e in evs:
                for pattern, handler, name in list(self._subs):
                    if fnmatch.fnmatchcase(e.type, pattern):
                        try:
                            handler(e)
                        except Exception:
                            log.exception("event subscriber %s failed", name)
        return n

    def read(self, after_seq: int = 0, types=None, limit: int = 1000, call_id=None) -> List[Event]:
        if self.log is None:
            return []
        return self.log.read(after_seq, types=types, limit=limit, call_id=call_id)

    def consume(self, consumer: str, types=None, batch: int = 500) -> Iterator[Event]:
        """Yield unseen events for ``consumer`` and advance its durable cursor after each batch."""
        if self.log is None:
            return
        while True:
            start = self.log.cursor(consumer)
            horizon = self.log.last_seq()          # sampled *before* reading: rows appended meanwhile are not skipped
            evs = self.log.read(start, types=types, limit=batch)
            if not evs:
                # read() scanned to the end of the log: advance past non-matching rows so the next poll is cheap
                self.log.set_cursor(consumer, max(start, horizon) if types else start)
                return
            for e in evs:
                yield e
            self.log.set_cursor(consumer, evs[-1].seq)

    # ----------------------------------------------------------- gates
    def register_gate(self, gate: str, handler: GateHandler, name: str = "") -> None:
        with self._lock:
            self._gates.setdefault(gate, []).append((name or getattr(handler, "__name__", "gate"), handler))

    def gates(self) -> Dict[str, List[str]]:
        return {g: [n for n, _ in hs] for g, hs in self._gates.items()}

    def gate(self, gate: str, payload: Dict[str, Any], *, source: str = "platform", call_id: Optional[str] = None,
             publish: bool = True, fail_closed: bool = True) -> Decision:
        handlers = list(self._gates.get(gate, []))
        if not handlers:
            d = Decision(True, ["no-gate"], [])
        else:
            allowed, reasons, by, data = True, [], [], {}
            for name, h in handlers:
                by.append(name)
                try:
                    r = h(payload)
                except Exception as e:  # a broken compliance gate must not silently allow
                    log.exception("gate %s/%s failed", gate, name)
                    r = Decision(not fail_closed, [f"{name}: error {e.__class__.__name__}"])
                allowed = allowed and r.allowed
                reasons += r.reasons
                data.update(r.data or {})
            d = Decision(allowed, reasons, by, data)
        if publish:
            ev = Event(type="compliance.decision", source=source, call_id=call_id,
                       direction=payload.get("direction", "none") if payload.get("direction") in
                       ("inbound", "outbound", "internal") else "none",
                       ani=payload.get("ani"), dnis=payload.get("dnis") or payload.get("phone"),
                       campaign=payload.get("campaign"), queue=payload.get("queue"), tenant=payload.get("tenant"),
                       data={"gate": gate, **d.to_dict()})
            d.corr = self.publish(ev).event_id
        return d
