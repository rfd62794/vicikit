"""Server-side guardrails and RBAC scope checks for every change.

They run when a plan is previewed AND again when it is applied, so a forged
or replayed request (web form, CLI, MCP tool call) cannot get around them.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

CAMPAIGN_FIELDS = ("active", "dial_method", "auto_dial_level", "hopper_level", "list_order",
                   "adaptive_dropped_percentage", "adaptive_maximum_level")
LIST_FIELDS = ("active",)
JOB_FIELDS = ("enabled", "dry_run", "run")
USER_FIELDS = ("create", "copy", "full_name", "user_level", "user_group", "active", "phone_login",
               "reset_password", "delete")
GROUP_FIELDS = ("create", "group_name", "allowed_campaigns", "delete")
DNC_FIELDS = ("add",)
ADMIN_LEVEL = 8                       # VICIdial: user_level >= 8 can administer


class GuardrailViolation(Exception):
    def __init__(self, problems: List[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int(v):
    try:
        return int(str(v))
    except (TypeError, ValueError):
        return None


def check_change(ch, g: Dict[str, Any], *, campaign_of_list: Dict[str, str], snapshot=None) -> List[str]:
    p: List[str] = []
    if ch.kind == "campaign":
        if ch.target in g["protected_campaigns"]:
            return [f"campaign {ch.target} is on the do-not-touch list"]
        if ch.field not in CAMPAIGN_FIELDS:
            return [f"campaign field '{ch.field}' cannot be changed from the dashboard"]
        v = ch.after
        if ch.field == "auto_dial_level":
            f = _float(v)
            if f is None:
                p.append(f"{ch.target}: dial level '{v}' is not a number")
            elif not (float(g["min_dial_level"]) <= f <= float(g["max_dial_level"])):
                p.append(f"{ch.target}: dial level {f:g} is outside the allowed range "
                         f"{float(g['min_dial_level']):g}-{float(g['max_dial_level']):g}")
            else:
                # drop-rate ceiling (default 3%, the usual abandonment limit): no dial-level INCREASE
                # on a campaign whose recent drop rate is at or above it
                ceiling = g.get("max_drop_pct")
                drops = getattr(snapshot, "drop_pct", {}) or {}
                before = _float(ch.before)
                if ceiling is not None and ch.target in drops and drops[ch.target] is not None and \
                        drops[ch.target] >= float(ceiling) and (before is None or f > before):
                    p.append(f"{ch.target}: drop rate {drops[ch.target]:.2f}% is at/above the {float(ceiling):g}% "
                             f"ceiling, so the dial level may not be raised ({before} -> {f:g})")
        elif ch.field == "adaptive_dropped_percentage":
            f, ceiling = _float(v), float(g.get("max_drop_pct", 3.0))
            if f is None or not (0 < f <= ceiling):
                p.append(f"{ch.target}: adaptive drop percentage {v} must be above 0 and at most the "
                         f"{ceiling:g}% drop ceiling")
        elif ch.field == "adaptive_maximum_level":
            f = _float(v)
            if f is None or not (1.0 <= f <= float(g["max_dial_level"])):
                p.append(f"{ch.target}: adaptive maximum level {v} must be 1-{float(g['max_dial_level']):g}")
        elif ch.field == "dial_method":
            if v not in g["allowed_dial_methods"]:
                p.append(f"{ch.target}: dial method {v} is not allowed ({', '.join(g['allowed_dial_methods'])})")
        elif ch.field == "hopper_level":
            n = _int(v)
            if n is None or not (int(g["min_hopper_level"]) <= n <= int(g["max_hopper_level"])):
                p.append(f"{ch.target}: hopper level {v} must be {g['min_hopper_level']}-{g['max_hopper_level']}")
        elif ch.field == "list_order":
            if v not in g["allowed_list_orders"]:
                p.append(f"{ch.target}: list order '{v}' is not allowed")
        elif ch.field == "active" and v not in ("Y", "N"):
            p.append(f"{ch.target}: active must be Y or N")
    elif ch.kind == "list":
        if ch.target in g["protected_lists"]:
            return [f"list {ch.target} is on the do-not-touch list"]
        camp = campaign_of_list.get(ch.target)
        if camp and camp in g["protected_campaigns"]:
            return [f"list {ch.target} belongs to do-not-touch campaign {camp}"]
        if ch.field not in LIST_FIELDS:
            return [f"list field '{ch.field}' cannot be changed from the dashboard"]
        if ch.after not in ("Y", "N"):
            p.append(f"list {ch.target}: active must be Y or N")
    elif ch.kind == "job":
        if ch.field not in JOB_FIELDS:
            p.append(f"job field '{ch.field}' cannot be changed")
    elif ch.kind == "user":
        if ch.field not in USER_FIELDS:
            return [f"user field '{ch.field}' cannot be changed"]
        if ch.target in g.get("protected_users", []):
            return [f"user {ch.target} is on the protected users list"]
        if ch.field in ("create", "copy"):
            after = ch.after if isinstance(ch.after, dict) else {}
            if not ch.target or not str(ch.target).isalnum() or not 2 <= len(str(ch.target)) <= 20:
                p.append(f"user id '{ch.target}' must be 2-20 letters/digits")
            if ch.field == "create":
                lvl = _int(after.get("user_level"))
                if lvl is None or not 1 <= lvl <= int(g.get("max_user_level", 9)):
                    p.append(f"user {ch.target}: user level {after.get('user_level')} must be 1-{g.get('max_user_level', 9)}")
                if after.get("user_group") in g.get("protected_user_groups", []):
                    p.append(f"user {ch.target}: group {after.get('user_group')} is protected")
            if not after.get("full_name"):
                p.append(f"user {ch.target}: full name is required")
        elif ch.field == "user_level":
            lvl = _int(ch.after)
            if lvl is None or not 1 <= lvl <= int(g.get("max_user_level", 9)):
                p.append(f"user {ch.target}: user level {ch.after} must be 1-{g.get('max_user_level', 9)}")
        elif ch.field == "active" and ch.after not in ("Y", "N"):
            p.append(f"user {ch.target}: active must be Y or N")
        elif ch.field == "user_group" and ch.after in g.get("protected_user_groups", []):
            p.append(f"user {ch.target}: cannot move into protected group {ch.after}")
        elif ch.field == "delete" and not g.get("allow_user_delete", True):
            p.append(f"user {ch.target}: deleting users is disabled (deactivate instead)")
    elif ch.kind == "group":
        if ch.field not in GROUP_FIELDS:
            return [f"user group field '{ch.field}' cannot be changed"]
        if ch.target in g.get("protected_user_groups", []):
            return [f"user group {ch.target} is protected"]
        if ch.field == "create" and (not str(ch.target).replace("_", "").isalnum() or not 2 <= len(ch.target) <= 20):
            p.append(f"user group id '{ch.target}' must be 2-20 letters/digits/underscores")
        if ch.field == "allowed_campaigns" or ch.field == "create":
            camps = ch.after.get("allowed_campaigns", []) if isinstance(ch.after, dict) else (ch.after or [])
            prot = [c for c in camps if c in g["protected_campaigns"]]
            if prot:
                p.append(f"user group {ch.target}: cannot grant do-not-touch campaign(s) {', '.join(prot)}")
    elif ch.kind == "dnc":
        if ch.field not in DNC_FIELDS:
            p.append(f"dnc field '{ch.field}' cannot be changed")
        if not str(ch.target).isdigit() or not 6 <= len(str(ch.target)) <= 16:
            p.append(f"DNC: '{ch.target}' is not a phone number")
    else:
        p.append(f"unknown change kind {ch.kind}")
    return p


def check_scope(plan, actor, snapshot, users_by_id: Optional[Dict[str, Any]] = None) -> List[str]:
    """RBAC: the actor may only touch campaigns/lists/teams in its scope."""
    if actor is None:
        return []
    p: List[str] = []
    if not actor.is_admin:
        return [f"{actor.label()} has a read-only role ({actor.role})"]
    campaign_of_list = {l.list_id: l.campaign_id for l in getattr(snapshot, "lists", [])}
    users_by_id = users_by_id or {}
    for ch in plan.changes:
        if ch.kind == "campaign" and not actor.can_campaign(ch.target):
            p.append(f"campaign {ch.target} is outside {actor.name}'s scope")
        elif ch.kind == "list" and not actor.can_campaign(campaign_of_list.get(ch.target)):
            p.append(f"list {ch.target} (campaign {campaign_of_list.get(ch.target, '?')}) is outside {actor.name}'s scope")
        elif ch.kind == "job" and not actor.full_scope:
            p.append(f"jobs can only be changed by an admin with full scope ({actor.name} is scoped)")
        elif ch.kind == "dnc" and not actor.can_campaign(None if ch.after == "SYSTEM_INTERNAL" else ch.after):
            p.append(f"DNC list {ch.after} is outside {actor.name}'s scope")
        elif ch.kind == "user":
            cur = users_by_id.get(ch.target)
            groups = []
            if cur is not None:
                groups.append(cur.user_group)
            if ch.field == "create" and isinstance(ch.after, dict):
                groups.append(ch.after.get("user_group"))
            if ch.field == "copy" and isinstance(ch.after, dict):
                src = users_by_id.get(ch.after.get("source_user"))
                groups.append(src.user_group if src else None)
                if src is None:
                    p.append(f"user {ch.target}: template user {ch.after.get('source_user')} not found")
                elif (src.user_level or 0) >= ADMIN_LEVEL and not actor.full_scope:
                    p.append(f"user {ch.target}: template {src.user} is admin-level; only a full-scope admin may copy it")
            if ch.field in ("create", "copy") and cur is not None:
                p.append(f"user {ch.target} already exists")
            if ch.field == "create" and isinstance(ch.after, dict) and \
                    (_int(ch.after.get("user_level")) or 0) >= ADMIN_LEVEL and not actor.full_scope:
                p.append(f"user {ch.target}: only a full-scope admin may create admin-level (8+) users")
            if ch.field == "user_level" and (_int(ch.after) or 0) >= ADMIN_LEVEL and not actor.full_scope:
                p.append(f"user {ch.target}: only a full-scope admin may grant admin level (8+)")
            if ch.field == "user_group":
                groups.append(ch.after)
            for grp in groups:
                if not actor.can_group(grp):
                    p.append(f"user {ch.target}: team {grp} is outside {actor.name}'s scope")
                    break
            if cur is not None and actor.kind != "job" and (cur.user_level or 0) >= ADMIN_LEVEL and not actor.full_scope:
                p.append(f"user {ch.target} is an admin-level user; only a full-scope admin may change it")
        elif ch.kind == "group":
            if not actor.can_group(ch.target):
                p.append(f"user group {ch.target} is outside {actor.name}'s scope")
            camps = ch.after.get("allowed_campaigns", []) if isinstance(ch.after, dict) else \
                (ch.after if ch.field == "allowed_campaigns" else [])
            for c in camps or []:
                if ("ALL" in c and not actor.full_scope) or ("ALL" not in c and not actor.can_campaign(c)):
                    p.append(f"user group {ch.target}: {actor.name} may not grant campaign {c}")
    return p


def check_plan(plan, g: Dict[str, Any], snapshot, *, users: Optional[List[Any]] = None, profiles=None) -> None:
    """Raise GuardrailViolation listing every problem with the plan."""
    problems: List[str] = []
    if not plan.changes:
        problems.append("nothing to change")
    if len(plan.changes) > int(g["max_changes_per_batch"]):
        problems.append(f"{len(plan.changes)} changes exceed max_changes_per_batch ({g['max_changes_per_batch']})")
    campaign_of_list = {l.list_id: l.campaign_id for l in snapshot.lists}
    for ch in plan.changes:
        gc = g
        if profiles is not None:
            cid = ch.target if ch.kind == "campaign" else campaign_of_list.get(ch.target) if ch.kind == "list" else None
            gc = profiles.guardrails(cid, g)
        problems.extend(check_change(ch, gc, campaign_of_list=campaign_of_list, snapshot=snapshot))
    if g.get("keep_one_active_list"):
        camp_active = {c.campaign_id: c.active for c in snapshot.campaigns}
        list_active = {l.list_id: l.active for l in snapshot.lists}
        for ch in plan.changes:
            if ch.kind == "campaign" and ch.field == "active":
                camp_active[ch.target] = ch.after
            if ch.kind == "list" and ch.field == "active":
                list_active[ch.target] = ch.after
        touched = {campaign_of_list.get(ch.target) for ch in plan.changes if ch.kind == "list"} | \
                  {ch.target for ch in plan.changes if ch.kind == "campaign"}
        for cid in sorted(c for c in touched if c):
            known = [lid for lid, c in campaign_of_list.items() if c == cid]
            if known and camp_active.get(cid) == "Y" and not any(list_active.get(l) == "Y" for l in known):
                problems.append(f"campaign {cid} would be active with no active list (keep_one_active_list)")
    # never leave the dialer without an active admin-level user
    if users is not None and any(ch.kind == "user" for ch in plan.changes):
        state = {u.user: {"level": u.user_level or 0, "active": u.active} for u in users}
        for ch in plan.changes:
            if ch.kind != "user" or ch.target not in state:
                continue
            if ch.field == "delete":
                state.pop(ch.target)
            elif ch.field == "active":
                state[ch.target]["active"] = ch.after
            elif ch.field == "user_level":
                state[ch.target]["level"] = _int(ch.after) or 0
        before = sum(1 for u in users if (u.user_level or 0) >= ADMIN_LEVEL and u.active == "Y")
        after = sum(1 for s in state.values() if s["level"] >= ADMIN_LEVEL and s["active"] == "Y")
        if after < int(g.get("min_active_admins", 1)) and after < before:
            problems.append(f"this would leave {after} active admin-level user(s); at least "
                            f"{g.get('min_active_admins', 1)} must remain")
    if problems:
        raise GuardrailViolation(problems)
