"""List-performance model for Balancer v2: explainable smoothed rates.

For each target (``contact``, ``sale`` and ``answer`` per dial) the rate of a
list at an hour on a weekday is estimated by empirical-Bayes shrinkage down a
hierarchy, with recent days weighted more (exponential half-life):

    campaign rate            p_c   = (S_c + a*p_global) / (N_c + a)
    list                     p_l   = (S_l + k1*p_c) / (N_l + k1)
    list x hour              p_lh  = (S_lh + k2*p_l*H_c[h]) / (N_lh + k2)        H_c = campaign hour lift
    list x hour x weekday    p_lhd = (S_lhd + k3*p_lh*D_c[d]) / (N_lhd + k3)    D_c = campaign weekday lift
    x day-of-month lift      M_l[b] (observed/expected per day-of-month bucket, shrunk to 1)

S/N are recency-weighted successes/dials. A cell with lots of its own history
is driven by its own rate; a sparse one falls back to the list's overall rate
shaped by the campaign's hour and weekday pattern. Every prediction carries
those components, so a recommendation can say *why*.

Half-life and the prior strengths are tuned on the last two weeks of the
training window (small grid). ``backtest`` replays the last N weeks with a
rolling origin and compares against a naive baseline (each list's trailing
28-day overall rate - the end-of-day-report view).
"""
from __future__ import annotations

import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .store import AnalyticsStore

TARGETS = ("contact", "sale", "answer", "appt", "xfer", "xfer_sale")
OBJECTIVE_TARGET = {"appointment": "appt", "sale": "sale", "transfer": "xfer", "transfer_sale": "xfer_sale",
                    "contact": "contact", "value": "appt"}
DOM_BUCKETS = ((1, 3, "1st-3rd"), (4, 10, "4th-10th"), (11, 14, "11th-14th"), (15, 17, "15th-17th"),
               (18, 24, "18th-24th"), (25, 31, "25th-31st"))
DOW_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
EPS = 1e-6


def dom_bucket(dom: int) -> int:
    for i, (a, b, _) in enumerate(DOM_BUCKETS):
        if a <= dom <= b:
            return i
    return len(DOM_BUCKETS) - 1


def _succ(r: Dict, target: str) -> int:
    if target == "contact":
        return r["contacts"]
    if target == "sale":
        return r["sales"]
    if target == "appt":
        return r.get("appts") or 0
    if target == "xfer":
        return r.get("xfers") or 0
    if target == "xfer_sale":
        return r.get("xfer_sales") or 0
    return r["contacts"] + r["drops"]          # answer: a human picked up


def load_rows(store: AnalyticsStore, since: str, until: str, campaigns=None) -> List[Dict]:
    """Hourly list rows in [since, until) (YYYY-MM-DD), list_id '*' (API-level data) excluded."""
    sql = ("SELECT campaign_id, list_id, day, hod, dow, dom, dials, contacts, drops, sales, "
           "COALESCE(appts, 0) appts, COALESCE(xfers, 0) xfers, COALESCE(xfer_sales, 0) xfer_sales FROM list_hourly "
           "WHERE day >= ? AND day < ? AND list_id != '*' AND dials > 0")
    p: List[Any] = [since, until]
    if campaigns:
        sql += f" AND campaign_id IN ({','.join('?' * len(campaigns))})"
        p += list(campaigns)
    return store.query(sql, p)


@dataclass
class Params:
    half_life_days: float = 28.0
    strength: float = 1.0          # multiplies the prior strengths below
    a: float = 500.0               # campaign -> global
    k1: float = 3000.0             # list -> campaign
    k2: float = 1500.0             # list x hour -> list (shaped by campaign hour lift)
    k3: float = 2500.0             # list x hour x weekday -> list x hour (shaped by campaign weekday lift)
    kd: float = 200.0              # day-of-month lift -> 1 (in expected successes)
    lift_k: float = 2000.0         # campaign hour/weekday lifts -> 1


