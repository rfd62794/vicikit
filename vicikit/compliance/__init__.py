"""Outbound Compliance Control Plane (vicikit module).

One dialer-agnostic plane: suppression lists (synthetic national/state/
internal DNC, versioned), a mock Reassigned Numbers Database, an append-only
consent/revocation ledger, state calling windows and attempt caps, the 3%
abandon guard, a pre-dial gate for VICIdial and any other dialer (plus
callback and inbound flows), list scrubs, campaign preflight and audit packs.

Lab only: synthetic data, localhost, no real DNC/RND/carrier integrations.
Not legal advice.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

from .abandon import AbandonGuard
from .consent import ConsentLedger
from .gate import BLOCK_LABELS, ComplianceGate, Decision, DialRequest
from .rnd import MockRnd
from .rules import RULEPACK_VERSION, RulePack
from .store import ComplianceStore

__all__ = ["AbandonGuard", "BLOCK_LABELS", "CompliancePlane", "ComplianceGate", "ComplianceStore", "ConsentLedger",
           "Decision", "DialRequest", "MockRnd", "RULEPACK_VERSION", "RulePack"]


class CompliancePlane:
    """Everything the compliance module owns, built once per client config."""

    def __init__(self, state_dir: str, cfg: Optional[Dict[str, Any]] = None, *, analytics=None, store=None):
        self.cfg = dict(cfg or {})
        self.state_dir = Path(state_dir)
        self.store = store or ComplianceStore(self.cfg.get("db") or str(self.state_dir / "compliance.sqlite"))
        self.rules = RulePack(self.cfg.get("rules"))
        self.ledger = ConsentLedger(self.store, self.rules)
        self.abandon = AbandonGuard(self.rules, analytics)
        self.rnd = MockRnd(self.store)
        self.gate = ComplianceGate(self.store, self.rules, rnd=self.rnd, ledger=self.ledger, abandon=self.abandon,
                                   sellers=self.cfg.get("sellers"), mode=self.cfg.get("mode", "enforce"),
                                   campaign_modes=self.cfg.get("campaign_modes"))

    def check(self, **kw) -> Decision:
        return self.gate.check(DialRequest.from_dict(kw))

    def close(self):
        self.store.close()
