"""Industry presets for the CRM: use the ``industries`` module/package when installed, plus YAML dirs from config.

CRM only needs these preset keys (all optional; falls back to a generic sales pipeline): ``name``, ``title``,
``vertical``, ``statuses``, ``crm_pipeline``, ``funnel``, ``cadence`` (retry rules, speed-to-lead, max attempts),
``lists`` (tiers), ``compliance.ruleset``, ``lab.campaign_id``, ``generator``.
"""
from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

GENERIC: Dict[str, Any] = {
    "name": "generic", "title": "Generic sales", "vertical": "general",
    "statuses": [], "crm_pipeline": ["New", "Contacted", "Qualified", "Proposal", "Won"],
    "cadence": {"speed_to_lead_sec": 300, "max_attempts": 8, "max_attempts_per_day": 3,
                "retry_minutes": {"NA": 120, "B": 30, "AM": 240, "AA": 240, "DROP": 20, "CALLBK": 0}},
    "lists": [{"tier": "web", "list_type": "WEB", "name": "Web leads", "source": "web_form", "share": 1.0,
               "rank": [30, 90], "age_days": [0, 14], "consent_rate": 1.0, "consent_type": "pewc"}],
    "compliance": {"ruleset": "tcpa_telemarketing"}, "lab": {"campaign_id": "ICRM"},
}


def _industries_registry():
    for mod in ("vicikit.industries.registry", "vicikit.modules.industries.registry"):
        try:
            return importlib.import_module(mod)
        except ImportError:
            continue
    return None


def industries_available() -> bool:
    return _industries_registry() is not None


def load_dir(path) -> Dict[str, Dict[str, Any]]:
    import yaml
    out: Dict[str, Dict[str, Any]] = {}
    p = Path(path)
    for f in sorted(list(p.glob("*.yaml")) + list(p.glob("*.yml"))) if p.is_dir() else []:
        try:
            d = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
            if isinstance(d, dict) and d.get("name"):
                out[d["name"]] = d
        except Exception as e:  # a bad file must not take the CRM down
            log.warning("skipping preset %s: %s", f, e)
    return out


def load_all(dirs: Optional[List[str]] = None, *, use_industries: bool = True) -> Dict[str, Dict[str, Any]]:
    """name -> preset. Order of precedence (later wins): generic, industries module, ``presets_dir`` YAML."""
    out: Dict[str, Dict[str, Any]] = {"generic": GENERIC}
    reg = _industries_registry() if use_industries else None
    if reg is not None:
        try:
            out.update(reg.presets(list(dirs) if dirs else None, strict=False))
        except TypeError:
            out.update(reg.presets())
        except Exception as e:
            log.warning("industries registry unavailable: %s", e)
    for d in dirs or []:
        out.update(load_dir(d))
    return out


def lead_generator(preset: Dict[str, Any], **kw):
    """The industries module's LeadGenerator when available (None otherwise)."""
    for mod in ("vicikit.industries.leadgen", "vicikit.modules.industries.leadgen"):
        try:
            return importlib.import_module(mod).LeadGenerator(preset, **kw)
        except ImportError:
            continue
        except Exception as e:      # preset not generator-ready (e.g. built-in generic): caller falls back
            log.debug("LeadGenerator unavailable for %s: %s", preset.get("name"), e)
            return None
    return None