class TargetModel:
    """Fitted smoothed rates for one target."""

    def __init__(self, target: str, params: Params):
        self.target = target
        self.p = params
        self.glob = 0.0
        self.camp: Dict[str, float] = {}
        self.list: Dict[str, float] = {}        # "camp|list"
        self.hour_lift: Dict[str, float] = {}   # "camp|h"
        self.dow_lift: Dict[str, float] = {}    # "camp|d"
        self.lh: Dict[str, float] = {}          # "camp|list|h"
        self.lhd: Dict[str, Tuple[float, float, float]] = {}   # "camp|list|h|d" -> (rate, eff_dials, prior)
        self.dom_lift: Dict[str, float] = {}    # "camp|list|bucket"
        self.n_list: Dict[str, float] = {}

    # ----------------------------------------------------------- fitting
    def fit(self, rows: List[Dict], as_of: datetime) -> "TargetModel":
        p, t = self.p, self.target
        acc: Dict[str, List[float]] = {}

        def add(key, s, n):
            a = acc.setdefault(key, [0.0, 0.0])
            a[0] += s
            a[1] += n

        for r in rows:
            age = (as_of - datetime.strptime(r["day"], "%Y-%m-%d")).days
            w = 0.5 ** (max(age, 0) / p.half_life_days)
            s, n = _succ(r, t) * w, r["dials"] * w
            c, l, h, d = r["campaign_id"], r["list_id"], r["hod"], r["dow"]
            add("G", s, n)
            add(f"C|{c}", s, n)
            add(f"CH|{c}|{h}", s, n)
            add(f"CD|{c}|{d}", s, n)
            add(f"L|{c}|{l}", s, n)
            add(f"LH|{c}|{l}|{h}", s, n)
            add(f"LHD|{c}|{l}|{h}|{d}", s, n)
        g = acc.get("G", [0, 0])
        self.glob = g[0] / g[1] if g[1] else 0.0
        a, k1, k2, k3, lk = (p.a * p.strength, p.k1 * p.strength, p.k2 * p.strength, p.k3 * p.strength,
                             p.lift_k * p.strength)
        for key, (s, n) in acc.items():
            parts = key.split("|")
            if parts[0] == "C":
                self.camp[parts[1]] = (s + a * self.glob) / (n + a)
        for key, (s, n) in acc.items():
            parts = key.split("|")
            if parts[0] == "CH":
                pc = self.camp[parts[1]]
                self.hour_lift[f"{parts[1]}|{parts[2]}"] = ((s + lk * pc) / (n + lk)) / max(pc, EPS)
            elif parts[0] == "CD":
                pc = self.camp[parts[1]]
                self.dow_lift[f"{parts[1]}|{parts[2]}"] = ((s + lk * pc) / (n + lk)) / max(pc, EPS)
            elif parts[0] == "L":
                self.list[f"{parts[1]}|{parts[2]}"] = (s + k1 * self.camp[parts[1]]) / (n + k1)
                self.n_list[f"{parts[1]}|{parts[2]}"] = n
        for key, (s, n) in acc.items():
            parts = key.split("|")
            if parts[0] == "LH":
                c, l, h = parts[1:]
                prior = self.list[f"{c}|{l}"] * self.hour_lift.get(f"{c}|{h}", 1.0)
                self.lh[f"{c}|{l}|{h}"] = (s + k2 * prior) / (n + k2)
        for key, (s, n) in acc.items():
            parts = key.split("|")
            if parts[0] == "LHD":
                c, l, h, d = parts[1:]
                prior = self.lh[f"{c}|{l}|{h}"] * self.dow_lift.get(f"{c}|{d}", 1.0)
                self.lhd[f"{c}|{l}|{h}|{d}"] = ((s + k3 * prior) / (n + k3), n, prior)
        # day-of-month lift: observed / expected per bucket, shrunk to 1
        obs: Dict[str, List[float]] = {}
        for r in rows:
            age = (as_of - datetime.strptime(r["day"], "%Y-%m-%d")).days
            w = 0.5 ** (max(age, 0) / p.half_life_days)
            key = f"{r['campaign_id']}|{r['list_id']}|{dom_bucket(r['dom'])}"
            e = self._base(r["campaign_id"], r["list_id"], r["hod"], r["dow"])[0] * r["dials"] * w
            o = obs.setdefault(key, [0.0, 0.0])
            o[0] += _succ(r, t) * w
            o[1] += e
        kd = p.kd * p.strength
        self.dom_lift = {k: (o + kd) / (e + kd) for k, (o, e) in obs.items()}
        return self

    # --------------------------------------------------------- predicting
    def _base(self, c: str, l: str, h: int, d: int) -> Tuple[float, float, str]:
        k = f"{c}|{l}|{h}|{d}"
        if k in self.lhd:
            r, n, _ = self.lhd[k]
            return r, n, "list x hour x weekday"
        if f"{c}|{l}|{h}" in self.lh:
            return self.lh[f"{c}|{l}|{h}"] * self.dow_lift.get(f"{c}|{d}", 1.0), 0.0, "list x hour"
        if f"{c}|{l}" in self.list:
            return (self.list[f"{c}|{l}"] * self.hour_lift.get(f"{c}|{h}", 1.0) * self.dow_lift.get(f"{c}|{d}", 1.0),
                    0.0, "list")
        pc = self.camp.get(c, self.glob)
        return pc * self.hour_lift.get(f"{c}|{h}", 1.0) * self.dow_lift.get(f"{c}|{d}", 1.0), 0.0, "campaign"

    def predict(self, c: str, l: str, h: int, d: int, dom: Optional[int] = None) -> float:
        r = self._base(c, l, h, d)[0]
        if dom is not None:
            r *= self.dom_lift.get(f"{c}|{l}|{dom_bucket(dom)}", 1.0)
        return min(max(r, EPS), 1 - EPS)

    def explain(self, c: str, l: str, h: int, d: int, dom: Optional[int] = None) -> Dict[str, Any]:
        rate, n, level = self._base(c, l, h, d)
        lst = self.list.get(f"{c}|{l}")
        lh = self.lh.get(f"{c}|{l}|{h}")
        # multiplicative decomposition that reproduces the estimate exactly:
        #   rate = list_rate x hour_lift (this list at this hour) x dow_lift (this weekday) x dom_lift
        list_rate = lst if lst else rate
        hour_lift = (lh / list_rate) if (lh and list_rate) else self.hour_lift.get(f"{c}|{h}", 1.0)
        base_h = list_rate * hour_lift
        out = {"rate": self.predict(c, l, h, d, dom), "list_rate": lst, "campaign_rate": self.camp.get(c),
               "hour_lift": hour_lift, "dow_lift": (rate / base_h) if base_h else 1.0,
               "campaign_hour_lift": self.hour_lift.get(f"{c}|{h}", 1.0),
               "campaign_dow_lift": self.dow_lift.get(f"{c}|{d}", 1.0),
               "dom_lift": self.dom_lift.get(f"{c}|{l}|{dom_bucket(dom)}", 1.0) if dom is not None else 1.0,
               "cell_rate": lh, "evidence_dials": round(n), "level": level,
               "list_dials": round(self.n_list.get(f"{c}|{l}", 0))}
        # uncertainty: Beta posterior with the cell prior counted as k3 pseudo-dials
        k3 = self.p.k3 * self.p.strength
        m = n + k3
        out["sd"] = math.sqrt(max(out["rate"] * (1 - out["rate"]), EPS) / (m + 1))
        out["lcb"] = max(EPS, out["rate"] - 1.28 * out["sd"])
        return out

    def to_dict(self):
        return {"target": self.target, "glob": self.glob, "camp": self.camp, "list": self.list,
                "hour_lift": self.hour_lift, "dow_lift": self.dow_lift, "lh": self.lh,
                "lhd": {k: list(v) for k, v in self.lhd.items()}, "dom_lift": self.dom_lift, "n_list": self.n_list}

    @classmethod
    def from_dict(cls, d, params: Params):
        m = cls(d["target"], params)
        for k in ("glob", "camp", "list", "hour_lift", "dow_lift", "lh", "dom_lift", "n_list"):
            setattr(m, k, d[k])
        m.lhd = {k: tuple(v) for k, v in d["lhd"].items()}
        return m


