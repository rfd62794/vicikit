"""Compliance module: the outbound compliance control plane as a vicikit platform module.

Enable in the client YAML::

    modules:
      compliance:
        mode: enforce                    # or shadow (log what would be blocked, let calls through)
        sellers: {INSURE: brightpath_insurance, "*": default}     # campaign -> the entity whose consent applies
        campaign_modes: {SANDBOX: shadow}
        rules: {internal: {window: "09:00-20:00", max_attempts_24h: 3}}   # tighten only

It registers bus gates ``predial`` (outbound), ``preroute`` (inbound), ``prerecord`` and ``export``, consumes
``call.*`` events (abandon rates, callback consent, DNC dispositions) and adds dashboard pages, ``compliance_*`` MCP
tools and ``vici compliance ...``. Lab use only: synthetic data, no real DNC / RND / carrier. Not legal advice.
"""
from __future__ import annotations

from ...platform.manifest import ModuleManifest, NavItem
from ...compliance.synthetic import SELLERS
from .service import ComplianceService, get_service


def setup(ctx) -> None:
    ctx.extensions["compliance"] = ComplianceService(ctx)


def health(ctx):
    s = get_service(ctx)
    ch = s.chains()
    stale = [v["scope"] for v in s.list_freshness() if v["stale"]]
    return {"ok": ch["ok"], "chains_ok": ch["ok"], "rulepack": s.plane.rules.label(), "mode": s.plane.gate.mode,
            "lists": len(s.store.list_versions(active_only=True)), "stale_lists": stale, "counts": s.store.counts()}


def blueprint(ctx):
    from .views import blueprint as bp
    return bp(ctx)


def tools(ctx):
    from .tools import tools as t
    return t(ctx)


def cli():
    from .cli import group
    return group()


MODULE = ModuleManifest(
    name="compliance", title="Compliance", version="0.2.0", kind="compliance",
    description="Outbound compliance control plane: pre-dial gate, versioned DNC lists, consent/revocation ledger, "
                "calling windows, 3% abandon guard, hash-chained evidence and audit packs.",
    publishes=["compliance.decision", "compliance.consent", "compliance.scrub"],
    consumes=["call.answered", "call.abandoned", "call.callback.requested", "call.dispositioned"],
    gates=["predial", "preroute", "prerecord", "export"],
    nav=[NavItem("Overview", "overview"), NavItem("Check a number", "check"), NavItem("Evidence log", "decisions"),
         NavItem("Lists", "lists"), NavItem("Consent", "consent"), NavItem("Scrub", "scrub"),
         NavItem("Abandon guard", "abandon"), NavItem("Preflight", "preflight"), NavItem("Rule pack", "rules"), NavItem("Audit packs", "audit")],
    setup=setup, blueprint=blueprint, mcp_tools=tools, cli=cli, health=health,
    default_config={"mode": "enforce", "sellers": dict(SELLERS)})
