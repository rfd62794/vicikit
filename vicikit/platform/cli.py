"""`vici modules ...` and `vici events ...` plus mounting each installed module's CLI group."""
from __future__ import annotations

import json

import click


def platform_ctx(click_ctx=None):
    """PlatformContext for the current `vici -c <config>` invocation (for module CLI commands)."""
    from .context import PlatformContext
    root = (click_ctx or click.get_current_context()).find_root().obj
    if root is None or not getattr(root, "config_path", None):
        raise click.ClickException("this command needs -c CONFIG (with a modules: section)")
    return PlatformContext.from_config(root.cfg)


def register(cli):
    @cli.group("modules")
    def modules_grp():
        """Platform modules: list / health / event types."""

    @modules_grp.command("list")
    @click.pass_context
    def modules_list(ctx):
        from .registry import available
        p = platform_ctx(ctx)
        en = {m.name: m for m in p.registry}
        for name, ref in sorted({**available(), **{n: "(config path)" for n in en if n not in available()}}.items()):
            state = "enabled" if name in en else "available"
            if name in p.registry.errors:
                state = "ERROR " + p.registry.errors[name]
            m = en.get(name)
            click.echo(f"{name:12} {state:10} {m.title + ' ' + m.version if m else ref}")

    @modules_grp.command("health")
    @click.pass_context
    def modules_health(ctx):
        p = platform_ctx(ctx)
        click.echo(json.dumps(p.registry.health(p), indent=2, default=str))

    @modules_grp.command("event-types")
    def event_types():
        from .events import documented_types
        for t in documented_types():
            click.echo(f"{t['type']:26} {t['description']}  data={t['data']}")

    @cli.group("events")
    def events_grp():
        """Shared event log."""

    @events_grp.command("tail")
    @click.option("-n", "limit", default=20)
    @click.option("--type", "types", multiple=True, help="glob, e.g. call.*")
    @click.option("--call", "call_id")
    @click.pass_context
    def events_tail(ctx, limit, types, call_id):
        p = platform_ctx(ctx)
        last = p.bus.log.last_seq()
        evs = p.bus.read(max(0, last - limit * 50) if not call_id else 0, types=list(types) or None,
                         limit=10_000, call_id=call_id)[-limit:]
        for e in evs:
            click.echo(e.to_json())

    # mount module CLIs (discovered, not necessarily enabled; they fetch ctx at run time)
    from .registry import _load_ref, available
    for name, ref in available().items():
        try:
            m = _load_ref(ref)
            if m.cli:
                grp = m.cli()
                grp.name = name
                cli.add_command(grp, name)
        except Exception:  # a broken module must not break `vici`
            continue
