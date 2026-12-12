"""SQLite store for the built-in CRM (one file under the module's platform state dir, WAL, thread-safe).

Tables: accounts, contacts, contact_phones, leads, activities (the lead history / timeline), callbacks,
stage_history, screenpops, custom_dispositions. Everything is synthetic-data friendly: no external services.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, industry TEXT, tenant TEXT, kind TEXT DEFAULT 'household',
  city TEXT, state TEXT, website TEXT, notes TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (
  id INTEGER PRIMARY KEY AUTOINCREMENT, account_id INTEGER REFERENCES accounts(id),
  first_name TEXT, last_name TEXT, email TEXT, address1 TEXT, city TEXT, state TEXT, postal_code TEXT, tz TEXT,
  line_type TEXT, language TEXT DEFAULT 'en', tags TEXT DEFAULT '[]', fields TEXT DEFAULT '{}',
  synthetic INTEGER DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL);
CREATE INDEX IF NOT EXISTS ix_contacts_name ON contacts(last_name, first_name);
CREATE INDEX IF NOT EXISTS ix_contacts_account ON contacts(account_id);
CREATE TABLE IF NOT EXISTS contact_phones (
  contact_id INTEGER NOT NULL REFERENCES contacts(id), phone TEXT NOT NULL, kind TEXT DEFAULT 'mobile',
  is_primary INTEGER DEFAULT 0, PRIMARY KEY (contact_id, phone));
CREATE INDEX IF NOT EXISTS ix_phones_phone ON contact_phones(phone);
CREATE TABLE IF NOT EXISTS leads (
  id INTEGER PRIMARY KEY AUTOINCREMENT, contact_id INTEGER NOT NULL REFERENCES contacts(id),
  account_id INTEGER, external_id TEXT UNIQUE, tenant TEXT, industry TEXT, campaign TEXT, list_id TEXT,
  tier TEXT, source TEXT, direction TEXT DEFAULT 'outbound',
  status TEXT NOT NULL DEFAULT 'open', disposition TEXT, category TEXT DEFAULT 'new',
  pipeline TEXT, stage TEXT, stage_idx INTEGER DEFAULT 0, owner TEXT, score REAL DEFAULT 0, value REAL DEFAULT 0,
  attempts INTEGER DEFAULT 0, contacts_made INTEGER DEFAULT 0,
  consent_type TEXT, consent_ts TEXT, dnc INTEGER DEFAULT 0,
  fields TEXT DEFAULT '{}', synthetic INTEGER DEFAULT 1,
  created_at REAL NOT NULL, updated_at REAL NOT NULL, first_attempt_at REAL, last_attempt_at REAL,
  first_contact_at REAL, last_contact_at REAL, next_action_at REAL, closed_at REAL);
CREATE INDEX IF NOT EXISTS ix_leads_status ON leads(status, industry);
CREATE INDEX IF NOT EXISTS ix_leads_contact ON leads(contact_id);
CREATE INDEX IF NOT EXISTS ix_leads_owner ON leads(owner, status);
CREATE INDEX IF NOT EXISTS ix_leads_stage ON leads(pipeline, stage_idx);
CREATE INDEX IF NOT EXISTS ix_leads_campaign ON leads(campaign);
CREATE TABLE IF NOT EXISTS activities (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, lead_id INTEGER, contact_id INTEGER,
  kind TEXT NOT NULL, call_id TEXT, direction TEXT, agent TEXT, summary TEXT, data TEXT DEFAULT '{}',
  event_id TEXT UNIQUE, seq INTEGER, actor TEXT);
CREATE INDEX IF NOT EXISTS ix_act_lead ON activities(lead_id, ts);
CREATE INDEX IF NOT EXISTS ix_act_contact ON activities(contact_id, ts);
CREATE INDEX IF NOT EXISTS ix_act_call ON activities(call_id);
CREATE TABLE IF NOT EXISTS callbacks (
  id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER NOT NULL, contact_id INTEGER, phone TEXT,
  due_at REAL NOT NULL, owner TEXT, personal INTEGER DEFAULT 0, kind TEXT DEFAULT 'callback', note TEXT,
  status TEXT NOT NULL DEFAULT 'pending', source TEXT, call_id TEXT, created_by TEXT,
  created_at REAL NOT NULL, done_at REAL, result TEXT);
CREATE INDEX IF NOT EXISTS ix_cb_due ON callbacks(status, due_at);
CREATE INDEX IF NOT EXISTS ix_cb_owner ON callbacks(owner, status);
CREATE TABLE IF NOT EXISTS stage_history (
  id INTEGER PRIMARY KEY AUTOINCREMENT, lead_id INTEGER NOT NULL, ts REAL NOT NULL, pipeline TEXT,
  from_stage TEXT, to_stage TEXT, reason TEXT, actor TEXT);
CREATE INDEX IF NOT EXISTS ix_sh_lead ON stage_history(lead_id, ts);
CREATE TABLE IF NOT EXISTS screenpops (
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, agent TEXT, call_id TEXT, lead_id INTEGER,
  contact_id INTEGER, phone TEXT, matched INTEGER DEFAULT 0, consumed INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_sp_agent ON screenpops(agent, consumed, id);
CREATE TABLE IF NOT EXISTS custom_dispositions (
  code TEXT NOT NULL, industry TEXT NOT NULL DEFAULT '*', name TEXT NOT NULL, category TEXT NOT NULL,
  PRIMARY KEY (code, industry));
"""

