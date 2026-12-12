"""The backend-agnostic contract.

User scripts, the CLI and the job runner only ever talk to ``VicidialBackend``.
Concrete backends (``ApiBackend``, ``SeleniumBackend``, or your own) implement
the abstract methods; the convenience methods at the bottom are built on top
of them so every backend gets them for free.

Adding an operation:
  1. add an abstract method here (or a concrete one built on existing ops),
  2. implement it in each backend, or raise ``NotSupported`` where a backend
     genuinely cannot do it,
  3. add a mock-server route + tests.
"""
from __future__ import annotations

import abc
import logging
from typing import Dict, Iterable, List, Optional, Sequence

from .errors import ApiError, NotSupported
from .models import (AgentStatus, BulkResult, CallLogEntry, Campaign, HopperEntry, Lead,
                     LeadSearchResult, ListInfo, OpResult, Recording, UserGroup, VUser)

log = logging.getLogger(__name__)


class VicidialBackend(abc.ABC):
    """Abstract VICIdial operations. All IDs are strings, as VICIdial treats them."""

    name = "abstract"

    # ------------------------------------------------------------- system
    @abc.abstractmethod
    def version(self) -> Dict[str, str]:
        """Server/API version info; doubles as a connectivity/health check."""

    # -------------------------------------------------------------- leads
    @abc.abstractmethod
    def add_lead(self, lead: Lead, *, dnc_check: bool = False, duplicate_check: Optional[str] = None,
                 add_to_hopper: bool = False, campaign_id: Optional[str] = None,
                 custom_fields: Optional[Dict[str, str]] = None) -> OpResult:
        """Insert a lead. ``duplicate_check`` takes VICIdial codes, e.g. ``DUPLIST`` or ``DUPCAMP``."""

    @abc.abstractmethod
    def update_lead(self, lead_id: str, fields: Dict[str, str], *, add_to_hopper: bool = False,
                    reset_lead: bool = False) -> OpResult:
        """Update fields on an existing lead."""

    @abc.abstractmethod
    def delete_lead(self, lead_id: str) -> OpResult:
        ...

    @abc.abstractmethod
    def get_lead(self, lead_id: str) -> Optional[Lead]:
        """Full lead record, or None if it doesn't exist."""

    @abc.abstractmethod
    def search_leads(self, phone_numbers: Sequence[str]) -> List[LeadSearchResult]:
        """Find lead_ids by phone number (one result per number searched)."""

    # -------------------------------------------------------------- lists
    @abc.abstractmethod
    def add_list(self, list_id: str, list_name: str, campaign_id: str, *, active: bool = False,
                 **fields: str) -> OpResult:
        ...

    @abc.abstractmethod
    def update_list(self, list_id: str, *, reset_list: bool = False, **fields: str) -> OpResult:
        """Change list settings (``list_name``, ``active``, ``campaign_id`` ...)."""

    @abc.abstractmethod
    def list_info(self, list_id: str, *, counts: bool = True) -> Optional[ListInfo]:
        ...

    # ---------------------------------------------------------- campaigns
    @abc.abstractmethod
    def campaigns(self, campaign_id: Optional[str] = None) -> List[Campaign]:
        ...

    @abc.abstractmethod
    def update_campaign(self, campaign_id: str, **fields: str) -> OpResult:
        """Change campaign settings: ``active``, ``auto_dial_level``, ``dial_method``,
        ``hopper_level``, ``list_order``, ``reset_hopper`` ... (VICIdial field names)."""

    @abc.abstractmethod
    def hopper(self, campaign_id: str) -> List[HopperEntry]:
        """Leads currently in the campaign hopper (empty list if none)."""

    # ------------------------------------------------------------- agents
    @abc.abstractmethod
    def logged_in_agents(self, campaigns: Optional[Sequence[str]] = None) -> List[AgentStatus]:
        ...

    @abc.abstractmethod
    def agent_status(self, agent_user: str) -> Optional[AgentStatus]:
        """Real-time status for one agent, or None if not logged in."""

    @abc.abstractmethod
    def pause_agent(self, agent_user: str) -> OpResult:
        ...

    @abc.abstractmethod
    def resume_agent(self, agent_user: str) -> OpResult:
        ...

    @abc.abstractmethod
    def logout_agent(self, agent_user: str) -> OpResult:
        ...

    def list_ids(self) -> List[str]:
        """All list IDs visible to the user. The Non-Agent API has no list
        enumeration, so the API backend raises NotSupported (configure the
        lists instead); the admin UI lists them on ADD=100."""
        raise NotSupported(self.name, "list_ids", "configure list IDs (e.g. dashboard.lists) instead")

    def delete_list(self, list_id: str, *, delete_leads: bool = True) -> OpResult:
        """Delete a list (and, by default, its leads). Destructive; optional."""
        raise NotSupported(self.name, "delete_list")

    def set_pause_code(self, agent_user: str, code: str) -> OpResult:
        raise NotSupported(self.name, "set_pause_code")

    def dispo_agent(self, agent_user: str, status: str) -> OpResult:
        raise NotSupported(self.name, "dispo_agent")

    def hangup_agent(self, agent_user: str) -> OpResult:
        raise NotSupported(self.name, "hangup_agent")

    def external_dial(self, agent_user: str, phone_number: str, *, phone_code: str = "1",
                      search: bool = True, preview: bool = False) -> OpResult:
        raise NotSupported(self.name, "external_dial")

    # -------------------------------------------------------- calls / DNC
    @abc.abstractmethod
    def recordings(self, *, lead_id: Optional[str] = None, agent_user: Optional[str] = None,
                   date: Optional[str] = None) -> List[Recording]:
        ...

    @abc.abstractmethod
    def call_log(self, phone_number: str) -> List[CallLogEntry]:
        ...

    @abc.abstractmethod
    def add_dnc(self, phone_number: str, campaign_id: str = "SYSTEM_INTERNAL") -> OpResult:
        ...

    @abc.abstractmethod
    def delete_dnc(self, phone_number: str, campaign_id: str = "SYSTEM_INTERNAL") -> OpResult:
        ...

    # ------------------------------------------------- users & user groups
    # Optional: backends implement what they can and raise NotSupported for
    # the rest. The API has add/update/copy/delete user and users_list but
    # nothing for user groups; the admin UI (Selenium) has both.
    USER_FIELDS = ("full_name", "pass", "user_level", "user_group", "active", "phone_login", "phone_pass", "email")

    def users(self) -> List[VUser]:
        raise NotSupported(self.name, "users")

    def get_user(self, user: str) -> Optional[VUser]:
        return next((u for u in self.users() if u.user == user), None)

    def add_user(self, user: str, password: str, full_name: str, user_level: int, user_group: str,
                 **fields: str) -> OpResult:
        raise NotSupported(self.name, "add_user")

    def update_user(self, user: str, **fields: str) -> OpResult:
        """fields: full_name, pass, user_level, user_group, active, phone_login, phone_pass, email."""
        raise NotSupported(self.name, "update_user")

    def delete_user(self, user: str) -> OpResult:
        raise NotSupported(self.name, "delete_user")

    def copy_user(self, user: str, source_user: str, full_name: str, password: str) -> OpResult:
        raise NotSupported(self.name, "copy_user")

    def user_groups(self) -> List[UserGroup]:
        raise NotSupported(self.name, "user_groups", "VICIdial's API has no user-group functions; use the admin UI "
                                                     "(selenium) backend or a login with ui_fallback")

    def get_user_group(self, group: str) -> Optional[UserGroup]:
        return next((g for g in self.user_groups() if g.user_group == group), None)

    def add_user_group(self, group: str, group_name: str, allowed_campaigns: Sequence[str] = ()) -> OpResult:
        raise NotSupported(self.name, "add_user_group", "no API function; use the admin UI backend")

    def update_user_group(self, group: str, *, group_name: Optional[str] = None,
                          allowed_campaigns: Optional[Sequence[str]] = None) -> OpResult:
        raise NotSupported(self.name, "update_user_group", "no API function; use the admin UI backend")

    def delete_user_group(self, group: str) -> OpResult:
        raise NotSupported(self.name, "delete_user_group", "no API function; use the admin UI backend")

    # ---------------------------------------------------------- lifecycle
    def close(self) -> None:
        """Release resources (HTTP session, browser)."""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ====================================================================
    # Convenience operations built on the primitives above (all backends).
    # ====================================================================
    def get_campaign(self, campaign_id: str) -> Optional[Campaign]:
        for c in self.campaigns(campaign_id):
            if c.campaign_id == campaign_id:
                return c
        return None

    def set_dial_level(self, campaign_id: str, level: float) -> OpResult:
        if not 0 <= float(level) <= 18:
            raise ValueError("VICIdial auto_dial_level must be between 0 and 18")
        return self.update_campaign(campaign_id, auto_dial_level=_fmt_level(level))

    def set_campaign_active(self, campaign_id: str, active: bool) -> OpResult:
        return self.update_campaign(campaign_id, active="Y" if active else "N")

    def reset_hopper(self, campaign_id: str) -> OpResult:
        return self.update_campaign(campaign_id, reset_hopper="Y")

    def hopper_count(self, campaign_id: str) -> int:
        return len(self.hopper(campaign_id))

    def set_list_active(self, list_id: str, active: bool) -> OpResult:
        return self.update_list(list_id, active="Y" if active else "N")

    def reset_list(self, list_id: str) -> OpResult:
        return self.update_list(list_id, reset_list=True)

    # ---------------------------------------------------- recording files
    def _http_credentials(self):
        """(user, password) for fetching recording files, or None. Backends override."""
        return None

    def download_recording(self, rec: Recording, dest_dir: str, *, overwrite: bool = False,
                           timeout: float = 120, verify_tls: bool = True) -> str:
        """Download one recording file (from ``Recording.location``) into ``dest_dir``.

        Works for both backends: the location URL comes from recording_lookup
        (API) or the lead page (Selenium). Many installs protect the recording
        directory with the same HTTP basic auth as the admin, so the backend's
        credentials are sent. Returns the local path. Streams to disk; writes to
        a .part file first so a broken download never looks complete.
        """
        import os
        from urllib.parse import urlsplit, unquote
        import requests
        if not rec.location:
            raise ValueError(f"recording {rec.recording_id} has no location URL")
        name = unquote(os.path.basename(urlsplit(rec.location).path)) or f"{rec.recording_id}.wav"
        os.makedirs(dest_dir, exist_ok=True)
        path = os.path.join(dest_dir, name)
        if os.path.exists(path) and not overwrite:
            return path
        r = requests.get(rec.location, auth=self._http_credentials(), stream=True, timeout=timeout, verify=verify_tls)
        if r.status_code != 200:
            from .errors import TransportError
            raise TransportError(f"recording {rec.recording_id}: HTTP {r.status_code} for {rec.location}")
        with open(path + ".part", "wb") as f:
            for chunk in r.iter_content(65536):
                f.write(chunk)
        os.replace(path + ".part", path)
        return path

    def find_lead_ids(self, phone_number: str) -> List[str]:
        res = self.search_leads([phone_number])
        return res[0].lead_ids if res else []

    def upload_leads(self, leads: Iterable[Lead], *, list_id: Optional[str] = None,
                     duplicate_check: Optional[str] = None, dnc_check: bool = False,
                     stop_on_error: bool = False) -> BulkResult:
        """Add many leads one by one, collecting per-row results.

        Works on every backend. Duplicate errors count as ``skipped``.
        """
        result = BulkResult()
        for i, lead in enumerate(leads, start=1):
            result.total += 1
            if list_id and not lead.list_id:
                lead.list_id = str(list_id)
            try:
                r = self.add_lead(lead, duplicate_check=duplicate_check, dnc_check=dnc_check)
            except ApiError as e:
                if "DUPLICATE" in e.message or "DNC" in e.message:
                    result.skipped += 1
                else:
                    result.failed += 1
                result.errors.append({"row": i, "phone_number": lead.phone_number, "error": str(e)})
                if stop_on_error and result.failed:
                    break
                continue
            if r.ok:
                result.added += 1
                if r.id:
                    result.lead_ids.append(r.id)
            else:
                result.failed += 1
                result.errors.append({"row": i, "phone_number": lead.phone_number, "error": r.message})
        log.info("upload_leads: %s added, %s skipped, %s failed of %s", result.added, result.skipped,
                 result.failed, result.total)
        return result


def _fmt_level(level: float) -> str:
    """3 -> '3.0', 2.25 -> '2.25' (the format VICIdial stores/displays)."""
    s = f"{float(level):.2f}".rstrip("0")
    return s + "0" if s.endswith(".") else s