class NaiveModel:
    """Baseline: each list's trailing-28-day overall rate (no hour/weekday, no recency)."""

    def __init__(self, target: str, window_days: int = 28):
        self.target, self.window = target, window_days
        self.list: Dict[str, float] = {}
        self.camp: Dict[str, float] = {}
        self.glob = 0.0

    def fit(self, rows: List[Dict], as_of: datetime) -> "NaiveModel":
        cut = (as_of - timedelta(days=self.window)).strftime("%Y-%m-%d")
        acc: Dict[str, List[float]] = {}
        for r in rows:
            if r["day"] < cut:
                continue
            for k in ("G", f"C|{r['campaign_id']}", f"L|{r['campaign_id']}|{r['list_id']}"):
                a = acc.setdefault(k, [0, 0])
                a[0] += _succ(r, self.target)
                a[1] += r["dials"]
        g = acc.get("G", [0, 0])
        self.glob = g[0] / g[1] if g[1] else 0.0
        self.camp = {k[2:]: s / n for k, (s, n) in acc.items() if k.startswith("C|") and n}
        self.list = {k[2:]: s / n for k, (s, n) in acc.items() if k.startswith("L|") and n}
        return self

    def predict(self, c, l, h, d, dom=None) -> float:
        r = self.list.get(f"{c}|{l}", self.camp.get(c, self.glob))
        return min(max(r, EPS), 1 - EPS)


