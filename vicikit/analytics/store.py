"""Analytics store: SQLite (stdlib, one file) with monthly Parquet archives.

Layers (all idempotent - re-ingesting the same rows gives the same result):

  raw_calls / raw_agent   one row per dial / agent-log event, keyed by the
                          dialer's own ids (uniqueid, agent_log_id), so a
                          re-run or overlapping backfill just overwrites.
  list_hourly             per hour x campaign x list: dials, contacts, AM,
                          drops, sales, talk seconds (+ hod/dow/dom columns)
  agent_hourly            per hour x agent x campaign (+ user group = team)
  list_daily/agent_daily  rolled up from hourly
  list_inventory          lead counts per list per collection (remaining
                          dialable leads and penetration)

Retention (``analytics.retention``): raw rows ``raw_days`` (45), hourly
``hourly_days`` (400; older months are archived to Parquet before deletion),
daily forever. Archives: ``<dir>/parquet/<table>/month=YYYY-MM/part-0.parquet``
(Hive-style partitions; query them with DuckDB/pyarrow/Spark directly).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .statuses import IGNORE, StatusMap

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS raw_calls (
  uid TEXT PRIMARY KEY, ts TEXT NOT NULL, hour TEXT NOT NULL, campaign_id TEXT, list_id TEXT, lead_id TEXT,
  user TEXT, status TEXT, length_sec INTEGER DEFAULT 0, direction TEXT DEFAULT 'out', source TEXT);
CREATE INDEX IF NOT EXISTS raw_calls_hour ON raw_calls(hour);
CREATE TABLE IF NOT EXISTS raw_agent (
  uid TEXT PRIMARY KEY, ts TEXT NOT NULL, hour TEXT NOT NULL, user TEXT, user_group TEXT, campaign_id TEXT,
  pause_sec INTEGER DEFAULT 0, wait_sec INTEGER DEFAULT 0, talk_sec INTEGER DEFAULT 0, dispo_sec INTEGER DEFAULT 0,
  dead_sec INTEGER DEFAULT 0, status TEXT, lead_id TEXT, source TEXT);
CREATE INDEX IF NOT EXISTS raw_agent_hour ON raw_agent(hour);
CREATE TABLE IF NOT EXISTS list_hourly (
  hour TEXT, campaign_id TEXT, list_id TEXT, day TEXT, hod INTEGER, dow INTEGER, dom INTEGER,
  dials INTEGER, contacts INTEGER, am INTEGER, drops INTEGER, sales INTEGER, talk_sec INTEGER,
  source TEXT, appts INTEGER DEFAULT 0, xfers INTEGER DEFAULT 0, xfer_sales INTEGER DEFAULT 0,
  PRIMARY KEY (hour, campaign_id, list_id));
CREATE INDEX IF NOT EXISTS list_hourly_day ON list_hourly(day);
CREATE TABLE IF NOT EXISTS agent_hourly (
  hour TEXT, user TEXT, campaign_id TEXT, user_group TEXT, day TEXT, hod INTEGER, dow INTEGER, dom INTEGER,
  calls INTEGER, contacts INTEGER, sales INTEGER, talk_sec INTEGER, wait_sec INTEGER, pause_sec INTEGER,
  dispo_sec INTEGER, dead_sec INTEGER, source TEXT, appts INTEGER DEFAULT 0, xfers INTEGER DEFAULT 0,
  PRIMARY KEY (hour, user, campaign_id));
CREATE INDEX IF NOT EXISTS agent_hourly_day ON agent_hourly(day);
CREATE TABLE IF NOT EXISTS list_daily (
  day TEXT, campaign_id TEXT, list_id TEXT, dow INTEGER, dom INTEGER, hours INTEGER,
  dials INTEGER, contacts INTEGER, am INTEGER, drops INTEGER, sales INTEGER, talk_sec INTEGER,
  appts INTEGER DEFAULT 0, xfers INTEGER DEFAULT 0, xfer_sales INTEGER DEFAULT 0,
  PRIMARY KEY (day, campaign_id, list_id));
CREATE TABLE IF NOT EXISTS agent_daily (
  day TEXT, user TEXT, campaign_id TEXT, user_group TEXT, dow INTEGER, dom INTEGER,
  calls INTEGER, contacts INTEGER, sales INTEGER, talk_sec INTEGER, wait_sec INTEGER, pause_sec INTEGER,
  dispo_sec INTEGER, dead_sec INTEGER, appts INTEGER DEFAULT 0, xfers INTEGER DEFAULT 0,
  PRIMARY KEY (day, user, campaign_id));
CREATE TABLE IF NOT EXISTS list_inventory (
  ts TEXT, list_id TEXT, campaign_id TEXT, list_name TEXT, active TEXT, total INTEGER, dialable INTEGER,
  new_leads INTEGER, PRIMARY KEY (ts, list_id));
CREATE TABLE IF NOT EXISTS carrier_hourly (hour TEXT, dialstatus TEXT, calls INTEGER, PRIMARY KEY (hour, dialstatus));
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""

LIST_METRICS = ("dials", "contacts", "am", "drops", "sales", "talk_sec", "appts", "xfers", "xfer_sales")
AGENT_METRICS = ("calls", "contacts", "sales", "talk_sec", "wait_sec", "pause_sec", "dispo_sec", "dead_sec",
                 "appts", "xfers")
LIST_COLS = ("hour", "campaign_id", "list_id", "day", "hod", "dow", "dom", *LIST_METRICS, "source")
AGENT_COLS = ("hour", "user", "campaign_id", "user_group", "day", "hod", "dow", "dom", *AGENT_METRICS, "source")
MIGRATIONS = {"list_hourly": ("appts", "xfers", "xfer_sales"), "list_daily": ("appts", "xfers", "xfer_sales"),
              "agent_hourly": ("appts", "xfers"), "agent_daily": ("appts", "xfers")}


def _ins(table, cols):
    return f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})"


def hour_key(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H")


def parse_hour(h: str) -> datetime:
    return datetime.strptime(h, "%Y-%m-%d %H")


def _cal(hour: str):
    d = parse_hour(hour)
    return d.strftime("%Y-%m-%d"), d.hour, d.weekday(), d.day


def _ts(v) -> str:
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


class AnalyticsStore:
    def __init__(self, path: str, *, statuses: Optional[StatusMap] = None, retention: Optional[Dict] = None):
        self.path = str(path)
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.dir = Path(self.path).parent
        self.statuses = statuses or StatusMap()
        r = retention or {}
        self.raw_days = int(r.get("raw_days", 45))
        self.hourly_days = int(r.get("hourly_days", 400))
        self._local = threading.local()
        with self.tx() as db:
            db.executescript(SCHEMA)
            for t, cols in MIGRATIONS.items():          # v0.4 stores created before the funnel columns
                have = {r[1] for r in db.execute(f"PRAGMA table_info({t})")}
                for c in cols:
                    if c not in have:
                        db.execute(f"ALTER TABLE {t} ADD COLUMN {c} INTEGER DEFAULT 0")

    # ------------------------------------------------------------ plumbing
    @property
    def db(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=30)
            c.row_factory = sqlite3.Row
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=NORMAL")
            self._local.conn = c
        return c

    @contextmanager
    def tx(self):
        db = self.db
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise

    def query(self, sql: str, params: Sequence = ()) -> List[Dict[str, Any]]:
        return [dict(r) for r in self.db.execute(sql, params).fetchall()]

    def close(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    def meta(self, key: str, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return json.loads(r[0]) if r else default

    def set_meta(self, key: str, value):
        with self.tx() as db:
            db.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (key, json.dumps(value, default=str)))

    # -------------------------------------------------------------- ingest
    def ingest_calls(self, rows: Iterable[Dict[str, Any]], source: str = "") -> List[str]:
        """Upsert raw dial rows; returns the hours touched (call ``rollup`` next, or use ``ingest``)."""
        hours = set()
        batch = []
        for r in rows:
            ts = _ts(r["ts"])
            h = ts[:13]
            hours.add(h)
            batch.append((str(r["uid"]), ts, h, r.get("campaign_id"), str(r.get("list_id") or ""),
                          str(r.get("lead_id") or ""), r.get("user"), (r.get("status") or "").upper(),
                          int(r.get("length_sec") or 0), r.get("direction") or "out", source or r.get("source", "")))
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO raw_calls VALUES (?,?,?,?,?,?,?,?,?,?,?)", batch)
        return sorted(hours)

    def ingest_agent(self, rows: Iterable[Dict[str, Any]], source: str = "") -> List[str]:
        hours = set()
        batch = []
        for r in rows:
            ts = _ts(r["ts"])
            h = ts[:13]
            hours.add(h)
            batch.append((str(r["uid"]), ts, h, r.get("user"), r.get("user_group") or "", r.get("campaign_id") or "",
                          int(r.get("pause_sec") or 0), int(r.get("wait_sec") or 0), int(r.get("talk_sec") or 0),
                          int(r.get("dispo_sec") or 0), int(r.get("dead_sec") or 0),
                          (r.get("status") or "").upper() or None, str(r.get("lead_id") or ""),
                          source or r.get("source", "")))
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO raw_agent VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", batch)
        return sorted(hours)

    def ingest(self, calls=(), agent=(), source: str = "") -> Dict[str, int]:
        h1 = self.ingest_calls(calls, source)
        h2 = self.ingest_agent(agent, source)
        hours = sorted(set(h1) | set(h2))
        self.rollup(hours)
        return {"hours": len(hours), "call_hours": len(h1), "agent_hours": len(h2)}

    def ingest_hourly(self, list_rows: Iterable[Dict] = (), agent_rows: Iterable[Dict] = (), source: str = "") -> int:
        """Upsert pre-aggregated hourly rows (fast backfill from history or report scraping)."""
        days = set()
        lb, ab = [], []
        for r in list_rows:
            day, hod, dow, dom = _cal(r["hour"])
            days.add(day)
            lb.append((r["hour"], r["campaign_id"], str(r["list_id"]), day, hod, dow, dom,
                       *[int(r.get(k) or 0) for k in LIST_METRICS], source))
        for r in agent_rows:
            day, hod, dow, dom = _cal(r["hour"])
            days.add(day)
            ab.append((r["hour"], r["user"], r.get("campaign_id") or "", r.get("user_group") or "", day, hod, dow, dom,
                       *[int(r.get(k) or 0) for k in AGENT_METRICS], source))
        with self.tx() as db:
            db.executemany(_ins("list_hourly", LIST_COLS), lb)
            db.executemany(_ins("agent_hourly", AGENT_COLS), ab)
        self.rollup_days(sorted(days))
        return len(lb) + len(ab)

    def ingest_carrier(self, rows: Iterable[Dict]) -> int:
        b = [(r["hour"], r["dialstatus"] or "", int(r["calls"])) for r in rows]
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO carrier_hourly VALUES (?,?,?)", b)
        return len(b)

    def snapshot_inventory(self, lists: Iterable, ts: Optional[datetime] = None) -> int:
        """Record lead counts per list (ListInfo objects or dicts)."""
        t = (ts or datetime.now()).strftime("%Y-%m-%d %H:00:00")
        rows = []
        for li in lists:
            g = li.get if isinstance(li, dict) else (lambda k, d=None, li=li: getattr(li, k, d))
            rows.append((t, str(g("list_id")), g("campaign_id") or "", g("list_name") or "", g("active") or "",
                         g("all_leads_count"), g("dialable_count"), g("new_leads_count")))
        with self.tx() as db:
            db.executemany("INSERT OR REPLACE INTO list_inventory VALUES (?,?,?,?,?,?,?,?)", rows)
        return len(rows)

    # -------------------------------------------------------------- rollup
    def rollup(self, hours: Sequence[str]) -> int:
        """Recompute hourly rows for ``hours`` from raw, then the affected days."""
        if not hours:
            return 0
        s = self.statuses
        contact, am, drop, sale = (sorted(x) for x in (s.contact, s.am, s.drop, s.sale))
        appt, xfer = sorted(s.appt), sorted(s.xfer)
        ign = sorted(IGNORE)

        def inl(xs):
            return ",".join("?" * len(xs)) or "''"

        n = 0
        with self.tx() as db:
            for i in range(0, len(hours), 200):
                chunk = list(hours[i:i + 200])
                ph = inl(chunk)
                db.execute(f"DELETE FROM list_hourly WHERE hour IN ({ph})", chunk)
                db.execute(f"DELETE FROM agent_hourly WHERE hour IN ({ph})", chunk)
                rows = db.execute(f"""
                    SELECT hour, campaign_id, list_id, COUNT(*) dials,
                      SUM(status IN ({inl(contact)})) contacts, SUM(status IN ({inl(am)})) am,
                      SUM(status IN ({inl(drop)})) drops, SUM(status IN ({inl(sale)})) sales,
                      SUM(CASE WHEN status IN ({inl(contact)}) THEN length_sec ELSE 0 END) talk_sec,
                      SUM(status IN ({inl(appt)})) appts, SUM(status IN ({inl(xfer)})) xfers,
                      MIN(source) source
                    FROM raw_calls WHERE hour IN ({ph}) AND direction='out' AND status NOT IN ({inl(ign)})
                    GROUP BY hour, campaign_id, list_id""",
                                  [*contact, *am, *drop, *sale, *contact, *appt, *xfer, *chunk, *ign]).fetchall()
                # transfer -> sale funnel: closer-leg sales credited to the lead's list (vicidial_closer_log.list_id)
                xs = {(r[0], r[1], r[2]): r[3] for r in db.execute(f"""
                    SELECT hour, campaign_id, list_id, SUM(status IN ({inl(sale)})) FROM raw_calls
                    WHERE hour IN ({ph}) AND direction='in' GROUP BY hour, campaign_id, list_id""",
                                                                   [*sale, *chunk]).fetchall()}
                # closer legs carry the inbound group as campaign; re-key them onto the outbound list's campaign
                by_list = {}
                for (h, _c, lid), v in xs.items():
                    by_list[(h, lid)] = by_list.get((h, lid), 0) + (v or 0)
                out = []
                for r in rows:
                    out.append((r[0], r[1], r[2], *_cal(r[0]), r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10],
                                by_list.pop((r[0], r[2]), 0), r[11]))
                db.executemany(_ins("list_hourly", LIST_COLS), out)
                n += len(rows)
                rows = db.execute(f"""
                    SELECT hour, user, campaign_id, MAX(user_group),
                      SUM(status IS NOT NULL AND status != '') calls,
                      SUM(status IN ({inl(contact)})) contacts, SUM(status IN ({inl(sale)})) sales,
                      SUM(talk_sec), SUM(wait_sec), SUM(pause_sec), SUM(dispo_sec), SUM(dead_sec),
                      SUM(status IN ({inl(appt)})) appts, SUM(status IN ({inl(xfer)})) xfers, MIN(source)
                    FROM raw_agent WHERE hour IN ({ph}) GROUP BY hour, user, campaign_id""",
                                  [*contact, *sale, *appt, *xfer, *chunk]).fetchall()
                db.executemany(_ins("agent_hourly", AGENT_COLS),
                               [(r[0], r[1], r[2], r[3], *_cal(r[0]), *r[4:]) for r in rows])
                n += len(rows)
        self.rollup_days(sorted({h[:10] for h in hours}))
        return n

    def rollup_days(self, days: Sequence[str]) -> int:
        if not days:
            return 0
        with self.tx() as db:
            for i in range(0, len(days), 200):
                chunk = list(days[i:i + 200])
                ph = ",".join("?" * len(chunk))
                db.execute(f"DELETE FROM list_daily WHERE day IN ({ph})", chunk)
                db.execute(f"DELETE FROM agent_daily WHERE day IN ({ph})", chunk)
                db.execute(f"""INSERT INTO list_daily (day, campaign_id, list_id, dow, dom, hours, dials, contacts, am,
                    drops, sales, talk_sec, appts, xfers, xfer_sales)
                    SELECT day, campaign_id, list_id, MIN(dow), MIN(dom), COUNT(*),
                    SUM(dials), SUM(contacts), SUM(am), SUM(drops), SUM(sales), SUM(talk_sec),
                    SUM(appts), SUM(xfers), SUM(xfer_sales)
                    FROM list_hourly WHERE day IN ({ph}) GROUP BY day, campaign_id, list_id""", chunk)
                db.execute(f"""INSERT INTO agent_daily (day, user, campaign_id, user_group, dow, dom, calls, contacts,
                    sales, talk_sec, wait_sec, pause_sec, dispo_sec, dead_sec, appts, xfers)
                    SELECT day, user, campaign_id, MAX(user_group), MIN(dow), MIN(dom),
                    SUM(calls), SUM(contacts), SUM(sales), SUM(talk_sec), SUM(wait_sec), SUM(pause_sec), SUM(dispo_sec),
                    SUM(dead_sec), SUM(appts), SUM(xfers) FROM agent_hourly WHERE day IN ({ph}) GROUP BY day, user, campaign_id""", chunk)
        return len(days)

    def rebuild(self) -> int:
        """Recompute every hour that still has raw rows (after changing status definitions)."""
        hours = [r[0] for r in self.db.execute(
            "SELECT DISTINCT hour FROM raw_calls UNION SELECT DISTINCT hour FROM raw_agent").fetchall()]
        return self.rollup(sorted(hours))

    # ----------------------------------------------------- retention/archive
    def archive_month(self, month: str, tables=("list_hourly", "agent_hourly", "list_daily", "agent_daily")) -> List[str]:
        """Write one month of each table to Parquet (overwrites: idempotent)."""
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as e:  # pragma: no cover
            raise RuntimeError("Parquet archives need pyarrow: pip install 'vicikit[analytics]'") from e
        out = []
        for t in tables:
            col = "hour" if t.endswith("hourly") else "day"
            rows = self.query(f"SELECT * FROM {t} WHERE substr({col},1,7)=? ORDER BY {col}", (month,))
            if not rows:
                continue
            d = self.dir / "parquet" / t / f"month={month}"
            d.mkdir(parents=True, exist_ok=True)
            tbl = pa.Table.from_pylist(rows)
            tmp = d / "part-0.parquet.tmp"
            pq.write_table(tbl, tmp, compression="zstd")
            os.replace(tmp, d / "part-0.parquet")
            out.append(str(d / "part-0.parquet"))
        return out

    def campaign_pacing_stats(self, campaign_id: str, hours: int = 3, now: Optional[datetime] = None) -> Dict[str, Any]:
        """Recent-hours drop rate and agent wait per call for pacing (None when there is no data)."""
        now = now or datetime.now()
        cut = (now - timedelta(hours=hours)).strftime("%Y-%m-%d %H")
        r = self.db.execute("SELECT SUM(drops), SUM(contacts) FROM list_hourly WHERE campaign_id=? AND hour>=?",
                            (campaign_id, cut)).fetchone()
        drops, contacts = r[0] or 0, r[1] or 0
        a = self.db.execute("SELECT SUM(wait_sec), SUM(calls) FROM agent_hourly WHERE campaign_id=? AND hour>=?",
                            (campaign_id, cut)).fetchone()
        wait, calls = a[0] or 0, a[1] or 0
        return {"drop_pct_recent": round(100.0 * drops / (drops + contacts), 2) if drops + contacts else None,
                "answered_recent": drops + contacts,
                "wait_per_call": round(wait / calls, 1) if calls else None, "calls_recent": calls, "hours": hours}

    def months(self) -> List[str]:
        return [r[0] for r in self.db.execute(
            "SELECT DISTINCT substr(day,1,7) FROM list_daily UNION SELECT DISTINCT substr(day,1,7) FROM agent_daily "
            "ORDER BY 1").fetchall()]

    def apply_retention(self, now: Optional[datetime] = None, archive: bool = True) -> Dict[str, int]:
        now = now or datetime.now()
        raw_cut = (now - timedelta(days=self.raw_days)).strftime("%Y-%m-%d %H")
        # hourly rows go a whole month at a time, so every archive file holds a complete month
        hourly_cut = (now - timedelta(days=self.hourly_days)).replace(day=1).strftime("%Y-%m-%d 00")
        archived = []
        if archive:
            old = [r[0] for r in self.db.execute(
                "SELECT DISTINCT substr(hour,1,7) FROM list_hourly WHERE hour < ? UNION "
                "SELECT DISTINCT substr(hour,1,7) FROM agent_hourly WHERE hour < ?", (hourly_cut, hourly_cut))]
            for m in old:
                archived += self.archive_month(m)
        with self.tx() as db:
            a = db.execute("DELETE FROM raw_calls WHERE hour < ?", (raw_cut,)).rowcount
            b = db.execute("DELETE FROM raw_agent WHERE hour < ?", (raw_cut,)).rowcount
            c = db.execute("DELETE FROM list_hourly WHERE hour < ?", (hourly_cut,)).rowcount
            d = db.execute("DELETE FROM agent_hourly WHERE hour < ?", (hourly_cut,)).rowcount
            e = db.execute("DELETE FROM list_inventory WHERE ts < ?", (raw_cut,)).rowcount
        return {"raw_calls": a, "raw_agent": b, "list_hourly": c, "agent_hourly": d, "inventory": e,
                "archived_files": len(archived)}

    def counts(self) -> Dict[str, int]:
        return {t: self.db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("raw_calls", "raw_agent", "list_hourly", "agent_hourly", "list_daily", "agent_daily",
                          "list_inventory")}

    def span(self) -> Dict[str, Optional[str]]:
        r = self.db.execute("SELECT MIN(day), MAX(day) FROM list_daily").fetchone()
        return {"first_day": r[0], "last_day": r[1]}

    # ------------------------------------------------- convenience lookups
    def campaign_drop_pct(self, campaign_id: str, days: int = 30, now: Optional[datetime] = None) -> Optional[float]:
        since = ((now or datetime.now()) - timedelta(days=days)).strftime("%Y-%m-%d")
        r = self.db.execute("SELECT SUM(drops), SUM(contacts) FROM list_daily WHERE campaign_id=? AND day>=?",
                            (campaign_id, since)).fetchone()
        drops, contacts = r[0] or 0, r[1] or 0
        if drops + contacts == 0:
            return None
        return round(100.0 * drops / (drops + contacts), 2)
