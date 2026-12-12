"""Module manifest: the one contract every vicikit module implements.

A module is a Python package that exposes ``MODULE = ModuleManifest(...)``. The platform finds it in one of three
ways (first match wins): a sub-package of ``vicikit.modules`` (``vicikit/modules/<name>/__init__.py``), an
installed distribution's ``vicikit.modules`` entry point, or an explicit ``modules.<name>.path: pkg.mod:MODULE``
in the client YAML. A module is *enabled* only when the YAML lists it under ``modules:``.

Everything a module adds is namespaced by ``name``:
  dashboard blueprint ``<name>`` mounted at ``/m/<name>``  ·  MCP tools ``<name>_<tool>``  ·  CLI ``vici <name> ...``
  config ``modules.<name>.*``  ·  state dir ``<platform state>/<name>/``  ·  warehouse tables ``<name>_*``
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

KINDS = ("dialer", "inbound", "compliance", "qa", "crm", "integration", "other")


@dataclass
class NavItem:
    label: str
    endpoint: str                   # endpoint *inside* the module blueprint, e.g. "wallboard" -> "<name>.wallboard"
    admin_only: bool = False


@dataclass
class ToolSpec:
    """One MCP tool. ``fn(actor, **kwargs)``; the platform prepends the caller's ``Actor`` and namespaces the name.

    Type-annotate the kwargs: the MCP input schema is derived from them. ``write=True`` tools are only exposed to
    admin clients when the MCP server allows writes; destructive changes should follow the propose/confirm pattern
    (return a preview + token, apply on a second call)."""
    name: str
    fn: Callable[..., Any]
    description: str
    write: bool = False
    destructive: bool = False


@dataclass
class ModuleManifest:
    name: str                                       # slug: [a-z][a-z0-9_]*
    title: str
    version: str = "0.1.0"
    kind: str = "other"
    description: str = ""
    publishes: List[str] = field(default_factory=list)   # event types/patterns it emits (docs + `vici modules`)
    consumes: List[str] = field(default_factory=list)    # event patterns it subscribes to
    gates: List[str] = field(default_factory=list)       # gate names it implements (e.g. "predial", "preroute")
    requires: List[str] = field(default_factory=list)    # other modules that must be enabled
    nav: List[NavItem] = field(default_factory=list)
    # hooks (all optional). ``ctx`` is the PlatformContext.
    setup: Optional[Callable[[Any], None]] = None              # register subscribers / gates, open stores
    blueprint: Optional[Callable[[Any], Any]] = None           # -> flask.Blueprint (name must equal module name)
    mcp_tools: Optional[Callable[[Any], List[ToolSpec]]] = None
    cli: Optional[Callable[[], Any]] = None                    # -> click.Group; get ctx at run time via platform_ctx()
    health: Optional[Callable[[Any], Dict[str, Any]]] = None
    default_config: Dict[str, Any] = field(default_factory=dict)

    def validate(self) -> "ModuleManifest":
        import re
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", self.name):
            raise ValueError(f"module name {self.name!r} must be a lowercase slug")
        if self.kind not in KINDS:
            raise ValueError(f"module kind must be one of {KINDS}")
        return self

    def summary(self) -> Dict[str, Any]:
        return {"name": self.name, "title": self.title, "version": self.version, "kind": self.kind,
                "description": self.description, "publishes": self.publishes, "consumes": self.consumes,
                "gates": self.gates, "requires": self.requires,
                "has": [h for h in ("setup", "blueprint", "mcp_tools", "cli", "health") if getattr(self, h)]}
