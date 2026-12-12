"""Plain data objects returned by every backend.

Backends map their raw output (API text, scraped HTML) onto these so user
scripts never depend on which backend produced them. ``extra`` keeps any
field the model does not name, so nothing from a newer VICIdial is lost.
"""
from __future__ import annotations

from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

# Standard vicidial_list columns accepted by add_lead / update_lead.
LEAD_FIELDS = [
    "vendor_lead_code", "source_id", "gmt_offset_now", "title", "first_name", "middle_initial",
    "last_name", "address1", "address2", "address3", "city", "state", "province", "postal_code",
    "country_code", "gender", "date_of_birth", "alt_phone", "email", "security_phrase", "comments",
    "rank", "owner", "status", "user", "called_count", "phone_code", "phone_number", "list_id",
]


def _num(v, cast=int, default=None):
    try:
        return cast(v) if v not in (None, "") else default
    except (TypeError, ValueError):
        return default


class _Base:
    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class Lead(_Base):
    phone_number: str
    list_id: Optional[str] = None
    lead_id: Optional[str] = None
    phone_code: str = "1"
    first_name: str = ""
    last_name: str = ""
    status: str = ""
    vendor_lead_code: str = ""
    extra: Dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_row(cls, row: Dict[str, str]) -> "Lead":
        known = {"phone_number", "list_id", "lead_id", "phone_code", "first_name", "last_name", "status", "vendor_lead_code"}
        return cls(
            phone_number=row.get("phone_number", ""),
            list_id=row.get("list_id") or None,
            lead_id=row.get("lead_id") or None,
            phone_code=row.get("phone_code") or "1",
            first_name=row.get("first_name", ""),
            last_name=row.get("last_name", ""),
            status=row.get("status", ""),
            vendor_lead_code=row.get("vendor_lead_code", ""),
            extra={k: v for k, v in row.items() if k not in known},
        )

    def fields(self) -> Dict[str, str]:
        """Flatten to VICIdial field names (for add/update)."""
        out = {k: v for k, v in self.extra.items() if v not in (None, "")}
        for k in ("phone_number", "list_id", "phone_code", "first_name", "last_name", "status", "vendor_lead_code"):
            v = getattr(self, k)
            if v not in (None, ""):
                out[k] = str(v)
        return out


@dataclass
class OpResult(_Base):
    """Outcome of a write operation."""
    ok: bool
    message: str = ""
    id: Optional[str] = None          # lead_id / list_id created or touched
    notices: List[str] = field(default_factory=list)
    raw: str = ""


@dataclass
class LeadSearchResult(_Base):
    phone_number: str
    lead_ids: List[str] = field(default_factory=list)

    @property
    def found(self) -> bool:
        return bool(self.lead_ids)


@dataclass
class ListInfo(_Base):
    list_id: str
    list_name: str = ""
    campaign_id: str = ""
    active: str = ""
    expiration_date: str = ""
    resets_today: Optional[int] = None
    all_leads_count: Optional[int] = None
    new_leads_count: Optional[int] = None
    dialable_count: Optional[int] = None
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def is_active(self) -> bool:
        return self.active == "Y"


@dataclass
class Campaign(_Base):
    campaign_id: str
    campaign_name: str = ""
    active: str = ""
    dial_method: str = ""
    dial_level: Optional[float] = None
    lead_order: str = ""
    hopper_level: Optional[int] = None
    dial_statuses: List[str] = field(default_factory=list)
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def is_active(self) -> bool:
        return self.active == "Y"


@dataclass
class AgentStatus(_Base):
    user: str
    status: str = ""                  # READY, PAUSED, INCALL, QUEUE, CLOSER, DEAD...
    campaign_id: str = ""
    lead_id: str = ""
    calls_today: Optional[int] = None
    full_name: str = ""
    user_group: str = ""
    pause_code: str = ""
    sub_status: str = ""
    session_id: str = ""
    seconds_in_status: Optional[int] = None   # only some sources expose this
    extra: Dict[str, str] = field(default_factory=dict)


@dataclass
class HopperEntry(_Base):
    lead_id: str
    list_id: str = ""
    phone_number: str = ""
    status: str = ""
    priority: Optional[int] = None
    extra: Dict[str, str] = field(default_factory=dict)


@dataclass
class Recording(_Base):
    recording_id: str
    start_time: str = ""
    user: str = ""
    lead_id: str = ""
    location: str = ""
    duration: Optional[int] = None


@dataclass
class CallLogEntry(_Base):
    phone_number: str
    call_date: str = ""
    list_id: str = ""
    length_in_sec: Optional[int] = None
    status: str = ""
    user: str = ""
    extra: Dict[str, str] = field(default_factory=dict)


@dataclass
class BulkResult(_Base):
    total: int = 0
    added: int = 0
    skipped: int = 0
    failed: int = 0
    errors: List[Dict[str, Any]] = field(default_factory=list)
    lead_ids: List[str] = field(default_factory=list)


@dataclass
class VUser(_Base):
    """A VICIdial user (vicidial_users row as exposed by users_list / the admin UI)."""
    user: str
    full_name: str = ""
    user_group: str = ""
    user_level: Optional[int] = None
    active: str = ""
    email: str = ""
    phone_login: str = ""
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def is_active(self) -> bool:
        return self.active == "Y"


@dataclass
class UserGroup(_Base):
    """A VICIdial user group (= a team). ``allowed_campaigns`` ['-ALL-CAMPAIGNS-'] means every campaign."""
    user_group: str
    group_name: str = ""
    allowed_campaigns: List[str] = field(default_factory=list)
    users: Optional[int] = None
    extra: Dict[str, str] = field(default_factory=dict)

    @property
    def all_campaigns(self) -> bool:
        return any("ALL" in c for c in self.allowed_campaigns)
