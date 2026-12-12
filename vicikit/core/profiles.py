"""Per-campaign profiles: one client YAML, different rules per campaign.

    campaigns:
      SALES:
        objective: sale                       # balancer objective for this campaign
        sale_statuses: [SALE, UPSELL]         # documented for reports (statuses stay global in the store)
        balancer: {max_active_lists: 4, dial_level: {target_wait_sec: 8}}
        guardrails: {max_dial_level: 3.0, protected_lists: ["9001"]}
        login: east                           # which `logins:` entry runs this campaign (also settable there)
      APPTS:
        objective: appointment
        guardrails: {max_drop_pct: 2.0}       # may be stricter than the client-wide ceiling, never looser

Who may touch which campaign is still the RBAC scope of the web/MCP/CLI actor;
profiles decide *how* each campaign is run. The drop ceiling can only be
tightened per campaign: an override above the client-wide ``max_drop_pct`` is
clamped to it.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from ..errors import ConfigError

HARD_MIN_KEYS = ("max_drop_pct",)          # per-campaign value = min(global, override)
ALLOWED = {"objective", "balancer", "guardrails", "login", "sale_statuses", "appointment_statuses",
           "transfer_statuses", "description", "list_types"}


def _merge(base: Dict, over: Optional[Dict]) -> Dict:
    out = {k: (dict(v) if isinstance(v, dict) else v) for k, v in (base or {}).items()}
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


class Profiles:
    def __init__(self, raw: Optional[Dict[str, Dict[str, Any]]] = None):
        self.raw: Dict[str, Dict[str, Any]] = {}
        for cid, p in (raw or {}).items():
            p = dict(p or {})
            bad = set(p) - ALLOWED
            if bad:
                raise ConfigError(f"campaigns.{cid}: unknown key(s) {', '.join(sorted(bad))} "
                                  f"(allowed: {', '.join(sorted(ALLOWED))})")
            self.raw[str(cid)] = p

    def __contains__(self, cid) -> bool:
        return str(cid) in self.raw

    def get(self, cid: str) -> Dict[str, Any]:
        return self.raw.get(str(cid), {})

    def guardrails(self, cid: Optional[str], base: Dict[str, Any]) -> Dict[str, Any]:
        over = self.get(cid).get("guardrails") if cid else None
        if not over:
            return base
        g = _merge(base, over)
        for k in HARD_MIN_KEYS:
            if k in base and k in over and base[k] is not None:
                g[k] = min(float(base[k]), float(over[k]))
        for k in ("protected_campaigns", "protected_lists", "protected_users"):
            if k in over:                                   # lists only ever grow
                g[k] = sorted(set(base.get(k) or []) | set(over[k] or []))
        return g

    def balancer(self, cid: str, base: Dict[str, Any]) -> Dict[str, Any]:
        p = self.get(cid)
        cfg = _merge(base or {}, p.get("balancer"))
        if p.get("objective"):
            cfg["objective"] = p["objective"]
        return cfg

    def summary(self) -> Dict[str, Dict[str, Any]]:
        return {cid: {"objective": p.get("objective"), "login": p.get("login"),
                      "guardrails": p.get("guardrails") or {}, "description": p.get("description", "")}
                for cid, p in self.raw.items()}
