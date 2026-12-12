"""Pipelines: ordered stages per industry (from the preset's ``crm_pipeline``) + category -> stage rules."""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

DEFAULT_STAGES = ["New", "Contacted", "Qualified", "Proposal", "Won"]
_STRONG = re.compile(r"enroll|bound|sold|funded|\bwon\b|signed|closed|settled|paid|donat|pledge|purchase|converted|"
                     r"committed|registered|contract|policy issued|moved in|placed", re.I)
_WEAK = re.compile(r"book|submit|appl(?:y|ied|ication)|approv|install|appoint|proposal|quote", re.I)


def _won_index(stages) -> int:
    for rx in (_STRONG, _WEAK):
        for i, s in enumerate(stages):
            if i > 0 and rx.search(s):
                return i
    return max(1, len(stages) - 2)


_APPT = re.compile(r"book|appoint|schedul|survey|meeting|demo|consult|interview|visit|dispatch", re.I)
_QUAL = re.compile(r"qualif|needs|discover|interview|soa|assess|survey|pre-?app", re.I)


def from_preset(preset: Optional[Dict[str, Any]], won_stage: Optional[str] = None) -> Dict[str, Any]:
    """Pipeline definition. The "won" stage is the preset's ``crm_won_stage`` (or ``won_stage``) when given, else
    a name heuristic (Enrolled / Bound / Sold / Funded / Signed / ...), else the second-to-last stage."""
    if preset and preset.get("crm_pipeline"):
        stages = [str(s) for s in preset["crm_pipeline"]]
        name = preset["name"]
    else:
        stages, name = list(DEFAULT_STAGES), "generic"
    want = won_stage or (preset or {}).get("crm_won_stage")
    won = next((i for i, s in enumerate(stages) if want and s.lower() == str(want).lower()), None)
    if won is None:
        won = _won_index(stages)
    qual = next((i for i, s in enumerate(stages) if 0 < i < won and _QUAL.search(s)), max(1, won // 2))
    qual = min(qual, max(1, won - 1))
    appt = next((i for i, s in enumerate(stages) if qual < i < won and _APPT.search(s)), max(qual, won - 1))
    return {"name": name, "stages": stages, "won_index": won, "qualified_index": qual, "appt_index": appt,
            "contacted_index": 1 if len(stages) > 1 else 0}


def stage_for_category(pl: Dict[str, Any], category: str, current_idx: int = 0) -> Optional[int]:
    """Target stage index for a disposition category (None = leave the lead where it is). Moves forward only."""
    n = len(pl["stages"])
    target = {"contact": pl["contacted_index"], "callback": pl["contacted_index"],
              "qualified": pl["qualified_index"], "appt": pl["appt_index"],
              "sale": pl["won_index"]}.get(category)
    if target is None:
        return None
    target = min(target, n - 1)
    return target if target > current_idx else None
