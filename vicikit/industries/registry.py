"""Load, list and look up industry presets (packaged ``presets/*.yaml`` plus optional extra dirs)."""
from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from .schema import validate

PKG_DIR = Path(__file__).with_name("presets")
LIST_BASE = 3020          # lab list ids: 3020 + 4*slot + tier index (stays inside the simulator's 3000-3099 range)


class PresetError(ValueError):
    pass


def _dirs(extra: Optional[List[str]] = None) -> List[Path]:
    ds = [PKG_DIR]
    for d in (extra or []) + [x for x in os.environ.get("VICI_INDUSTRY_PRESETS", "").split(os.pathsep) if x]:
        ds.append(Path(d))
    return ds


def load_file(path) -> Dict[str, Any]:
    with open(path) as f:
        p = yaml.safe_load(f)
    if not isinstance(p, dict):
        raise PresetError(f"{path}: not a mapping")
    p.setdefault("_path", str(path))
    return p


@lru_cache(maxsize=4)
def _load_all(key: tuple) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for d in key:
        if not Path(d).is_dir():
            continue
        for f in sorted(Path(d).glob("*.yaml")):
            p = load_file(f)
            out[p.get("name", f.stem)] = p          # later dirs override packaged presets
    return out


def presets(extra: Optional[List[str]] = None, *, strict: bool = True) -> Dict[str, Dict[str, Any]]:
    allp = _load_all(tuple(str(d) for d in _dirs(extra)))
    if strict:
        probs = problems(allp)
        if probs:
            raise PresetError("invalid industry presets:\n  " + "\n  ".join(probs))
    return allp


def problems(allp: Dict[str, Dict[str, Any]]) -> List[str]:
    probs: List[str] = []
    slots: Dict[int, str] = {}
    cids: Dict[str, str] = {}
    for n, p in allp.items():
        probs += validate(p)
        lab = p.get("lab") or {}
        s, c = lab.get("slot"), lab.get("campaign_id")
        if s in slots:
            probs.append(f"{n}: lab.slot {s} already used by {slots[s]}")
        if c in cids:
            probs.append(f"{n}: lab.campaign_id {c} already used by {cids[c]}")
        slots[s], cids[c] = n, n
    return probs


def get(name: str, extra: Optional[List[str]] = None) -> Dict[str, Any]:
    allp = presets(extra)
    if name in allp:
        return allp[name]
    hits = [n for n in allp if n.startswith(name) or name.lower() in allp[n].get("title", "").lower()]
    if len(hits) == 1:
        return allp[hits[0]]
    raise PresetError(f"unknown industry {name!r}" + (f" (did you mean {', '.join(hits)}?)" if hits else
                                                      f"; known: {', '.join(sorted(allp))}"))


def list_ids(p: Dict[str, Any]) -> Dict[str, str]:
    """tier name -> lab list id."""
    base = LIST_BASE + 4 * int(p["lab"]["slot"])
    return {t["tier"]: str(base + i) for i, t in enumerate(p["lists"])}


def summary(p: Dict[str, Any]) -> Dict[str, Any]:
    comps = p.get("components", {})
    return {"name": p["name"], "title": p["title"], "vertical": p["vertical"],
            "campaign_id": p["lab"]["campaign_id"], "outbound": p["direction"]["outbound"],
            "inbound": p["direction"]["inbound"], "dial_method": p["campaign"]["dial_method"],
            "objective": p["funnel"]["objective"], "ruleset": p["compliance"]["ruleset"],
            "tiers": [t["tier"] for t in p["lists"]], "lists": list_ids(p),
            "components": {k: v for k, v in comps.items()}}


def campaign_profile(p: Dict[str, Any]) -> Dict[str, Any]:
    """A ``campaigns:`` entry for the client YAML (core/profiles.py) derived from the preset."""
    f, st = p["funnel"], p["statuses"]
    prof: Dict[str, Any] = {
        "description": f"{p['title']} (industry preset {p['name']})",
        "objective": f["objective"],
        "guardrails": {"max_drop_pct": float(p["campaign"].get("max_drop_pct", 3.0))},
        "balancer": {"dial_level": {"target_wait_sec": int(p["campaign"].get("target_wait_sec", 10))}},
        "list_types": {t["list_type"]: [lid] for t, lid in zip(p["lists"], list_ids(p).values())},
    }
    sale = [s["status"] for s in st if s.get("sale")]
    if sale:
        prof["sale_statuses"] = sale
    appt = [s for s in f.get("conversion", []) if f["objective"] == "appointment"]
    if appt:
        prof["appointment_statuses"] = appt
    xfer = [s for s in f.get("conversion", []) if f["objective"] in ("transfer", "transfer_sale")]
    if xfer:
        prof["transfer_statuses"] = xfer
    return prof
