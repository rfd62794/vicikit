"""vicikit ``crm`` module: built-in CRM (contacts, leads, accounts, dispositions, callbacks, pipelines, lead history from
call events, screen-pop, compliance-gated click-to-dial) on top of platform core v1.

Enable in the client YAML::

    modules:
      crm:
        presets_dir: [/path/to/extra/industry/presets]   # optional; the `industries` module is used when installed
        auto_create_inbound: true          # stub lead for unknown inbound callers
        abandoned_callback_min: 10         # queue a return call for abandoned inbound calls (0/false = off)
        tenant_industry: {clinic: medicare_aca}   # map tenant/campaign/queue -> industry preset
"""
from __future__ import annotations

from ...platform import ModuleManifest, NavItem
from .service import CrmError, CrmService  # noqa: F401

DEFAULTS = {"presets_dir": [], "use_industries": True, "auto_create_inbound": True, "abandoned_callback": True,
            "abandoned_callback_min": 10, "callback_default_min": 15, "callback_grace_min": 120,
            "purpose": "telemarketing", "purpose_by_ruleset": {}, "tenant_industry": {}, "default_industry": None,
            "catch_up": True,
            "dialer": {"mode": "off", "require_gate": True, "live": True, "agents": None, "phone_code": "1"}}


def service(ctx) -> CrmService:
    svc = ctx.extensions.get("crm")
    if svc is None:
        raise RuntimeError("crm module is not enabled in this platform context")
    return svc


def setup(ctx):
    svc = CrmService(ctx, ctx.module_config("crm"))
    ctx.extensions["crm"] = svc
    svc.attach()
    dcfg = {**DEFAULTS["dialer"], **(svc.cfg.get("dialer") or {})}
    if (dcfg.get("mode") or "off") != "off":
        from .dialer_adapter import ClickToDialAdapter, make_dialer
        svc.c2d = ClickToDialAdapter(svc, make_dialer(ctx, dcfg), require_gate=bool(dcfg.get("require_gate", True)),
                                     default_agent=dcfg.get("default_agent"))
        if dcfg.get("live", True):
            svc.c2d.attach_live()
    if svc.cfg.get("catch_up", True):
        try:
            svc.sync_events()
        except Exception:      # never block startup on history catch-up
            pass


def health(ctx):
    return service(ctx).health()


def _blueprint(ctx):
    from .web import make_blueprint
    return make_blueprint(ctx)


def _tools(ctx):
    from .tools import tools
    return tools(ctx)


def _cli():
    from .cli import crm_group
    return crm_group()


MODULE = ModuleManifest(
    name="crm", title="CRM", version="0.1.0", kind="crm",
    description="Contacts, leads, accounts, dispositions, callbacks, pipelines, lead history from call events, "
                "agent screen-pop and compliance-gated click-to-dial.",
    publishes=["crm.activity", "crm.screenpop", "crm.click_to_dial", "crm.click_to_dial.result"],
    consumes=["call.*", "qa.*", "compliance.decision", "crm.click_to_dial"], gates=[], requires=[],
    nav=[NavItem("Overview", "home"), NavItem("Leads", "leads"), NavItem("Pipeline", "pipeline"),
         NavItem("Callbacks", "callbacks"), NavItem("Contacts", "contacts"), NavItem("Screen-pop", "screenpop"),
         NavItem("Industries", "industries"), NavItem("Import", "import_page", admin_only=True)],
    setup=setup, blueprint=_blueprint, mcp_tools=_tools, cli=_cli, health=health, default_config=DEFAULTS)
