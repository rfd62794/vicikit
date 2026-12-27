"""Compliance store (SQLite, WAL): suppression list versions, internal DNC,
mock RND data, the consent ledger, dial attempts and the evidence log.

The consent ledger and the evidence (decision) log are append-only: SQLite
triggers refuse UPDATE and DELETE, and every row carries ``prev_hash`` and
``hash`` (SHA-256 over the row + previous hash), so :meth:`verify_chain`
detects any edit made behind the store's back.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple

from ..dnc import is_valid, normalize

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS list_versions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, scope TEXT NOT NULL, name TEXT NOT NULL,
  as_of TEXT NOT NULL, loaded_at TEXT NOT NULL, count INTEGER NOT NULL, sha256 TEXT NOT NULL,
  source TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS suppression (version_id INTEGER NOT NULL, phone TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_supp_phone ON suppression(phone);
CREATE INDEX IF NOT EXISTS ix_supp_ver ON suppression(version_id);
CREATE TABLE IF NOT EXISTS internal_dnc (
  phone TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '*', added_at TEXT NOT NULL, reason TEXT NOT NULL,
  source TEXT NOT NULL DEFAULT '', ref TEXT NOT NULL DEFAULT '', PRIMARY KEY (phone, scope));
CREATE TABLE IF NOT EXISTS rnd (phone TEXT PRIMARY KEY, disconnected_on TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rnd_queries (phone TEXT NOT NULL, as_of TEXT NOT NULL, result TEXT NOT NULL,
  queried_at TEXT NOT NULL, ref TEXT NOT NULL DEFAULT '');
CREATE INDEX IF NOT EXISTS ix_rndq_phone ON rnd_queries(phone);
CREATE TABLE IF NOT EXISTS consent_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, phone TEXT NOT NULL, seller TEXT NOT NULL, event TEXT NOT NULL,
  consent_type TEXT NOT NULL, purpose TEXT NOT NULL, category TEXT NOT NULL DEFAULT '', channel TEXT NOT NULL DEFAULT '',
  occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL, source TEXT NOT NULL DEFAULT '', evidence TEXT NOT NULL DEFAULT '',
  actor TEXT NOT NULL DEFAULT '', prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_consent_phone ON consent_events(phone, seller);
CREATE TABLE IF NOT EXISTS attempts (phone TEXT NOT NULL, campaign TEXT NOT NULL, purpose TEXT NOT NULL, at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_attempts ON attempts(phone, at);
CREATE TABLE IF NOT EXISTS decisions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, phone TEXT NOT NULL, campaign TEXT NOT NULL,
  list_id TEXT NOT NULL DEFAULT '', lead_id TEXT NOT NULL DEFAULT '', flow TEXT NOT NULL, purpose TEXT NOT NULL,
  dial_mode TEXT NOT NULL, allowed INTEGER NOT NULL, reasons TEXT NOT NULL, checks TEXT NOT NULL,
  rulepack TEXT NOT NULL, mode TEXT NOT NULL DEFAULT 'enforce', caller TEXT NOT NULL DEFAULT '',
  prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_dec_at ON decisions(at);
CREATE INDEX IF NOT EXISTS ix_dec_campaign ON decisions(campaign, at);
CREATE TABLE IF NOT EXISTS scrub_runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, campaign TEXT NOT NULL, name TEXT NOT NULL,
  rows INTEGER NOT NULL, clean INTEGER NOT NULL, removed INTEGER NOT NULL, by_reason TEXT NOT NULL,
  by_list_type TEXT NOT NULL DEFAULT '{}', rulepack TEXT NOT NULL, versions TEXT NOT NULL, sha256_in TEXT NOT NULL,
  sha256_clean TEXT NOT NULL, actor TEXT NOT NULL DEFAULT '', mode TEXT NOT NULL DEFAULT 'enforce');
CREATE TRIGGER IF NOT EXISTS consent_no_update BEFORE UPDATE ON consent_events BEGIN SELECT RAISE(ABORT, 'consent ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS consent_no_delete BEFORE DELETE ON consent_events BEGIN SELECT RAISE(ABORT, 'consent ledger is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_update BEFORE UPDATE ON decisions BEGIN SELECT RAISE(ABORT, 'evidence log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS decisions_no_delete BEFORE DELETE ON decisions BEGIN SELECT RAISE(ABORT, 'evidence log is append-only'); END;
"""

