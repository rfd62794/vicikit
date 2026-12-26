"""MCP tools + CLI for the inbound module (thin wrappers over Stats/Store)."""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import click

from ...platform import ToolSpec
from ...platform.cli import platform_ctx
from . import tenants as T
from .sim import OfflineSim
from .web import get_runtime


def _rt(ctx):
    rt = get_runtime(ctx)
    rt["store"].sync()
    return rt["stats"]


def mcp_tools(ctx):
    def wallboard(actor, window: str = "today", tenant: str = "") -> dict:
        w = _rt(ctx).wallboard(window, tenant or None)
        return {"window": w["window"], "totals": w["totals"], "queues": w["queues"], "agent_counts": w["agent_counts"],
                "tenants": w["tenants"]}

    def calls(actor, window: str = "today", tenant: str = "", queue: str = "", status: str = "", limit: int = 25) -> list:
        s = _rt(ctx)
        rows = s.calls(s.since(window), tenant or None, queue or None, status or None, limit=min(limit, 200))
        return [{k: r[k] for k in ("call_id", "tenant", "ani", "queue", "agent", "wait", "talk", "status", "result", "outcome",
                                   "abandon_reason", "disposition", "offered")} for r in rows]

    def call_detail(actor, call_id: str) -> dict:
        s = _rt(ctx)
        c = s.call(call_id)
        if not c:
            return {"error": "unknown call_id"}
        c["events"] = [e.to_dict() for e in ctx.bus.read(call_id=call_id, limit=300)]
        return c

    def ivr_funnel(actor, window: str = "today", tenant: str = "") -> list:
        s = _rt(ctx)
        return s.ivr_funnel(s.since(window), tenant or None)

    def agents(actor, window: str = "today", tenant: str = "") -> list:
        s = _rt(ctx)
        return s.agents(s.since(window), tenant or None)

    def simulate_history(actor, days: int = 2, seed: int = 7) -> dict:
        evs = OfflineSim(ctx, seed=seed).generate(days=max(1, min(days, 14)))
        ctx.audit.write(action="inbound.simulate_history", user=actor.label(), days=days, events=len(evs))
        return {"events": len(evs), "days": days, "system": "sim"}

    return [ToolSpec("wallboard", wallboard, "Live inbound wallboard: queues, SLA, abandon rate, ASA/AHT, agents (window: today|hour|4h|24h|7d|all)."),
            ToolSpec("calls", calls, "Recent inbound calls (filter by tenant, queue, status answered|abandoned|self-service|callback|blocked|live)."),
            ToolSpec("call_detail", call_detail, "One call: summary, IVR path and every vicikit.event/1 event."),
            ToolSpec("ivr_funnel", ivr_funnel, "IVR menu usage, exits and containment per business line."),
            ToolSpec("agents", agents, "Agent roster with live state and handled calls."),
            ToolSpec("simulate_history", simulate_history, "Generate synthetic inbound history onto the bus (system=sim).", write=True)]


def health(ctx) -> Dict[str, Any]:
    p = ctx.module_state("inbound") / "runtime.json"
    out: Dict[str, Any] = {"ok": True, "bridge": "not running", "call_events": ctx.bus.log.count("call.") if ctx.bus.log else 0}
    if p.exists():
        try:
            hb = json.loads(p.read_text())
            age = time.time() - hb.get("ts", 0)
            out.update(bridge="running" if age < 15 else f"stale ({age:.0f}s)", ami=hb.get("ami_connected"), published=hb.get("published"))
        except (OSError, ValueError, TypeError, AttributeError):   # unreadable / half-written / not a JSON object
            out["bridge"] = "heartbeat unreadable"
    return out


