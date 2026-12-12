"""Scheduled jobs for analytics (registered with the core JobRunner).

    jobs:
      - {name: collect, type: analytics_collect, every: 1h}
      - {name: retrain, type: model_retrain, every: 7d, days: sun, hours: "02-04"}
      - {name: balance, type: balancer_v2, every: 1h, hours: "09-21", params: {campaigns: [SALES], apply: false}}

``balancer_v2`` only recommends unless ``apply: true`` *and* the job is not in
dry-run; applying goes through the core AdminService (guardrails + audit, as
actor ``job:<name>``).
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from ..jobs.runner import JobContext, JobResult, job, now_in


def _cfg(ctx: JobContext):
    cfg = ctx.defaults.get("_config")
    if cfg is None:
        raise RuntimeError("analytics jobs need the client config (run them via `vici jobs` or the dashboard)")
    return cfg


def models_dir(cfg) -> str:
    return (cfg.analytics or {}).get("models_dir") or f"{cfg.state_dir}/models"


@job("analytics_collect")
def analytics_collect(vici, ctx: JobContext, source: Optional[str] = None, retention: bool = True,
                      inventory: bool = True, lookback_hours: int = 2) -> JobResult:
    """Pull the latest dialer history into the analytics store (idempotent)."""
    from .collectors import Collector, build_source, store_for
    cfg = _cfg(ctx)
    store = store_for(cfg)
    src = build_source(cfg, vici, kind=source)
    if hasattr(src, "statuses") and callable(getattr(src, "statuses")):
        from .statuses import StatusMap
        try:
            store.statuses = StatusMap.from_config(cfg.analytics, src.statuses())
        except Exception:
            pass
    res = Collector(store, src, lookback_hours=lookback_hours).collect(inventory=inventory)
    if retention and not ctx.dry_run:
        res["retention"] = store.apply_retention()
    return JobResult(summary=f"{res.get('calls', 0)} calls, {res.get('agent_rows', 0)} agent rows, "
                             f"{res.get('hours', res.get('hourly_rows', 0))} hours from {res['source']}", data=res)


@job("model_retrain")
def model_retrain(vici, ctx: JobContext, lookback_days: int = 180, backtest_weeks: int = 6,
                  promote: str = "if_better", campaigns: Optional[List[str]] = None) -> JobResult:
    """Weekly: train a new model version, backtest it vs the naive baseline, promote if better."""
    from .collectors import store_for
    from .model import ModelRegistry, backtest, train
    cfg = _cfg(ctx)
    store = store_for(cfg)
    objective = ((cfg.analytics or {}).get("balancer") or {}).get("objective", "appointment")
    m = train(store, lookback_days=lookback_days, campaigns=campaigns, objective=objective)
    bt = backtest(store, weeks=backtest_weeks, lookback_days=lookback_days, campaigns=campaigns, params=m.params)
    if ctx.dry_run:
        return JobResult(summary="[dry-run] trained and backtested, not saved", data={"backtest": bt["summary"]})
    entry = ModelRegistry(models_dir(cfg)).save(m, bt, promote=promote)
    tgt = m.meta.get("tuned_on", "sale")
    s = bt["summary"].get(tgt, {})
    return JobResult(summary=f"{entry['version']} {'promoted' if entry['promoted'] else 'saved (not promoted)'}; "
                             f"{tgt} log-loss {s.get('logloss_improvement_pct')}% better than naive",
                     data=entry, alert=not entry["promoted"])


@job("balancer_v2")
def balancer_v2(vici, ctx: JobContext, campaigns: Optional[List[str]] = None, apply: bool = False,
                min_changes: int = 1) -> JobResult:
    """Hourly recommendation per campaign; applies through guardrails only when apply=true and not dry-run."""
    from ..core import Actor
    from ..core.factory import service_for_config
    cfg = _cfg(ctx)
    svc = service_for_config(cfg, vici)
    actor = Actor.system(ctx.name)
    recs = svc.balancer_recommendations(actor, campaigns=campaigns)
    actions, data = [], {"recommendations": [r.to_dict() for r in recs]}
    hist = Path(cfg.state_dir) / "balancer_history.jsonl"
    hist.parent.mkdir(parents=True, exist_ok=True)
    with hist.open("a") as f:
        for r in recs:
            f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), **r.to_dict()}) + "\n")
    for r in recs:
        changes = r.to_changes()
        if len(changes) < min_changes:
            actions.append(f"{r.campaign_id}: no change ({r.dial_reason or 'lists already optimal'})")
            continue
        desc = "; ".join(f"{c.target} {c.field} {c.before}->{c.after}" for c in changes)
        if not apply or ctx.dry_run:
            actions.append(f"[recommend] {r.campaign_id}: {desc}")
            continue
        plan = svc.make_plan(actor, "balancer", changes, note=f"balancer_v2 {r.model_version}",
                             explain=r.explanations())
        svc.apply(plan)
        actions.append(f"{r.campaign_id}: {plan.status}: {desc}")
    ctx.actions.extend(actions)
    return JobResult(summary=f"{len(recs)} campaign(s) evaluated", actions=actions, data=data)
