"""Consent capture and revocation on top of the append-only ledger.

Event model (one row per event, never edited):

* ``grant``   consent_type ``pewc`` (prior express *written* consent),
              ``pec`` (prior express consent), ``ebr_purchase`` / ``ebr_inquiry``
              (established business relationship) for a purpose
              (``telemarketing`` / ``informational``; informational may name a
              ``category`` such as ``appointment``, ``account``, ``fraud``).
* ``revoke``  purpose ``telemarketing`` stops *all* telemarketing from that
              seller; purpose ``informational`` with a category stops only that
              category (empty category = every informational category);
              purpose ``all`` stops everything and adds the number to the
              seller's internal DNC list.
* ``dnc_request`` a company-specific do-not-call request (internal DNC).

The lab reads FCC 26-67 (effective Nov 25, 2026) as summarised in
docs/INDUSTRY.md. Revocations take effect in the gate immediately, which is
stricter than the 10-business-day processing outer limit. Not legal advice.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from ..dnc import is_valid, normalize
from .store import ComplianceStore, iso, parse_ts, utcnow

GRANT_TYPES = ("pewc", "pec", "ebr_purchase", "ebr_inquiry")
EVENTS = ("grant", "revoke", "dnc_request")
CHANNELS = ("web_form", "ivr", "agent", "sms_reply", "email", "mail", "inbound_call", "import", "api", "other")


@dataclass
class ConsentState:
    phone: str
    seller: str
    purpose: str
    category: str = ""
    pewc: Optional[Dict[str, Any]] = None
    pec: Optional[Dict[str, Any]] = None
    ebr: Optional[Dict[str, Any]] = None        # newest unexpired EBR, with "expires"
    revoked: Optional[Dict[str, Any]] = None    # revocation that applies (newer than the grant it cancels)
    expired_ebr: Optional[Dict[str, Any]] = None
    notes: List[str] = field(default_factory=list)

    @property
    def written(self) -> bool:
        return self.pewc is not None and not self.revoked

    @property
    def any_consent(self) -> bool:
        return (self.pewc or self.pec) is not None and not self.revoked

    @property
    def ebr_ok(self) -> bool:
        return self.ebr is not None and not self.revoked

    def basis_date(self) -> Optional[str]:
        """The date the caller relies on (for the RND query): newest applicable consent/EBR."""
        evs = [e for e in (self.pewc, self.pec, self.ebr) if e]
        return max(e["occurred_at"] for e in evs)[:10] if evs else None

    def summary(self) -> Dict[str, Any]:
        def s(e):
            return None if not e else {k: e.get(k) for k in ("id", "event", "consent_type", "purpose", "category",
                                                              "channel", "occurred_at", "source", "expires")}
        return {"pewc": s(self.pewc), "pec": s(self.pec), "ebr": s(self.ebr), "revoked": s(self.revoked),
                "expired_ebr": s(self.expired_ebr), "notes": self.notes}


class ConsentLedger:
    def __init__(self, store: ComplianceStore, rules=None):
        self.store = store
        self.rules = rules

    # ---------------------------------------------------------------- write
    def record(self, phone: str, *, event: str, seller: str = "default", consent_type: str = "", purpose: str = "telemarketing",
               category: str = "", channel: str = "other", occurred_at=None, source: str = "", evidence: str = "",
               actor: str = "", recorded_at=None) -> Dict[str, Any]:
        """``recorded_at`` is for backfills/imports of history (synthetic data); live callers leave it unset."""
        p = normalize(phone)
        if not is_valid(p):
            raise ValueError(f"not a valid NANP number: {phone!r}")
        if event not in EVENTS:
            raise ValueError(f"event must be one of {EVENTS}")
        if event == "grant" and consent_type not in GRANT_TYPES:
            raise ValueError(f"consent_type must be one of {GRANT_TYPES}")
        if event == "revoke":
            consent_type = "revocation"
            if purpose not in ("telemarketing", "informational", "all"):
                raise ValueError("revoke purpose: telemarketing, informational or all")
        if event == "dnc_request":
            consent_type, purpose = "dnc_request", "telemarketing"
        if event == "grant" and purpose not in ("telemarketing", "informational"):
            raise ValueError("grant purpose: telemarketing or informational")
        if channel not in CHANNELS:
            raise ValueError(f"channel must be one of {CHANNELS}")
        now = utcnow()
        occ = parse_ts(occurred_at) if occurred_at else now
        if occ > now + timedelta(minutes=5):
            raise ValueError("occurred_at is in the future")
        rec = self.store.append_consent({"phone": p, "seller": seller, "event": event, "consent_type": consent_type,
                                         "purpose": purpose, "category": category, "channel": channel,
                                         "occurred_at": iso(occ), "recorded_at": iso(parse_ts(recorded_at) if recorded_at else now), "source": source,
                                         "evidence": evidence, "actor": actor})
        if event == "dnc_request" or (event == "revoke" and purpose in ("all", "telemarketing")):
            # company-specific DNC: the seller's internal list (TSR 310.4(b)(1)(iii)(A))
            self.store.add_internal_dnc(p, scope=seller, reason=f"{event}:{purpose}", source=channel,
                                        ref=f"consent#{rec['id']}", at=occ)
        return rec

    # ----------------------------------------------------------------- read
    def state(self, phone: str, seller: str, purpose: str, category: str = "", at: Optional[datetime] = None) -> ConsentState:
        p = normalize(phone)
        at = at or utcnow()
        st = ConsentState(phone=p, seller=seller, purpose=purpose, category=category)
        evs = sorted(self.store.consent_events(phone=p, seller=seller, limit=10000), key=lambda e: (e["occurred_at"], e["id"]))
        evs = [e for e in evs if parse_ts(e["occurred_at"]) <= at]
        fed = getattr(self.rules, "federal", {}) if self.rules is not None else {}
        days = {"ebr_purchase": int(fed.get("ebr_purchase_days", 548)), "ebr_inquiry": int(fed.get("ebr_inquiry_days", 90))}
        for e in evs:
            if e["event"] == "revoke" and self._revocation_applies(e, purpose, category):
                st.revoked = e
            elif e["event"] == "dnc_request" and purpose == "telemarketing":
                st.revoked = e
            elif e["event"] == "grant" and self._grant_applies(e, purpose, category):
                if st.revoked and e["occurred_at"] > st.revoked["occurred_at"]:
                    st.notes.append(f"new consent #{e['id']} after revocation #{st.revoked['id']}")
                    st.revoked = None
                t = e["consent_type"]
                if t == "pewc":
                    st.pewc = e
                elif t == "pec":
                    st.pec = e
                else:
                    exp = parse_ts(e["occurred_at"]) + timedelta(days=days[t])
                    e = dict(e, expires=iso(exp))
                    if exp > at:
                        st.ebr = e if not st.ebr or e["occurred_at"] > st.ebr["occurred_at"] else st.ebr
                    else:
                        st.expired_ebr = e
        if st.revoked:   # grants older than the revocation no longer count
            for k in ("pewc", "pec", "ebr"):
                e = getattr(st, k)
                if e and e["occurred_at"] <= st.revoked["occurred_at"]:
                    setattr(st, k, None)
        if st.pewc is None and st.pec is not None and purpose == "telemarketing":
            st.notes.append("prior express consent (non-written) does not cover telemarketing robocalls")
            st.pec = None
        return st

    @staticmethod
    def _revocation_applies(e, purpose, category) -> bool:
        if e["purpose"] == "all":
            return True
        if e["purpose"] != purpose:
            return False
        if purpose == "telemarketing":
            return True
        return not e["category"] or e["category"] == category

    @staticmethod
    def _grant_applies(e, purpose, category) -> bool:
        if e["purpose"] != purpose:
            return False
        if purpose == "informational":
            return not e["category"] or not category or e["category"] == category
        return True

    # ------------------------------------------------------------ reporting
    def revocation_sla(self, business_days: int = 10, now: Optional[datetime] = None) -> List[Dict[str, Any]]:
        """Every revocation with received (occurred) -> recorded latency in business days."""
        out = []
        now = now or utcnow()
        for e in self.store.query("SELECT * FROM consent_events WHERE event IN ('revoke','dnc_request') ORDER BY id"):
            occ, rec = parse_ts(e["occurred_at"]), parse_ts(e["recorded_at"])
            bd = business_days_between(occ, rec)
            out.append({**e, "business_days": bd, "within_sla": bd <= business_days})
        return out

    def aging(self, now: Optional[datetime] = None) -> Dict[str, int]:
        """Consent grants by age bucket (for the dashboard's consent-aging chart)."""
        now = now or utcnow()
        buckets = {"<30d": 0, "30-90d": 0, "90-365d": 0, "1-2y": 0, ">2y": 0}
        for e in self.store.query("SELECT occurred_at FROM consent_events WHERE event='grant'"):
            d = (now - parse_ts(e["occurred_at"])).days
            k = "<30d" if d < 30 else "30-90d" if d < 90 else "90-365d" if d < 365 else "1-2y" if d < 730 else ">2y"
            buckets[k] += 1
        return buckets


def business_days_between(a: datetime, b: datetime) -> int:
    if b <= a:
        return 0
    d, n = a.date(), 0
    while d < b.date():
        d += timedelta(days=1)
        if d.weekday() < 5:
            n += 1
    return n
