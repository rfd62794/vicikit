"""vicikit inbound module: FreePBX/Asterisk inbound call-center (IVR, queues/ACD, agents) -> vicikit.event/1.

Pieces: ``labgen`` renders the Asterisk 22 lab config; ``runtime`` bridges AMI/AGI to the platform bus; ``mapper``
turns Asterisk events into ``vicikit.event/1``; ``store``/``stats`` derive wallboard metrics from the event log;
``web``/``tools`` are the dashboard, MCP and CLI surfaces; ``sim`` generates synthetic traffic (live and offline).
"""
from __future__ import annotations

from ...platform import Decision, ModuleManifest, NavItem


def setup(ctx):
    cfg = ctx.module_config("inbound")
    blocked = {str(x) for x in cfg.get("blocked_ani") or []}
    if blocked:
        def blocklist(p):
            if p.get("direction") == "inbound" and p.get("ani") in blocked:
                return Decision(False, ["inbound-blocklist"])
            return Decision(True)
        ctx.bus.register_gate("preroute", blocklist, name="inbound-blocklist")


def _blueprint(ctx):
    from .web import blueprint
    return blueprint(ctx)


def _tools(ctx):
    from .tools import mcp_tools
    return mcp_tools(ctx)


def _cli():
    from .tools import cli_group
    return cli_group()


def _health(ctx):
    from .tools import health
    return health(ctx)


MODULE = ModuleManifest(
    name="inbound", title="Inbound", kind="inbound", version="0.1.0",
    description="FreePBX/Asterisk inbound call center: IVR, queues/ACD, agents, callbacks, recordings.",
    publishes=["call.*", "agent.state"], consumes=["compliance.decision"], gates=[],
    nav=[NavItem("Wallboard", "wallboard"), NavItem("Calls", "calls"), NavItem("IVR", "ivr"), NavItem("Agents", "agents"),
         NavItem("Lab", "settings", admin_only=True)],
    setup=setup, blueprint=_blueprint, mcp_tools=_tools, cli=_cli, health=_health,
    default_config={"system": "asterisk", "recording": True, "callback_delay": 10, "recordings_dir": "/opt/ivrlab/recordings"})
