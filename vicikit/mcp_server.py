"""MCP server: the core AdminService as Model Context Protocol tools.

    vici -c config/acme.yaml mcp                       # stdio (Claude Desktop, Cursor, other MCP clients)
    vici -c config/acme.yaml mcp --transport http      # streamable HTTP on 127.0.0.1:8765/mcp, bearer token

Same RBAC scope, guardrails (incl. the drop ceiling), plans and audit log
as the web console, CLI and jobs. Clients are declared in the YAML::

    mcp:
      allow_writes: false            # global switch; false = every client is read-only
      stdio_client: desktop          # identity used for stdio
      clients:
        - {name: desktop, token_env: VICI_MCP_DESKTOP_TOKEN, role: admin, allow_writes: true}
        - {name: sales-bot, token_env: VICI_MCP_SALES_TOKEN, role: admin, campaigns: [SALES],
           user_groups: [SALES_TEAM], allow_writes: true}
        - {name: analyst, token_env: VICI_MCP_ANALYST_TOKEN, role: viewer}

Read-only by default. Mutating tools never change anything: they return a
preview (``plan_id`` + ``confirm_token`` + the diff + guardrail result); a
separate ``confirm_change`` call with both values applies it (re-checked at
apply time). Deletes also need ``typed_confirm`` ("DELETE n"). Temporary
passwords are never returned to the client (they would land in an LLM
transcript); they are written to an owner-only file (0600, or a single-user
ACL on Windows) under the state directory and the path is returned. The audit
actor is ``mcp:<client name>``.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

try:  # optional extra: pip install 'vicikit[mcp]'
    from mcp.server.mcpserver import Context, MCPServer
    from mcp.types import ToolAnnotations
except ImportError:  # pragma: no cover
    Context = MCPServer = ToolAnnotations = None

from .core import Actor, GuardrailViolation
from .core.service import AdminService, Change, Plan, campaign_value
from .errors import ConfigError, PrivateFileError, VicidialError
from .private_file import write_private

log = logging.getLogger(__name__)


@dataclass
class McpClient:
    name: str
    role: str = "viewer"
    token_env: str = ""
    campaigns: List[str] = field(default_factory=lambda: ["*"])
    user_groups: List[str] = field(default_factory=lambda: ["*"])
    allow_writes: bool = False


def parse_clients(mcp_cfg: Dict[str, Any]) -> Dict[str, McpClient]:
    out = {}
    for c in mcp_cfg.get("clients") or []:
        if not c.get("name"):
            raise ConfigError("mcp.clients entries need a name")
        if "token" in c:
            raise ConfigError("mcp.clients: put the token in an env var and reference it with token_env")
        role = (c.get("role") or "viewer").lower()
        if role not in ("viewer", "admin"):
            raise ConfigError(f"mcp client {c['name']}: role must be viewer or admin")
        out[c["name"]] = McpClient(name=str(c["name"]), role=role, token_env=str(c.get("token_env") or ""),
                                   campaigns=[str(x) for x in c.get("campaigns") or ["*"]],
                                   user_groups=[str(x) for x in c.get("user_groups") or ["*"]],
                                   allow_writes=bool(c.get("allow_writes", False)))
    return out


class McpGateway:
    """Transport-independent tool implementations (unit-testable without an MCP client)."""

    def __init__(self, svc: AdminService, clients: Dict[str, McpClient], *, allow_writes: bool = False,
                 env: Optional[Dict[str, str]] = None, state_dir: str = "state"):
        self.svc = svc
        self.clients = clients
        self.allow_writes = allow_writes
        self.env = os.environ if env is None else env
        self.state_dir = Path(state_dir)

    # ------------------------------------------------------------- identity
    def client_for_token(self, token: str) -> Optional[McpClient]:
        token = (token or "").strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        if not token:
            return None
        found = None
        for c in self.clients.values():
            expected = self.env.get(c.token_env) if c.token_env else None
            if expected and len(expected) >= 16 and hmac.compare_digest(expected.encode(), token.encode()):
                found = c
        return found

    def actor(self, client: McpClient) -> Actor:
        return Actor(name=f"mcp:{client.name}", role=client.role, kind="mcp", campaigns=list(client.campaigns),
                     user_groups=list(client.user_groups))

    def _writer(self, client: McpClient) -> Actor:
        if not self.allow_writes:
            raise PermissionError("this MCP server is read-only (mcp.allow_writes is false)")
        if not client.allow_writes or client.role != "admin":
            raise PermissionError(f"MCP client {client.name} is read-only")
        return self.actor(client)

    # ---------------------------------------------------------------- reads
    def live_status(self, client: McpClient, campaign: Optional[str] = None) -> Dict[str, Any]:
        a = self.actor(client)
        snap = self.svc.snapshot(actor=a)
        camps = [c for c in snap.campaigns if not campaign or c.campaign_id == campaign]
        return {"campaigns": [{"campaign_id": c.campaign_id, "name": c.campaign_name, "active": c.active,
                               "dial_method": c.dial_method, "dial_level": c.dial_level,
                               "hopper": snap.hopper.get(c.campaign_id), "drop_pct_30d": snap.drop_pct.get(c.campaign_id),
                               "lists": [{"list_id": l.list_id, "name": l.list_name, "active": l.active,
                                          "dialable": l.dialable_count, "leads": l.all_leads_count}
                                         for l in snap.lists_for(c.campaign_id)]} for c in camps],
                "agents": [{"user": x.user, "campaign_id": x.campaign_id, "status": x.status,
                            "pause_code": x.pause_code, "calls_today": x.calls_today}
                           for x in snap.agents if not campaign or x.campaign_id == campaign],
                "agent_counts": snap.agent_counts(), "errors": snap.errors}

    def campaign_settings(self, client: McpClient, campaign: str) -> Dict[str, Any]:
        a = self.actor(client)
        if not a.can_campaign(campaign):
            raise PermissionError(f"campaign {campaign} is outside {client.name}'s scope")
        c = self.svc.snapshot(actor=a).campaign(campaign)
        if c is None:
            raise ValueError(f"unknown campaign {campaign}")
        g = self.svc.settings.guardrails
        return {**{f: campaign_value(c, f) for f in ("active", "dial_method", "auto_dial_level", "hopper_level",
                                                    "list_order")},
                "campaign_id": campaign, "name": c.campaign_name,
                "guardrails": {k: g.get(k) for k in ("min_dial_level", "max_dial_level", "allowed_dial_methods",
                                                     "max_drop_pct", "min_hopper_level", "max_hopper_level")},
                "protected": campaign in g.get("protected_campaigns", [])}

    def analytics(self, client: McpClient, query: str, **kw) -> Any:
        from .analytics import queries as q
        res = self.svc.analytics_query(self.actor(client), query, **{k: v for k, v in kw.items() if v not in (None, "")})
        if query == "heatmap":
            res = {"metric": res["metric"], "rows": q.heatmap_rows(res)}
        if query == "trend":
            res = {"metric": res["metric"], "weekly": res["weekly"], "monthly": res["monthly"],
                   "daily": [{k: d[k] for k in ("day", "value", "rolling_7d", "rolling_28d", "dials", "sales")}
                             for d in res["daily"]]}
        return res

    def report(self, client: McpClient, spec: Dict[str, Any]) -> Dict[str, Any]:
        res = self.svc.report(self.actor(client), spec)
        return {k: res[k] for k in ("spec", "columns", "rows", "totals", "compare_range", "drill_next", "truncated")
                if k in res}

    def campaign_profiles(self, client: McpClient) -> Dict[str, Dict]:
        return self.svc.campaign_profiles(self.actor(client))

    def report_views(self, client: McpClient) -> List[Dict]:
        return [{"name": v["name"], "owner": v["owner"], "shared": v["shared"], "spec": v["spec"]}
                for v in self.svc.report_views(self.actor(client))]

    def balancer_recommendations(self, client: McpClient, campaign: Optional[str] = None,
                                 at: Optional[str] = None) -> List[Dict]:
        from datetime import datetime
        when = datetime.strptime(at, "%Y-%m-%d %H:%M") if at else None
        recs = self.svc.balancer_recommendations(self.actor(client), [campaign] if campaign else None, when)
        return [r.to_dict() for r in recs]

    def list_users(self, client: McpClient, team: Optional[str] = None, search: Optional[str] = None,
                   include_inactive: bool = False) -> List[Dict]:
        s = (search or "").lower()
        return [{"user": u.user, "full_name": u.full_name, "team": u.user_group, "level": u.user_level,
                 "active": u.active} for u in self.svc.users(actor=self.actor(client), force=True)
                if (not team or u.user_group == team) and (include_inactive or u.is_active)
                and (not s or s in u.user.lower() or s in (u.full_name or "").lower())]

    def list_teams(self, client: McpClient) -> List[Dict]:
        return [{"team": g.user_group, "name": g.group_name, "users": g.users,
                 "allowed_campaigns": "ALL" if g.all_campaigns else g.allowed_campaigns}
                for g in self.svc.user_groups(actor=self.actor(client), force=True)]

    def jobs(self, client: McpClient) -> Dict[str, Any]:
        r = self.svc.runner
        if r is None:
            return {"jobs": [], "note": "no job runner attached"}
        a = self.actor(client)
        hist = r.history(limit=30) if a.full_scope else []
        return {"jobs": [{"name": j.name, "type": j.type, "enabled": j.enabled, "dry_run": j.dry_run,
                          "every_s": j.every, "hours": j.hours, "days": j.days} for j in r.jobs],
                "history": hist}

    def dnc_scrub(self, client: McpClient, phones: List[str], campaign: str = "SYSTEM_INTERNAL") -> Dict[str, Any]:
        return self.svc.dnc_scrub(self.actor(client), phones, campaign)

    def audit_tail(self, client: McpClient, limit: int = 50) -> List[Dict]:
        a = self.actor(client)
        rows = self.svc.audit.read(limit=500)
        if not a.full_scope:
            rows = [r for r in rows if r.get("user") == a.name]
        return rows[:max(1, min(int(limit), 300))]

    # --------------------------------------------------------- write: preview
    def _preview(self, client: McpClient, source: str, changes: List[Change], note: str = "",
                 explain: Optional[List[str]] = None) -> Dict[str, Any]:
        a = self._writer(client)
        if not changes:
            return {"status": "nothing to change"}
        try:
            plan = self.svc.make_plan(a, f"mcp:{source}", changes, note=note, explain=explain)
        except GuardrailViolation as e:
            self.svc.audit.write(action="rejected", user=a.name, role=a.role, actor_kind="mcp", source=f"mcp:{source}",
                                 problems=e.problems)
            return {"status": "refused", "problems": e.problems}
        d = plan.to_dict()
        d.update(status="preview", confirm_token=plan.confirm_token, expires_in_s=self.svc.PLAN_TTL,
                 next_step="call confirm_change with plan_id and confirm_token" +
                           (f" and typed_confirm='{plan.typed_confirm}'" if plan.typed_confirm else ""))
        return d

    def propose_campaign_settings(self, client, campaign: str, **fields) -> Dict[str, Any]:
        self._writer(client)
        snap = self.svc.snapshot(force=True)
        try:
            ch = self.svc.campaign_changes(snap, campaign, fields)
        except GuardrailViolation as e:
            return {"status": "refused", "problems": e.problems}
        return self._preview(client, "settings", ch)

    def propose_list_active(self, client, list_id: str, active: bool) -> Dict[str, Any]:
        self._writer(client)                    # read-only clients stop here, before any lookup
        snap = self.svc.snapshot(force=True)
        try:
            ch = [self.svc.list_change(snap, list_id, "Y" if active else "N")]
        except GuardrailViolation as e:
            return {"status": "refused", "problems": e.problems}
        return self._preview(client, "lists", ch)

    def propose_balancer(self, client, campaign: str, at: Optional[str] = None) -> Dict[str, Any]:
        from datetime import datetime
        a = self._writer(client)
        when = datetime.strptime(at, "%Y-%m-%d %H:%M") if at else None
        recs = self.svc.balancer_recommendations(a, [campaign], when)
        if not recs:
            return {"status": "refused", "problems": [f"no recommendation for {campaign}"]}
        r = recs[0]
        return self._preview(client, "balancer", r.to_changes(), note=f"balancer v2 {r.model_version}",
                             explain=r.explanations())

    def propose_dnc_add(self, client, phones: List[str], campaign: str = "SYSTEM_INTERNAL") -> Dict[str, Any]:
        return self._preview(client, "dnc", self.svc.dnc_changes(phones, campaign))

    def _wrap(self, client, source, fn):
        self._writer(client)
        try:
            return self._preview(client, source, fn())
        except GuardrailViolation as e:
            return {"status": "refused", "problems": e.problems}

    def propose_user_add(self, client, user, full_name, user_group, user_level=1, phone_login=""):
        return self._wrap(client, "users", lambda: [self.svc.new_user_change(user, full_name, user_level, user_group,
                                                                             phone_login)])

    def propose_user_copy(self, client, user, source_user, full_name):
        return self._wrap(client, "users", lambda: [self.svc.copy_user_change(user, source_user, full_name)])

    def propose_user_update(self, client, user, **fields):
        return self._wrap(client, "users", lambda: self.svc.user_changes(user, fields))

    def propose_password_reset(self, client, user):
        return self._wrap(client, "users", lambda: self.svc.user_changes(user, {"reset_password": True}))

    def propose_user_delete(self, client, user):
        return self._wrap(client, "users", lambda: [self.svc.delete_user_change(user)])

    def propose_team_create(self, client, team, name, allowed_campaigns):
        return self._wrap(client, "groups", lambda: [self.svc.new_group_change(team, name, allowed_campaigns)])

    def propose_team_update(self, client, team, name=None, allowed_campaigns=None):
        return self._wrap(client, "groups", lambda: self.svc.group_changes(team, group_name=name,
                                                                           allowed_campaigns=allowed_campaigns))

    def propose_move_users(self, client, users, team):
        return self._wrap(client, "groups", lambda: self.svc.move_user_changes(users, team))

    def propose_team_delete(self, client, team):
        return self._wrap(client, "groups", lambda: [self.svc.delete_group_change(team)])

    def propose_job(self, client, job: str, action: str):
        r = self.svc.runner
        if r is None:
            return {"status": "refused", "problems": ["no job runner attached"]}
        try:
            sj = r.get(job)
        except ConfigError:
            return {"status": "refused", "problems": [f"no job named {job}"]}
        acts = {"enable": ("enabled", sj.enabled, True), "disable": ("enabled", sj.enabled, False),
                "dry_run_on": ("dry_run", sj.dry_run, True), "dry_run_off": ("dry_run", sj.dry_run, False),
                "run_dry": ("run", "idle", "dry-run"), "run_live": ("run", "idle", "live")}
        if action not in acts:
            return {"status": "refused", "problems": [f"action must be one of {', '.join(acts)}"]}
        if action == "run_live" and sj.dry_run:
            return {"status": "refused", "problems": ["job is in dry-run mode; turn dry-run off first"]}
        f, b, a = acts[action]
        return self._preview(client, "jobs", [Change("job", job, f, b, a, label=f"job {job} · {action}")])

    # --------------------------------------------------------- write: confirm
    def confirm_change(self, client, plan_id: str, confirm_token: str, typed_confirm: str = "") -> Dict[str, Any]:
        a = self._writer(client)
        plan = self.svc.get_plan(plan_id, a)
        if plan is None or not self.svc.check_token(plan, confirm_token):
            self.svc.audit.write(action="rejected", user=a.name, role=a.role, actor_kind="mcp", plan_id=plan_id,
                                 problems=["unknown/expired plan or wrong confirm token"])
            return {"status": "refused", "problems": ["unknown or expired plan_id, or wrong confirm_token"]}
        try:
            self.svc.apply(plan, typed_confirm=typed_confirm)
        except GuardrailViolation as e:
            return {"status": "refused", "problems": e.problems}
        out = plan.to_dict()
        if plan.secrets:
            try:
                out["temporary_passwords_file"] = self._write_secrets(plan)
                out["note"] = ("temporary passwords were written to a local file readable only by the server's "
                               "OS user; they are not returned over MCP")
            except (OSError, PrivateFileError) as e:
                log.error("temporary passwords for plan %s not saved: %s", plan.id, e)
                out["temporary_passwords_error"] = (
                    f"the change was applied, but the temporary passwords were not saved ({e}); "
                    "they are discarded, so fix this and reset them again")
            plan.secrets.clear()
        return out

    def cancel_change(self, client, plan_id: str) -> Dict[str, Any]:
        a = self.actor(client)
        plan = self.svc.get_plan(plan_id, a)
        if plan:
            self.svc.cancel(plan)
        return {"status": "cancelled" if plan else "unknown plan"}

    def _write_secrets(self, plan: Plan) -> str:
        d = self.state_dir / "temp_passwords"
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
        p = d / f"{time.strftime('%Y%m%d-%H%M%S')}-{plan.id[:8]}.txt"
        write_private(p, "".join(f"{u}\t{pw}\n" for u, pw in plan.secrets.items()))
        return str(p)


# ------------------------------------------------------------- MCP binding
def build_mcp(gw: McpGateway, *, stdio_client: Optional[McpClient] = None):
    """Register every gateway method as an MCP tool."""
    if MCPServer is None:
        raise ConfigError("the MCP server needs the mcp package: pip install 'vicikit[mcp]'")

    server = MCPServer(name="vicikit", title="VICIdial admin (vicikit)",
                       instructions=("Read and manage a VICIdial dialer through vicikit's guarded admin core. "
                                     "Reads are scoped to this client. Changes are two-step: a propose_* tool returns "
                                     "a preview with plan_id and confirm_token; show it to the user and only call "
                                     "confirm_change after they approve."))
    RO = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
    WR = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False)
    DESTR = ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=False)

    def who(ctx: Optional[Context]) -> McpClient:
        headers = getattr(ctx, "headers", None) if ctx is not None else None
        if headers:
            c = gw.client_for_token(headers.get("authorization") or headers.get("Authorization") or "")
            if c is None:
                raise PermissionError("missing or invalid bearer token")
            return c
        if stdio_client is None:
            raise PermissionError("no client identity for this transport")
        return stdio_client

    def run(fn):
        try:
            res = fn()
            return {"rows": res, "count": len(res)} if isinstance(res, list) else res
        except (PermissionError, ValueError, VicidialError) as e:
            return {"status": "error", "error": f"{e.__class__.__name__}: {e}"}

    @server.tool(annotations=RO, description=(
        "Report builder. spec = {level: list|agent, by: [dimensions outer->inner from campaign,list,list_type,agent,"
        "team,hour,dow,dom,day,week,month], metrics: [...], since/until: YYYY-MM-DD, filters: {campaign|list|"
        "list_type|team|agent|hour|dow|dom: [values]}, compare: previous|prior_year, sort: '-metric', limit}. "
        "List metrics: dials, contacts, sales, appts, xfers, xfer_sales, contact_rate, appt_per_contact, "
        "appt_per_dial, conv_per_dial, drop_rate, am_rate, xfer_close_rate... Agent metrics: calls, appts, "
        "appt_rate, conversion_rate, utilization, wait_per_call, appts_per_hour..."))
    def report(ctx: Context, spec: dict) -> Any:
        c = who(ctx)
        return run(lambda: gw.report(c, spec))

    @server.tool(annotations=RO, description="Per-campaign profiles: objective, login, and effective guardrails "
                                             "(drop ceiling, max dial level) for campaigns in this client's scope.")
    def campaign_profiles(ctx: Context) -> Any:
        c = who(ctx)
        return run(lambda: gw.campaign_profiles(c))

    @server.tool(annotations=RO, description="Saved report-builder views visible to this client (own + shared).")
    def report_views(ctx: Context) -> Any:
        c = who(ctx)
        return run(lambda: gw.report_views(c))

    @server.tool(annotations=RO, description="Who am I to this server: client name, role, scope, write access.")
    def whoami(ctx: Context) -> dict:
        c = who(ctx)
        return {"client": c.name, "role": c.role, "campaigns": c.campaigns, "teams": c.user_groups,
                "writes": bool(gw.allow_writes and c.allow_writes and c.role == "admin")}

    @server.tool(annotations=RO, description="Live status: campaigns (dial method/level, hopper, lists, 30-day drop %) "
                                             "and logged-in agents, scoped to this client.")
    def live_status(ctx: Context, campaign: Optional[str] = None) -> dict:
        return run(lambda: gw.live_status(who(ctx), campaign))

    @server.tool(annotations=RO, description="One campaign's dialing settings plus the guardrails that bound changes.")
    def campaign_settings(ctx: Context, campaign: str) -> dict:
        return run(lambda: gw.campaign_settings(who(ctx), campaign))

    @server.tool(annotations=RO, description=(
        "Performance analytics from the history store. query: lists | campaigns | agents | teams | leaderboard | "
        "slice | heatmap | trend. Optional: since/until (YYYY-MM-DD), days, campaigns, by (slice: hour|dow|dom|day|"
        "week|month), metric (heatmap/trend/leaderboard), level (slice: list|agent), lists."))
    def analytics(ctx: Context, query: str, since: Optional[str] = None, until: Optional[str] = None,
                  days: Optional[int] = None, campaigns: Optional[List[str]] = None, by: Optional[str] = None,
                  metric: Optional[str] = None, level: Optional[str] = None, lists: Optional[List[str]] = None) -> Any:
        kw = dict(since=since, until=until, days=days, campaigns=campaigns, lists=lists)
        if query == "slice":
            kw.update(by=by or "hour", level=level or "list")
        if query in ("heatmap", "trend", "leaderboard") and metric:
            kw["metric"] = metric
        if query not in ("lists", "slice", "trend"):
            kw.pop("lists")
        return run(lambda: gw.analytics(who(ctx), query, **kw))

    @server.tool(annotations=RO, description="Balancer v2 recommendations (lists, weights, dial level, explanations) "
                                             "per campaign for now or at 'YYYY-MM-DD HH:MM'. Changes nothing.")
    def balancer_recommendations(ctx: Context, campaign: Optional[str] = None, at: Optional[str] = None) -> Any:
        return run(lambda: gw.balancer_recommendations(who(ctx), campaign, at))

    @server.tool(annotations=RO, description="VICIdial users in scope (optionally by team or search text).")
    def list_users(ctx: Context, team: Optional[str] = None, search: Optional[str] = None,
                   include_inactive: bool = False) -> Any:
        return run(lambda: gw.list_users(who(ctx), team, search, include_inactive))

    @server.tool(annotations=RO, description="Teams (VICIdial user groups) in scope with allowed campaigns.")
    def list_teams(ctx: Context) -> Any:
        return run(lambda: gw.list_teams(who(ctx)))

    @server.tool(annotations=RO, description="Scheduled jobs and recent job history.")
    def jobs(ctx: Context) -> Any:
        return run(lambda: gw.jobs(who(ctx)))

    @server.tool(annotations=RO, description="DNC scrub: validate numbers and check them against the system/campaign "
                                             "DNC lists (needs the read-only DB). Changes nothing.")
    def dnc_scrub(ctx: Context, phones: List[str], campaign: str = "SYSTEM_INTERNAL") -> Any:
        return run(lambda: gw.dnc_scrub(who(ctx), phones, campaign))

    @server.tool(annotations=RO, description="Recent audit log entries (scoped clients see their own actions).")
    def audit_log(ctx: Context, limit: int = 50) -> Any:
        return run(lambda: gw.audit_tail(who(ctx), limit))

    # ---- two-step writes
    @server.tool(annotations=WR, description="PREVIEW campaign setting changes (dial_level, dial_method, active Y/N, "
                                             "hopper_level, list_order). Returns plan_id + confirm_token; applies nothing.")
    def propose_campaign_settings(ctx: Context, campaign: str, dial_level: Optional[float] = None,
                                  dial_method: Optional[str] = None, active: Optional[str] = None,
                                  hopper_level: Optional[int] = None, list_order: Optional[str] = None) -> Any:
        return run(lambda: gw.propose_campaign_settings(who(ctx), campaign, auto_dial_level=dial_level,
                                                        dial_method=dial_method, active=active,
                                                        hopper_level=hopper_level, list_order=list_order))

    @server.tool(annotations=WR, description="PREVIEW turning a list on or off.")
    def propose_list_active(ctx: Context, list_id: str, active: bool) -> Any:
        return run(lambda: gw.propose_list_active(who(ctx), list_id, active))

    @server.tool(annotations=WR, description="PREVIEW applying the Balancer v2 recommendation for a campaign.")
    def propose_balancer(ctx: Context, campaign: str, at: Optional[str] = None) -> Any:
        return run(lambda: gw.propose_balancer(who(ctx), campaign, at))

    @server.tool(annotations=WR, description="PREVIEW adding numbers to a DNC list (SYSTEM_INTERNAL or a campaign).")
    def propose_dnc_add(ctx: Context, phones: List[str], campaign: str = "SYSTEM_INTERNAL") -> Any:
        return run(lambda: gw.propose_dnc_add(who(ctx), phones, campaign))

    @server.tool(annotations=WR, description="PREVIEW adding a VICIdial user (a temporary password is generated on apply).")
    def propose_user_add(ctx: Context, user: str, full_name: str, team: str, user_level: int = 1,
                         phone_login: str = "") -> Any:
        return run(lambda: gw.propose_user_add(who(ctx), user, full_name, team, user_level, phone_login))

    @server.tool(annotations=WR, description="PREVIEW adding a user as a copy of a template user.")
    def propose_user_copy(ctx: Context, user: str, template_user: str, full_name: str) -> Any:
        return run(lambda: gw.propose_user_copy(who(ctx), user, template_user, full_name))

    @server.tool(annotations=WR, description="PREVIEW editing a user: full_name, user_level, team, active (Y/N), "
                                             "phone_login. Use active='N' to deactivate (preferred over delete).")
    def propose_user_update(ctx: Context, user: str, full_name: Optional[str] = None, user_level: Optional[int] = None,
                            team: Optional[str] = None, active: Optional[str] = None,
                            phone_login: Optional[str] = None) -> Any:
        return run(lambda: gw.propose_user_update(who(ctx), user, full_name=full_name, user_level=user_level,
                                                  user_group=team, active=active, phone_login=phone_login))

    @server.tool(annotations=WR, description="PREVIEW a password reset (temporary password generated on apply).")
    def propose_password_reset(ctx: Context, user: str) -> Any:
        return run(lambda: gw.propose_password_reset(who(ctx), user))

    @server.tool(annotations=DESTR, description="PREVIEW permanently deleting a user (needs typed_confirm on confirm).")
    def propose_user_delete(ctx: Context, user: str) -> Any:
        return run(lambda: gw.propose_user_delete(who(ctx), user))

    @server.tool(annotations=WR, description="PREVIEW creating a team (user group) with allowed campaigns.")
    def propose_team_create(ctx: Context, team: str, name: str, allowed_campaigns: List[str]) -> Any:
        return run(lambda: gw.propose_team_create(who(ctx), team, name, allowed_campaigns))

    @server.tool(annotations=WR, description="PREVIEW renaming a team or replacing its allowed campaigns.")
    def propose_team_update(ctx: Context, team: str, name: Optional[str] = None,
                            allowed_campaigns: Optional[List[str]] = None) -> Any:
        return run(lambda: gw.propose_team_update(who(ctx), team, name, allowed_campaigns))

    @server.tool(annotations=WR, description="PREVIEW moving users into a team.")
    def propose_move_users(ctx: Context, users: List[str], team: str) -> Any:
        return run(lambda: gw.propose_move_users(who(ctx), users, team))

    @server.tool(annotations=DESTR, description="PREVIEW deleting an empty team (needs typed_confirm on confirm).")
    def propose_team_delete(ctx: Context, team: str) -> Any:
        return run(lambda: gw.propose_team_delete(who(ctx), team))

    @server.tool(annotations=WR, description="PREVIEW a job action: enable | disable | dry_run_on | dry_run_off | "
                                             "run_dry | run_live.")
    def propose_job(ctx: Context, job: str, action: str) -> Any:
        return run(lambda: gw.propose_job(who(ctx), job, action))

    @server.tool(annotations=DESTR, description="APPLY a previewed change. Needs the plan_id and confirm_token from the "
                                                "propose_* result (and typed_confirm for deletes). Only call after the "
                                                "user approved the preview.")
    def confirm_change(ctx: Context, plan_id: str, confirm_token: str, typed_confirm: str = "") -> Any:
        return run(lambda: gw.confirm_change(who(ctx), plan_id, confirm_token, typed_confirm))

    @server.tool(annotations=WR, description="Discard a previewed change.")
    def cancel_change(ctx: Context, plan_id: str) -> Any:
        return run(lambda: gw.cancel_change(who(ctx), plan_id))

    # ---- platform modules (vicikit.platform): shared tools + every enabled module's ToolSpecs as <module>_<tool>
    plat = getattr(gw, "platform", None)
    if plat is not None:
        @server.tool(annotations=RO, description="Platform modules enabled on this server, their health, events "
                                                 "and gates.")
        def platform_modules(ctx: Context) -> Any:
            who(ctx)
            return {"modules": plat.registry.summaries(), "health": plat.registry.health(plat),
                    "gates": plat.bus.gates()}

        @server.tool(annotations=RO, description="Recent shared call events (vicikit.event/1). types: glob list "
                                                 "like ['call.*']; call_id to follow one call.")
        def platform_events(ctx: Context, types: Optional[List[str]] = None, call_id: Optional[str] = None,
                            limit: int = 50) -> Any:
            who(ctx)
            last = plat.bus.log.last_seq() if plat.bus.log else 0
            evs = plat.bus.read(0 if call_id else max(0, last - 5000), types=types, call_id=call_id, limit=100000)
            return [e.to_dict() for e in evs[-max(1, min(limit, 500)):]]

        plat.registry.register_mcp(server, plat, who=who, run=run, actor_for=gw.actor, writer_for=gw._writer,
                                   annotations=(RO, WR, DESTR))

    return server


class BearerAuth:
    """ASGI middleware: every HTTP request needs a known client's bearer token (constant-time compare)."""

    def __init__(self, app, gw: McpGateway):
        self.app, self.gw = app, gw

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
            if self.gw.client_for_token(headers.get("authorization", "")) is None:
                body = json.dumps({"error": "missing or invalid bearer token"}).encode()
                await send({"type": "http.response.start", "status": 401,
                            "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
                await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)


def gateway_for_config(cfg, backend, env=None) -> McpGateway:
    from .core.factory import service_for_config
    from .jobs import JobRunner
    m = cfg.mcp or {}
    runner = JobRunner(backend, cfg.jobs, state_dir=cfg.state_dir, defaults={**cfg.defaults, "_config": cfg},
                       timezone=cfg.timezone) if cfg.jobs else None
    svc = service_for_config(cfg, backend, runner=runner)
    gw = McpGateway(svc, parse_clients(m), allow_writes=bool(m.get("allow_writes", False)), env=env,
                    state_dir=cfg.state_dir)
    from .platform import PlatformContext
    gw.platform = PlatformContext.from_config(cfg, backend=backend) if PlatformContext.enabled_in(cfg) else None
    return gw


def serve(cfg, backend, *, transport: str = "stdio", host: str = "127.0.0.1", port: int = 8765,
          client_name: Optional[str] = None):  # pragma: no cover - exercised by the live MCP test via subprocess
    gw = gateway_for_config(cfg, backend)
    m = cfg.mcp or {}
    if transport == "stdio":
        name = client_name or m.get("stdio_client")
        client = gw.clients.get(name) if name else None
        if client is None:
            raise ConfigError("stdio MCP needs a client identity: --client NAME or mcp.stdio_client (one of "
                              f"{', '.join(gw.clients) or 'no clients configured'})")
        server = build_mcp(gw, stdio_client=client)
        logging.basicConfig(level=logging.WARNING)
        import anyio
        anyio.run(server.run_stdio_async)
        return
    if host not in ("127.0.0.1", "localhost", "::1") and not m.get("allow_remote"):
        raise ConfigError("the MCP HTTP server binds to localhost only (set mcp.allow_remote: true and put TLS in "
                          "front of it if you really need otherwise)")
    if not any(gw.env.get(c.token_env) for c in gw.clients.values()):
        raise ConfigError("no MCP client has a token: set the env vars named by mcp.clients[].token_env")
    server = build_mcp(gw)
    app = BearerAuth(server.streamable_http_app(host=host), gw)
    import uvicorn
    print(f"vicikit MCP (streamable HTTP) on http://{host}:{port}/mcp - bearer token required")
    uvicorn.run(app, host=host, port=port, log_level="warning")
