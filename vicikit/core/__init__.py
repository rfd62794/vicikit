"""One admin service layer shared by the web console, the CLI, the job runner and the MCP server.

Every read and every change goes through :class:`AdminService`: the same
role/scope checks (RBAC), the same guardrails, the same preview -> confirm
plans and the same audit log, whoever the actor is.
"""
from .actor import Actor
from .audit import AuditLog
from .guardrails import GuardrailViolation
from .service import AdminService, Change, DialerService, Plan, Snapshot

__all__ = ["Actor", "AdminService", "AuditLog", "Change", "DialerService", "GuardrailViolation", "Plan", "Snapshot"]
