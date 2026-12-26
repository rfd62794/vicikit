"""AdminService: the single way any front end (web console, CLI, job runner,
MCP server) reads from or changes the dialer.

Reads and writes go through the ``VicidialBackend`` core (which may be a
``RoutedBackend`` choosing a VICIdial login per campaign) and the core
``JobRunner``. Every change is a :class:`Plan`: built for an :class:`Actor`,
checked against RBAC scope and the YAML guardrails, shown as a diff, applied
only on explicit confirmation, re-checked at apply time, and audited (actor,
front end, VICIdial login used, before/after, result). Backend calls are
serialized (the Selenium backend drives one browser) and reads are cached.
"""
from __future__ import annotations

import hmac
import logging
import secrets
import string
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..backend import _fmt_level
from ..errors import NotSupported, VicidialError
from ..models import AgentStatus, Campaign, ListInfo, UserGroup, VUser
from .actor import Actor
from .audit import AuditLog
from .guardrails import ADMIN_LEVEL, GuardrailViolation, check_plan, check_scope

log = logging.getLogger(__name__)


@dataclass
class Snapshot:
    ts: float
    campaigns: List[Campaign] = field(default_factory=list)
    hopper: Dict[str, Optional[int]] = field(default_factory=dict)
    lists: List[ListInfo] = field(default_factory=list)
    agents: List[AgentStatus] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    backend: str = ""
    drop_pct: Dict[str, Optional[float]] = field(default_factory=dict)   # recent drop rate per campaign (analytics)

    def campaign(self, cid: str) -> Optional[Campaign]:
        return next((c for c in self.campaigns if c.campaign_id == cid), None)

    def list(self, lid: str) -> Optional[ListInfo]:
        return next((l for l in self.lists if l.list_id == lid), None)

    def lists_for(self, cid: str) -> List[ListInfo]:
        return [l for l in self.lists if l.campaign_id == cid]

    def agent_counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for a in self.agents:
            out[a.status or "?"] = out.get(a.status or "?", 0) + 1
        return out

    def scoped(self, actor: Optional[Actor]) -> "Snapshot":
        """A copy holding only what ``actor`` may see (campaign scope)."""
        if actor is None or "*" in actor.campaigns:
            return self
        ok = actor.can_campaign
        return Snapshot(ts=self.ts, campaigns=[c for c in self.campaigns if ok(c.campaign_id)],
                        hopper={k: v for k, v in self.hopper.items() if ok(k)},
                        lists=[l for l in self.lists if ok(l.campaign_id)],
                        agents=[a for a in self.agents if ok(a.campaign_id)], errors=self.errors,
                        backend=self.backend, drop_pct={k: v for k, v in self.drop_pct.items() if ok(k)})


@dataclass
class Change:
    kind: str            # campaign | list | job | user | group | dnc
    target: str
    field: str
    before: Any
    after: Any
    label: str = ""

    def key(self):
        return (self.kind, self.target, self.field)


@dataclass
class Plan:
    id: str
    user: str
    source: str          # settings | strategy | jobs | users | groups | balancer | dnc | mcp ...
    changes: List[Change]
    created: float = field(default_factory=time.time)
    note: str = ""
    status: str = "pending"      # pending | applied | cancelled | failed
    results: List[Dict[str, Any]] = field(default_factory=list)
    actor: Optional[Actor] = None
    confirm_token: str = ""      # for two-step (MCP / CLI) confirmation
    typed_confirm: str = ""      # destructive plans: the exact phrase the confirmer must type
    secrets: Dict[str, str] = field(default_factory=dict)   # temp passwords: shown once, never audited
    explain: List[str] = field(default_factory=list)        # why (balancer recommendations)

    def to_dict(self, include_secrets: bool = False) -> Dict[str, Any]:
        d = {"plan_id": self.id, "source": self.source, "status": self.status, "note": self.note,
             "changes": [{"kind": c.kind, "target": c.target, "field": c.field, "before": c.before,
                          "after": c.after, "label": c.label} for c in self.changes],
             "results": self.results, "explain": self.explain, "typed_confirm": self.typed_confirm}
        if include_secrets and self.secrets:
            d["temporary_passwords"] = dict(self.secrets)
        return d


def campaign_value(c: Optional[Campaign], fld: str):
    if c is None:
        return None
    return {"active": c.active, "dial_method": c.dial_method,
            "auto_dial_level": None if c.dial_level is None else float(c.dial_level),
            "hopper_level": c.hopper_level, "list_order": c.lead_order}.get(fld)


def same(a, b) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, (list, tuple)) or isinstance(b, (list, tuple)):
        return sorted(map(str, a or [])) == sorted(map(str, b or []))
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return str(a) == str(b)


