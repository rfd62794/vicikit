"""Per-campaign / per-server VICIdial logins and a routing backend.

VICIdial restricts what a login can touch through its user group's *allowed
campaigns* (and admin-viewable groups). Real installs therefore often hand out
one login per campaign or client. This module lets one config hold several:

    logins:
      - name: main                  # default: every campaign not claimed below
        user_env: ACME_API_USER
        pass_env: ACME_API_PASS
        campaigns: ["*"]
      - name: east
        user_env: ACME_EAST_USER
        pass_env: ACME_EAST_PASS
        campaigns: [EAST1, EAST2]
        user_groups: [EASTTEAM]     # user management for these groups goes through this login
        backend: selenium           # api | selenium | auto (default: the config's backend)
        server: https://dialer2.example.com   # optional: a different server
      - name: east-agent
        kind: agent                 # agent / remote-agent login: resolvable, never used for admin calls
        user_env: ACME_EAST_AGENT
        pass_env: ACME_EAST_AGENT_PASS
        campaigns: [EAST1]

Passwords come from environment variables or a secrets file (``secrets_file:``
in the config, env-style KEY=VALUE, mode 600), never from the YAML.

``RoutedBackend`` is a ``VicidialBackend``: every operation resolves the login
for its target campaign (lists and leads via their campaign, agents via the
campaign they are logged into, users via their user group), runs on that
login's own backend instance (Selenium: its own browser + profile, re-login on
expiry), refuses targets no login covers, and records which login acted.

Verified on VICIdial 2.14-969a (lab): a login whose user group does not allow a
campaign gets "CAMPAIGN DOES NOT EXIST" / "LIST DOES NOT EXIST" for it, but
add_lead and add_dnc_phone are NOT restricted by allowed campaigns. So the
router enforces scope itself before calling the server, for writes too.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from .backend import VicidialBackend
from .errors import ApiError, ConfigError, LoginPermissionError, NotSupported, UiError, VicidialError
from .models import Campaign, Lead

log = logging.getLogger(__name__)

ALL = "*"


@dataclass
class LoginSpec:
    name: str
    user_env: str
    pass_env: str
    campaigns: List[str] = field(default_factory=lambda: [ALL])
    user_groups: List[str] = field(default_factory=list)
    kind: str = "admin"                  # admin (API / admin UI) | agent
    backend: Optional[str] = None        # api | selenium | auto
    server: Optional[str] = None
    ui_fallback: bool = True             # use the admin UI with the same login for ops the API lacks

    def covers(self, campaign: Optional[str]) -> bool:
        return ALL in self.campaigns or (campaign is not None and campaign in self.campaigns)

    def covers_group(self, group: Optional[str]) -> bool:
        return ALL in self.user_groups or (group is not None and group in self.user_groups)


def load_secrets_file(path: Optional[str]) -> Dict[str, str]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        raise ConfigError(f"secrets_file not found: {p}")
    if os.name == "posix" and p.stat().st_mode & 0o077:
        log.warning("secrets_file %s is readable by group/others; chmod 600 it", p)
    out = {}
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            out[k.strip().removeprefix("export ").strip()] = v.strip().strip("'\"")
    return out


def parse_logins(raw: Optional[List[Dict[str, Any]]], *, default_user_env: str, default_pass_env: str) -> List[LoginSpec]:
    if not raw:
        return [LoginSpec(name="default", user_env=default_user_env, pass_env=default_pass_env)]
    specs, names = [], set()
    for i, r in enumerate(raw):
        if not isinstance(r, dict) or not r.get("user_env") or not r.get("pass_env"):
            raise ConfigError(f"logins[{i}]: needs user_env and pass_env (credentials come from env/secrets only)")
        name = str(r.get("name") or f"login{i}")
        if name in names:
            raise ConfigError(f"logins: duplicate name {name}")
        names.add(name)
        kind = str(r.get("kind", "admin"))
        if kind not in ("admin", "agent"):
            raise ConfigError(f"logins[{name}]: kind must be admin or agent")
        camps = r.get("campaigns", [ALL])
        camps = [str(c) for c in (camps if isinstance(camps, list) else [camps])]
        specs.append(LoginSpec(name=name, user_env=str(r["user_env"]), pass_env=str(r["pass_env"]), campaigns=camps,
                               user_groups=[str(g) for g in r.get("user_groups") or []], kind=kind,
                               backend=r.get("backend"), server=r.get("server"),
                               ui_fallback=bool(r.get("ui_fallback", True))))
    return specs


class LoginManager:
    """Resolves the login for a target and owns one backend per login (the session pool)."""

    def __init__(self, specs: List[LoginSpec], factory: Callable[[LoginSpec, str], VicidialBackend], *,
                 env: Optional[Dict[str, str]] = None, idle_seconds: float = 900):
        self.specs = specs
        self.factory = factory
        self.env = env if env is not None else dict(os.environ)
        self.idle_seconds = idle_seconds
        self._pool: Dict[tuple, VicidialBackend] = {}
        self._used: Dict[tuple, float] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------ resolve
    def admin_specs(self) -> List[LoginSpec]:
        return [s for s in self.specs if s.kind == "admin"]

    def get(self, name: str) -> LoginSpec:
        for s in self.specs:
            if s.name == name:
                return s
        raise ConfigError(f"no login named {name}")

    def for_campaign(self, campaign: Optional[str], kind: str = "admin") -> LoginSpec:
        cands = [s for s in self.specs if s.kind == kind]
        exact = [s for s in cands if campaign is not None and campaign in s.campaigns]
        if exact:
            return exact[0]
        wild = [s for s in cands if ALL in s.campaigns]
        if wild:
            return wild[0]
        raise LoginPermissionError(f"no {kind} login is configured for campaign {campaign} "
                                   f"(configured: {', '.join(s.name + '=' + ','.join(s.campaigns) for s in cands)})",
                                   target=str(campaign))

    def for_user_group(self, group: Optional[str]) -> LoginSpec:
        cands = self.admin_specs()
        exact = [s for s in cands if group is not None and group in s.user_groups]
        if exact:
            return exact[0]
        wild = [s for s in cands if ALL in s.user_groups or (not s.user_groups and ALL in s.campaigns)]
        if wild:
            return wild[0]
        raise LoginPermissionError(f"no login is configured to manage user group {group}", target=str(group))

    def default(self) -> LoginSpec:
        return self.for_campaign(None)

    def credentials(self, spec: LoginSpec):
        u, p = self.env.get(spec.user_env), self.env.get(spec.pass_env)
        if not u or not p:
            missing = [n for n, v in ((spec.user_env, u), (spec.pass_env, p)) if not v]
            raise ConfigError(f"login {spec.name}: missing credential(s) {', '.join(missing)} (env or secrets_file)")
        return u, p

    # --------------------------------------------------------------- pool
    def backend(self, spec: LoginSpec, flavor: Optional[str] = None) -> VicidialBackend:
        """One backend per (login, flavor); recycled after ``idle_seconds`` so a stale UI session re-logs in."""
        flavor = flavor or spec.backend or "default"
        key = (spec.name, flavor)
        with self._lock:
            b = self._pool.get(key)
            if b is not None and self.idle_seconds and time.time() - self._used.get(key, 0) > self.idle_seconds:
                log.info("login %s/%s idle > %ss: recycling session", spec.name, flavor, self.idle_seconds)
                self._close(key)
                b = None
            if b is None:
                b = self.factory(spec, flavor)
                self._pool[key] = b
            self._used[key] = time.time()
            return b

    def recycle(self, spec: LoginSpec, flavor: Optional[str] = None):
        with self._lock:
            self._close((spec.name, flavor or spec.backend or "default"))

    def _close(self, key):
        b = self._pool.pop(key, None)
        self._used.pop(key, None)
        if b is not None:
            try:
                b.close()
            except Exception:  # pragma: no cover
                pass

    def open_sessions(self) -> List[tuple]:
        return list(self._pool)

    def close(self):
        with self._lock:
            for key in list(self._pool):
                self._close(key)


_AUTH_HINTS = ("401", "unauthorized", "login", "session", "invalid username/password")


def _scope_error(spec: LoginSpec, e: VicidialError, target: str, op: str) -> Optional[LoginPermissionError]:
    if isinstance(e, ApiError) and (e.is_permission_error or "Invalid Username" in e.message):
        return LoginPermissionError(f"login '{spec.name}' is not permitted to {op} {target}: {e}",
                                    login=spec.name, target=target, operation=op)
    if isinstance(e, ApiError) and ALL not in spec.campaigns and "DOES NOT EXIST" in e.message and target:
        return LoginPermissionError(
            f"login '{spec.name}' cannot see {target} for {op}: VICIdial answered '{e.message}', which is what it "
            f"reports for campaigns outside the login's user-group allowed campaigns ({', '.join(spec.campaigns)})",
            login=spec.name, target=target, operation=op)
    return None


class RoutedBackend(VicidialBackend):
    """A VicidialBackend that sends each operation through the right login."""

    name = "routed"

    def __init__(self, manager: LoginManager):
        self.mgr = manager
        self._list_campaign: Dict[str, str] = {}
        self._local = threading.local()

    # ------------------------------------------------------------ helpers
    @property
    def last_login(self) -> str:
        return getattr(self._local, "login", "")

    def login_for_campaign(self, campaign: Optional[str]) -> str:
        return self.mgr.for_campaign(campaign).name

    def _call(self, spec: LoginSpec, op: str, target: str, fn: Callable[[VicidialBackend], Any]):
        self._local.login = spec.name
        b = self.mgr.backend(spec)
        try:
            try:
                return fn(b)
            except NotSupported:
                if not spec.ui_fallback or (spec.backend or "") == "selenium":
                    raise
                log.info("%s not available on %s for login %s: using the admin UI with the same login",
                         op, b.name, spec.name)
                return fn(self.mgr.backend(spec, "selenium"))
            except UiError as e:
                if any(h in str(e).lower() for h in _AUTH_HINTS):      # expired / broken session: re-login once
                    self.mgr.recycle(spec)
                    if e.repeatable:                # a step that may already have gone through is never run again
                        return fn(self.mgr.backend(spec))
                raise
        except LoginPermissionError:
            raise
        except VicidialError as e:
            err = _scope_error(spec, e, target, op)
            if err:
                raise err from e
            raise

    def _campaign(self, campaign: Optional[str], op: str, fn):
        spec = self.mgr.for_campaign(campaign)
        if campaign and not spec.covers(campaign):     # pragma: no cover - for_campaign guarantees it
            raise LoginPermissionError(f"login {spec.name} does not cover {campaign}")
        return self._call(spec, op, f"campaign {campaign}", fn)

    def campaign_of_list(self, list_id: str) -> str:
        lid = str(list_id)
        if lid in self._list_campaign:
            return self._list_campaign[lid]
        for spec in self.mgr.admin_specs():
            try:
                li = self.mgr.backend(spec).list_info(lid, counts=False)
            except VicidialError:
                continue
            if li and li.campaign_id:
                self._list_campaign[lid] = li.campaign_id
                return li.campaign_id
        raise LoginPermissionError(f"list {lid} is not visible to any configured login", target=f"list {lid}")

    def _list(self, list_id, op: str, fn):
        camp = self.campaign_of_list(list_id)
        spec = self.mgr.for_campaign(camp)
        return self._call(spec, op, f"list {list_id} (campaign {camp})", fn)

    def _default(self, op: str, fn):
        return self._call(self.mgr.default(), op, "", fn) if self._has_default() else \
            self._call(self.mgr.admin_specs()[0], op, "", fn)

    def _has_default(self) -> bool:
        return any(ALL in s.campaigns for s in self.mgr.admin_specs())

    def _union(self, op: str, fn, key) -> list:
        out, seen, errors = [], set(), []
        for spec in self.mgr.admin_specs():
            try:
                rows = self._call(spec, op, "", fn)
            except LoginPermissionError as e:
                errors.append(str(e))
                continue
            for r in rows or []:
                k = key(r)
                if k in seen:
                    continue
                seen.add(k)
                if ALL not in spec.campaigns and getattr(r, "campaign_id", None) and \
                        r.campaign_id not in spec.campaigns:
                    continue        # a scoped login only answers for its own campaigns
                if hasattr(r, "extra") and isinstance(r.extra, dict):
                    r.extra.setdefault("login", spec.name)
                out.append(r)
        if errors and not out:
            raise LoginPermissionError("; ".join(errors))
        return out

    def _agent_campaign(self, agent_user: str) -> Optional[str]:
        for a in self.logged_in_agents():
            if a.user == agent_user:
                return a.campaign_id
        return None

    def _agent(self, agent_user: str, op: str, fn):
        camp = self._agent_campaign(agent_user)
        if camp is None:
            return self._default(op, fn)
        return self._campaign(camp, op, fn)

    # ------------------------------------------------------------- system
    def version(self):
        return self._default("version", lambda b: b.version())

    # -------------------------------------------------------------- leads
    def add_lead(self, lead: Lead, **kw):
        if not lead.list_id:
            raise VicidialError("add_lead: list_id is required to route to the right login")
        return self._list(lead.list_id, "add_lead", lambda b: b.add_lead(lead, **kw))

    def _lead_list(self, lead_id: str) -> str:
        for spec in self.mgr.admin_specs():
            try:
                lead = self.mgr.backend(spec).get_lead(lead_id)
            except VicidialError:
                continue
            if lead and lead.list_id:
                return lead.list_id
        raise LoginPermissionError(f"lead {lead_id} is not visible to any configured login", target=f"lead {lead_id}")

    def update_lead(self, lead_id, fields, **kw):
        return self._list(self._lead_list(lead_id), "update_lead", lambda b: b.update_lead(lead_id, fields, **kw))

    def delete_lead(self, lead_id):
        return self._list(self._lead_list(lead_id), "delete_lead", lambda b: b.delete_lead(lead_id))

    def get_lead(self, lead_id):
        try:
            lid = self._lead_list(lead_id)
        except LoginPermissionError:
            return None
        return self._list(lid, "get_lead", lambda b: b.get_lead(lead_id))

    def search_leads(self, phone_numbers):
        return self._default("search_leads", lambda b: b.search_leads(phone_numbers))

    # -------------------------------------------------------------- lists
    def add_list(self, list_id, list_name, campaign_id, **kw):
        res = self._campaign(campaign_id, "add_list", lambda b: b.add_list(list_id, list_name, campaign_id, **kw))
        self._list_campaign[str(list_id)] = campaign_id
        return res

    def update_list(self, list_id, **kw):
        if kw.get("campaign_id"):          # moving a list: both campaigns must be in scope of the acting login
            src = self.campaign_of_list(list_id)
            spec = self.mgr.for_campaign(src)
            if not spec.covers(kw["campaign_id"]):
                raise LoginPermissionError(f"login {spec.name} may not move list {list_id} to {kw['campaign_id']}",
                                           login=spec.name, target=f"list {list_id}")
            self._list_campaign.pop(str(list_id), None)
        return self._list(list_id, "update_list", lambda b: b.update_list(list_id, **kw))

    def delete_list(self, list_id, **kw):
        res = self._list(list_id, "delete_list", lambda b: b.delete_list(list_id, **kw))
        self._list_campaign.pop(str(list_id), None)
        return res

    def list_info(self, list_id, *, counts=True):
        try:
            return self._list(list_id, "list_info", lambda b: b.list_info(list_id, counts=counts))
        except LoginPermissionError:
            return None

    def list_ids(self):
        ids: List[str] = []
        for spec in self.mgr.admin_specs():
            try:
                for x in self._call(spec, "list_ids", "", lambda b: b.list_ids()):
                    if x not in ids:
                        ids.append(x)
            except (NotSupported, LoginPermissionError):
                continue
        if not ids:
            raise NotSupported(self.name, "list_ids")
        return ids

    # ---------------------------------------------------------- campaigns
    def campaigns(self, campaign_id=None) -> List[Campaign]:
        if campaign_id:
            rows = self._campaign(campaign_id, "campaigns", lambda b: b.campaigns(campaign_id))
        else:
            rows = self._union("campaigns", lambda b: b.campaigns(), key=lambda c: c.campaign_id)
        for c in rows:
            try:
                c.extra["login"] = self.login_for_campaign(c.campaign_id)
            except LoginPermissionError:
                c.extra["login"] = ""
        return rows

    def update_campaign(self, campaign_id, **fields):
        return self._campaign(campaign_id, "update_campaign", lambda b: b.update_campaign(campaign_id, **fields))

    def hopper(self, campaign_id):
        return self._campaign(campaign_id, "hopper", lambda b: b.hopper(campaign_id))

    # ------------------------------------------------------------- agents
    def logged_in_agents(self, campaigns=None):
        rows = self._union("logged_in_agents", lambda b: b.logged_in_agents(campaigns),
                           key=lambda a: (a.user, a.campaign_id))
        return rows

    def agent_status(self, agent_user):
        return self._agent(agent_user, "agent_status", lambda b: b.agent_status(agent_user))

    def pause_agent(self, agent_user):
        return self._agent(agent_user, "pause_agent", lambda b: b.pause_agent(agent_user))

    def resume_agent(self, agent_user):
        return self._agent(agent_user, "resume_agent", lambda b: b.resume_agent(agent_user))

    def logout_agent(self, agent_user):
        return self._agent(agent_user, "logout_agent", lambda b: b.logout_agent(agent_user))

    def set_pause_code(self, agent_user, code):
        return self._agent(agent_user, "set_pause_code", lambda b: b.set_pause_code(agent_user, code))

    def dispo_agent(self, agent_user, status):
        return self._agent(agent_user, "dispo_agent", lambda b: b.dispo_agent(agent_user, status))

    def hangup_agent(self, agent_user):
        return self._agent(agent_user, "hangup_agent", lambda b: b.hangup_agent(agent_user))

    def external_dial(self, agent_user, phone_number, **kw):
        return self._agent(agent_user, "external_dial", lambda b: b.external_dial(agent_user, phone_number, **kw))

    # ----------------------------------------------------------- reports
    def recordings(self, **kw):
        return self._default("recordings", lambda b: b.recordings(**kw))

    def call_log(self, phone_number):
        return self._default("call_log", lambda b: b.call_log(phone_number))

    # ---------------------------------------------------------------- DNC
    def add_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL"):
        camp = None if campaign_id == "SYSTEM_INTERNAL" else campaign_id
        return self._campaign(camp, "add_dnc", lambda b: b.add_dnc(phone_number, campaign_id))

    def delete_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL"):
        camp = None if campaign_id == "SYSTEM_INTERNAL" else campaign_id
        return self._campaign(camp, "delete_dnc", lambda b: b.delete_dnc(phone_number, campaign_id))

    # ------------------------------------------------ users & user groups
    def users(self):
        return self._union("users", lambda b: b.users(), key=lambda u: u.user)

    def _user_group_of(self, user: str) -> Optional[str]:
        for u in self.users():
            if u.user == user:
                return u.user_group
        return None

    def _group(self, group: Optional[str], op: str, fn):
        spec = self.mgr.for_user_group(group)
        return self._call(spec, op, f"user group {group}", fn)

    def get_user(self, user):
        return self._group(self._user_group_of(user), "get_user", lambda b: b.get_user(user))

    def add_user(self, user, password, full_name, user_level, user_group, **fields):
        return self._group(user_group, "add_user",
                           lambda b: b.add_user(user, password, full_name, user_level, user_group, **fields))

    def update_user(self, user, **fields):
        cur = self._user_group_of(user)
        if fields.get("user_group") and fields["user_group"] != cur:
            spec = self.mgr.for_user_group(cur)
            if not spec.covers_group(fields["user_group"]) and not (not spec.user_groups and ALL in spec.campaigns):
                raise LoginPermissionError(f"login {spec.name} may not move {user} to group {fields['user_group']}",
                                           login=spec.name, target=user)
        return self._group(cur, "update_user", lambda b: b.update_user(user, **fields))

    def delete_user(self, user):
        return self._group(self._user_group_of(user), "delete_user", lambda b: b.delete_user(user))

    def copy_user(self, user, source_user, full_name, password):
        return self._group(self._user_group_of(source_user), "copy_user",
                           lambda b: b.copy_user(user, source_user, full_name, password))

    def user_groups(self):
        return self._union("user_groups", lambda b: b.user_groups(), key=lambda g: g.user_group)

    def get_user_group(self, group):
        return self._group(group, "get_user_group", lambda b: b.get_user_group(group))

    def add_user_group(self, group, group_name, allowed_campaigns=()):
        return self._group(group, "add_user_group", lambda b: b.add_user_group(group, group_name, allowed_campaigns))

    def update_user_group(self, group, **kw):
        return self._group(group, "update_user_group", lambda b: b.update_user_group(group, **kw))

    def delete_user_group(self, group):
        return self._group(group, "delete_user_group", lambda b: b.delete_user_group(group))

    # ---------------------------------------------------------- lifecycle
    def _http_credentials(self):
        return self.mgr.credentials(self.mgr.default())

    def close(self):
        self.mgr.close()


def build_factory(cfg, env: Dict[str, str]):
    """Backend factory for a ClientConfig (used by config.make_backend)."""
    def factory(spec: LoginSpec, flavor: str) -> VicidialBackend:
        user, pw = LoginManager([spec], lambda *a: None, env=env).credentials(spec)
        base = spec.server or cfg.base_url
        kind = (flavor if flavor != "default" else (spec.backend or cfg.backend)).lower()
        if kind in ("api", "auto"):
            from .api import ApiBackend
            api = ApiBackend(base, user, pw, verify_tls=cfg.verify_tls, **cfg.api)
            if kind == "api":
                return api
            try:
                api.version()
                api.campaigns()
                return api
            except VicidialError as e:
                log.warning("auto: API unavailable for login %s (%s); using Selenium", spec.name, e)
                api.close()
        from .web import SeleniumBackend
        s = dict(cfg.selenium)
        s.pop("session_idle_seconds", None)
        overrides = s.pop("overrides", None)
        s["artifacts_dir"] = str(Path(s.get("artifacts_dir", "artifacts")) / spec.name)   # per-login artifacts
        return SeleniumBackend(base, user, pw, profile_overrides=overrides, **s)
    return factory