# ------------------------------------------------------------------ scoring
def score(model, rows: List[Dict], target: str) -> Dict[str, float]:
    """Dial-weighted MAE of the rate, log-loss per dial, and a decision metric:
    in each campaign-hour where several lists were dialed, does the list the
    model ranks first actually deliver more than the average dialed list?"""
    n_tot = s_ae = ll = 0.0
    groups: Dict[Tuple[str, str], List[Tuple[float, float]]] = {}
    for r in rows:
        n, s = r["dials"], _succ(r, target)
        p = model.predict(r["campaign_id"], r["list_id"], r["hod"], r["dow"], r.get("dom"))
        n_tot += n
        s_ae += abs(p * n - s)
        ll -= s * math.log(p) + (n - s) * math.log(1 - p)
        groups.setdefault((r["campaign_id"], f"{r['day']} {r['hod']}"), []).append((p, s / n if n else 0.0))
    picks = hits = 0
    pick_rate = avg_rate = 0.0
    for g in groups.values():
        if len(g) < 2:
            continue
        picks += 1
        best = max(g, key=lambda x: x[0])
        pick_rate += best[1]
        avg_rate += sum(x[1] for x in g) / len(g)
        hits += best[1] >= max(x[1] for x in g) - 1e-12
    return {"dials": n_tot, "mae_rate_pp": round(100 * s_ae / n_tot, 4) if n_tot else None,
            "logloss": round(ll / n_tot, 6) if n_tot else None, "decisions": picks,
            "top_pick_hit_rate": round(hits / picks, 4) if picks else None,
            "top_pick_rate_pct": round(100 * pick_rate / picks, 4) if picks else None,
            "avg_list_rate_pct": round(100 * avg_rate / picks, 4) if picks else None,
            "top_pick_uplift_pct": round(100 * (pick_rate / avg_rate - 1), 2) if picks and avg_rate else None}


def predicted_vs_actual(model, rows: List[Dict], target: str) -> Dict[str, Dict[str, float]]:
    """Per "campaign|list": dials, predicted conversions and actual conversions over ``rows``."""
    out: Dict[str, Dict[str, float]] = {}
    for r in rows:
        o = out.setdefault(f"{r['campaign_id']}|{r['list_id']}", {"dials": 0, "predicted": 0.0, "actual": 0})
        o["dials"] += r["dials"]
        o["predicted"] += r["dials"] * model.predict(r["campaign_id"], r["list_id"], r["hod"], r["dow"], r.get("dom"))
        o["actual"] += _succ(r, target)
    return out


# --------------------------------------------------------------- the model
class BalancerModel:
    def __init__(self, params: Optional[Params] = None):
        self.params = params or Params()
        self.targets: Dict[str, TargetModel] = {}
        self.meta: Dict[str, Any] = {}

    def fit(self, rows: List[Dict], as_of: datetime) -> "BalancerModel":
        self.targets = {t: TargetModel(t, self.params).fit(rows, as_of) for t in TARGETS}
        self.meta.update(as_of=as_of.strftime("%Y-%m-%d"), rows=len(rows),
                         lists=sorted({f"{r['campaign_id']}|{r['list_id']}" for r in rows}))
        return self

    def predict(self, target: str, c: str, l: str, h: int, d: int, dom: Optional[int] = None) -> float:
        return self.targets[target].predict(c, l, h, d, dom)

    def explain(self, target: str, c, l, h, d, dom=None) -> Dict[str, Any]:
        return self.targets[target].explain(c, l, h, d, dom)

    def to_dict(self) -> Dict[str, Any]:
        return {"params": self.params.__dict__, "meta": self.meta,
                "targets": {t: m.to_dict() for t, m in self.targets.items()}}

    @classmethod
    def from_dict(cls, d) -> "BalancerModel":
        m = cls(Params(**d["params"]))
        m.meta = d.get("meta", {})
        m.targets = {t: TargetModel.from_dict(x, m.params) for t, x in d["targets"].items()}
        return m


