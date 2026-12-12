"""QA store: SQLite tables (``qa_*``) that live in the platform's shared analytics database when one is
configured (so QA joins agent_daily / list_daily on day + agent / list), or in a standalone file."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

SCHEMA = """
CREATE TABLE IF NOT EXISTS qa_calls (
  call_id TEXT PRIMARY KEY, source TEXT, campaign_id TEXT, list_id TEXT, list_type TEXT, agent TEXT, team TEXT,
  persona TEXT, started_at TEXT, day TEXT, hour INTEGER, duration REAL, audio_path TEXT, stereo INTEGER,
  engine TEXT, transcribe_sec REAL, score REAL, raw_score REAL, passed INTEGER, auto_failed INTEGER,
  synthetic INTEGER DEFAULT 0, wer REAL, diar_acc REAL, outcome TEXT, truth_path TEXT, scored_at TEXT,
  card_json TEXT, transcript_json TEXT, status TEXT DEFAULT 'scored', error TEXT);
CREATE INDEX IF NOT EXISTS qa_calls_day ON qa_calls(day);
CREATE INDEX IF NOT EXISTS qa_calls_agent ON qa_calls(agent, day);
CREATE TABLE IF NOT EXISTS qa_results (
  call_id TEXT, criterion TEXT, applicable INTEGER, passed INTEGER, score REAL, critical INTEGER,
  truth INTEGER, PRIMARY KEY (call_id, criterion));
CREATE TABLE IF NOT EXISTS qa_flags (
  id INTEGER PRIMARY KEY AUTOINCREMENT, call_id TEXT, criterion TEXT, severity TEXT, kind TEXT, phrase TEXT,
  t REAL, text TEXT, agent TEXT, team TEXT, campaign_id TEXT, list_id TEXT, list_type TEXT, day TEXT,
  created_at TEXT, published INTEGER DEFAULT 0, UNIQUE (call_id, criterion, kind, t));
CREATE TABLE IF NOT EXISTS qa_coaching (
  id INTEGER PRIMARY KEY AUTOINCREMENT, agent TEXT, team TEXT, persona TEXT, criterion TEXT, status TEXT,
  priority REAL, calls INTEGER, last_call_id TEXT, first_seen TEXT, last_seen TEXT, coach TEXT, note TEXT,
  closed_at TEXT, closed_by TEXT);
CREATE INDEX IF NOT EXISTS qa_coaching_open ON qa_coaching(status, agent);
CREATE TABLE IF NOT EXISTS qa_coaching_calls (item_id INTEGER, call_id TEXT, PRIMARY KEY (item_id, call_id));
CREATE TABLE IF NOT EXISTS qa_calibration (
  session_id TEXT, call_id TEXT, reviewer TEXT, criterion TEXT, passed INTEGER, created_at TEXT,
  PRIMARY KEY (session_id, call_id, reviewer, criterion));
CREATE TABLE IF NOT EXISTS qa_agent_daily (
  day TEXT, agent TEXT, campaign_id TEXT, team TEXT, persona TEXT, calls INTEGER, avg_score REAL, pass_rate REAL,
  critical_flags INTEGER, auto_fails INTEGER, PRIMARY KEY (day, agent, campaign_id));
CREATE TABLE IF NOT EXISTS qa_meta (key TEXT PRIMARY KEY, value TEXT);
"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class QAStore:
    def __init__(self, path: str):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        with self.tx() as c:
            c.executescript(SCHEMA)

    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA busy_timeout=30000")
            self._local.c = c
        return c

    @contextmanager
    def tx(self):
        c = self.db
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise

    def q(self, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Sequence = ()) -> Optional[Dict[str, Any]]:
        r = self.db.execute(sql, params).fetchone()
        return dict(r) if r else None

    def meta(self, key: str, default=None):
        r = self.one("SELECT value FROM qa_meta WHERE key=?", (key,))
        return json.loads(r["value"]) if r else default

    def set_meta(self, key: str, value) -> None:
        with self.tx() as c:
            c.execute("INSERT OR REPLACE INTO qa_meta VALUES (?,?)", (key, json.dumps(value)))

    # ----------------------------------------------------------------- writes
    def save_call(self, row: Dict[str, Any], results: Iterable[Dict[str, Any]]) -> None:
        cols = [k for k in row]
        with self.tx() as c:
            c.execute(f"INSERT OR REPLACE INTO qa_calls ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      [row[k] for k in cols])
            c.execute("DELETE FROM qa_results WHERE call_id=?", (row["call_id"],))
            c.executemany("INSERT INTO qa_results VALUES (?,?,?,?,?,?,?)",
                          [(row["call_id"], r["criterion"], r["applicable"], r["passed"], r["score"], r["critical"],
                            r.get("truth")) for r in results])

    def add_flags(self, flags: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        new = []
        with self.tx() as c:
            for f in flags:
                cur = c.execute("INSERT OR IGNORE INTO qa_flags (call_id, criterion, severity, kind, phrase, t, text, agent,"
                                " team, campaign_id, list_id, list_type, day, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                (f["call_id"], f["criterion"], f["severity"], f["kind"], f.get("phrase", ""), f.get("t", 0.0),
                                 f.get("text", ""), f.get("agent"), f.get("team"), f.get("campaign_id"), f.get("list_id"),
                                 f.get("list_type"), f.get("day"), now_iso()))
                if cur.rowcount:
                    new.append({**f, "id": cur.lastrowid})
        return new

    def mark_published(self, ids: Sequence[int]) -> None:
        if ids:
            with self.tx() as c:
                c.execute(f"UPDATE qa_flags SET published=1 WHERE id IN ({','.join('?' * len(ids))})", list(ids))

    def rollup_agent_daily(self, days: Optional[Sequence[str]] = None) -> int:
        where, params = "", []
        if days:
            where = f"WHERE day IN ({','.join('?' * len(days))})"
            params = list(days)
        rows = self.q(f"""SELECT day, agent, campaign_id, MAX(team) team, MAX(persona) persona, COUNT(*) calls,
                          AVG(score) avg_score, AVG(passed) pass_rate, SUM(auto_failed) auto_fails
                          FROM qa_calls {where} {'AND' if where else 'WHERE'} status='scored' GROUP BY day, agent, campaign_id""",
                      params)
        flags = {(r["day"], r["agent"], r["campaign_id"]): r["n"] for r in self.q(
            f"SELECT day, agent, campaign_id, COUNT(*) n FROM qa_flags {where} {'AND' if where else 'WHERE'} severity='critical' "
            "GROUP BY day, agent, campaign_id", params)}
        with self.tx() as c:
            if days:
                c.execute(f"DELETE FROM qa_agent_daily {where}", params)
            else:
                c.execute("DELETE FROM qa_agent_daily")
            c.executemany("INSERT INTO qa_agent_daily VALUES (?,?,?,?,?,?,?,?,?,?)",
                          [(r["day"], r["agent"], r["campaign_id"], r["team"], r["persona"], r["calls"],
                            round(r["avg_score"] or 0, 2), round(r["pass_rate"] or 0, 3),
                            flags.get((r["day"], r["agent"], r["campaign_id"]), 0), r["auto_fails"] or 0) for r in rows])
        return len(rows)
