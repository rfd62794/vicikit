"""QA behaviour profiles for the lab's agent personas (ace, steady, rookie, burnout, rude, chatty).

The dialer simulator (vicidial-lab/sim/personas.json) owns talk times and conversion; this file owns how
each persona *sounds* on a call: how often they give a full greeting, read the disclosures, handle
objections, interrupt, leave dead air, and so on. These probabilities are the ground truth the QA
scorer is measured against.
"""
from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field, replace
from typing import Dict, Iterable, List, Optional

LAB_PERSONAS = os.environ.get("VICI_SIM_PERSONAS", "/workspace/vicidial-lab/sim/personas.json")
DEFAULT_ROSTER = ["ace", "steady", "rookie", "burnout", "rude", "chatty",
                  "steady", "ace", "rookie", "steady", "burnout", "chatty"]

# knob -> probability (or multiplier for rate / talk)
KNOBS: Dict[str, Dict[str, float]] = {
    "ace":     dict(greet=0.97, recnotice=0.95, miranda=0.95, objection=0.92, empathy=0.85, interrupt=0.40,
                    prohibited=0.03, closing=0.95, dnc_ack=0.95, dead_air=0.03, rate=0.92, filler=0.02, small_talk=0.2),
    "steady":  dict(greet=0.98, recnotice=0.98, miranda=0.97, objection=0.70, empathy=0.60, interrupt=0.05,
                    prohibited=0.01, closing=0.95, dnc_ack=0.98, dead_air=0.05, rate=1.00, filler=0.05, small_talk=0.1),
    "rookie":  dict(greet=0.40, recnotice=0.70, miranda=0.70, objection=0.30, empathy=0.50, interrupt=0.02,
                    prohibited=0.02, closing=0.60, dnc_ack=0.70, dead_air=0.50, rate=1.15, filler=0.35, small_talk=0.1),
    "burnout": dict(greet=0.55, recnotice=0.60, miranda=0.60, objection=0.15, empathy=0.15, interrupt=0.15,
                    prohibited=0.10, closing=0.30, dnc_ack=0.60, dead_air=0.20, rate=0.90, filler=0.10, small_talk=0.0),
    "rude":    dict(greet=0.80, recnotice=0.70, miranda=0.25, objection=0.10, empathy=0.05, interrupt=0.55,
                    prohibited=0.65, closing=0.30, dnc_ack=0.40, dead_air=0.05, rate=0.90, filler=0.02, small_talk=0.0),
    "chatty":  dict(greet=0.95, recnotice=0.85, miranda=0.85, objection=0.75, empathy=0.90, interrupt=0.20,
                    prohibited=0.02, closing=0.90, dnc_ack=0.90, dead_air=0.05, rate=1.00, filler=0.08, small_talk=0.9),
}
# knobs that coaching improves, keyed by the scorecard criterion that raised the coaching item
COACHABLE = {"greeting": "greet", "recording_notice": "recnotice", "mini_miranda": "miranda",
             "objection_handling": "objection", "prohibited_language": "prohibited", "closing": "closing",
             "dnc_handling": "dnc_ack", "dead_air": "dead_air", "interruptions": "interrupt", "sentiment": "empathy"}
LOWER_IS_BETTER = {"prohibited", "dead_air", "interrupt"}

AGENT_VOICES = {"ace": "en_US-ryan-medium", "steady": "en_US-lessac-medium", "rookie": "en_US-kristin-medium",
                "burnout": "en_US-norman-medium", "rude": "en_US-joe-medium", "chatty": "en_US-amy-medium"}
CUSTOMER_VOICES = ["en_US-hfc_female-medium", "en_US-hfc_male-medium", "en_US-john-medium", "en_GB-alan-medium",
                   "en_US-amy-medium", "en_US-ryan-medium"]
AGENT_NAMES = ["Marcus", "Dana", "Tyler", "Gloria", "Vince", "Bella", "Priya", "Owen", "Kayla", "Rob", "Hank", "Lucy"]
TEAMS = {"A": "SIMTEAMA", "B": "SIMTEAMB"}


@dataclass(frozen=True)
class Persona:
    key: str
    label: str
    attitude: str
    knobs: Dict[str, float] = field(default_factory=dict)

    def coached(self, criteria: Iterable[str], strength: float = 0.6) -> "Persona":
        """Persona after coaching on ``criteria``: each coached knob moves ``strength`` of the way to ideal."""
        k = dict(self.knobs)
        for c in criteria:
            knob = COACHABLE.get(c)
            if not knob or knob not in k:
                continue
            k[knob] = k[knob] * (1 - strength) if knob in LOWER_IS_BETTER else k[knob] + (1 - k[knob]) * strength
        return replace(self, knobs=k)


def load_personas(path: Optional[str] = None) -> Dict[str, Persona]:
    meta = {}
    p = path or LAB_PERSONAS
    try:
        with open(p) as fh:
            meta = json.load(fh).get("personas", {})
    except (OSError, ValueError):
        meta = {}
    out = {}
    for key, knobs in KNOBS.items():
        m = meta.get(key, {})
        out[key] = Persona(key=key, label=m.get("label", key.title()), attitude=m.get("attitude", ""), knobs=dict(knobs))
    return out


def roster(path: Optional[str] = None) -> List[str]:
    try:
        with open(path or LAB_PERSONAS) as fh:
            r = json.load(fh).get("roster")
            if r:
                return list(r)
    except (OSError, ValueError):
        pass
    return list(DEFAULT_ROSTER)


@dataclass(frozen=True)
class SimAgent:
    user: str          # simagent01
    persona: str       # ace
    name: str          # spoken first name
    team: str          # SIMTEAMA / SIMTEAMB
    voice: str


def sim_agents(n: Optional[int] = None, path: Optional[str] = None) -> List[SimAgent]:
    """The lab's simagentNN roster (same persona mapping and team split as vicidial-lab/sim/setup-sim.sh)."""
    r = roster(path)
    n = n or len(r)
    out = []
    for i in range(1, n + 1):
        persona = r[(i - 1) % len(r)]
        team = TEAMS["B"] if i % 2 == 0 else TEAMS["A"]
        out.append(SimAgent(user=f"simagent{i:02d}", persona=persona, name=AGENT_NAMES[(i - 1) % len(AGENT_NAMES)],
                            team=team, voice=AGENT_VOICES[persona]))
    return out


def agent_for_user(user: str, path: Optional[str] = None) -> Optional[SimAgent]:
    for a in sim_agents(path=path):
        if a.user == user:
            return a
    return None


def stable_pick(seq: List[str], *keys: str) -> str:
    h = int(hashlib.sha1("|".join(keys).encode()).hexdigest()[:8], 16)
    return seq[h % len(seq)]
