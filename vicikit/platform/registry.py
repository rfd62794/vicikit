"""Module discovery + wiring into the dashboard, MCP server and CLI."""
from __future__ import annotations

import functools
import importlib
import inspect
import logging
import pkgutil
import typing
from typing import Any, Dict, List, Optional

from .bus import Decision
from .manifest import ModuleManifest, ToolSpec

log = logging.getLogger(__name__)
ENTRY_POINT_GROUP = "vicikit.modules"


def _load_ref(ref: str) -> ModuleManifest:
    mod, _, attr = ref.partition(":")
    obj = getattr(importlib.import_module(mod), attr or "MODULE")
    return obj() if callable(obj) and not isinstance(obj, ModuleManifest) else obj


def available() -> Dict[str, str]:
    """name -> import ref for every module the platform can find (enabled or not)."""
    found: Dict[str, str] = {}
    try:
        import vicikit.modules as pkg
        for m in pkgutil.iter_modules(pkg.__path__):
            if m.ispkg and not m.name.startswith("_"):
                found[m.name] = f"vicikit.modules.{m.name}:MODULE"
    except ImportError:  # pragma: no cover
        pass
    try:
        from importlib.metadata import entry_points
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            found.setdefault(ep.name, ep.value)
    except Exception:  # pragma: no cover
        pass
    return found


class ModuleRegistry:
    def __init__(self):
        self.modules: Dict[str, ModuleManifest] = {}
        self.errors: Dict[str, str] = {}

    def add(self, m: ModuleManifest) -> ModuleManifest:
        m.validate()
        if m.name in self.modules:
            raise ValueError(f"module {m.name} registered twice")
        self.modules[m.name] = m
        return m

    def load(self, enabled: Dict[str, Dict[str, Any]], *, strict: bool = False) -> "ModuleRegistry":
        refs = available()
        for name, mcfg in (enabled or {}).items():
            mcfg = mcfg or {}
            if mcfg.get("enabled", True) is False:
                continue
            ref = mcfg.get("path") or refs.get(name)
            try:
                if not ref:
                    raise ImportError(f"no module named {name!r} (looked in vicikit.modules and entry points)")
                m = _load_ref(ref)
                if m.name != name:
                    raise ValueError(f"{ref} declares name {m.name!r}, config says {name!r}")
                self.add(m)
            except Exception as e:
                if strict:
                    raise
                log.error("module %s failed to load: %s", name, e)
                self.errors[name] = f"{e.__class__.__name__}: {e}"
        for m in self.modules.values():
            missing = [r for r in m.requires if r not in self.modules and r != "dialer"]
            if missing:
                self.errors[m.name] = f"requires {missing}"
        return self

    def __iter__(self):
        return iter(self.modules.values())

    def __contains__(self, name):
        return name in self.modules

    def get(self, name: str) -> Optional[ModuleManifest]:
        return self.modules.get(name)

    # ----------------------------------------------------------- lifecycle
    def setup(self, ctx) -> None:
        for m in self:
            if m.setup:
                try:
                    m.setup(ctx)
                except Exception as e:
                    log.exception("module %s setup failed", m.name)
                    self.errors[m.name] = f"setup: {e}"
        if "compliance" in self.errors:       # asked for and not running: refuse calls, don't fall back to "no gate"
            def refuse(_payload):
                return Decision(False, ["COMPLIANCE_NOT_LOADED"])
            for name in ("predial", "export"):
                ctx.bus.register_gate(name, refuse, name="compliance")

    def health(self, ctx) -> Dict[str, Any]:
        out = {}
        for m in self:
            h = {"ok": m.name not in self.errors, "error": self.errors.get(m.name)}
            if m.health and m.name not in self.errors:
                try:
                    h.update(m.health(ctx))
                except Exception as e:
                    h.update(ok=False, error=str(e))
            out[m.name] = h
        for n, e in self.errors.items():
            out.setdefault(n, {"ok": False, "error": e})
        return out

    # ----------------------------------------------------------- dashboard
    def init_app(self, app, ctx) -> None:
        """Mount each module blueprint at /m/<name> and expose ``module_nav`` to every template."""
        from flask import request, url_for
        mounted = []
        for m in self:
            if not m.blueprint:
                continue
            try:
                bp = m.blueprint(ctx)
                if bp.name != m.name:
                    raise ValueError(f"blueprint name {bp.name!r} must equal module name {m.name!r}")
                _require_login(bp, public=getattr(bp, "public_endpoints", ()))
                app.register_blueprint(bp, url_prefix=f"/m/{m.name}")
                mounted.append(m)
            except Exception as e:
                log.exception("module %s blueprint failed", m.name)
                self.errors[m.name] = f"blueprint: {e}"
        app.extensions["vicikit_platform"] = ctx

        @app.context_processor
        def _module_nav():
            from flask import session
            items, active = [], None
            ep = request.endpoint or ""
            for m in mounted:
                subs = []
                for n in m.nav:
                    if n.admin_only and session.get("role") != "admin":
                        continue
                    full = f"{m.name}.{n.endpoint}"
                    try:
                        subs.append({"label": n.label, "url": url_for(full), "on": ep == full})
                    except Exception:
                        continue
                if not subs:
                    continue
                on = ep.startswith(m.name + ".")
                items.append({"name": m.name, "label": m.title, "url": subs[0]["url"], "on": on, "subnav": subs})
                if on:
                    active = items[-1]
            return {"module_nav": items, "module_active": active, "platform": ctx}

    # ----------------------------------------------------------- MCP
    def register_mcp(self, server, ctx, *, who, run, actor_for, writer_for, annotations) -> List[str]:
        """Register every module's ToolSpecs on a FastMCP-style server as ``<module>_<tool>``."""
        RO, WR, DESTR = annotations
        names = []
        for m in self:
            if not m.mcp_tools:
                continue
            try:
                specs = m.mcp_tools(ctx) or []
            except Exception as e:
                log.exception("module %s mcp_tools failed", m.name)
                self.errors[m.name] = f"mcp: {e}"
                continue
            for spec in specs:
                full = f"{m.name}_{spec.name}"
                server.tool(name=full, annotations=DESTR if spec.destructive else (WR if spec.write else RO),
                            description=f"[{m.title}] {spec.description}")(
                    _mcp_wrapper(spec, who=who, run=run, actor_for=writer_for if spec.write else actor_for))
                names.append(full)
        return names

    # ----------------------------------------------------------- CLI
    def summaries(self) -> List[Dict[str, Any]]:
        return [m.summary() for m in self]


