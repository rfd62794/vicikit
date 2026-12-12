"""Shared call-event schema (``vicikit.event/1``).

Every module speaks this one envelope. The dialer (VICIdial), inbound (FreePBX/Asterisk), compliance,
speech-QA and CRM modules all publish and consume ``Event`` objects on the platform ``EventBus``.

Design rules
* One envelope for everything; type-specific detail goes in ``data`` (documented per type in TYPES).
* ``call_id`` is globally unique across systems: ``"<system>:<native id>"`` e.g. ``"vicidial:M1291339280000000145"``
  or ``"freepbx:1764450000.42"``. All events of one call share it; ``seq`` orders them.
* Times are UTC epoch seconds (float). Phone numbers are E.164-ish digit strings, synthetic 555-01xx in labs.
* Additive evolution only: new optional fields / new types keep ``schema`` at ``vicikit.event/1``; a breaking change
  bumps to ``/2`` and the bus keeps both readable.
"""
from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

SCHEMA = "vicikit.event/1"

DIRECTIONS = ("inbound", "outbound", "internal", "none")

# type -> (description, data keys commonly present). Keys are documentation, not a hard validator.
TYPES: Dict[str, tuple] = {
    # ---- call lifecycle (dialer + inbound)
    "call.offered": ("a call arrives at / is placed by a system (DID hit, dial attempt)", ["did", "trunk"]),
    "call.ivr.enter": ("caller entered an IVR menu", ["ivr", "node"]),
    "call.ivr.step": ("caller pressed a key / timed out / was routed by an IVR node", ["ivr", "node", "digit", "next"]),
    "call.ivr.exit": ("caller left the IVR (to queue, voicemail, self-service, hangup)", ["ivr", "outcome", "path"]),
    "call.queued": ("call entered an ACD queue / in-group / hopper-to-agent wait", ["queue", "position", "skills"]),
    "call.callback.offered": ("queue offered a virtual-hold callback", ["queue", "est_wait"]),
    "call.callback.requested": ("caller accepted a callback (keeps place in line)", ["queue", "callback_number"]),
    "call.callback.placed": ("system called the caller back", ["queue", "attempt"]),
    "call.abandoned": ("caller hung up before an agent answered", ["queue", "wait"]),
    "call.answered": ("an agent (or AMD human) answered", ["queue", "agent", "wait"]),
    "call.transferred": ("transferred to another agent/queue/external", ["from_agent", "to", "kind"]),
    "call.hold": ("hold started/ended", ["state"]),
    "call.ended": ("call fully ended; carries the summary durations", ["wait", "talk", "hold", "wrap", "cause"]),
    "call.dispositioned": ("agent/system set a disposition (VICIdial status, inbound wrap code)", ["disposition"]),
    "call.recording.ready": ("a recording file is closed and readable", ["uri", "format", "seconds"]),
    # ---- agents
    "agent.state": ("agent state change (login, ready, paused+reason, on-call, wrap, logout)", ["state", "reason"]),
    # ---- compliance (gates + decisions)
    "compliance.check": ("a pre-dial / pre-route check request was evaluated", ["checks"]),
    "compliance.decision": ("allow/deny + reasons for one call/lead", ["allowed", "reasons", "ruleset"]),
    "compliance.consent": ("consent grant / revocation / DNC request appended to the consent ledger", ["event", "seller", "purpose", "ledger_id"]),
    "compliance.scrub": ("a lead list was scrubbed against the compliance rules", ["rows", "clean", "removed", "by_reason"]),
    # ---- speech / QA
    "qa.transcript.ready": ("transcript produced for a recording", ["uri", "words"]),
    "qa.scored": ("a call was scored against a QA form", ["form", "score", "flags"]),
    "qa.flag": ("a critical QA/compliance finding on a call (missing disclosure, prohibited phrase, DNC not honored)",
                ["criterion", "kind", "severity", "phrase", "t", "text"]),
    # ---- CRM
    "crm.activity": ("CRM activity logged / synced for a call", ["crm", "activity_id"]),
    "crm.screenpop": ("CRM record popped for an agent", ["crm", "record", "agent"]),
    "crm.click_to_dial": ("CRM user requested an outbound call", ["crm", "phone", "agent"]),
    "crm.click_to_dial.result": ("the dialer adapter dispatched or refused a click-to-dial request (re-checked at dispatch)",
                                 ["ok", "outcome", "reasons", "ref", "dialer", "request_event"]),
    # ---- platform
    "platform.module.started": ("a module started", ["version"]),
    "platform.audit": ("mirror of an audit-log write", ["action"]),
}


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Event:
    type: str
    source: str                              # module name that published it: dialer | inbound | compliance | qa | crm
    call_id: Optional[str] = None            # "<system>:<native id>"
    system: Optional[str] = None             # vicidial | freepbx | asterisk | sim | ...
    direction: str = "none"                  # inbound | outbound | internal | none
    ts: float = field(default_factory=time.time)
    tenant: Optional[str] = None             # client / business line (e.g. "clinic", "utility", "acme")
    campaign: Optional[str] = None           # VICIdial campaign or inbound "service" (DID group)
    queue: Optional[str] = None              # inbound queue / VICIdial in-group
    agent: Optional[str] = None
    ani: Optional[str] = None                # caller number
    dnis: Optional[str] = None               # dialed number / DID
    contact_id: Optional[str] = None         # lead_id / CRM contact id, "<system>:<id>"
    data: Dict[str, Any] = field(default_factory=dict)
    corr: Optional[str] = None               # correlation id (e.g. the compliance check that allowed this call)
    event_id: str = field(default_factory=new_id)
    schema: str = SCHEMA
    seq: Optional[int] = None                # assigned by the durable bus

    def validate(self) -> "Event":
        if not self.type or "." not in self.type:
            raise ValueError(f"event type must be dotted (e.g. call.answered), got {self.type!r}")
        if not self.source:
            raise ValueError("event source (publishing module) is required")
        if self.direction not in DIRECTIONS:
            raise ValueError(f"direction must be one of {DIRECTIONS}")
        if self.type.startswith("call.") and not self.call_id:
            raise ValueError("call.* events need call_id")
        if self.call_id and ":" not in self.call_id:
            raise ValueError("call_id must be '<system>:<native id>'")
        json.dumps(self.data)  # must be JSON-serialisable
        return self

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), separators=(",", ":"), default=str)

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Event":
        known = {k: d[k] for k in cls.__dataclass_fields__ if k in d}
        return cls(**known)


def call_id(system: str, native: str) -> str:
    return f"{system}:{native}"


def documented_types() -> List[Dict[str, Any]]:
    return [{"type": t, "description": d, "data": keys} for t, (d, keys) in TYPES.items()]
