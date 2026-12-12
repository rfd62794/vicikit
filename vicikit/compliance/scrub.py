"""List-level scrub: classify every lead in a file before it is loaded into any dialer.

Unlike the bulk DNC scrubber (vicikit/dnc.py: numbers vs blacklists only),
this runs the gate's time-independent checks per lead: internal DNC,
revocations, national/state DNC with consent/EBR exemptions, risk lists,
consent for the campaign's dial type and the mock RND. Calling windows are
time-of-dial checks, so the scrub reports how many leads are callable at a
given moment instead of removing them.

Every run is stored (scrub_runs) with the rule-pack and list versions used
and SHA-256 of the input and the clean output, for the audit pack.
"""
from __future__ import annotations

import csv
import hashlib
import io
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .gate import ComplianceGate, DialRequest
from .store import iso, utcnow

TIME_CHECKS = {"OUTSIDE_CALLING_WINDOW", "ATTEMPT_CAP", "ABANDON_HOLD"}


def _rows(src) -> List[Dict[str, str]]:
    if isinstance(src, (str, Path)) and Path(src).exists():
        with open(src, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    if isinstance(src, str):
        return list(csv.DictReader(io.StringIO(src)))
    return [dict(r) for r in src]


def scrub(gate: ComplianceGate, src, *, campaign: str, purpose: str = "telemarketing", category: str = "",
          dial_mode: str = "auto", phone_column: str = "phone_number", name: str = "", at: Optional[datetime] = None,
          out_clean: Optional[str] = None, out_removed: Optional[str] = None, actor: str = "",
          record: bool = True) -> Dict[str, Any]:
    rows = _rows(src)
    at = at or utcnow()
    h_in = hashlib.sha256()
    h_clean = hashlib.sha256()
    clean: List[Dict[str, str]] = []
    removed: List[Dict[str, str]] = []
    by_reason: Counter = Counter()
    by_type: Dict[str, Counter] = defaultdict(Counter)
    callable_now = 0
    seen = set()
    for r in rows:
        ph = r.get(phone_column, "")
        h_in.update((ph + "\n").encode())
        lt = r.get("list_type", "") or "unknown"
        req = DialRequest(phone=ph, campaign=campaign, purpose=purpose, category=category, dial_mode=dial_mode,
                          flow="preview", lead_state=r.get("state", ""), line_type=r.get("line_type", ""),
                          list_id=r.get("list_id", ""), at=at, caller="scrub")
        d = gate.check(req, record=False, record_attempt=False)
        if d.phone in seen:
            reasons = ["DUPLICATE"]
        else:
            seen.add(d.phone)
            reasons = [x for x in d.reasons if x.split(":")[0] not in TIME_CHECKS]
        by_type[lt]["rows"] += 1
        if reasons:
            first = reasons[0]
            by_reason[first.split(":")[0]] += 1
            by_type[lt][first.split(":")[0]] += 1
            removed.append({**r, "reason": first, "all_reasons": "|".join(reasons)})
        else:
            clean.append(r)
            by_type[lt]["clean"] += 1
            h_clean.update((d.phone + "\n").encode())
            if "OUTSIDE_CALLING_WINDOW" not in d.reasons:
                callable_now += 1
    fields = list(rows[0].keys()) if rows else [phone_column]
    for path, data, extra in ((out_clean, clean, []), (out_removed, removed, ["reason", "all_reasons"])):
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            with open(path, "w", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=fields + extra, extrasaction="ignore")
                w.writeheader()
                w.writerows(data)
    versions = {f"{v['kind']}:{v['scope']}": {"id": v["id"], "as_of": v["as_of"], "sha256": v["sha256"][:16], "count": v["count"]}
                for v in gate.store.list_versions(active_only=True)}
    res = {"campaign": campaign, "name": name or (str(src) if isinstance(src, (str, Path)) and len(str(src)) < 300 else "rows"),
           "rows": len(rows), "clean": len(clean), "removed": len(removed), "by_reason": dict(by_reason),
           "by_list_type": {k: dict(v) for k, v in sorted(by_type.items())}, "callable_now": callable_now, "at": iso(at),
           "rulepack": gate.rules.label(), "versions": versions, "sha256_in": h_in.hexdigest(),
           "sha256_clean": h_clean.hexdigest(), "purpose": purpose, "dial_mode": dial_mode,
           "mode": gate.campaign_modes.get(campaign, gate.mode)}
    if record:
        res["id"] = gate.store.add_scrub_run({**res, "actor": actor})
    res["clean_rows"] = clean
    res["removed_rows"] = removed
    return res


def summarize(res: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in res.items() if k not in ("clean_rows", "removed_rows")}
