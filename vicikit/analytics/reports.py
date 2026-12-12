"""Report builder: any dimensions x metrics x date range, with period comparison,
drill-down and saved views. Used by the web console (/reports), the CLI
(``vici report``), and MCP (``report`` tool) through the core service, which
forces the caller's RBAC scope into the filters.

A spec (JSON-able dict)::

    {"level": "list",                      # list | agent
     "by": ["list_type", "hour"],          # dimensions (see DIMENSIONS)
     "metrics": ["dials", "contact_rate", "appt_per_contact"],
     "since": "2026-11-01", "until": "2026-11-28",
     "filters": {"campaign": ["SALES"], "list_type": ["Aged"], "dow": [0, 1, 2, 3, 4], "hour": [9, 10, 11]},
     "compare": "previous",                # previous | prior_year | {"since":..., "until":...} | null
     "sort": "-appts", "limit": 500}

Hour-level dimensions/filters read the hourly tables, everything else the daily
ones. List types come from ``analytics.list_types`` (explicit ids) and
``analytics.list_type_rules`` (regex on the list name), else "unclassified".
"""
from __future__ import annotations

import json
import re
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .queries import DOW_NAMES, derive_agent, derive_list
from .store import AnalyticsStore

# dimension -> (sql expression, needs hourly table, levels it applies to)
DIMENSIONS: Dict[str, Tuple[str, bool, Tuple[str, ...]]] = {
    "campaign": ("t.campaign_id", False, ("list", "agent")),
    "list": ("t.list_id", False, ("list",)),
    "list_type": ("COALESCE(lt.list_type, 'unclassified')", False, ("list",)),
    "agent": ("t.user", False, ("agent",)),
    "team": ("t.user_group", False, ("agent",)),
    "hour": ("t.hod", True, ("list", "agent")),
    "dow": ("t.dow", False, ("list", "agent")),
    "dom": ("t.dom", False, ("list", "agent")),
    "day": ("t.day", False, ("list", "agent")),
    "week": ("strftime('%Y-W%W', t.day)", False, ("list", "agent")),
    "month": ("substr(t.day, 1, 7)", False, ("list", "agent")),
}
DRILL = {"list": ["campaign", "list_type", "list", "hour"], "agent": ["campaign", "team", "agent", "hour"]}
BASE = {"list": ("dials", "contacts", "am", "drops", "sales", "appts", "xfers", "xfer_sales"),
        "agent": ("calls", "contacts", "sales", "appts", "xfers", "talk_sec", "wait_sec", "pause_sec", "dispo_sec",
                  "dead_sec")}
DERIVED = {"list": ("contact_rate", "am_rate", "drop_rate", "conv_per_dial", "conv_per_contact", "appt_per_dial",
                    "appt_per_contact", "xfer_per_contact", "xfer_close_rate", "xfer_sale_per_dial", "dials_per_hour"),
           "agent": ("conversion_rate", "sales_per_hour", "appt_rate", "appts_per_hour", "xfer_rate", "utilization",
                     "avg_talk_sec", "wait_per_call", "logged_sec")}
DEFAULT_METRICS = {"list": ["dials", "contacts", "contact_rate", "appts", "appt_per_contact", "sales", "drop_rate"],
                   "agent": ["calls", "contacts", "appts", "appt_rate", "sales", "conversion_rate", "utilization",
                             "wait_per_call"]}
FILTER_COLS = {"campaign": "t.campaign_id", "list": "t.list_id", "agent": "t.user", "team": "t.user_group",
               "dow": "t.dow", "dom": "t.dom", "hour": "t.hod"}


def metrics_for(level: str) -> List[str]:
    return list(BASE[level]) + list(DERIVED[level])


class ListTypes:
    def __init__(self, explicit: Optional[Dict[str, Sequence[str]]] = None, rules: Optional[List[Dict]] = None):
        self.by_id: Dict[str, str] = {}
        for typ, ids in (explicit or {}).items():
            for i in ids or []:
                self.by_id[str(i)] = str(typ)
        self.rules = [(re.compile(r["match"]), str(r["type"])) for r in (rules or []) if r.get("match")]

    @classmethod
    def from_config(cls, analytics_cfg: Optional[Dict]) -> "ListTypes":
        a = analytics_cfg or {}
        return cls(a.get("list_types"), a.get("list_type_rules"))

    def classify(self, list_id: str, name: str = "") -> str:
        if str(list_id) in self.by_id:
            return self.by_id[str(list_id)]
        for rx, typ in self.rules:
            if rx.search(name or ""):
                return typ
        return "unclassified"

    def mapping(self, store: AnalyticsStore) -> List[Tuple[str, str, str]]:
        names = {(r["campaign_id"], r["list_id"]): r["list_name"] for r in store.query(
            "SELECT campaign_id, list_id, list_name FROM list_inventory GROUP BY campaign_id, list_id")}
        ids = {(r["campaign_id"], r["list_id"]) for r in store.query(
            "SELECT DISTINCT campaign_id, list_id FROM list_daily")} | set(names)
        return [(c, l, self.classify(l, names.get((c, l), ""))) for c, l in ids]


