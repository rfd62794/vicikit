"""Dashboard settings (the ``dashboard:`` section of a client YAML)."""
from __future__ import annotations

import ipaddress
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..errors import ConfigError

ROLES = ("viewer", "admin")

DIAL_METHODS = ["MANUAL", "RATIO", "INBOUND_MAN", "ADAPT_AVERAGE", "ADAPT_HARD_LIMIT", "ADAPT_TAPERED"]
LIST_ORDERS = ["DOWN", "UP", "DOWN PHONE", "UP PHONE", "DOWN LAST NAME", "UP LAST NAME", "DOWN COUNT", "UP COUNT",
               "RANDOM", "DOWN LAST CALL TIME", "UP LAST CALL TIME", "DOWN RANK", "UP RANK", "DOWN OWNER", "UP OWNER",
               "DOWN TIMEZONE", "UP TIMEZONE"]

DEFAULT_GUARDRAILS: Dict[str, Any] = {
    "min_dial_level": 0.0,
    "max_dial_level": 3.0,            # hard ceiling for any change made from the dashboard
    "allowed_dial_methods": ["MANUAL", "RATIO", "ADAPT_AVERAGE", "ADAPT_HARD_LIMIT", "ADAPT_TAPERED"],
    "allowed_list_orders": LIST_ORDERS,
    "min_hopper_level": 1,
    "max_hopper_level": 2000,
    "protected_campaigns": [],        # do-not-touch: no change of any kind
    "protected_lists": [],
    "max_changes_per_batch": 25,
    "keep_one_active_list": True,     # an active campaign may not be left with zero active lists
    "max_drop_pct": 3.0,              # no dial-level increase while a campaign's recent drop rate is >= this
    "drop_window_days": 30,           # window for that drop rate (analytics store)
    "protected_users": [],            # users nobody may change from here (e.g. the API login itself)
    "protected_user_groups": [],
    "min_active_admins": 1,           # never leave fewer active level-8+ users than this
    "max_user_level": 9,              # highest user level that may be assigned from here
    "allow_user_delete": True,        # deletes also need a typed confirmation; deactivate is preferred
}

DEFAULT_PRESETS: Dict[str, Dict[str, Any]] = {
    "conservative": {"label": "Conservative", "dial_method": "RATIO", "auto_dial_level": 1.0,
                     "description": "One line per available agent. Lowest abandon risk; use for new lists or thin staffing."},
    "normal": {"label": "Normal", "dial_method": "RATIO", "auto_dial_level": 2.0,
               "description": "Two lines per agent. A common steady-state outbound setting."},
    "aggressive": {"label": "Aggressive", "dial_method": "RATIO", "auto_dial_level": 3.0,
                   "description": "Three lines per agent. Watch the drop rate; capped by the max_dial_level guardrail."},
}


@dataclass
class DashUser:
    user: str
    role: str
    pass_env: str
    campaigns: List[str] = field(default_factory=lambda: ["*"])      # campaign/client scope
    user_groups: List[str] = field(default_factory=lambda: ["*"])    # teams this user may manage


@dataclass
class DashboardSettings:
    title: str = "Dialer Control"
    host: str = "127.0.0.1"
    port: int = 8090
    allow_remote: bool = False
    secret_env: str = "VICI_DASH_SECRET"
    users: List[DashUser] = field(default_factory=list)
    guardrails: Dict[str, Any] = field(default_factory=lambda: dict(DEFAULT_GUARDRAILS))
    presets: Dict[str, Dict[str, Any]] = field(default_factory=lambda: {k: dict(v) for k, v in DEFAULT_PRESETS.items()})
    lists: List[str] = field(default_factory=list)       # list IDs to show/manage (API has no list enumeration)
    refresh_seconds: int = 10
    cache_seconds: int = 5
    timezone: str = "America/New_York"
    session_hours: int = 8
    demo: bool = False

    def check_bind(self, host: Optional[str] = None) -> str:
        host = host or self.host
        try:
            loopback = host == "localhost" or ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback and not self.allow_remote:
            raise ConfigError(f"refusing to bind the dashboard to {host}: set dashboard.allow_remote: true "
                              "(and put it behind TLS/VPN) to expose it beyond this machine")
        return host


def load_settings(raw: Optional[Dict[str, Any]], *, timezone: Optional[str] = None,
                  extra_lists: Optional[List[str]] = None) -> DashboardSettings:
    raw = dict(raw or {})
    s = DashboardSettings()
    for k in ("title", "host", "port", "allow_remote", "secret_env", "refresh_seconds", "cache_seconds",
              "timezone", "session_hours"):
        if k in raw:
            setattr(s, k, raw[k])
    if timezone and "timezone" not in raw:
        s.timezone = timezone
    s.port = int(s.port)
    for u in raw.get("users") or []:
        if not isinstance(u, dict) or not u.get("user") or not u.get("pass_env"):
            raise ConfigError("dashboard.users entries need user and pass_env (the password comes from that env var)")
        role = (u.get("role") or "viewer").lower()
        if role not in ROLES:
            raise ConfigError(f"dashboard user {u['user']}: role must be one of {ROLES}")
        s.users.append(DashUser(user=str(u["user"]), role=role, pass_env=str(u["pass_env"]),
                                campaigns=[str(c) for c in u.get("campaigns") or ["*"]],
                                user_groups=[str(c) for c in u.get("user_groups") or ["*"]]))
    g = dict(DEFAULT_GUARDRAILS)
    g.update(raw.get("guardrails") or {})
    g["protected_campaigns"] = [str(x) for x in g.get("protected_campaigns") or []]
    g["protected_lists"] = [str(x) for x in g.get("protected_lists") or []]
    g["protected_users"] = [str(x) for x in g.get("protected_users") or []]
    g["protected_user_groups"] = [str(x) for x in g.get("protected_user_groups") or []]
    s.guardrails = g
    if raw.get("presets"):
        s.presets = {k: dict(v) for k, v in raw["presets"].items()}
    lists = [str(x) for x in raw.get("lists") or []]
    for x in extra_lists or []:
        if str(x) not in lists:
            lists.append(str(x))
    s.lists = lists
    return s


def lists_from_config(cfg) -> List[str]:
    """List IDs mentioned elsewhere in a client config (defaults + job params)."""
    out: List[str] = []
    if cfg.defaults.get("list_id"):
        out.append(str(cfg.defaults["list_id"]))
    for j in cfg.jobs:
        p = j.get("params") or {}
        for x in p.get("lists") or []:
            out.append(str(x))
        if p.get("list_id"):
            out.append(str(p["list_id"]))
    seen: List[str] = []
    for x in out:
        if x not in seen:
            seen.append(x)
    return seen
