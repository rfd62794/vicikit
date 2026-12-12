"""Analytics queries over the store: list & agent performance, team rollups,
time slices, heatmaps, trends with rolling averages, leaderboards, export.

All functions take ``since``/``until`` as YYYY-MM-DD (inclusive) and an
optional ``campaigns`` scope (the caller's RBAC scope is applied by the core
service / dashboard before calling).
"""
from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .store import AnalyticsStore

LIST_RATE_METRICS = ("contact_rate", "am_rate", "drop_rate", "conv_per_dial", "conv_per_contact", "dials_per_hour")
LIST_METRICS = ("dials", "contacts", "am", "drops", "sales") + LIST_RATE_METRICS
AGENT_METRICS = ("calls", "contacts", "sales", "conversion_rate", "sales_per_hour", "utilization", "avg_talk_sec",
                 "talk_sec", "wait_sec", "pause_sec", "dispo_sec")
SLICES = {"hour": "hod", "dow": "dow", "dom": "dom", "day": "day",
          "week": "strftime('%Y-W%W', day)", "month": "substr(day,1,7)"}
DOW_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _r(a, b, pct=True, nd=2):
    if not b:
        return None
    return round((100.0 if pct else 1.0) * a / b, nd)


def derive_list(r: Dict[str, Any]) -> Dict[str, Any]:
    d, c, dr = r.get("dials") or 0, r.get("contacts") or 0, r.get("drops") or 0
    r["contact_rate"] = _r(c, d)
    r["am_rate"] = _r(r.get("am") or 0, d)
    r["drop_rate"] = _r(dr, c + dr)
    r["conv_per_dial"] = _r(r.get("sales") or 0, d, nd=3)
    r["conv_per_contact"] = _r(r.get("sales") or 0, c)
    ap, xf, xs = r.get("appts") or 0, r.get("xfers") or 0, r.get("xfer_sales") or 0
    r["appt_per_dial"] = _r(ap, d, nd=3)
    r["appt_per_contact"] = _r(ap, c)
    r["xfer_per_contact"] = _r(xf, c)
    r["xfer_close_rate"] = _r(xs, xf)
    r["xfer_sale_per_dial"] = _r(xs, d, nd=3)
    if "hours" in r:
        r["dials_per_hour"] = _r(d, r["hours"], pct=False, nd=1)
    return r


def derive_agent(r: Dict[str, Any]) -> Dict[str, Any]:
    logged = sum(r.get(k) or 0 for k in ("talk_sec", "wait_sec", "pause_sec", "dispo_sec", "dead_sec"))
    r["logged_sec"] = logged
    r["conversion_rate"] = _r(r.get("sales") or 0, r.get("contacts") or 0)
    r["sales_per_hour"] = _r(r.get("sales") or 0, logged / 3600 if logged else 0, pct=False)
    r["utilization"] = _r((r.get("talk_sec") or 0) + (r.get("dispo_sec") or 0) + (r.get("dead_sec") or 0), logged)
    r["avg_talk_sec"] = _r(r.get("talk_sec") or 0, r.get("contacts") or 0, pct=False, nd=0)
    r["appt_rate"] = _r(r.get("appts") or 0, r.get("contacts") or 0)
    r["appts_per_hour"] = _r(r.get("appts") or 0, logged / 3600 if logged else 0, pct=False)
    r["xfer_rate"] = _r(r.get("xfers") or 0, r.get("contacts") or 0)
    r["wait_per_call"] = _r(r.get("wait_sec") or 0, r.get("calls") or 0, pct=False, nd=1)
    return r


def _filters(since=None, until=None, campaigns=None, lists=None, users=None, groups=None, col="day"):
    w, p = [], []
    if since:
        w.append(f"{col} >= ?")
        p.append(str(since)[:10])
    if until:
        w.append(f"{col} <= ?")
        p.append(str(until)[:10])
    for name, vals in (("campaign_id", campaigns), ("list_id", lists), ("user", users), ("user_group", groups)):
        if vals is not None and "*" not in vals:
            vals = list(vals)
            w.append(f"{name} IN ({','.join('?' * len(vals)) or 'NULL'})")
            p += vals
    return (" WHERE " + " AND ".join(w)) if w else "", p