def temp_password(n: int = 12) -> str:
    """VICIdial passwords: 1-20 chars; letters+digits avoid every escaping quirk."""
    alphabet = string.ascii_letters + string.digits
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(n))
        if any(c.isdigit() for c in pw) and any(c.isalpha() for c in pw):
            return pw


def acting_login(backend) -> str:
    """Which VICIdial login performed the last call (for the audit log)."""
    name = getattr(backend, "last_login", "")
    if name:
        return name
    user = getattr(backend, "user", None) or getattr(getattr(backend, "session", None), "user", None)
    return f"{getattr(backend, 'name', '')}:{user}" if user else getattr(backend, "name", "")


class AdminService:
    PLAN_TTL = 15 * 60
    USERS_TTL = 30

    def __init__(self, backend, settings, *, runner=None, audit: AuditLog, list_ids: Optional[List[str]] = None,
                 analytics=None, models=None, balancer: Optional[Dict] = None):
        self.backend = backend
        self.settings = settings
        self.runner = runner
        self.audit = audit
        self.analytics = analytics          # analytics.AnalyticsStore (optional)
        self.models = models                # analytics.ModelRegistry (optional)
        self.balancer_cfg = balancer or {}
        from .profiles import Profiles
        self.profiles = Profiles()            # per-campaign rules (campaigns: in the client YAML)
        self.list_types = None              # analytics.reports.ListTypes (from analytics.list_types/_rules)
        self.views = None                   # analytics.reports.SavedViews
        self.dnc_source = None              # callable -> read-only DbSource (bulk scrub)
        self.dnc_lookup = None              # callable(phones, campaign) -> {"system": [...], "campaign": [...]} (read-only DB)
        self._list_ids = list(list_ids or [])
        self._lock = threading.RLock()
        self._cache: Optional[Snapshot] = None
        self._users: Optional[tuple] = None
        self._groups: Optional[tuple] = None
        self._plans: Dict[str, Plan] = {}

    # ------------------------------------------------------------- reads
    def list_ids(self) -> List[str]:
        if self._list_ids:
            return self._list_ids
        try:
            with self._lock:
                return self.backend.list_ids()
        except NotSupported:
            return []

    def snapshot(self, force: bool = False, actor: Optional[Actor] = None) -> Snapshot:
        with self._lock:
            if not force and self._cache and time.time() - self._cache.ts < self.settings.cache_seconds:
                return self._cache.scoped(actor)
            snap = Snapshot(ts=time.time(), backend=getattr(self.backend, "name", ""))
            try:
                snap.campaigns = self.backend.campaigns()
            except VicidialError as e:
                snap.errors.append(f"campaigns: {e}")
            for c in snap.campaigns:
                try:
                    snap.hopper[c.campaign_id] = self.backend.hopper_count(c.campaign_id)
                except VicidialError as e:
                    snap.hopper[c.campaign_id] = None
                    snap.errors.append(f"hopper {c.campaign_id}: {e}")
            for lid in self.list_ids():
                try:
                    li = self.backend.list_info(lid, counts=True)
                    if li:
                        snap.lists.append(li)
                except VicidialError as e:
                    snap.errors.append(f"list {lid}: {e}")
            try:
                snap.agents = self.backend.logged_in_agents()
            except NotSupported:
                pass
            except VicidialError as e:
                snap.errors.append(f"agents: {e}")
            if self.analytics is not None:
                days = int(self.settings.guardrails.get("drop_window_days", 30))
                for c in snap.campaigns:
                    try:
                        snap.drop_pct[c.campaign_id] = self.analytics.campaign_drop_pct(c.campaign_id, days=days)
                    except Exception as e:  # analytics must never break the live view
                        log.debug("drop rate for %s unavailable: %s", c.campaign_id, e)
            self._cache = snap
            return snap.scoped(actor)

    def invalidate(self):
        self._cache = None
        self._users = None
        self._groups = None

    def users(self, actor: Optional[Actor] = None, force: bool = False) -> List[VUser]:
        with self._lock:
            if force or not self._users or time.time() - self._users[0] > self.USERS_TTL:
                self._users = (time.time(), self.backend.users())
            rows = self._users[1]
        return [u for u in rows if actor is None or actor.can_group(u.user_group)]

    def user_groups(self, actor: Optional[Actor] = None, force: bool = False) -> List[UserGroup]:
        with self._lock:
            if force or not self._groups or time.time() - self._groups[0] > self.USERS_TTL:
                try:
                    groups = self.backend.user_groups()
                except NotSupported:
                    # API-only: derive the team list from users_list (allowed campaigns unknown)
                    seen: Dict[str, UserGroup] = {}
                    for u in self.users(force=force):
                        g = seen.setdefault(u.user_group, UserGroup(user_group=u.user_group, users=0,
                                                                    extra={"derived": "1"}))
                        g.users = (g.users or 0) + 1
                    groups = list(seen.values())
                self._groups = (time.time(), groups)
            rows = self._groups[1]
        return [g for g in rows if actor is None or actor.can_group(g.user_group)]

    # ------------------------------------------------------------- plans
    def make_plan(self, user, source: str, desired: List[Change], note: str = "", *,
                  explain: Optional[List[str]] = None) -> Plan:
        """Keep only real differences, check scope + guardrails, store for confirmation.

        ``user`` is an :class:`Actor` (or a plain name for backwards compatibility: full-scope admin)."""
        actor = user if isinstance(user, Actor) else Actor(name=str(user), role="admin")
        snap = self.snapshot(force=True)
        changes = [c for c in desired if not same(c.before, c.after) or c.field in
                   ("run", "create", "copy", "delete", "reset_password", "add")]
        plan = Plan(id=secrets.token_urlsafe(12), user=actor.name, source=source, changes=changes, note=note,
                    actor=actor, confirm_token=secrets.token_urlsafe(16), explain=list(explain or []))
        self._check(plan, snap)
        deletes = [c.target for c in changes if c.field == "delete"]
        if deletes:
            plan.typed_confirm = f"DELETE {len(deletes)}"
        self._expire()
        self._plans[plan.id] = plan
        return plan

    def _check(self, plan: Plan, snap: Snapshot):
        needs_users = any(c.kind in ("user", "group") for c in plan.changes)
        users = None
        if needs_users:
            try:
                users = self.users(force=True)
            except VicidialError as e:
                raise GuardrailViolation([f"cannot read users to check this change: {e}"])
        problems = check_scope(plan, plan.actor, snap, {u.user: u for u in users or []})
        try:
            check_plan(plan, self.settings.guardrails, snap, users=users, profiles=self.profiles)
        except GuardrailViolation as e:
            problems += e.problems
        if problems:
            raise GuardrailViolation(problems)

    def get_plan(self, plan_id: str, user) -> Optional[Plan]:
        name = user.name if isinstance(user, Actor) else user
        self._expire()
        p = self._plans.get(plan_id)
        return p if p and p.user == name else None

    def check_token(self, plan: Plan, token: str) -> bool:
        return bool(token) and hmac.compare_digest(plan.confirm_token, token)

    def cancel(self, plan: Plan):
        plan.status = "cancelled"
        self._plans.pop(plan.id, None)

    def _expire(self):
        now = time.time()
        for k in [k for k, p in self._plans.items() if now - p.created > self.PLAN_TTL or p.status != "pending"]:
            self._plans.pop(k, None)

    def current_value(self, snap: Snapshot, ch: Change, users=None):
        if ch.kind == "campaign":
            return campaign_value(snap.campaign(ch.target), ch.field)
        if ch.kind == "list":
            li = snap.list(ch.target)
            return li.active if li else None
        if ch.kind == "job" and self.runner:
            j = self.runner.get(ch.target)
            return {"enabled": j.enabled, "dry_run": j.dry_run}.get(ch.field, ch.before)
        if ch.kind == "user" and users is not None and ch.field in ("full_name", "user_level", "user_group", "active"):
            u = next((u for u in users if u.user == ch.target), None)
            return getattr(u, ch.field, None) if u else None
        return ch.before

    def apply(self, plan: Plan, *, user=None, role: str = "", ip: str = "", typed_confirm: str = "") -> Plan:
        """Re-validate against fresh state, apply, audit each change."""
        actor = plan.actor or Actor(name=str(user or plan.user), role=role or "admin")
        if ip:
            actor.ip = ip
        if plan.status != "pending":
            raise GuardrailViolation([f"plan already {plan.status}"])
        if plan.typed_confirm and typed_confirm.strip() != plan.typed_confirm:
            raise GuardrailViolation([f"this plan deletes something: type '{plan.typed_confirm}' to confirm"])
        with self._lock:
            snap = self.snapshot(force=True)
            users = self.users(force=True) if any(c.kind == "user" for c in plan.changes) else None
            stale = [f"{c.kind} {c.target} {c.field}: was {c.before!r} at preview, now "
                     f"{self.current_value(snap, c, users)!r}"
                     for c in plan.changes
                     if c.before is not None and c.field not in ("run", "create", "copy", "delete", "reset_password",
                                                                 "add", "allowed_campaigns", "group_name")
                     and not same(self.current_value(snap, c, users), c.before)]
            if stale:
                plan.status = "failed"
                self._plans.pop(plan.id, None)
                raise GuardrailViolation(["the dialer changed since the preview; re-open the page"] + stale)
            self._check(plan, snap)
            results: Dict[int, Dict[str, Any]] = {}
            idx = {id(c): i for i, c in enumerate(plan.changes)}
            # groups first (a new user may need a new team), then users, campaigns, lists, jobs, DNC
            for c in [c for c in plan.changes if c.kind == "group"]:
                results[idx[id(c)]] = self._do(lambda c=c: self._group_change(c))
            by_user: Dict[str, List[Change]] = {}
            for c in plan.changes:
                if c.kind == "user":
                    by_user.setdefault(c.target, []).append(c)
            for uid, chs in by_user.items():
                for i, r in self._user_changes(plan, uid, chs).items():
                    results[idx[id(chs[i])]] = r
            by_camp: Dict[str, List[Change]] = {}
            for c in plan.changes:
                if c.kind == "campaign":
                    by_camp.setdefault(c.target, []).append(c)
            for cid, chs in by_camp.items():
                fields = {c.field: (_fmt_level(float(c.after)) if c.field == "auto_dial_level" else str(c.after))
                          for c in chs}
                r = self._do(lambda cid=cid, fields=fields: self.backend.update_campaign(cid, **fields))
                for c in chs:
                    results[idx[id(c)]] = dict(r)
            for c in sorted([c for c in plan.changes if c.kind == "list"], key=lambda c: c.after != "Y"):
                results[idx[id(c)]] = self._do(lambda c=c: self.backend.set_list_active(c.target, c.after == "Y"))
            for c in [c for c in plan.changes if c.kind == "job"]:
                results[idx[id(c)]] = self._do(lambda c=c: self._job_change(c))
            for c in [c for c in plan.changes if c.kind == "dnc"]:
                results[idx[id(c)]] = self._do(lambda c=c: self.backend.add_dnc(c.target, c.after))
            self.invalidate()
            after = self.snapshot(force=True)
            after_users = self.users(force=True) if users is not None else None
            ordered = []
            for i, c in enumerate(plan.changes):
                r = results.get(i, {"ok": False, "error": "not applied"})
                if "after_actual" not in r:
                    r["after_actual"] = self.current_value(after, c, after_users)
                ordered.append(r)
                self.audit.write(action="change", user=actor.name, role=actor.role, actor_kind=actor.kind, ip=actor.ip,
                                 plan_id=plan.id, source=plan.source, kind=c.kind, target=c.target, field=c.field,
                                 before=_audit_safe(c, c.before), after_requested=_audit_safe(c, c.after),
                                 after_actual=_audit_safe(c, r["after_actual"]), ok=r["ok"],
                                 error=r.get("error", ""), login=r.get("login", ""), backend=after.backend,
                                 note=plan.note)
            plan.results = ordered
            plan.status = "applied" if all(r["ok"] for r in ordered) else "failed"
            self._plans.pop(plan.id, None)
            return plan

    def _do(self, fn) -> Dict[str, Any]:
        try:
            res = fn()
            ok = getattr(res, "ok", True) is not False
            out: Dict[str, Any] = {"ok": ok, "login": acting_login(self.backend)}
            if isinstance(res, dict):
                out["message"] = res.get("message", "")
                if res.get("after_actual") is not None:
                    out["after_actual"] = res["after_actual"]
            else:
                out["message"] = getattr(res, "message", "")
            return out
        except (VicidialError, ValueError) as e:
            log.warning("change failed: %s", e)
            return {"ok": False, "error": f"{e.__class__.__name__}: {e}", "login": acting_login(self.backend)}

    def _user_changes(self, plan: Plan, uid: str, chs: List[Change]) -> Dict[int, Dict[str, Any]]:
        out: Dict[int, Dict[str, Any]] = {}
        simple: Dict[str, Any] = {}
        simple_idx: List[int] = []
        for i, c in enumerate(chs):
            if c.field == "create":
                a = dict(c.after)
                pw = a.pop("password", None) or temp_password()
                plan.secrets[uid] = pw
                extra = {k: v for k, v in a.items() if k in ("phone_login", "phone_pass", "email") and v}
                out[i] = self._do(lambda a=a, pw=pw, extra=extra: self.backend.add_user(
                    uid, pw, a["full_name"], int(a["user_level"]), a["user_group"], **extra))
                out[i]["after_actual"] = "created"
            elif c.field == "copy":
                pw = temp_password()
                plan.secrets[uid] = pw
                out[i] = self._do(lambda c=c, pw=pw: self.backend.copy_user(uid, c.after["source_user"],
                                                                            c.after["full_name"], pw))
                out[i]["after_actual"] = "created"
            elif c.field == "reset_password":
                pw = temp_password()
                plan.secrets[uid] = pw
                out[i] = self._do(lambda pw=pw: self.backend.update_user(uid, **{"pass": pw}))
                out[i]["after_actual"] = "temporary password set"
            elif c.field == "delete":
                out[i] = self._do(lambda: self.backend.delete_user(uid))
                out[i]["after_actual"] = "deleted" if out[i]["ok"] else "still present"
            else:
                simple[c.field] = c.after
                simple_idx.append(i)
        if simple:
            r = self._do(lambda: self.backend.update_user(uid, **{k: str(v) for k, v in simple.items()}))
            for i in simple_idx:
                out[i] = dict(r)
        return out

    def _group_change(self, c: Change):
        if c.field == "create":
            return self.backend.add_user_group(c.target, c.after.get("group_name") or c.target,
                                               c.after.get("allowed_campaigns") or [])
        if c.field == "group_name":
            return self.backend.update_user_group(c.target, group_name=c.after)
        if c.field == "allowed_campaigns":
            return self.backend.update_user_group(c.target, allowed_campaigns=list(c.after))
        if c.field == "delete":
            return self.backend.delete_user_group(c.target)
        raise ValueError(f"unknown group change {c.field}")

    def _job_change(self, c: Change):
        if not self.runner:
            raise ValueError("no job runner configured")
        if c.field == "run":
            sj = self.runner.get(c.target)
            r = self.runner.run_job(sj, dry_run=(c.after == "dry-run"), trigger="dashboard")
            return {"message": r.summary, "after_actual": f"{'ok' if r.ok else 'FAILED'}: {r.summary}"}
        flags = self.runner.set_override(c.target, **{c.field: bool(c.after)})
        return {"message": f"{c.field}={flags[c.field]}", "after_actual": flags[c.field]}

    # ------------------------------------------------------ change builders
    # Shared by the web console, CLI and MCP tools so all three build identical plans.
    def campaign_changes(self, snap: Snapshot, campaign_id: str, fields: Dict[str, Any]) -> List[Change]:
        c = snap.campaign(campaign_id)
        if c is None:
            raise GuardrailViolation([f"unknown campaign {campaign_id}"])
        out = []
        for fld, v in fields.items():
            if v in (None, ""):
                continue
            if fld == "auto_dial_level":
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    pass
            out.append(Change("campaign", campaign_id, fld, campaign_value(c, fld), v,
                              label=f"{campaign_id} · {fld.replace('_', ' ')}"))
        return out

    def list_change(self, snap: Snapshot, list_id: str, active: str) -> Change:
        li = snap.list(list_id)
        if li is None:
            raise GuardrailViolation([f"unknown list {list_id}"])
        return Change("list", list_id, "active", li.active, active, label=f"list {list_id} ({li.list_name}) · active")

    def user_changes(self, user: str, fields: Dict[str, Any]) -> List[Change]:
        cur = next((u for u in self.users(force=True) if u.user == user), None)
        if cur is None:
            raise GuardrailViolation([f"unknown user {user}"])
        out = []
        for fld in ("full_name", "user_level", "user_group", "active", "phone_login"):
            if fields.get(fld) not in (None, ""):
                before = getattr(cur, fld, None)
                after = int(fields[fld]) if fld == "user_level" else fields[fld]
                out.append(Change("user", user, fld, before, after, label=f"user {user} · {fld.replace('_', ' ')}"))
        if fields.get("reset_password"):
            out.append(Change("user", user, "reset_password", "(hidden)", "new temporary password",
                              label=f"user {user} · reset password"))
        return out

    def new_user_change(self, user: str, full_name: str, user_level, user_group: str, phone_login: str = "",
                        password: Optional[str] = None) -> Change:
        after = {"full_name": full_name, "user_level": int(user_level), "user_group": user_group}
        if phone_login:
            after["phone_login"] = phone_login
        if password:
            after["password"] = password
        return Change("user", user, "create", None, after,
                      label=f"add user {user} ({full_name}, level {user_level}, team {user_group})")

    def copy_user_change(self, user: str, source_user: str, full_name: str) -> Change:
        return Change("user", user, "copy", None, {"source_user": source_user, "full_name": full_name},
                      label=f"add user {user} ({full_name}) as a copy of {source_user}")

    def delete_user_change(self, user: str) -> Change:
        cur = next((u for u in self.users(force=True) if u.user == user), None)
        if cur is None:
            raise GuardrailViolation([f"unknown user {user}"])
        return Change("user", user, "delete", f"{cur.full_name} ({cur.user_group})", "deleted",
                      label=f"DELETE user {user} ({cur.full_name}) - permanent; deactivating keeps history")

    def bulk_user_changes(self, rows: List[Dict[str, str]]) -> List[Change]:
        """CSV rows: user, full_name, user_level, user_group[, phone_login][, copy_from]."""
        out, seen = [], set()
        for i, r in enumerate(rows, 1):
            r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
            u = r.get("user") or r.get("user_id")
            if not u:
                raise GuardrailViolation([f"row {i}: missing user"])
            if u in seen:
                raise GuardrailViolation([f"row {i}: user {u} appears twice"])
            seen.add(u)
            if r.get("copy_from"):
                out.append(self.copy_user_change(u, r["copy_from"], r.get("full_name") or u))
            else:
                out.append(self.new_user_change(u, r.get("full_name", ""), r.get("user_level") or 1,
                                                r.get("user_group", ""), r.get("phone_login", "")))
        return out

    def group_changes(self, group: str, *, group_name: Optional[str] = None,
                      allowed_campaigns: Optional[List[str]] = None) -> List[Change]:
        cur = next((g for g in self.user_groups(force=True) if g.user_group == group), None)
        if cur is None:
            raise GuardrailViolation([f"unknown user group {group}"])
        out = []
        if group_name not in (None, "") and group_name != cur.group_name:
            out.append(Change("group", group, "group_name", cur.group_name, group_name, label=f"team {group} · name"))
        if allowed_campaigns is not None:
            before = sorted(cur.allowed_campaigns or [])
            after = sorted({str(c).strip() for c in allowed_campaigns if str(c).strip()})
            if before != after:
                out.append(Change("group", group, "allowed_campaigns", before, after,
                                  label=f"team {group} · allowed campaigns"))
        return out

    def new_group_change(self, group: str, group_name: str, allowed_campaigns: List[str]) -> Change:
        if any(g.user_group == group for g in self.user_groups(force=True)):
            raise GuardrailViolation([f"user group {group} already exists"])
        return Change("group", group, "create", None,
                      {"group_name": group_name or group, "allowed_campaigns": sorted(allowed_campaigns)},
                      label=f"add team {group} ({group_name or group})")

    def delete_group_change(self, group: str) -> Change:
        cur = next((g for g in self.user_groups(force=True) if g.user_group == group), None)
        if cur is None:
            raise GuardrailViolation([f"unknown user group {group}"])
        members = [u.user for u in self.users(force=True) if u.user_group == group]
        if members:
            raise GuardrailViolation([f"team {group} still has {len(members)} user(s) ({', '.join(members[:5])}"
                                      f"{'...' if len(members) > 5 else ''}); move them first"])
        return Change("group", group, "delete", cur.group_name, "deleted", label=f"DELETE team {group}")

    def move_user_changes(self, users: List[str], group: str) -> List[Change]:
        known = {u.user: u for u in self.users(force=True)}
        out = []
        for u in users:
            if u not in known:
                raise GuardrailViolation([f"unknown user {u}"])
            if known[u].user_group != group:
                out.append(Change("user", u, "user_group", known[u].user_group, group,
                                  label=f"move {u} ({known[u].full_name}) to team {group}"))
        return out

    def explain_changes(self, plan: Plan) -> List[str]:
        return plan.explain

    # ------------------------------------------------------------------ DNC
    @staticmethod
    def normalize_phone(p: str) -> str:
        digits = "".join(ch for ch in str(p) if ch.isdigit())
        if len(digits) == 11 and digits.startswith("1"):
            digits = digits[1:]
        return digits

    def dnc_scrub(self, actor: Optional[Actor], phones: List[str], campaign_id: str = "SYSTEM_INTERNAL") -> Dict[str, Any]:
        """Validate numbers and (with a read-only DB) check them against the system / campaign DNC lists."""
        if actor is not None and campaign_id != "SYSTEM_INTERNAL" and not actor.can_campaign(campaign_id):
            raise GuardrailViolation([f"campaign {campaign_id} is outside {actor.name}'s scope"])
        norm, invalid, seen, dupes = [], [], set(), []
        for p in phones:
            n = self.normalize_phone(p)
            if len(n) != 10:
                invalid.append(str(p))
            elif n in seen:
                dupes.append(n)
            else:
                seen.add(n)
                norm.append(n)
        out: Dict[str, Any] = {"checked": len(norm), "invalid": invalid, "duplicates": dupes, "campaign_id": campaign_id}
        if self.dnc_lookup is None:
            out.update(dnc_checked=False, clean=norm,
                       note="no read-only DB configured (analytics.db) - numbers were validated but not checked "
                            "against the VICIdial DNC tables")
            return out
        hit = self.dnc_lookup(norm, campaign_id)
        on = set(hit.get("system", [])) | set(hit.get("campaign", []))
        out.update(dnc_checked=True, on_system_dnc=hit.get("system", []), on_campaign_dnc=hit.get("campaign", []),
                   clean=[n for n in norm if n not in on])
        return out

    def dnc_changes(self, phones: List[str], campaign_id: str = "SYSTEM_INTERNAL") -> List[Change]:
        out = []
        for p in phones:
            n = self.normalize_phone(p) or str(p)
            out.append(Change("dnc", n, "add", None, campaign_id, label=f"add {n} to DNC list {campaign_id}"))
        return out

    # ------------------------------------------------------------ analytics
    def _need_analytics(self):
        if self.analytics is None:
            raise VicidialError("analytics store not configured (analytics: in the client YAML)")
        return self.analytics

    def analytics_query(self, actor: Optional[Actor], kind: str, **kw) -> Any:
        """Scoped analytics: the actor only ever sees its campaigns and teams."""
        from ..analytics import queries as q
        store = self._need_analytics()
        days = int(kw.pop("days", None) or 28)
        if not (kw.get("since") and kw.get("until")):
            f, l = q.default_range(store, days)
            kw["since"], kw["until"] = kw.get("since") or f, kw.get("until") or l
        camps = kw.pop("campaigns", None)
        if actor is not None and "*" not in actor.campaigns:
            camps = [c for c in (camps or actor.campaigns) if actor.can_campaign(c)] or ["__none__"]
        groups = kw.pop("groups", None)
        if actor is not None and "*" not in actor.user_groups:
            groups = [g for g in (groups or actor.user_groups) if actor.can_group(g)] or ["__none__"]
        fns = {"lists": q.list_performance, "campaigns": q.campaign_performance, "agents": q.agent_performance,
               "teams": q.team_performance, "leaderboard": q.leaderboard, "slice": q.slice_by, "heatmap": q.heatmap,
               "trend": q.trend, "agent_trend": q.agent_trend}
        if kind not in fns:
            raise ValueError(f"unknown analytics query {kind!r} (one of {', '.join(fns)})")
        if kind in ("agents", "teams", "leaderboard", "agent_trend") or (kind == "slice" and kw.get("level") == "agent"):
            kw["groups"] = groups
        return fns[kind](store, campaigns=camps, **kw)

    def bulk_scrub(self, actor: Optional[Actor], leads_path: str, *, phone_column: str = "phone_number",
                   blacklists: Optional[List[str]] = None, vicidial_dnc: bool = False,
                   campaign_id: Optional[str] = None, out_dir: Optional[str] = None,
                   engine: str = "auto") -> Dict[str, Any]:
        """Scrub a lead file against blacklist files and (read-only DB) VICIdial's DNC tables. Read-only; audited."""
        from pathlib import Path as _P
        from ..dnc import Scrubber
        if actor is not None and campaign_id and not actor.can_campaign(campaign_id):
            raise GuardrailViolation([f"campaign {campaign_id} is outside {actor.name}'s scope"])
        out = _P(out_dir or _P(leads_path).parent)
        out.mkdir(parents=True, exist_ok=True)
        stem = _P(leads_path).stem
        s = Scrubber(engine=engine)
        for b in blacklists or []:
            s.add_blacklist(_P(b).stem.replace(" ", "_")[:40] or "list", b)
        if vicidial_dnc:
            if self.dnc_source is None:
                raise VicidialError("vicidial_dnc needs a read-only DB (analytics.db)")
            s.add_vicidial_dnc(self.dnc_source(), campaign=campaign_id)
        res = s.scrub(leads_path, phone_column, out_clean=str(out / f"{stem}.clean.csv"),
                      out_removed=str(out / f"{stem}.removed.csv"))
        res.update(clean_file=str(out / f"{stem}.clean.csv"), removed_file=str(out / f"{stem}.removed.csv"))
        if actor is not None:
            self.audit.write(action="dnc_scrub", user=actor.name, role=actor.role, actor_kind=actor.kind,
                             target=_P(leads_path).name, campaign=campaign_id,
                             **{k: res[k] for k in ("input", "clean", "invalid", "duplicate", "dnc", "seconds")})
        return res

    # ------------------------------------------------------------ report builder
    def _scoped_spec(self, actor: Optional[Actor], spec: Dict[str, Any]) -> Dict[str, Any]:
        s = dict(spec)
        f = dict(s.get("filters") or {})
        if actor is not None and "*" not in actor.campaigns:
            want = f.get("campaign") or actor.campaigns
            want = want if isinstance(want, list) else [want]
            f["campaign"] = [c for c in want if actor.can_campaign(c)] or ["__none__"]
        if actor is not None and "*" not in actor.user_groups and s.get("level") == "agent":
            want = f.get("team") or actor.user_groups
            want = want if isinstance(want, list) else [want]
            f["team"] = [g for g in want if actor.can_group(g)] or ["__none__"]
        s["filters"] = f
        return s

    def report(self, actor: Optional[Actor], spec: Dict[str, Any]) -> Dict[str, Any]:
        """Run a report-builder spec inside the actor's scope (campaigns; teams for agent reports)."""
        from ..analytics.reports import ListTypes, run
        store = self._need_analytics()
        return run(store, self._scoped_spec(actor, spec), self.list_types or ListTypes())

    def campaign_profiles(self, actor: Actor) -> Dict[str, Dict[str, Any]]:
        """Per-campaign rules in effect (objective, login, effective guardrails), scoped to the actor."""
        out = {}
        g0 = self.settings.guardrails
        for cid, p in self.profiles.summary().items():
            if not actor.can_campaign(cid):
                continue
            g = self.profiles.guardrails(cid, g0)
            out[cid] = dict(p, effective={"max_drop_pct": g.get("max_drop_pct"), "max_dial_level": g.get("max_dial_level"),
                                          "objective": self.profiles.balancer(cid, self.balancer_cfg or {}).get("objective")
                                          or _bal_default_objective()})
        return out

    def report_views(self, actor: Actor) -> List[Dict]:
        return self.views.list(actor.name) if self.views is not None else []

    def save_report_view(self, actor: Actor, name: str, spec: Dict[str, Any], shared: bool = False) -> Dict:
        if self.views is None:
            raise VicidialError("saved views need a state directory")
        v = self.views.save(name, spec, actor.name, shared=shared)
        self.audit.write(action="view_saved", user=actor.name, role=actor.role, actor_kind=actor.kind, target=name,
                         shared=bool(shared))
        return v

    def delete_report_view(self, actor: Actor, name: str) -> bool:
        ok = self.views.delete(name, actor.name) if self.views is not None else False
        if ok:
            self.audit.write(action="view_deleted", user=actor.name, role=actor.role, actor_kind=actor.kind, target=name)
        return ok

    def active_model(self):
        if self.models is None:
            raise VicidialError("no model registry configured (analytics.models_dir)")
        m = self.models.load()
        if m is None:
            raise VicidialError("no trained model yet - run `vici analytics train` (or the model_retrain job)")
        return m

    def balancer_recommendations(self, actor: Optional[Actor], campaigns: Optional[List[str]] = None,
                                 when=None) -> List[Any]:
        """Balancer v2 recommendations for the campaigns the actor may see (nothing is applied)."""
        from datetime import datetime as _dt
        from ..analytics.balancer import Balancer
        model = self.active_model()
        snap = self.snapshot(force=True)
        if when is None:
            when = _dt.now()
            try:
                from zoneinfo import ZoneInfo
                when = _dt.now(ZoneInfo(self.settings.timezone)).replace(tzinfo=None)
            except (KeyError, ValueError, TypeError):   # unknown/blank timezone: keep local time
                pass
        modelled = {k.split("|")[0] for k in model.meta.get("lists", [])}
        bals = {}
        out = []
        for c in snap.campaigns:
            cid = c.campaign_id
            if campaigns and cid not in campaigns:
                continue
            if actor is not None and not actor.can_campaign(cid):
                continue
            if cid not in modelled:
                continue
            lists = snap.lists_for(cid) or self._model_lists(model, cid)
            if not lists:
                continue
            stats = None
            if self.analytics is not None and hasattr(self.analytics, "campaign_pacing_stats"):
                try:
                    stats = self.analytics.campaign_pacing_stats(
                        cid, hours=int((self.balancer_cfg or {}).get("dial_level", {}).get("recent_hours", 3)))
                except Exception as e:  # noqa: BLE001 - pacing falls back to the 30-day drop rate
                    log.debug("pacing stats for %s unavailable: %s", cid, e)
            bal = bals.get(cid) or Balancer(model, self.profiles.balancer(cid, self.balancer_cfg),
                                            self.profiles.guardrails(cid, self.settings.guardrails))
            bals[cid] = bal
            out.append(bal.recommend(c, lists, when, drop_pct=snap.drop_pct.get(cid), stats=stats))
        return out

    def _model_lists(self, model, campaign_id: str) -> List[Any]:
        """Lists the model knows for a campaign, read live (used when no list ids are configured)."""
        out = []
        for key in model.meta.get("lists", []):
            cid, _, lid = key.partition("|")
            if cid != campaign_id:
                continue
            try:
                info = self.backend.list_info(lid)
            except Exception:  # noqa: BLE001 - a missing list just drops out of the recommendation
                info = None
            if info is not None and (info.campaign_id or campaign_id) == campaign_id:
                out.append(info)
        return out

    def balancer_plan(self, actor: Actor, campaign_id: str, when=None) -> Optional[Plan]:
        recs = self.balancer_recommendations(actor, [campaign_id], when)
        if not recs:
            raise GuardrailViolation([f"no recommendation for {campaign_id} (out of scope, no model history, or no lists)"])
        r = recs[0]
        changes = r.to_changes()
        return self.make_plan(actor, "balancer", changes, note=f"balancer v2 {r.model_version}",
                              explain=r.explanations())


DialerService = AdminService       # v0.3 name


def _audit_safe(c: Change, v):
    if isinstance(v, dict) and "password" in v:
        v = {k: ("***" if k == "password" else x) for k, x in v.items()}
    if c.field == "reset_password":
        return "(temporary password set)" if v not in (None, "(hidden)") else v
    return v


def _bal_default_objective() -> str:
    from ..analytics.balancer import DEFAULTS
    return DEFAULTS["objective"]
