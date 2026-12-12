"""Build the one AdminService for a client config (CLI, jobs, MCP, dashboard)."""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from .audit import AuditLog
from .service import AdminService


def service_for_config(cfg, backend, *, runner=None, state_dir: Optional[str] = None,
                       with_analytics: bool = True) -> AdminService:
    from ..dashboard.settings import lists_from_config, load_settings
    settings = load_settings(cfg.dashboard, timezone=cfg.timezone, extra_lists=lists_from_config(cfg))
    state = state_dir or cfg.state_dir
    audit = AuditLog(Path(state) / "audit.jsonl")
    store = models = None
    if with_analytics:
        from ..analytics.collectors import store_for
        from ..analytics.jobs import models_dir
        from ..analytics.model import ModelRegistry
        store = store_for(cfg)
        models = ModelRegistry(models_dir(cfg))
    list_ids = list(settings.lists)
    if store is not None and not list_ids:          # no lists configured: use the ones analytics has seen
        try:
            list_ids = sorted({str(r["list_id"]) for r in store.query("SELECT DISTINCT list_id FROM list_inventory")})
        except Exception:  # noqa: BLE001 - optional convenience
            list_ids = []
    svc = AdminService(backend, settings, runner=runner, audit=audit, list_ids=list_ids, analytics=store,
                       models=models, balancer=(cfg.analytics or {}).get("balancer"))
    from .profiles import Profiles
    svc.profiles = Profiles(getattr(cfg, "campaigns", None) or (cfg.raw.get("campaigns") if hasattr(cfg, "raw") else None))
    from ..analytics.reports import ListTypes, SavedViews
    svc.list_types = ListTypes.from_config(cfg.analytics)
    svc.views = SavedViews(str(Path(state) / "report_views.json"))
    if (cfg.analytics or {}).get("db"):
        holder = {}

        def lookup(phones, campaign):      # lazy: connect (read-only user) on first use
            if "src" not in holder:
                from ..analytics.collectors import build_source
                holder["src"] = build_source(cfg, backend, kind="db")
            return holder["src"].dnc_lookup(phones, campaign)
        svc.dnc_lookup = lookup

        def source():
            if "src" not in holder:
                from ..analytics.collectors import build_source
                holder["src"] = build_source(cfg, backend, kind="db")
            return holder["src"]
        svc.dnc_source = source
    return svc
