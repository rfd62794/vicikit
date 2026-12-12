"""Per-client YAML config -> backend instance.

Credentials are NEVER read from the YAML file: it names environment
variables (``credentials.user_env`` / ``credentials.pass_env``) and the
values come from the environment at run time. A config that contains a
literal password is rejected.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .backend import VicidialBackend
from .errors import ConfigError, VicidialError

log = logging.getLogger(__name__)

_FORBIDDEN_KEYS = {"password", "pass", "passwd", "secret", "api_pass"}


@dataclass
class ClientConfig:
    name: str
    base_url: str
    backend: str = "api"                    # api | selenium | auto
    user_env: str = "VICI_USER"
    pass_env: str = "VICI_PASS"
    verify_tls: bool = True
    api: Dict[str, Any] = field(default_factory=dict)
    selenium: Dict[str, Any] = field(default_factory=dict)
    defaults: Dict[str, Any] = field(default_factory=dict)
    jobs: List[Dict[str, Any]] = field(default_factory=list)
    timezone: Optional[str] = None          # IANA tz for job windows / display, e.g. America/New_York
    dashboard: Dict[str, Any] = field(default_factory=dict)
    logins: List[Dict[str, Any]] = field(default_factory=list)   # per-campaign / per-server logins (logins.py)
    secrets_file: Optional[str] = None      # env-style KEY=VALUE file for credentials (mode 600)
    analytics: Dict[str, Any] = field(default_factory=dict)
    mcp: Dict[str, Any] = field(default_factory=dict)
    raw: Dict[str, Any] = field(default_factory=dict)
    path: Optional[str] = None

    def env(self) -> Dict[str, str]:
        """Credential lookup: the secrets file, overridden by real environment variables."""
        from .logins import load_secrets_file
        out = load_secrets_file(self.secrets_file)
        out.update(os.environ)
        return out

    @property
    def state_dir(self) -> str:
        return str(self.defaults.get("state_dir") or f"state/{self.name}")

    def credentials(self):
        env = self.env()
        user, pw = env.get(self.user_env), env.get(self.pass_env)
        missing = [n for n, v in ((self.user_env, user), (self.pass_env, pw)) if not v]
        if missing:
            raise ConfigError(f"missing credential environment variable(s): {', '.join(missing)}")
        return user, pw


def _scan_for_secrets(node, path="") -> None:
    if isinstance(node, dict):
        for k, v in node.items():
            if str(k).lower() in _FORBIDDEN_KEYS and v not in (None, ""):
                raise ConfigError(f"config key '{path}{k}' looks like a literal secret; "
                                  "use credentials.user_env / pass_env environment variables instead")
            _scan_for_secrets(v, f"{path}{k}.")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _scan_for_secrets(v, f"{path}{i}.")


def load_config(path) -> ClientConfig:
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"config file not found: {p}")
    data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    _scan_for_secrets(data)
    server = data.get("server") or {}
    base_url = server.get("base_url") or data.get("base_url")
    if not base_url:
        raise ConfigError(f"{p}: server.base_url is required")
    backend = (data.get("backend") or "api").lower()
    if backend not in ("api", "selenium", "auto"):
        raise ConfigError(f"{p}: backend must be api, selenium or auto (got {backend})")
    creds = data.get("credentials") or {}
    sel = dict(data.get("selenium") or {})
    # Relative profile paths are resolved against the config file location.
    prof = sel.get("profile")
    if prof and prof != "default" and not Path(prof).is_absolute() and (p.parent / prof).exists():
        sel["profile"] = str(p.parent / prof)
    return ClientConfig(
        name=data.get("client") or p.stem, base_url=base_url, backend=backend,
        user_env=creds.get("user_env", "VICI_USER"), pass_env=creds.get("pass_env", "VICI_PASS"),
        verify_tls=bool(server.get("verify_tls", True)), api=data.get("api") or {}, selenium=sel,
        defaults=data.get("defaults") or {}, jobs=data.get("jobs") or [], timezone=data.get("timezone"),
        dashboard=data.get("dashboard") or {}, logins=data.get("logins") or [],
        secrets_file=_rel(p, data.get("secrets_file")), analytics=data.get("analytics") or {},
        mcp=data.get("mcp") or {}, raw=data, path=str(p))


def _rel(cfg_path: Path, value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    v = Path(os.path.expandvars(os.path.expanduser(str(value))))
    return str(v if v.is_absolute() else (cfg_path.parent / v))


def make_backend(cfg: ClientConfig, backend: Optional[str] = None) -> VicidialBackend:
    """Build the configured backend. ``backend`` overrides the config's choice."""
    kind = (backend or cfg.backend).lower()
    if cfg.logins:
        from .logins import LoginManager, RoutedBackend, build_factory, parse_logins
        env = cfg.env()
        specs = parse_logins(cfg.logins, default_user_env=cfg.user_env, default_pass_env=cfg.pass_env)
        by_name = {sp.name: sp for sp in specs}
        for cid, prof in (cfg.raw.get("campaigns") or {}).items():     # campaigns.X.login: <name>
            ln = (prof or {}).get("login")
            if ln:
                if ln not in by_name:
                    raise ConfigError(f"campaigns.{cid}.login: no login named {ln!r} in logins:")
                tgt = by_name[ln]
                for sp in specs:                  # the profile's choice wins over other explicit lists
                    if sp is not tgt and sp.kind == tgt.kind and str(cid) in sp.campaigns:
                        sp.campaigns = [c for c in sp.campaigns if c != str(cid)]
                if str(cid) not in tgt.campaigns:
                    tgt.campaigns = tgt.campaigns + [str(cid)]
        if backend:
            for sp in specs:
                sp.backend = backend
        mgr = LoginManager(specs, build_factory(cfg, env), env=env,
                           idle_seconds=float(cfg.selenium.get("session_idle_seconds", 900)))
        for sp in mgr.admin_specs():
            mgr.credentials(sp)          # fail fast on a missing env var / secret
        return RoutedBackend(mgr)
    user, pw = cfg.credentials()
    if kind in ("api", "auto"):
        from .api import ApiBackend
        api = ApiBackend(cfg.base_url, user, pw, verify_tls=cfg.verify_tls, **cfg.api)
        if kind == "api":
            return api
        try:
            api.version()
            api.campaigns()   # proves the user actually has API rights
            log.info("auto: using API backend for %s", cfg.name)
            return api
        except VicidialError as e:
            log.warning("auto: API unavailable for %s (%s); falling back to Selenium", cfg.name, e)
            api.close()
    from .web import SeleniumBackend
    s = dict(cfg.selenium)
    overrides = s.pop("overrides", None)
    return SeleniumBackend(cfg.base_url, user, pw, profile_overrides=overrides, **s)