def cli_group():
    @click.group("inbound")
    def grp():
        """Inbound call center (Asterisk/FreePBX): wallboard, calls, IVR funnel, simulators, bridge."""

    @grp.command("status")
    @click.option("--window", default="today")
    def status(window):
        ctx = platform_ctx()
        w = _rt(ctx).wallboard(window)
        t = w["totals"]
        click.echo(f"window={window} offered={t['offered']} answered={t['answered']} abandoned={t['abandoned']} "
                   f"SL={t['sla_pct']}% abandon={t['abandon_pct']}% ASA={t['asa']}s AHT={t['aht']}s waiting={t['waiting']}")
        for q in w["queues"]:
            click.echo(f"  {q['queue']:16} offered={q['offered']:4} ans={q['answered']:4} ab={q['abandoned']:3} SL={q['sla_pct']} "
                       f"ASA={q['asa']} waiting={q['waiting']} agents={q['agents']}")

    @grp.command("calls")
    @click.option("--window", default="today")
    @click.option("--tenant")
    @click.option("--status", "st")
    @click.option("-n", "limit", default=20)
    def calls(window, tenant, st, limit):
        ctx = platform_ctx()
        s = _rt(ctx)
        for r in s.calls(s.since(window), tenant, None, st, limit=limit):
            click.echo(f"{r['call_id']:28} {r['tenant']:8} {r['ani']} q={r['queue']} agent={r['agent']} wait={r['wait']} talk={r['talk']} {r['result'] or r['status']} {r['disposition'] or ''}")

    @grp.command("ivr")
    @click.option("--window", default="today")
    def ivr(window):
        ctx = platform_ctx()
        s = _rt(ctx)
        click.echo(json.dumps(s.ivr_funnel(s.since(window)), indent=1))

    @grp.command("simulate-history")
    @click.option("--days", default=2)
    @click.option("--seed", default=7)
    def sim_hist(days, seed):
        ctx = platform_ctx()
        evs = OfflineSim(ctx, seed=seed).generate(days=days)
        click.echo(f"published {len(evs)} synthetic events (system=sim)")

    @grp.command("rebuild")
    def rebuild():
        ctx = platform_ctx()
        click.echo(f"replayed {get_runtime(ctx)['store'].rebuild()} events into facts.sqlite")

    @grp.command("render-config")
    @click.argument("outdir")
    @click.option("--credentials", default="/workspace/inbound-ivr-lab/credentials.env")
    def render_config(outdir, credentials):
        from .labgen import read_env, render
        click.echo("\n".join(render(outdir, read_env(credentials))))

    @grp.command("serve")
    @click.option("--credentials", default="/workspace/inbound-ivr-lab/credentials.env")
    @click.option("--no-login", is_flag=True)
    def serve(credentials, no_login):
        """Run the AMI bridge + FastAGI hooks (inside the lab pod: lab/inbound/ns.sh runbox ... vici inbound serve)."""
        import asyncio
        from .runtime import InboundRuntime, load_credentials
        ctx = platform_ctx()
        asyncio.run(InboundRuntime(ctx, env=load_credentials(credentials)).serve(login=not no_login))

    @grp.command("lab-sim")
    @click.option("--seconds", default=120)
    @click.option("--rate", default=0.25, help="average calls per second")
    @click.option("--storm-at", type=float, default=None, help="seconds into the run to fire an outage-storm burst")
    @click.option("--seed", default=11)
    @click.option("--credentials", default="/workspace/inbound-ivr-lab/credentials.env")
    def lab_sim(seconds, rate, storm_at, seed, credentials):
        """Drive the REAL Asterisk lab with synthetic callers through the fake carrier (run inside the pod)."""
        import asyncio
        from .runtime import InboundRuntime, load_credentials
        from .sim import LiveSim
        ctx = platform_ctx()

        async def go():
            rt = InboundRuntime(ctx, env=load_credentials(credentials))
            await rt.connect()
            rt.ami.on_event = None      # the bridge (`serve`) is the one publisher; a second mapper would double every event
            await LiveSim(rt, seed).run(seconds=seconds, rate=rate, burst_at=storm_at)
            await asyncio.sleep(8)
            await rt.ami.close()
        asyncio.run(go())

    return grp