def _require_login(bp, public=()):
    """Every module page sits behind the core dashboard login (same session, roles and CSRF as core pages).
    A module may list endpoints in ``bp.public_endpoints`` (e.g. a TV wallboard with its own token check)."""
    from flask import g, redirect, request, session, url_for

    @bp.before_request
    def _platform_auth():
        ep = (request.endpoint or "").split(".", 1)[-1]
        if ep in public:
            return None
        if not session.get("user"):
            return redirect(url_for("login", next=request.path))
        g.user, g.role = session["user"], session.get("role", "viewer")
        return None


def _mcp_wrapper(spec: ToolSpec, *, who, run, actor_for):
    """Build ``tool(ctx: Context, **kwargs)`` whose signature/types mirror ``spec.fn(actor, **kwargs)``."""
    fn = spec.fn
    sig = inspect.signature(fn)
    try:
        hints = typing.get_type_hints(fn)
    except Exception:
        hints = {}
    params = list(sig.parameters.values())[1:]  # drop actor
    try:
        from mcp.server.mcpserver import Context
    except Exception:  # pragma: no cover
        Context = Any
    new_params = [inspect.Parameter("ctx", inspect.Parameter.POSITIONAL_OR_KEYWORD, annotation=Context)]
    ann = {"ctx": Context}
    for p in params:
        t = hints.get(p.name, Any)
        new_params.append(p.replace(annotation=t, kind=inspect.Parameter.POSITIONAL_OR_KEYWORD))
        ann[p.name] = t
    ret = hints.get("return", Any)

    def tool(ctx, **kw):
        client = who(ctx)
        return run(lambda: fn(actor_for(client), **kw))

    tool.__name__ = spec.name
    tool.__doc__ = spec.description
    tool.__signature__ = inspect.Signature(new_params, return_annotation=ret)
    tool.__annotations__ = {**ann, "return": ret}
    return tool
