"""Platform module ``industries``: industry presets (components, lead handling, fake lead data) as MCP tools + CLI.

Enable in client YAML:  ``modules: {industries: {}}``. The dashboard pages and MCP tools are read-only: they never touch a
dialer; ``profile`` returns a ``campaigns:`` entry for core/profiles.py that an admin can apply through the normal confirm
flow. Loading a preset's lists and synthetic leads into the simulator/lab by slot is the explicit CLI action
``vici industries load <slot|name> --apply`` (dry run by default, localhost only).
"""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from vicikit.platform import ModuleManifest, NavItem, ToolSpec

from vicikit.industries import docs, loader, registry
from vicikit.industries.leadgen import LeadGenerator


def _list(actor) -> List[Dict[str, Any]]:
    return [{k: v for k, v in registry.summary(p).items() if k != "components"} for p in registry.presets().values()]


def _get(actor, name: str) -> Dict[str, Any]:
    p = registry.get(name)
    return {k: v for k, v in p.items() if not k.startswith("_")}


def _sample(actor, name: str, n: int = 5, seed: int = 20261129, tier: Optional[str] = None) -> List[Dict[str, Any]]:
    """n synthetic leads (max 200) for industry ``name``; optional quality tier."""
    return list(LeadGenerator(registry.get(name), seed=seed).rows(max(1, min(int(n), 200)), only_tier=tier))


def _profile(actor, name: str) -> Dict[str, Any]:
    return registry.campaign_profile(registry.get(name))


def _load_plan(actor, industry: str, leads: int = 20) -> Dict[str, Any]:
    """Read-only: what ``vici industries load`` would create for a slot number or industry name."""
    return loader.plan(loader.resolve(industry), leads=max(0, min(int(leads), 5000)))


def _slots(actor) -> List[Dict[str, Any]]:
    return [{"slot": p["lab"]["slot"], "name": p["name"], "campaign_id": p["lab"]["campaign_id"],
             "lists": registry.list_ids(p)} for p in sorted(registry.presets().values(), key=lambda p: p["lab"]["slot"])]


def tools(ctx) -> List[ToolSpec]:
    return [
        ToolSpec("list", _list, "List industry presets with campaign id, objective, ruleset and lead tiers."),
        ToolSpec("get", _get, "Full preset for one industry: statuses, cadence, lists, compliance, IVR, QA scorecard, generator."),
        ToolSpec("sample_leads", _sample, "Generate n (<=200) synthetic leads for an industry; deterministic per seed."),
        ToolSpec("load_plan", _load_plan, "Read-only plan to load an industry (slot number or name) into the simulator/lab: campaign, lists, settings."),
        ToolSpec("slots", _slots, "Lab slot map: slot -> industry, campaign id and list ids (lists 3020+4*slot)."),
        ToolSpec("profile", _profile, "A campaigns: profile entry derived from the preset (objective, guardrails, list types)."),
    ]


def health(ctx) -> Dict[str, Any]:
    probs = registry.problems(registry.presets(strict=False))
    return {"ok": not probs, "presets": len(registry.presets(strict=False)), "problems": probs}


def cli():
    import click

    @click.group("industries")
    def grp():
        """Industry presets and synthetic lead data."""

    @grp.command("list")
    def _ls():
        for n, p in registry.presets().items():
            click.echo(f"{n:24} {p['lab']['campaign_id']:8} {p['funnel']['objective']:12} {p['compliance']['ruleset']:20} {p['title']}")

    @grp.command("show")
    @click.argument("name")
    def _show(name):
        click.echo(json.dumps(_get(None, name), indent=2, default=str))

    @grp.command("table")
    def _table():
        click.echo(docs.table())

    @grp.command("docs")
    @click.option("-o", "--out", default="docs/industries/INDUSTRY_PRESETS.md")
    def _docs(out):
        with open(out, "w") as f:
            f.write(docs.render() + "\n")
        click.echo(f"wrote {out}")

    @grp.command("generate")
    @click.argument("name")
    @click.option("-n", "rows", default=1000, show_default=True)
    @click.option("-o", "--out", required=True, help="output .csv or .parquet")
    @click.option("--seed", default=20261129)
    @click.option("--tier")
    @click.option("--workers", default=1)
    def _gen(name, rows, out, seed, tier, workers):
        from vicikit.industries.leadgen import generate
        click.echo(json.dumps(generate(registry.get(name), rows, out, seed=seed, only_tier=tier, workers=workers), default=str))

    def _root():
        return click.get_current_context().find_root().obj

    @grp.command("slots")
    def _slots_cmd():
        for r in _slots(None):
            click.echo(f"slot {r['slot']:2}  {r['name']:24} {r['campaign_id']:8} lists {','.join(r['lists'].values())}")

    @grp.command("load")
    @click.argument("industry")
    @click.option("--leads", default=20, show_default=True, help="synthetic leads to add, spread over the tiers")
    @click.option("--seed", default=20261129, show_default=True)
    @click.option("--campaign", help="load into this existing campaign instead of the preset's own (lists stay slot-derived)")
    @click.option("--activate", is_flag=True, help="create the lists active (default: inactive)")
    @click.option("--no-settings", is_flag=True, help="do not push the preset's dial method/level/hopper to the campaign")
    @click.option("--create-campaign", is_flag=True,
                  help="create the campaign via the lab admin form (needs VICI_LAB_ADMIN_USER / VICI_LAB_ADMIN_PASS, localhost only)")
    @click.option("--apply", "do_apply", is_flag=True, help="actually write (default is a dry run)")
    def _load(industry, leads, seed, campaign, activate, no_settings, create_campaign, do_apply):
        """Load an industry preset into the dialer by lab slot (number) or name: lists, synthetic leads, campaign settings."""
        import os
        root = _root()
        factory = None
        if create_campaign:
            u, pw = os.environ.get("VICI_LAB_ADMIN_USER"), os.environ.get("VICI_LAB_ADMIN_PASS")
            if not (u and pw):
                raise click.ClickException("--create-campaign needs VICI_LAB_ADMIN_USER and VICI_LAB_ADMIN_PASS in the environment")
            factory = loader.lab_campaign_factory(root.vici.base_url, u, pw)
        try:
            rep = loader.load(root.vici if do_apply else None, industry, leads=leads, seed=seed, apply=do_apply,
                              activate=activate, apply_settings=not no_settings, campaign=campaign, create_campaign=factory)
        except loader.LoadError as e:
            raise click.ClickException(str(e))
        click.echo(json.dumps(rep, indent=2, default=str))

    @grp.command("unload")
    @click.argument("industry")
    @click.option("--apply", "do_apply", is_flag=True)
    def _unload(industry, do_apply):
        """Delete the slot's lists and leads from the dialer (never the campaign). Dry run unless --apply."""
        try:
            rep = loader.unload(_root().vici if do_apply else None, industry, apply=do_apply)
        except loader.LoadError as e:
            raise click.ClickException(str(e))
        click.echo(json.dumps(rep, indent=2))

    return grp


def blueprint(ctx):
    from .views import blueprint as bp
    return bp(ctx)


MODULE = ModuleManifest(
    name="industries", title="Industry presets", version="0.1.0", kind="other",
    description="Per-industry call-center presets: components, lead handling, dispositions, compliance notes and "
                "synthetic lead generators (synthetic only).",
    nav=[NavItem("Presets", "index")], blueprint=blueprint, mcp_tools=tools, cli=cli, health=health)