def default_range(store: AnalyticsStore, days: int = 28):
    last = store.span()["last_day"] or date.today().isoformat()
    first = (datetime.strptime(last, "%Y-%m-%d") - timedelta(days=days - 1)).strftime("%Y-%m-%d")
    return first, last


# ------------------------------------------------------------------ lists
def list_performance(store: AnalyticsStore, since=None, until=None, campaigns=None, lists=None) -> List[Dict]:
    w, p = _filters(since, until, campaigns, lists)
    rows = store.query(f"""SELECT campaign_id, list_id, SUM(dials) dials, SUM(contacts) contacts, SUM(am) am,
        SUM(drops) drops, SUM(sales) sales, SUM(hours) hours FROM list_daily{w}
        GROUP BY campaign_id, list_id ORDER BY campaign_id, list_id""", p)
    inv = {r["list_id"]: r for r in store.query("""SELECT i.* FROM list_inventory i JOIN
        (SELECT list_id, MAX(ts) ts FROM list_inventory GROUP BY list_id) m ON m.list_id=i.list_id AND m.ts=i.ts""")}
    for r in rows:
        derive_list(r)
        i = inv.get(r["list_id"])
        r["list_name"] = i["list_name"] if i else ""
        r["remaining_dialable"] = i["dialable"] if i else None
        r["total_leads"] = i["total"] if i else None
        r["penetration"] = (_r((i["total"] or 0) - (i["new_leads"] or 0), i["total"]) if i and i["total"] else None)
    return rows


def campaign_performance(store: AnalyticsStore, since=None, until=None, campaigns=None) -> List[Dict]:
    w, p = _filters(since, until, campaigns)
    return [derive_list(r) for r in store.query(f"""SELECT campaign_id, SUM(dials) dials, SUM(contacts) contacts,
        SUM(am) am, SUM(drops) drops, SUM(sales) sales, SUM(hours) hours FROM list_daily{w}
        GROUP BY campaign_id ORDER BY campaign_id""", p)]


# ----------------------------------------------------------------- agents
def agent_performance(store: AnalyticsStore, since=None, until=None, campaigns=None, groups=None,
                      users=None) -> List[Dict]:
    w, p = _filters(since, until, campaigns, users=users, groups=groups)
    return [derive_agent(r) for r in store.query(f"""SELECT user, MAX(user_group) user_group, SUM(calls) calls,
        SUM(contacts) contacts, SUM(sales) sales, SUM(talk_sec) talk_sec, SUM(wait_sec) wait_sec,
        SUM(pause_sec) pause_sec, SUM(dispo_sec) dispo_sec, SUM(dead_sec) dead_sec, COUNT(DISTINCT day) days
        FROM agent_daily{w} GROUP BY user ORDER BY user""", p)]


def team_performance(store: AnalyticsStore, since=None, until=None, campaigns=None, groups=None) -> List[Dict]:
    """User group = team."""
    w, p = _filters(since, until, campaigns, groups=groups)
    return [derive_agent(r) for r in store.query(f"""SELECT user_group, COUNT(DISTINCT user) agents, SUM(calls) calls,
        SUM(contacts) contacts, SUM(sales) sales, SUM(talk_sec) talk_sec, SUM(wait_sec) wait_sec,
        SUM(pause_sec) pause_sec, SUM(dispo_sec) dispo_sec, SUM(dead_sec) dead_sec
        FROM agent_daily{w} GROUP BY user_group ORDER BY user_group""", p)]


def leaderboard(store: AnalyticsStore, since=None, until=None, metric: str = "sales", min_contacts: int = 20,
                campaigns=None, groups=None, limit: int = 25) -> List[Dict]:
    rows = [r for r in agent_performance(store, since, until, campaigns, groups) if (r["contacts"] or 0) >= min_contacts]
    rows.sort(key=lambda r: (r.get(metric) is None, -(r.get(metric) or 0)))
    for i, r in enumerate(rows, 1):
        r["rank"] = i
    return rows[:limit]