def _shift(since: str, until: str, how) -> Tuple[str, str]:
    a, b = datetime.strptime(since, "%Y-%m-%d"), datetime.strptime(until, "%Y-%m-%d")
    if isinstance(how, dict):
        return how["since"], how["until"]
    if how == "prior_year":
        return (a.replace(year=a.year - 1).strftime("%Y-%m-%d"), b.replace(year=b.year - 1).strftime("%Y-%m-%d"))
    n = (b - a).days + 1
    return ((a - timedelta(days=n)).strftime("%Y-%m-%d"), (b - timedelta(days=n)).strftime("%Y-%m-%d"))


def validate(spec: Dict[str, Any]) -> Dict[str, Any]:
    s = dict(spec)
    level = s.setdefault("level", "list")
    if level not in BASE:
        raise ValueError("level must be list or agent")
    s["by"] = [b for b in (s.get("by") or ["campaign"]) if b]
    for b in s["by"]:
        if b not in DIMENSIONS or level not in DIMENSIONS[b][2]:
            raise ValueError(f"dimension {b!r} is not available for {level} reports "
                             f"({', '.join(d for d, v in DIMENSIONS.items() if level in v[2])})")
    s["metrics"] = [m for m in (s.get("metrics") or DEFAULT_METRICS[level]) if m]
    bad = [m for m in s["metrics"] if m not in metrics_for(level)]
    if bad:
        raise ValueError(f"unknown metric(s) {', '.join(bad)} for {level} reports")
    for k in (s.get("filters") or {}):
        if k not in FILTER_COLS and k != "list_type":
            raise ValueError(f"unknown filter {k!r}")
    if s.get("compare") not in (None, "", "previous", "prior_year") and not isinstance(s.get("compare"), dict):
        raise ValueError("compare must be previous, prior_year, {since, until} or empty")
    s["limit"] = max(1, min(int(s.get("limit") or 500), 20000))
    return s


def _query(store: AnalyticsStore, spec: Dict, since: str, until: str, types: ListTypes) -> List[Dict]:
    level, by = spec["level"], spec["by"]
    f = spec.get("filters") or {}
    hourly = any(DIMENSIONS[b][1] for b in by) or bool(f.get("hour"))
    table = f"{level}_{'hourly' if hourly else 'daily'}"
    base = BASE[level]
    sel = [f"{DIMENSIONS[b][0]} AS {b}" for b in by]
    hours_expr = "COUNT(*)" if hourly else ("SUM(t.hours)" if level == "list" else "COUNT(*)")
    sel += [f"SUM(t.{m}) AS {m}" for m in base] + [f"{hours_expr} AS hours"]
    where, params = ["t.day >= ?", "t.day <= ?"], [since, until]
    for k, vals in f.items():
        if vals in (None, "", []) or k == "list_type":
            continue
        vals = vals if isinstance(vals, (list, tuple)) else [vals]
        if "*" in vals:
            continue
        where.append(f"{FILTER_COLS[k]} IN ({','.join('?' * len(vals))})")
        params += [int(v) if k in ("dow", "dom", "hour") else str(v) for v in vals]
    join = ""
    if level == "list" and ("list_type" in by or f.get("list_type")):
        db = store.db
        db.execute("CREATE TEMP TABLE IF NOT EXISTS lt (campaign_id TEXT, list_id TEXT, list_type TEXT)")
        db.execute("DELETE FROM lt")
        db.executemany("INSERT INTO lt VALUES (?,?,?)", types.mapping(store))
        join = " LEFT JOIN lt ON lt.campaign_id = t.campaign_id AND lt.list_id = t.list_id"
        if f.get("list_type"):
            lts = f["list_type"] if isinstance(f["list_type"], (list, tuple)) else [f["list_type"]]
            where.append(f"COALESCE(lt.list_type, 'unclassified') IN ({','.join('?' * len(lts))})")
            params += [str(x) for x in lts]
    sql = (f"SELECT {', '.join(sel)} FROM {table} t{join} WHERE {' AND '.join(where)}"
           + (f" GROUP BY {', '.join(str(i + 1) for i in range(len(by)))}" if by else ""))
    rows = store.query(sql, params)
    derive = derive_list if level == "list" else derive_agent
    return [derive(r) for r in rows]


def _key(r: Dict, by: Sequence[str]) -> Tuple:
    return tuple(r.get(b) for b in by)


def label(dim: str, v: Any) -> str:
    if dim == "dow" and v is not None:
        return DOW_NAMES[int(v)]
    if dim == "hour" and v is not None:
        return f"{int(v):02d}:00"
    return "" if v is None else str(v)


