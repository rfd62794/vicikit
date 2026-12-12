"""PlatformContext: the shared services handed to every module hook."""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from ..core.audit import AuditLog
from .bus import EventBus
from .events import Event
from .registry import ModuleRegistry
from .warehouse import Warehouse

log = logging.getLogger(__name__)

_cache: Dict[str, "PlatformContext"] = {}
_lock = threading.Lock()


class PlatformContext:
    """Shared core for all modules: config, event bus, warehouse, audit, registry, secrets.

    YAML (in the same client config the dialer uses)::

        platform:
          state_dir: state/platform        # events.sqlite, warehouse/, <module>/ state
          timezone: America/New_York
        modules:
          inbound: {ami_port: 5039, ...}   # listing a module enables it; its block is modules.<name>
          compliance: {}
    """

    def __init__(self, *, state_dir="state/platform", modules: Optional[Dict[str, Any]] = None,
                 platform: Optional[Dict[str, Any]] = None, cfg=None, env=None, timezone: Optional[str] = None,
                 backend=None, setup: bool = True, strict: bool = False):
        self.cfg = cfg
        self.settings = dict(platform or {})
        self.state_dir = Path(self.settings.get("state_dir") or state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.timezone = self.settings.get("timezone") or timezone or "America/New_York"
        self._env = env
        self.backend = backend                     # dialer backend when running inside the VICIdial dashboard/MCP
        self.bus = EventBus(self.state_dir / "events.sqlite")
        self.warehouse = Warehouse(self.settings.get("warehouse_dir") or self.state_dir / "warehouse")
        self.audit = AuditLog(self.state_dir / "audit.jsonl")
        self.modules_config: Dict[str, Dict[str, Any]] = {k: (v or {}) for k, v in (modules or {}).items()}
        self.registry = ModuleRegistry().load(self.modules_config, strict=strict)
        self.extensions: Dict[str, Any] = {}       # modules may stash runtime objects here under their own name
        if setup:
            self.registry.setup(self)
            for m in self.registry:
                if m.name not in self.registry.errors:
                    try:
                        self.bus.publish(Event(type="platform.module.started", source=m.name,
                                               data={"version": m.version}))
                    except Exception:  # pragma: no cover
                        pass

    # ----------------------------------------------------------- construction
    @classmethod
    def from_config(cls, cfg, *, backend=None, cached: bool = True, **kw) -> "PlatformContext":
        raw = getattr(cfg, "raw", None) or {}
        key = f"{getattr(cfg, 'path', None)}::{getattr(cfg, 'name', '')}"
        with _lock:
            if cached and key in _cache:
                ctx = _cache[key]
                if backend is not None and ctx.backend is None:
                    ctx.backend = backend
                return ctx
            plat = dict(raw.get("platform") or {})
            plat.setdefault("state_dir", str(Path(cfg.state_dir) / "platform"))
            ctx = cls(platform=plat, modules=raw.get("modules") or {}, cfg=cfg, timezone=cfg.timezone,
                      backend=backend, **kw)
            if cached:
                _cache[key] = ctx
            return ctx

    @staticmethod
    def enabled_in(cfg) -> bool:
        return bool((getattr(cfg, "raw", None) or {}).get("modules"))

    # ----------------------------------------------------------- helpers for modules
    def env(self) -> Dict[str, str]:
        if self._env is not None:
            return dict(self._env)
        if self.cfg is not None:
            return self.cfg.env()
        return dict(os.environ)

    def module_config(self, name: str) -> Dict[str, Any]:
        m = self.registry.get(name)
        base = dict(m.default_config) if m else {}
        base.update(self.modules_config.get(name) or {})
        return base

    def module_state(self, name: str) -> Path:
        d = self.state_dir / name
        d.mkdir(parents=True, exist_ok=True)
        return d

    def publish(self, ev: Event) -> Event:
        return self.bus.publish(ev)


def reset_cache():
    with _lock:
        _cache.clear()
