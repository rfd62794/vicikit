"""Load and merge selector profiles (YAML)."""
from __future__ import annotations

import copy
import os
from pathlib import Path
from typing import Any, Dict, Optional, Union

import yaml

from ..errors import ConfigError

PROFILE_DIR = Path(__file__).parent / "profiles"


def deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def load_profile(profile: Union[str, os.PathLike, None] = None,
                 overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Load a profile by built-in name ("default") or file path, then apply overrides.

    A custom profile file may set ``extends: default`` and list only what differs.
    """
    base = _read(PROFILE_DIR / "default.yaml")
    if profile and str(profile) != "default":
        p = Path(profile)
        if not p.exists():
            p = PROFILE_DIR / f"{profile}.yaml"
        if not p.exists():
            raise ConfigError(f"selector profile not found: {profile}")
        data = _read(p)
        if data.pop("extends", "default") in (None, "none", False):
            base = data
        else:
            base = deep_merge(base, data)
    return deep_merge(base, overrides or {})


def _read(path: Path) -> Dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