GENESIS = "0" * 64
CONSENT_HASH_COLS = ("phone", "seller", "event", "consent_type", "purpose", "category", "channel", "occurred_at",
                     "recorded_at", "source", "evidence", "actor")
DECISION_HASH_COLS = ("at", "phone", "campaign", "list_id", "lead_id", "flow", "purpose", "dial_mode", "allowed",
                      "reasons", "checks", "rulepack", "mode", "caller")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_ts(v) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    s = str(v)
    if len(s) == 10:
        s += "T00:00:00+00:00"
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def row_hash(prev: str, rec: Dict[str, Any], cols: Sequence[str]) -> str:
    payload = json.dumps([prev] + [rec.get(c) for c in cols], default=str, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()


class ComplianceStore:
    def __init__(self, path: str):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    # ------------------------------------------------------------ plumbing
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                yield self._db
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def query(self, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def one(self, sql: str, params: Sequence = ()) -> Optional[Dict[str, Any]]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def close(self):
        with self._lock:
            self._db.close()

    def meta(self, k: str, default=None):
        r = self.one("SELECT v FROM meta WHERE k=?", (k,))
        return json.loads(r["v"]) if r else default

    def set_meta(self, k: str, v) -> None:
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES (?,?)", (k, json.dumps(v, default=str)))

    # ------------------------------------------------------ suppression lists
    def load_list(self, kind: str, scope: str, numbers: Iterable[str], *, name: str = "", as_of: Optional[str] = None,
                  source: str = "synthetic", loaded_at: Optional[datetime] = None) -> Dict[str, Any]:
        """Load a new *version* of a list (federal / state / litigator...). The previous version of the same
        kind+scope is deactivated but kept, so old decisions still point at the version they used."""
        if kind not in ("federal", "state", "litigator", "wireless_block", "custom"):
            raise ValueError(f"unknown list kind {kind!r}")
        clean = sorted({d for d in (normalize(n) for n in numbers) if is_valid(d)})
        h = hashlib.sha256("\n".join(clean).encode()).hexdigest()
        now = loaded_at or utcnow()
        with self.tx() as db:
            db.execute("UPDATE list_versions SET active=0 WHERE kind=? AND scope=?", (kind, scope))
            cur = db.execute("INSERT INTO list_versions(kind, scope, name, as_of, loaded_at, count, sha256, source, active)"
                             " VALUES (?,?,?,?,?,?,?,?,1)",
                             (kind, scope, name or f"{kind}:{scope}", as_of or now.date().isoformat(), iso(now),
                              len(clean), h, source))
            vid = cur.lastrowid
            db.executemany("INSERT INTO suppression(version_id, phone) VALUES (?,?)", ((vid, p) for p in clean))
            # keep only the two latest versions' rows per kind+scope to bound size (metadata is kept forever)
            old = [r[0] for r in db.execute("SELECT id FROM list_versions WHERE kind=? AND scope=? ORDER BY id DESC",
                                            (kind, scope)).fetchall()[2:]]
            if old:
                db.execute(f"DELETE FROM suppression WHERE version_id IN ({','.join('?' * len(old))})", old)
        return {"id": vid, "kind": kind, "scope": scope, "count": len(clean), "sha256": h, "as_of": as_of or now.date().isoformat()}

    def list_versions(self, active_only: bool = False) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM list_versions" + (" WHERE active=1" if active_only else "") + " ORDER BY kind, scope, id DESC"
        return self.query(sql)

    def active_version(self, kind: str, scope: str) -> Optional[Dict[str, Any]]:
        return self.one("SELECT * FROM list_versions WHERE kind=? AND scope=? AND active=1", (kind, scope))

    def suppression_hits(self, phone: str) -> List[Dict[str, Any]]:
        return self.query("SELECT lv.id, lv.kind, lv.scope, lv.name, lv.as_of, lv.sha256 FROM suppression s "
                          "JOIN list_versions lv ON lv.id=s.version_id AND lv.active=1 WHERE s.phone=?", (phone,))

    def active_numbers(self, kind: str, scope: Optional[str] = None) -> List[str]:
        sql = ("SELECT s.phone FROM suppression s JOIN list_versions lv ON lv.id=s.version_id AND lv.active=1 "
               "WHERE lv.kind=?" + (" AND lv.scope=?" if scope else ""))
        return [r["phone"] for r in self.query(sql, (kind, scope) if scope else (kind,))]

    # ---------------------------------------------------------- internal DNC
    def add_internal_dnc(self, phone: str, *, scope: str = "*", reason: str = "request", source: str = "",
                         ref: str = "", at: Optional[datetime] = None) -> bool:
        p = normalize(phone)
        if not is_valid(p):
            raise ValueError(f"not a valid NANP number: {phone!r}")
        with self.tx() as db:
            # A "stop everything" replaces a narrower reason: it blocks informational calls too.
            cur = db.execute("INSERT INTO internal_dnc(phone, scope, added_at, reason, source, ref) "
                             "VALUES (?,?,?,?,?,?) ON CONFLICT(phone, scope) DO UPDATE SET added_at=excluded.added_at, "
                             "reason=excluded.reason, source=excluded.source, ref=excluded.ref "
                             "WHERE excluded.reason LIKE 'revoke:all%' AND internal_dnc.reason NOT LIKE 'revoke:all%'",
                             (p, scope, iso(at or utcnow()), reason, source, ref))
            return cur.rowcount > 0

    def internal_dnc(self, phone: str, scopes: Sequence[str] = ("*",)) -> List[Dict[str, Any]]:
        q = ",".join("?" * len(scopes))
        return self.query(f"SELECT * FROM internal_dnc WHERE phone=? AND scope IN ({q})", (phone, *scopes))

    def internal_dnc_rows(self, limit: int = 500) -> List[Dict[str, Any]]:
        return self.query("SELECT * FROM internal_dnc ORDER BY added_at DESC LIMIT ?", (limit,))

    # ------------------------------------------------------------- mock RND
    def load_rnd(self, rows: Iterable[Tuple[str, str]]) -> int:
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO rnd(phone, disconnected_on) VALUES (?,?)",
                           ((normalize(p), d) for p, d in rows))
            return db.execute("SELECT COUNT(*) FROM rnd").fetchone()[0]

    def rnd_disconnect(self, phone: str) -> Optional[str]:
        r = self.one("SELECT disconnected_on FROM rnd WHERE phone=?", (phone,))
        return r["disconnected_on"] if r else None

    def log_rnd_query(self, phone: str, as_of: str, result: str, ref: str = "", at: Optional[datetime] = None):
        with self.tx() as db:
            db.execute("INSERT INTO rnd_queries(phone, as_of, result, queried_at, ref) VALUES (?,?,?,?,?)",
                       (phone, as_of, result, iso(at or utcnow()), ref))

    def last_rnd_query(self, phone: str) -> Optional[Dict[str, Any]]:
        return self.one("SELECT * FROM rnd_queries WHERE phone=? ORDER BY queried_at DESC LIMIT 1", (phone,))

    # -------------------------------------------------------- consent ledger
    def append_consent(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        rec = {c: ("" if rec.get(c) is None else str(rec.get(c))) for c in CONSENT_HASH_COLS}
        with self.tx() as db:
            last = db.execute("SELECT hash FROM consent_events ORDER BY id DESC LIMIT 1").fetchone()
            prev = last[0] if last else GENESIS
            rec["prev_hash"], rec["hash"] = prev, row_hash(prev, rec, CONSENT_HASH_COLS)
            cols = list(CONSENT_HASH_COLS) + ["prev_hash", "hash"]
            cur = db.execute(f"INSERT INTO consent_events({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                             [rec[c] for c in cols])
            rec["id"] = cur.lastrowid
        return rec

    def append_consents(self, recs: Iterable[Dict[str, Any]]) -> int:
        n = 0
        with self.tx() as db:
            last = db.execute("SELECT hash FROM consent_events ORDER BY id DESC LIMIT 1").fetchone()
            prev = last[0] if last else GENESIS
            cols = list(CONSENT_HASH_COLS) + ["prev_hash", "hash"]
            sql = f"INSERT INTO consent_events({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"
            for r in recs:
                r = {c: ("" if r.get(c) is None else str(r.get(c))) for c in CONSENT_HASH_COLS}
                r["prev_hash"], r["hash"] = prev, row_hash(prev, r, CONSENT_HASH_COLS)
                db.execute(sql, [r[c] for c in cols])
                prev = r["hash"]
                n += 1
        return n

    def consent_events(self, phone: Optional[str] = None, seller: Optional[str] = None, limit: int = 1000) -> List[Dict]:
        where, params = [], []
        if phone:
            where.append("phone=?")
            params.append(phone)
        if seller:
            where.append("seller=?")
            params.append(seller)
        sql = "SELECT * FROM consent_events" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        return self.query(sql, (*params, limit))

    # --------------------------------------------------------------- attempts
    def record_attempt(self, phone: str, campaign: str, purpose: str, at: datetime) -> None:
        with self.tx() as db:
            db.execute("INSERT INTO attempts(phone, campaign, purpose, at) VALUES (?,?,?,?)", (phone, campaign, purpose, iso(at)))

    def attempts_since(self, phone: str, since: datetime) -> int:
        r = self.one("SELECT COUNT(*) n FROM attempts WHERE phone=? AND at>=?", (phone, iso(since)))
        return int(r["n"]) if r else 0

    # ---------------------------------------------------------- evidence log
    def append_decision(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        rec = dict(rec)
        rec["reasons"] = json.dumps(rec.get("reasons") or [], separators=(",", ":"))
        rec["checks"] = json.dumps(rec.get("checks") or [], separators=(",", ":"), default=str)
        rec["allowed"] = int(bool(rec.get("allowed")))
        for c in DECISION_HASH_COLS:
            if rec.get(c) is None:
                rec[c] = ""
        with self.tx() as db:
            last = db.execute("SELECT hash FROM decisions ORDER BY id DESC LIMIT 1").fetchone()
            prev = last[0] if last else GENESIS
            rec["prev_hash"], rec["hash"] = prev, row_hash(prev, rec, DECISION_HASH_COLS)
            cols = list(DECISION_HASH_COLS) + ["prev_hash", "hash"]
            cur = db.execute(f"INSERT INTO decisions({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                             [rec[c] for c in cols])
            rec["id"] = cur.lastrowid
        return rec

    def decisions(self, *, since: Optional[str] = None, until: Optional[str] = None, campaign: Optional[str] = None,
                  campaigns: Optional[Sequence[str]] = None, mode: Optional[str] = None, limit: int = 1000) -> List[Dict]:
        where, params = [], []
        for col, op, v in (("at", ">=", since), ("at", "<", until), ("campaign", "=", campaign), ("mode", "=", mode)):
            if v:
                where.append(f"{col}{op}?")
                params.append(v)
        if campaigns is not None:
            if not campaigns:
                return []
            where.append(f"campaign IN ({','.join('?' * len(campaigns))})")
            params += list(campaigns)
        sql = "SELECT * FROM decisions" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY id DESC LIMIT ?"
        rows = self.query(sql, (*params, limit))
        for r in rows:
            r["reasons"] = json.loads(r["reasons"])
            r["checks"] = json.loads(r["checks"])
        return rows

    # ----------------------------------------------------------- integrity
    def verify_chain(self, table: str) -> Dict[str, Any]:
        cols = {"consent_events": CONSENT_HASH_COLS, "decisions": DECISION_HASH_COLS}[table]
        prev, n = GENESIS, 0
        with self._lock:
            cur = self._db.execute(f"SELECT * FROM {table} ORDER BY id")
            for r in cur:
                r = dict(r)
                if r["prev_hash"] != prev or row_hash(prev, r, cols) != r["hash"]:
                    return {"table": table, "ok": False, "rows": n, "broken_at_id": r["id"]}
                prev, n = r["hash"], n + 1
        return {"table": table, "ok": True, "rows": n, "head": prev}

    # ------------------------------------------------------------ scrub runs
    def add_scrub_run(self, rec: Dict[str, Any]) -> int:
        cols = ("at", "campaign", "name", "rows", "clean", "removed", "by_reason", "by_list_type", "rulepack",
                "versions", "sha256_in", "sha256_clean", "actor", "mode")
        vals = [json.dumps(rec[c], default=str) if isinstance(rec.get(c), (dict, list)) else rec.get(c, "") for c in cols]
        with self.tx() as db:
            return db.execute(f"INSERT INTO scrub_runs({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals).lastrowid

    def scrub_runs(self, campaign: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        rows = self.query("SELECT * FROM scrub_runs" + (" WHERE campaign=?" if campaign else "") + " ORDER BY id DESC LIMIT ?",
                          ((campaign, limit) if campaign else (limit,)))
        for r in rows:
            for k in ("by_reason", "by_list_type", "versions"):
                r[k] = json.loads(r[k] or "{}")
        return rows

    def counts(self) -> Dict[str, int]:
        return {t: self.one(f"SELECT COUNT(*) n FROM {t}")["n"] for t in
                ("list_versions", "suppression", "internal_dnc", "rnd", "rnd_queries", "consent_events", "attempts", "decisions",
                 "scrub_runs")}