def run(store: AnalyticsStore, spec: Dict[str, Any], types: Optional[ListTypes] = None) -> Dict[str, Any]:
    t0 = time.time()
    s = validate(spec)
    types = types or ListTypes()
    if not s.get("since") or not s.get("until"):
        last = store.span()["last_day"] or datetime.now().strftime("%Y-%m-%d")
        s.setdefault("until", last)
        s["until"] = s["until"] or last
        s["since"] = s.get("since") or (datetime.strptime(s["until"], "%Y-%m-%d") - timedelta(days=27)).strftime(
            "%Y-%m-%d")
    rows = _query(store, s, s["since"], s["until"], types)
    total = _query(store, {**s, "by": []}, s["since"], s["until"], types)
    out = {"spec": s, "columns": s["by"] + s["metrics"], "rows": [], "totals": None, "compare_range": None}
    prev = {}
    if s.get("compare"):
        ps, pu = _shift(s["since"], s["until"], s["compare"])
        out["compare_range"] = {"since": ps, "until": pu}
        prev = {_key(r, s["by"]): r for r in _query(store, s, ps, pu, types)}
        ptot = _query(store, {**s, "by": []}, ps, pu, types)
    for r in rows:
        row = {b: r.get(b) for b in s["by"]}
        row.update({m: r.get(m) for m in s["metrics"]})
        if s.get("compare"):
            p = prev.get(_key(r, s["by"]), {})
            for m in s["metrics"]:
                a, b = r.get(m), p.get(m)
                row[f"{m}_prev"] = b
                row[f"{m}_delta"] = None if a is None or b is None else round(a - b, 3)
        out["rows"].append(row)
    sort = s.get("sort") or (f"-{s['metrics'][0]}" if not any(DIMENSIONS[b][1] or b in ("dow", "dom", "day", "week",
                                                                                         "month") for b in s["by"])
                             else None)
    if sort:
        k, rev = sort.lstrip("-"), sort.startswith("-")
        out["rows"].sort(key=lambda r: (r.get(k) is None, r.get(k) if not rev else -(r.get(k) or 0)
                                        if isinstance(r.get(k), (int, float)) else r.get(k)))
    else:
        out["rows"].sort(key=lambda r: tuple((r.get(b) is None, r.get(b)) for b in s["by"]))
    out["truncated"] = len(out["rows"]) > s["limit"]
    out["rows"] = out["rows"][:s["limit"]]
    if total:
        out["totals"] = {m: total[0].get(m) for m in s["metrics"]}
        if s.get("compare") and ptot:
            out["totals_prev"] = {m: ptot[0].get(m) for m in s["metrics"]}
    out["drill_next"] = _next_dim(s)
    out["ms"] = round(1000 * (time.time() - t0), 1)
    return out


def _next_dim(s: Dict[str, Any]) -> Optional[str]:
    """Next level down the hierarchy (campaign > list type > list > hour; campaign > team > agent > hour)."""
    order = DRILL[s["level"]]
    deepest = max((order.index(b) for b in s["by"] if b in order), default=-1)
    return order[deepest + 1] if deepest + 1 < len(order) else None


def drill(spec: Dict[str, Any], row: Dict[str, Any], next_dim: Optional[str] = None) -> Dict[str, Any]:
    """Spec for drilling into one result row: its dimension values become filters, grouped by the next level."""
    s = validate(spec)
    f = dict(s.get("filters") or {})
    for b in s["by"]:
        if b in FILTER_COLS or b == "list_type":
            f[b] = [row[b]]
        elif b in ("day", "week", "month"):
            pass
    by = [b for b in s["by"] if b in ("day", "week", "month")]
    nxt = next_dim or _next_dim(s)
    if nxt:
        by.append(nxt)
    return {**s, "filters": f, "by": by or ["day"]}


# ------------------------------------------------------------ saved views
class SavedViews:
    """Named report specs in <state>/report_views.json. Private to the owner unless shared."""

    def __init__(self, path: str):
        self.path = Path(path)
        self._lock = threading.Lock()

    def _read(self) -> Dict[str, Dict]:
        return json.loads(self.path.read_text()) if self.path.exists() else {}

    def _write(self, d):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1, sort_keys=True))
        tmp.replace(self.path)

    def list(self, owner: str) -> List[Dict]:
        return [{"name": k, **v} for k, v in sorted(self._read().items()) if v["owner"] == owner or v.get("shared")]

    def get(self, name: str, owner: str) -> Optional[Dict]:
        v = self._read().get(name)
        return {"name": name, **v} if v and (v["owner"] == owner or v.get("shared")) else None

    def save(self, name: str, spec: Dict, owner: str, shared: bool = False) -> Dict:
        name = name.strip()[:80]
        if not re.fullmatch(r"[\w .\-()/]+", name or ""):
            raise ValueError("view names may use letters, digits, spaces and . - ( ) /")
        s = validate(spec)
        with self._lock:
            d = self._read()
            if name in d and d[name]["owner"] != owner:
                raise PermissionError(f"view {name!r} belongs to {d[name]['owner']}")
            d[name] = {"spec": s, "owner": owner, "shared": bool(shared),
                       "saved": time.strftime("%Y-%m-%d %H:%M")}
            self._write(d)
        return {"name": name, **d[name]}

    def delete(self, name: str, owner: str) -> bool:
        with self._lock:
            d = self._read()
            if name not in d:
                return False
            if d[name]["owner"] != owner:
                raise PermissionError(f"view {name!r} belongs to {d[name]['owner']}")
            del d[name]
            self._write(d)
        return True
