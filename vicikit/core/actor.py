"""Who is acting (web user, MCP client, CLI operator, scheduled job) and what they may touch."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, List, Optional

ALL = "*"


@dataclass
class Actor:
    name: str
    role: str = "viewer"                 # viewer | admin
    kind: str = "web"                    # web | mcp | cli | job
    campaigns: List[str] = field(default_factory=lambda: [ALL])     # campaign/client scope
    user_groups: List[str] = field(default_factory=lambda: [ALL])   # teams this actor may manage
    ip: str = ""

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def full_scope(self) -> bool:
        return ALL in self.campaigns and ALL in self.user_groups

    def can_campaign(self, cid: Optional[str]) -> bool:
        return ALL in self.campaigns or (cid is not None and cid in self.campaigns)

    def can_group(self, group: Optional[str]) -> bool:
        return ALL in self.user_groups or (group is not None and group in self.user_groups)

    def visible_campaigns(self, ids: Iterable[str]) -> List[str]:
        return [c for c in ids if self.can_campaign(c)]

    def label(self) -> str:
        return f"{self.kind}:{self.name}"

    @classmethod
    def system(cls, name: str = "scheduler") -> "Actor":
        return cls(name=name, role="admin", kind="job")