# ----------------------------------------------------------------- slices
def slice_by(store: AnalyticsStore, by: str, since=None, until=None, campaigns=None, lists=None, level: str = "list",
             groups=None, users=None) -> List[Dict]:
    """Totals and rates grouped by hour | dow | dom | day | week | month (list or agent level)."""
    if by not in SLICES:
        raise ValueError(f"slice must be one of {', '.join(SLICES)}")
    key = SLICES[by]
    if level == "agent":
        table = "agent_hourly" if by == "hour" else "agent_daily"
        w, p = _filters(since, until, campaigns, users=users, groups=groups)
        rows = store.query(f"""SELECT {key} k, SUM(calls) calls, SUM(contacts) contacts, SUM(sales) sales,
            SUM(talk_sec) talk_sec, SUM(wait_sec) wait_sec, SUM(pause_sec) pause_sec, SUM(dispo_sec) dispo_sec,
            SUM(dead_sec) dead_sec FROM {table}{w} GROUP BY k ORDER BY k""", p)
        out = [derive_agent(r) for r in rows]
    else:
        table = "list_hourly" if by == "hour" else "list_daily"
        hours = "COUNT(*)" if by == "hour" else "SUM(hours)"
        w, p = _filters(since, until, campaigns, lists)
        rows = store.query(f"""SELECT {key} k, SUM(dials) dials, SUM(contacts) contacts, SUM(am) am, SUM(drops) drops,
            SUM(sales) sales, {hours} hours, COUNT(DISTINCT day) days FROM {table}{w} GROUP BY k ORDER BY k""", p)
        out = [derive_list(r) for r in rows]
        for r in out:          # averages per calendar day in the slice (weekday/day-of-month averages)
            if r["days"]:
                r["avg_dials_per_day"] = round(r["dials"] / r["days"], 1)
                r["avg_sales_per_day"] = round(r["sales"] / r["days"], 2)
    for r in out:
        r[by] = r.pop("k")
        if by == "dow":
            r["label"] = DOW_NAMES[int(r["dow"])]
        elif by == "hour":
            r["label"] = f"{int(r['hour']):02d}:00"
        else:
            r["label"] = str(r[by])
    return out


# ---------------------------------------------------------------- heatmap
def heatmap(store: AnalyticsStore, metric: str = "contact_rate", since=None, until=None, campaigns=None,
            rows: str = "list", cols: str = "hour") -> Dict[str, Any]:
    """list x hour (or list x dow, dow x hour) grid of ``metric``."""
    keys = {"list": "campaign_id || ' / ' || list_id", "hour": "hod", "dow": "dow", "campaign": "campaign_id"}
    w, p = _filters(since, until, campaigns)
    data = store.query(f"""SELECT {keys[rows]} r, {keys[cols]} c, SUM(dials) dials, SUM(contacts) contacts,
        SUM(am) am, SUM(drops) drops, SUM(sales) sales, COUNT(*) hours FROM list_hourly{w}
        GROUP BY r, c""", p)
    rlab = sorted({d["r"] for d in data}, key=str)
    clab = sorted({d["c"] for d in data})
    cells = {}
    vals = []
    for d in data:
        derive_list(d)
        v = d.get(metric)
        cells[(d["r"], d["c"])] = {"value": v, "dials": d["dials"]}
        if v is not None:
            vals.append(v)
    fmt = (lambda c: DOW_NAMES[int(c)]) if cols == "dow" else (lambda c: f"{int(c):02d}")
    return {"metric": metric, "rows": rlab, "cols": clab, "col_labels": [fmt(c) for c in clab],
            "row_labels": [DOW_NAMES[int(r)] if rows == "dow" else str(r) for r in rlab], "cells": cells,
            "min": min(vals) if vals else None, "max": max(vals) if vals else None}