def tune(rows: List[Dict], as_of: datetime, target: str = "sale", holdout_days: int = 14,
         grid_half_life=(14, 28, 56), grid_strength=(0.25, 0.5, 1.0, 2.0)) -> Tuple[Params, List[Dict]]:
    cut = (as_of - timedelta(days=holdout_days)).strftime("%Y-%m-%d")
    train = [r for r in rows if r["day"] < cut]
    test = [r for r in rows if r["day"] >= cut]
    if not train or not test:
        return Params(), []
    results = []
    for hl in grid_half_life:
        for st in grid_strength:
            p = Params(half_life_days=hl, strength=st)
            tm = TargetModel(target, p).fit(train, datetime.strptime(cut, "%Y-%m-%d"))
            sc = score(tm, test, target)
            results.append({"half_life_days": hl, "strength": st, **sc})
    best = min(results, key=lambda r: r["logloss"])
    return Params(half_life_days=best["half_life_days"], strength=best["strength"]), results


def train(store: AnalyticsStore, as_of: Optional[datetime] = None, lookback_days: int = 180, campaigns=None,
          tune_params: bool = True, params: Optional[Params] = None, objective: str = "appointment") -> BalancerModel:
    as_of = as_of or datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    since = (as_of - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    rows = load_rows(store, since, as_of.strftime("%Y-%m-%d"), campaigns)
    if not rows:
        raise ValueError(f"no list history between {since} and {as_of:%Y-%m-%d} - run `vici analytics collect` "
                         "or `backfill` first")
    tuning: List[Dict] = []
    target = OBJECTIVE_TARGET.get(objective, "appt")
    if not any(_succ(r, target) for r in rows):        # e.g. no appointment statuses in use: tune on sales
        target = "sale" if any(r["sales"] for r in rows) else "contact"
    if params is None and tune_params:
        params, tuning = tune(rows, as_of, target=target)
    m = BalancerModel(params).fit(rows, as_of)
    m.meta.update(lookback_days=lookback_days, tuning=tuning, since=since, campaigns=campaigns,
                  objective=objective, tuned_on=target)
    return m


def backtest(store: AnalyticsStore, as_of: Optional[datetime] = None, weeks: int = 6, lookback_days: int = 180,
             campaigns=None, params: Optional[Params] = None, tune_params: bool = False) -> Dict[str, Any]:
    """Rolling-origin backtest: for each of the last ``weeks`` weeks, train on the
    data before it and score that week; same for the naive baseline."""
    as_of = as_of or datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    weeks_out = []
    tot: Dict[str, Dict[str, List[Dict]]] = {t: {"model": [], "naive": []} for t in TARGETS}
    for w in range(weeks, 0, -1):
        start = as_of - timedelta(days=7 * w)
        end = start + timedelta(days=7)
        hist = load_rows(store, (start - timedelta(days=lookback_days)).strftime("%Y-%m-%d"),
                         start.strftime("%Y-%m-%d"), campaigns)
        test = load_rows(store, start.strftime("%Y-%m-%d"), end.strftime("%Y-%m-%d"), campaigns)
        if not hist or not test:
            continue
        p = params
        if p is None and tune_params:
            p, _ = tune(hist, start)
        p = p or Params()
        row = {"week_start": start.strftime("%Y-%m-%d"), "test_rows": len(test)}
        for t in TARGETS:
            fitted = TargetModel(t, p).fit(hist, start)
            sm = score(fitted, test, t)
            sn = score(NaiveModel(t).fit(hist, start), test, t)
            row[t] = {"model": sm, "naive": sn, "by_list": predicted_vs_actual(fitted, test, t)}
            tot[t]["model"].append(sm)
            tot[t]["naive"].append(sn)
        weeks_out.append(row)
    summary = {}
    for t in TARGETS:
        def avg(key, who):
            xs = [(s[key], s["dials"] if key in ("mae_rate_pp", "logloss") else (s["decisions"] or 0))
                  for s in tot[t][who] if s.get(key) is not None]
            wsum = sum(w for _, w in xs)
            return round(sum(v * w for v, w in xs) / wsum, 6) if wsum else None
        m = {k: avg(k, "model") for k in ("mae_rate_pp", "logloss", "top_pick_hit_rate", "top_pick_uplift_pct")}
        n = {k: avg(k, "naive") for k in ("mae_rate_pp", "logloss", "top_pick_hit_rate", "top_pick_uplift_pct")}
        summary[t] = {"model": m, "naive": n,
                      "logloss_improvement_pct": round(100 * (1 - m["logloss"] / n["logloss"]), 3)
                      if m["logloss"] and n["logloss"] else None,
                      "mae_improvement_pct": round(100 * (1 - m["mae_rate_pp"] / n["mae_rate_pp"]), 2)
                      if m["mae_rate_pp"] and n["mae_rate_pp"] else None,
                      "beats_naive": bool(m["logloss"] and n["logloss"] and m["logloss"] < n["logloss"])}
    return {"as_of": as_of.strftime("%Y-%m-%d"), "weeks": weeks_out, "summary": summary,
            "params": (params or Params()).__dict__ if not tune_params else "tuned per week"}


# ----------------------------------------------------------------- registry
class ModelRegistry:
    """Versioned models on disk: <dir>/<version>.json plus registry.json (active version, history)."""

    def __init__(self, directory: str, keep: int = 12):
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.keep = keep
        self.index_path = self.dir / "registry.json"

    def index(self) -> Dict[str, Any]:
        if self.index_path.exists():
            return json.loads(self.index_path.read_text())
        return {"active": None, "versions": []}

    def _write_index(self, idx):
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(idx, indent=1))
        tmp.replace(self.index_path)

    def save(self, model: BalancerModel, backtest_result: Optional[Dict] = None, promote: str = "if_better") -> Dict:
        """promote: always | if_better (beats the naive baseline on the objective's target) | never."""
        body = json.dumps(model.to_dict(), sort_keys=True)
        version = f"v{time.strftime('%Y%m%d-%H%M%S')}-{hashlib.sha1(body.encode()).hexdigest()[:8]}"
        known = {v["version"] for v in self.index()["versions"]}
        base, n = version, 1
        while version in known or (self.dir / f"{version}.json").exists():
            n += 1
            version = f"{base}-{n}"
        (self.dir / f"{version}.json").write_text(body)
        if backtest_result is not None:
            (self.dir / f"{version}.backtest.json").write_text(json.dumps(backtest_result, indent=1))
        tgt = model.meta.get("tuned_on") or "sale"
        better = bool(backtest_result and backtest_result["summary"].get(tgt, {}).get("beats_naive"))
        promoted = promote == "always" or (promote == "if_better" and (better or backtest_result is None))
        idx = self.index()
        entry = {"version": version, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "as_of": model.meta.get("as_of"),
                 "params": model.params.__dict__, "rows": model.meta.get("rows"), "promoted": promoted,
                 "backtest": backtest_result["summary"] if backtest_result else None}
        idx["versions"].append(entry)
        if promoted:
            idx["active"] = version
        while len(idx["versions"]) > self.keep:
            victim = next((v for v in idx["versions"] if v["version"] != idx["active"]), None)
            if victim is None:
                break
            for suffix in (".json", ".backtest.json"):
                (self.dir / f"{victim['version']}{suffix}").unlink(missing_ok=True)
            idx["versions"].remove(victim)
        self._write_index(idx)
        return entry

    def backtest_for(self, version: str) -> Optional[Dict[str, Any]]:
        """The saved backtest of a version, if it has one."""
        path = self.dir / f"{version}.backtest.json"
        return json.loads(path.read_text()) if path.exists() else None

    def load(self, version: Optional[str] = None) -> Optional[BalancerModel]:
        version = version or self.index().get("active")
        if not version:
            return None
        m = BalancerModel.from_dict(json.loads((self.dir / f"{version}.json").read_text()))
        m.meta["version"] = version
        return m

    def promote(self, version: str):
        idx = self.index()
        if not any(v["version"] == version for v in idx["versions"]):
            raise KeyError(version)
        idx["active"] = version
        self._write_index(idx)
