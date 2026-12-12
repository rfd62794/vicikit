"""Collectors: pull dialer history into the analytics store.

Sources, best first (``analytics.source``: auto | db | api | synthetic):

  db         read-only MySQL/MariaDB user on the VICIdial database (or a
             replica). Reads vicidial_log, vicidial_closer_log,
             vicidial_agent_log, vicidial_list/vicidial_lists (inventory),
             vicidial_statuses (+campaign statuses) and vicidial_carrier_log
             if present. Refuses to run with a user that can write unless
             ``analytics.db.allow_write_user: true``.
  api        Non-Agent API fallback: call_status_stats (per campaign, hourly
             dial counts + daily status mix) and agent_stats_export (per agent,
             queried per hour). Campaign-level only (list_id "*"), the day's
             status counts apportioned over its hours by dials (see
             ``_apportion``: day totals are exact, the latest hours never show
             fewer drops than their share) - good enough for trends, not for
             per-list balancing. Every hour of each day touched is rewritten,
             including hours outside the requested window.
  synthetic  the generator (demo / tests).

Every pull overlaps the previous one by ``lookback_hours`` (agent-log rows
are updated after they are written) and upserts by the dialer's own ids, so
collection and backfill are idempotent.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional

from ..errors import VicidialError

from .statuses import StatusMap
from .store import AnalyticsStore, hour_key

log = logging.getLogger(__name__)

WRITE_PRIVS = ("ALL PRIVILEGES", "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "INDEX", "GRANT OPTION",
               "SUPER", "FILE")


class DbSource:
    name = "db"

    def __init__(self, host: str, user: str, password: str, *, port: int = 3306, database: str = "asterisk",
                 include_inbound: bool = True, allow_write_user: bool = False, connect_timeout: int = 10,
                 inventory_mode: str = "db"):
        self.kw = dict(host=host, port=int(port), user=user, password=password, database=database,
                       connect_timeout=connect_timeout, charset="utf8mb4")
        self.include_inbound = include_inbound
        self.allow_write_user = allow_write_user
        self.inventory_mode = inventory_mode
        self._conn = None
        self._checked = False

    def __repr__(self):
        return f"DbSource({self.kw['user']}@{self.kw['host']}:{self.kw['port']}/{self.kw['database']})"

    @property
    def conn(self):
        if self._conn is None:
            import pymysql
            self._conn = pymysql.connect(cursorclass=pymysql.cursors.DictCursor, autocommit=True, **self.kw)
            if not self._checked:
                bad = self.write_privileges()
                if bad and not self.allow_write_user:
                    self._conn.close()
                    self._conn = None
                    raise PermissionError(
                        f"analytics DB user {self.kw['user']!r} can write ({', '.join(bad)}); use a read-only user "
                        "(GRANT SELECT ON asterisk.* ...) or set analytics.db.allow_write_user: true")
                self._checked = True
                with self._conn.cursor() as c:     # belt and braces: this session can't write even if granted
                    c.execute("SET SESSION TRANSACTION READ ONLY")
        return self._conn

    def write_privileges(self) -> List[str]:
        with self._conn.cursor() as c:
            c.execute("SHOW GRANTS FOR CURRENT_USER()")
            grants = " ".join(list(r.values())[0].upper() for r in c.fetchall())
        found = []
        for p in WRITE_PRIVS:
            if p == "GRANT OPTION":
                if "WITH GRANT OPTION" in grants:
                    found.append(p)
            elif f"{p}," in grants or f"{p} ON" in grants or f" {p} " in grants.replace(",", " "):
                found.append(p)
        return found

    def _rows(self, sql: str, args=()) -> List[Dict[str, Any]]:
        with self.conn.cursor() as c:
            c.execute(sql, args)
            return list(c.fetchall())

    def has_table(self, name: str) -> bool:
        return bool(self._rows("SHOW TABLES LIKE %s", (name,)))

    def statuses(self) -> List[Dict[str, Any]]:
        rows = self._rows("SELECT status, human_answered, sale, answering_machine FROM vicidial_statuses")
        if self.has_table("vicidial_campaign_statuses"):
            rows += self._rows("SELECT status, human_answered, sale, answering_machine FROM vicidial_campaign_statuses")
        return rows

    def fetch(self, since: datetime, until: datetime) -> Dict[str, List[Dict]]:
        calls = [{"uid": f"vl.{r['uniqueid']}", "ts": r["call_date"], "campaign_id": r["campaign_id"],
                  "list_id": r["list_id"], "lead_id": r["lead_id"], "user": r["user"], "status": r["status"],
                  "length_sec": r["length_in_sec"] or 0, "direction": "out"}
                 for r in self._rows("SELECT uniqueid, call_date, campaign_id, list_id, lead_id, user, status, "
                                     "length_in_sec FROM vicidial_log WHERE call_date >= %s AND call_date < %s",
                                     (since, until))]
        if self.include_inbound:
            calls += [{"uid": f"vcl.{r['closecallid']}", "ts": r["call_date"], "campaign_id": r["campaign_id"],
                       "list_id": r["list_id"], "lead_id": r["lead_id"], "user": r["user"], "status": r["status"],
                       "length_sec": r["length_in_sec"] or 0, "direction": "in"}
                      for r in self._rows("SELECT closecallid, call_date, campaign_id, list_id, lead_id, user, status, "
                                          "length_in_sec FROM vicidial_closer_log WHERE call_date >= %s AND "
                                          "call_date < %s", (since, until))]
        agent = [{"uid": f"val.{r['agent_log_id']}", "ts": r["event_time"], "user": r["user"],
                  "user_group": r["user_group"], "campaign_id": r["campaign_id"], "pause_sec": r["pause_sec"],
                  "wait_sec": r["wait_sec"], "talk_sec": r["talk_sec"], "dispo_sec": r["dispo_sec"],
                  "dead_sec": r["dead_sec"], "status": r["status"], "lead_id": r["lead_id"]}
                 for r in self._rows("SELECT agent_log_id, event_time, user, user_group, campaign_id, pause_sec, "
                                     "wait_sec, talk_sec, dispo_sec, dead_sec, status, lead_id FROM vicidial_agent_log "
                                     "WHERE event_time >= %s AND event_time < %s", (since, until))]
        carrier = []
        if self.has_table("vicidial_carrier_log"):
            carrier = [{"hour": r["h"], "dialstatus": r["dialstatus"], "calls": r["n"]} for r in self._rows(
                "SELECT DATE_FORMAT(call_date, '%%Y-%%m-%%d %%H') h, dialstatus, COUNT(*) n FROM vicidial_carrier_log "
                "WHERE call_date >= %s AND call_date < %s GROUP BY h, dialstatus", (since, until))]
        return {"calls": calls, "agent": agent, "carrier": carrier}

    def inventory(self) -> List[Dict[str, Any]]:
        rows = self._rows("""
            SELECT l.list_id, l.campaign_id, l.list_name, l.active, COUNT(v.lead_id) all_leads_count,
              SUM(v.status = 'NEW') new_leads_count,
              SUM(v.called_since_last_reset = 'N' AND FIND_IN_SET(v.status,
                  REPLACE(TRIM(REPLACE(c.dial_statuses, ' -', '')), ' ', ','))) dialable_count
            FROM vicidial_lists l LEFT JOIN vicidial_list v ON v.list_id = l.list_id
              LEFT JOIN vicidial_campaigns c ON c.campaign_id = l.campaign_id
            GROUP BY l.list_id, l.campaign_id, l.list_name, l.active""")
        for r in rows:          # MySQL SUM() returns Decimal; SQLite wants int
            for k in ("all_leads_count", "new_leads_count", "dialable_count"):
                r[k] = int(r[k] or 0)
            r["list_id"] = str(r["list_id"])
        return rows

    def stream_column(self, sql: str, params=(), chunk: int = 200_000):
        """Yield the first column of a (read-only) query without loading it all into memory."""
        import pymysql
        with self.conn.cursor(pymysql.cursors.SSCursor) as c:
            c.execute(sql, params or None)
            while True:
                rows = c.fetchmany(chunk)
                if not rows:
                    break
                for r in rows:
                    yield str(r[0])

    def dnc_lookup(self, phones: List[str], campaign_id: Optional[str] = None) -> Dict[str, List[str]]:
        """Which numbers are on the system DNC list (vicidial_dnc) / a campaign DNC list (read-only)."""
        phones = [p for p in phones if p]
        if not phones:
            return {"system": [], "campaign": []}
        ph = ",".join(["%s"] * len(phones))
        sysd = [r["phone_number"] for r in self._rows(f"SELECT phone_number FROM vicidial_dnc WHERE phone_number IN ({ph})",
                                                     phones)]
        camp = []
        if campaign_id and campaign_id != "SYSTEM_INTERNAL" and self.has_table("vicidial_campaign_dnc"):
            camp = [r["phone_number"] for r in self._rows(
                f"SELECT phone_number FROM vicidial_campaign_dnc WHERE campaign_id=%s AND phone_number IN ({ph})",
                [campaign_id, *phones])]
        return {"system": sysd, "campaign": camp}

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None


def _apportion(total: int, weights: List[int], *, round_up: bool = False) -> List[int]:
    """Split the integer ``total`` over ``weights`` (oldest first) so that the parts add up to ``total``.

    The running sum is rounded from the latest entry backwards, so every run of latest entries gets its
    proportional share rounded up (``round_up``) or down, never the other way. Rounding each entry on its
    own would lose small counts altogether (4 drops over 10 equal hours would all round to 0).
    """
    whole = sum(weights)
    out, seen, given = [0] * len(weights), 0, 0
    for i in range(len(weights) - 1, -1, -1):
        seen += weights[i]
        upto = -(-total * seen // whole) if round_up else total * seen // whole
        out[i], given = upto - given, upto
    return out


class ApiSource:
    """Non-Agent API fallback (campaign-level)."""
    name = "api"

    def __init__(self, backend, campaigns: Optional[List[str]] = None, list_ids: Optional[List[str]] = None,
                 statuses: Optional[StatusMap] = None):
        self.backend = backend
        self.campaigns = campaigns
        self.list_ids = list_ids
        self.statuses = statuses or StatusMap()

    def _na(self, function: str, **params) -> str:
        b = self.backend
        if not hasattr(b, "non_agent") and hasattr(b, "manager"):      # RoutedBackend: use the default login
            b = b.manager.backend(b.manager.default(), "api")
        try:
            return b.non_agent(function, **params)
        except VicidialError as e:          # an empty hour/day is not an error for a collector
            if "NO RECORDS FOUND" in str(e) or "NO CALLS FOUND" in str(e):
                return ""
            raise

    def _camps(self) -> List[str]:
        return self.campaigns or [c.campaign_id for c in self.backend.campaigns()]

    def fetch(self, since: datetime, until: datetime) -> Dict[str, List[Dict]]:
        lrows, arows = [], []
        day = since.replace(hour=0, minute=0, second=0, microsecond=0)
        camps = ",".join(self._camps())
        while day < until:
            text = self._na("call_status_stats", campaigns=camps, query_date=day.strftime("%Y-%m-%d"))
            for line in text.splitlines():
                p = line.split("|")
                if len(p) < 5 or p[1] not in ("OUTBOUND",):
                    continue
                hourly = {int(h): int(n) for h, n in (x.split("-") for x in p[4].split(",") if "-" in x)}
                mix = {s: int(n) for s, n in (x.rsplit("-", 1) for x in (p[5].split(",") if len(p) > 5 else [])
                                              if "-" in x)}
                agg = {"contacts": 0, "am": 0, "drops": 0, "sales": 0}
                for status, n in mix.items():
                    c = self.statuses.classify(status)
                    agg["contacts"] += c["contact"] * n
                    agg["am"] += c["am"] * n
                    agg["drops"] += c["drop"] * n
                    agg["sales"] += c["sale"] * n
                # The counts are for the whole day, so every hour is written, not only those in the window:
                # an earlier pull's split of the older hours would not add up with this one.
                hours = sorted(h for h, n in hourly.items() if n)
                dials = [hourly[h] for h in hours]
                # drops round up and contacts down, so the recent drop rate is never read low
                parts = {k: _apportion(v, dials, round_up=k == "drops") for k, v in agg.items()}
                for i, h in enumerate(hours):
                    lrows.append({"hour": hour_key(day.replace(hour=h)), "campaign_id": p[0], "list_id": "*",
                                  "dials": dials[i], **{k: v[i] for k, v in parts.items()}, "talk_sec": 0})
            day += timedelta(days=1)
        t = since.replace(minute=0, second=0, microsecond=0)
        while t < until:
            text = self._na("agent_stats_export", datetime_start=t.strftime("%Y-%m-%d %H:%M:%S"),
                                         datetime_end=(t + timedelta(seconds=3599)).strftime("%Y-%m-%d %H:%M:%S"),
                                         time_format="S", stage="pipe", header="YES")
            lines = [l for l in text.splitlines() if "|" in l]
            if lines and lines[0].startswith("user|"):
                head = lines[0].split("|")
                for l in lines[1:]:
                    r = dict(zip(head, l.split("|")))
                    if int(r.get("calls") or 0) == 0 and int(r.get("login_time") or 0) == 0:
                        continue
                    arows.append({"hour": hour_key(t), "user": r["user"], "campaign_id": "*",
                                  "user_group": r.get("user_group", ""), "calls": int(r.get("calls") or 0),
                                  "contacts": 0, "sales": 0, "talk_sec": int(r.get("talk_time") or 0),
                                  "wait_sec": int(r.get("wait_time") or 0), "pause_sec": int(r.get("pause_time") or 0),
                                  "dispo_sec": int(r.get("dispo_time") or 0), "dead_sec": int(r.get("dead_time") or 0)})
            t += timedelta(hours=1)
        return {"list_hourly": lrows, "agent_hourly": arows}

    def inventory(self) -> List[Any]:
        ids = self.list_ids if self.list_ids is not None else self.backend.list_ids()
        out = []
        for lid in ids:
            li = self.backend.list_info(lid, counts=True)
            if li:
                out.append(li)
        return out


class SyntheticSource:
    name = "synthetic"

    def __init__(self, generator=None, mode: str = "raw"):
        from .synthetic import Generator
        self.gen = generator or Generator()
        self.mode = mode

    def fetch(self, since: datetime, until: datetime) -> Dict[str, List[Dict]]:
        if self.mode == "hourly":
            l, a = self.gen.hourly(since, until)
            return {"list_hourly": l, "agent_hourly": a}
        c, a = self.gen.raw(since, until, uid_prefix=f"synth.{since:%Y%m%d%H}")
        return {"calls": c, "agent": a}

    def inventory(self):
        return self.gen.inventory()


class Collector:
    def __init__(self, store: AnalyticsStore, source, *, lookback_hours: int = 2, initial_hours: int = 24):
        self.store = store
        self.source = source
        self.lookback = timedelta(hours=lookback_hours)
        self.initial = timedelta(hours=initial_hours)

    def _pull(self, since: datetime, until: datetime) -> Dict[str, int]:
        data = self.source.fetch(since, until)
        out = {"calls": len(data.get("calls", [])), "agent_rows": len(data.get("agent", []))}
        if data.get("calls") or data.get("agent"):
            out.update(self.store.ingest(data.get("calls", []), data.get("agent", []), source=self.source.name))
        if data.get("list_hourly") or data.get("agent_hourly"):
            out["hourly_rows"] = self.store.ingest_hourly(data.get("list_hourly", []), data.get("agent_hourly", []),
                                                          source=self.source.name)
        if data.get("carrier"):
            out["carrier_rows"] = self.store.ingest_carrier(data["carrier"])
        return out

    def collect(self, now: Optional[datetime] = None, inventory: bool = True) -> Dict[str, Any]:
        """Incremental pull since the last watermark (minus the overlap)."""
        now = now or datetime.now()
        wm = self.store.meta(f"watermark:{self.source.name}")
        since = (datetime.fromisoformat(wm) - self.lookback) if wm else now - self.initial
        out = self._pull(since, now)
        if inventory and hasattr(self.source, "inventory"):
            try:
                out["inventory_lists"] = self.store.snapshot_inventory(self.source.inventory(), now)
            except Exception as e:      # inventory is best-effort
                out["inventory_error"] = str(e)
        self.store.set_meta(f"watermark:{self.source.name}", now.isoformat(timespec="seconds"))
        out.update(source=self.source.name, since=since.isoformat(timespec="minutes"),
                   until=now.isoformat(timespec="minutes"))
        return out

    def backfill(self, since: datetime, until: datetime, chunk_hours: int = 24) -> Dict[str, Any]:
        """Re-pull a historic window in chunks (safe to repeat; overlapping windows just overwrite)."""
        tot: Dict[str, int] = {}
        t = since
        while t < until:
            e = min(until, t + timedelta(hours=chunk_hours))
            for k, v in self._pull(t, e).items():
                tot[k] = tot.get(k, 0) + v
            t = e
        tot["chunks"] = int(((until - since).total_seconds() + 3599) // 3600 // chunk_hours) or 1
        return {"source": self.source.name, "since": since.isoformat(timespec="minutes"),
                "until": until.isoformat(timespec="minutes"), **tot}


def build_source(cfg, backend=None, *, kind: Optional[str] = None):
    """Source from ``analytics:`` config (credentials by env var name only)."""
    a = cfg.analytics or {}
    kind = kind or a.get("source", "auto")
    db = a.get("db") or {}
    if kind == "auto":
        kind = "db" if db else "api"
    if kind == "db":
        env = cfg.env()
        u, p = env.get(db.get("user_env", "VICI_DB_USER")), env.get(db.get("pass_env", "VICI_DB_PASS"))
        if not u or p is None:
            from ..errors import ConfigError
            raise ConfigError(f"analytics.db: set {db.get('user_env', 'VICI_DB_USER')} / "
                              f"{db.get('pass_env', 'VICI_DB_PASS')} (env or secrets file)")
        return DbSource(db.get("host", "127.0.0.1"), u, p, port=db.get("port", 3306),
                        database=db.get("database", "asterisk"), include_inbound=db.get("include_inbound", True),
                        allow_write_user=bool(db.get("allow_write_user", False)))
    if kind == "api":
        return ApiSource(backend, campaigns=a.get("campaigns"), statuses=StatusMap.from_config(a))
    if kind == "synthetic":
        return SyntheticSource()
    from ..errors import ConfigError
    raise ConfigError(f"unknown analytics.source {kind!r}")


def store_for(cfg, statuses: Optional[StatusMap] = None) -> AnalyticsStore:
    a = cfg.analytics or {}
    path = a.get("store") or f"{cfg.state_dir}/analytics.sqlite"
    return AnalyticsStore(path, statuses=statuses or StatusMap.from_config(a), retention=a.get("retention"))