JSON_COLS = {"tags", "fields", "data"}


def _row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    for k in JSON_COLS & set(d):
        try:
            d[k] = json.loads(d[k]) if isinstance(d[k], str) else d[k]
        except ValueError:
            pass
    return d


class CrmStore:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._wlock = threading.RLock()
        with self._wlock:
            c = self.conn()
            c.executescript(SCHEMA)
            c.commit()

    def conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "c", None)
        if c is None:
            c = sqlite3.connect(str(self.path), timeout=30, check_same_thread=False)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            c.execute("PRAGMA foreign_keys=OFF")
            self._local.c = c
        return c

    # --------------------------------------------------------------- generic helpers
    def q(self, sql: str, args: Iterable[Any] = ()) -> List[Dict[str, Any]]:
        return [_row(r) for r in self.conn().execute(sql, tuple(args)).fetchall()]

    def one(self, sql: str, args: Iterable[Any] = ()) -> Optional[Dict[str, Any]]:
        r = self.conn().execute(sql, tuple(args)).fetchone()
        return _row(r) if r else None

    def scalar(self, sql: str, args: Iterable[Any] = (), default=None):
        r = self.conn().execute(sql, tuple(args)).fetchone()
        return default if r is None or r[0] is None else r[0]

    def exec(self, sql: str, args: Iterable[Any] = ()) -> int:
        with self._wlock:
            c = self.conn()
            cur = c.execute(sql, tuple(args))
            c.commit()
            return cur.lastrowid

    def insert(self, table: str, row: Dict[str, Any], *, or_ignore: bool = False) -> int:
        row = {k: (json.dumps(v, default=str) if k in JSON_COLS and not isinstance(v, str) else v)
               for k, v in row.items()}
        cols = ",".join(row)
        ph = ",".join("?" for _ in row)
        return self.exec(f"INSERT {'OR IGNORE ' if or_ignore else ''}INTO {table} ({cols}) VALUES ({ph})", row.values())

    def update(self, table: str, id_: int, changes: Dict[str, Any]) -> None:
        if not changes:
            return
        changes = {k: (json.dumps(v, default=str) if k in JSON_COLS and not isinstance(v, str) else v)
                   for k, v in changes.items()}
        sets = ",".join(f"{k}=?" for k in changes)
        self.exec(f"UPDATE {table} SET {sets} WHERE id=?", [*changes.values(), id_])

    def many(self, sql: str, rows: Iterable[Iterable[Any]]) -> None:
        with self._wlock:
            c = self.conn()
            c.executemany(sql, [tuple(r) for r in rows])
            c.commit()

    def transaction(self):
        """Context manager: hold the writer lock and commit once (bulk imports)."""
        store = self

        class _T:
            def __enter__(s):
                store._wlock.acquire()
                return store.conn()

            def __exit__(s, et, ev, tb):
                try:
                    (store.conn().commit() if et is None else store.conn().rollback())
                finally:
                    store._wlock.release()
        return _T()

    def counts(self) -> Dict[str, int]:
        return {t: self.scalar(f"SELECT COUNT(*) FROM {t}", default=0)
                for t in ("accounts", "contacts", "leads", "activities", "callbacks")}