def heatmap_rows(hm: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for r, rl in zip(hm["rows"], hm["row_labels"]):
        row = {"row": rl}
        for c, cl in zip(hm["cols"], hm["col_labels"]):
            cell = hm["cells"].get((r, c))
            row[cl] = cell["value"] if cell else None
        out.append(row)
    return out


# ------------------------------------------------------------------ trend
def trend(store: AnalyticsStore, metric: str = "contact_rate", since=None, until=None, campaigns=None,
          lists=None) -> Dict[str, Any]:
    """Daily series + rolling over the last 7 and 28 days with data (not calendar days; volume-weighted for
    rates), weekly and monthly averages."""
    w, p = _filters(since, until, campaigns, lists)
    days = [derive_list(r) for r in store.query(f"""SELECT day, SUM(dials) dials, SUM(contacts) contacts, SUM(am) am,
        SUM(drops) drops, SUM(sales) sales, SUM(hours) hours FROM list_daily{w} GROUP BY day ORDER BY day""", p)]
    sums = ("dials", "contacts", "am", "drops", "sales", "hours")
    for i, d in enumerate(days):
        for win in (7, 28):
            part = days[max(0, i - win + 1):i + 1]
            agg = derive_list({k: sum(x[k] or 0 for x in part) for k in sums})
            v = agg.get(metric)
            if metric in ("dials", "contacts", "sales", "am", "drops"):
                v = round(v / len(part), 1)
            d[f"rolling_{win}d"] = v
        d["value"] = d.get(metric)

    def bucket(fn):
        groups: Dict[str, List[Dict]] = {}
        for d in days:
            groups.setdefault(fn(d["day"]), []).append(d)
        out = []
        for k, part in groups.items():
            agg = derive_list({k2: sum(x[k2] or 0 for x in part) for k2 in sums})
            v = agg.get(metric)
            out.append({"period": k, "days": len(part), "value": v,
                        "avg_per_day": round(v / len(part), 1) if metric in ("dials", "contacts", "sales") else v,
                        "dials": agg["dials"], "sales": agg["sales"]})
        return out

    weekly = bucket(lambda d: datetime.strptime(d, "%Y-%m-%d").strftime("%G-W%V"))
    monthly = bucket(lambda d: d[:7])
    return {"metric": metric, "daily": days, "weekly": weekly, "monthly": monthly}


# ------------------------------------------------------------ agent trend
AGENT_TREND_METRICS = ("conversion_rate", "sales_per_hour", "utilization", "sales", "contacts", "calls")


def agent_trend(store: AnalyticsStore, metric: str = "conversion_rate", since=None, until=None, campaigns=None,
                users=None, groups=None) -> Dict[str, Any]:
    """``trend`` for agents: daily series + rolling over 7/28 days with data (ratios from summed totals),
    weekly and monthly."""
    w, p = _filters(since, until, campaigns, users=users, groups=groups)
    sums = ("calls", "contacts", "sales", "talk_sec", "wait_sec", "pause_sec", "dispo_sec", "dead_sec")
    days = [derive_agent(r) for r in store.query(
        f"SELECT day, {', '.join(f'SUM({k}) {k}' for k in sums)} FROM agent_daily{w} GROUP BY day ORDER BY day", p)]
    counts = metric in ("sales", "contacts", "calls")

    def total(part):
        return derive_agent({k: sum(x[k] or 0 for x in part) for k in sums}).get(metric)

    for i, d in enumerate(days):
        for win in (7, 28):
            part = days[max(0, i - win + 1):i + 1]
            d[f"rolling_{win}d"] = round(total(part) / len(part), 1) if counts else total(part)
        d["value"] = d.get(metric)

    def bucket(fmt):
        groups_: Dict[str, List[Dict]] = {}
        for d in days:
            groups_.setdefault(datetime.strptime(d["day"], "%Y-%m-%d").strftime(fmt), []).append(d)
        out = []
        for k, part in groups_.items():
            v = total(part)
            out.append({"period": k, "days": len(part), "value": v,
                        "avg_per_day": round(v / len(part), 1) if counts else v,
                        "contacts": sum(x["contacts"] or 0 for x in part), "sales": sum(x["sales"] or 0 for x in part)})
        return out

    return {"metric": metric, "daily": days, "weekly": bucket("%G-W%V"), "monthly": bucket("%Y-%m")}


# ----------------------------------------------------------------- export
def to_csv(rows: Sequence[Dict[str, Any]]) -> str:
    buf = io.StringIO()
    if rows:
        keys = list(dict.fromkeys(k for r in rows for k in r))
        w = csv.DictWriter(buf, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    return buf.getvalue()


def export(rows: Sequence[Dict[str, Any]], path: str) -> str:
    if path.endswith(".parquet"):
        import pyarrow as pa
        import pyarrow.parquet as pq
        pq.write_table(pa.Table.from_pylist(list(rows)), path, compression="zstd")
    else:
        with open(path, "w", newline="") as f:
            f.write(to_csv(rows))
    return path
