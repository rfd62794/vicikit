"""SeleniumBackend: the same VicidialBackend contract, driven through the
VICIdial admin web UI, for installs where the API is disabled or the client
won't grant an API user.

What it can't do honestly it refuses with ``NotSupported`` (agent pause /
resume / dispo happen in the agent's own browser session, not the admin UI).
"""
from __future__ import annotations

import logging
import re
from typing import Dict, List, Optional, Sequence

from ..backend import VicidialBackend
from ..errors import NotSupported
from ..models import (AgentStatus, CallLogEntry, Campaign, HopperEntry, Lead, LeadSearchResult,
                      ListInfo, OpResult, Recording, _num, UserGroup, VUser)
from . import pages as P
from .profile import load_profile
try:
    from selenium.common.exceptions import WebDriverException
except ImportError:  # pragma: no cover
    WebDriverException = Exception
from .session import RETRYABLE, HAVE_SELENIUM, WebSession, ui_step

log = logging.getLogger(__name__)

# API field names that the admin UI exposes under another name.
_CAMPAIGN_ALIASES = {"list_order": "lead_order"}


class SeleniumBackend(VicidialBackend):
    name = "selenium"

    def __init__(self, base_url: str, user: str, password: str, *, profile=None,
                 profile_overrides: Optional[Dict] = None, headless: bool = True, timeout: float = 15,
                 retries: int = 2, artifacts_dir: str = "artifacts", browser: str = "chrome",
                 chrome_binary: Optional[str] = None, driver=None):
        self.profile = profile if isinstance(profile, dict) else load_profile(profile, profile_overrides)
        self.session = WebSession(base_url, user, password, self.profile, headless=headless, timeout=timeout,
                                  retries=retries, artifacts_dir=artifacts_dir, browser=browser,
                                  chrome_binary=chrome_binary, driver=driver)

    # --------------------------------------------------------------- system
    @ui_step("version")
    def version(self) -> Dict[str, str]:
        cfg = self.profile.get("version", {})
        self.session.open(cfg.get("url", "/vicidial/admin.php"))
        m = re.search(cfg.get("regex", r"VERSION:\s*(\S+).*?BUILD:\s*(\S+)"), self.session.driver.page_source, re.S)
        if not m:
            return {"version": "unknown", "build": "unknown", "source": "admin-ui"}
        return {"version": m.group(1), "build": m.group(2) if m.lastindex and m.lastindex > 1 else "",
                "source": "admin-ui"}

    @ui_step("check_pages")
    def check_pages(self, sample: Optional[Dict[str, str]] = None) -> Dict[str, str]:
        """Smoke-test each configured page against a live install (read-only).

        ``sample`` supplies IDs to use, e.g. {"campaign_id": "TESTCAMP",
        "list_id": "101", "lead_id": "1"}. Returns page -> "ok" / error text.
        Use this first on any new client server to see which selectors need fixing.
        """
        sample = sample or {}
        report = {}
        for key, cfg in self.profile.get("pages", {}).items():
            if not cfg.get("url") or cfg.get("enabled") is False:
                continue
            needed = re.findall(r"{(\w+)}", cfg["url"])
            if any(n not in sample for n in needed):
                report[key] = f"skipped (needs {', '.join(needed)})"
                continue
            try:
                self.session.open(cfg["url"], ready=cfg.get("ready"), **{n: sample[n] for n in needed})
                missing = [f for f, sel in (cfg.get("fields") or {}).items() if not self.session.exists(sel)]
                report[key] = "ok" if not missing else f"missing fields: {', '.join(missing)}"
            except Exception as e:  # report, don't stop
                report[key] = f"error: {e.__class__.__name__}"
        return report

    # ---------------------------------------------------------------- leads
    @ui_step("add_lead", retry=False)
    def add_lead(self, lead, *, dnc_check=False, duplicate_check=None, add_to_hopper=False,
                 campaign_id=None, custom_fields=None) -> OpResult:
        if not lead.list_id:
            raise ValueError("lead.list_id is required")
        if duplicate_check:
            # The UI has no duplicate check: emulate the common DUPLIST/DUPSYS cases by searching first.
            existing = self.find_lead_ids(lead.phone_number)
            if existing:
                from ..errors import ApiError
                raise ApiError("add_lead", "DUPLICATE PHONE NUMBER (ui search)", [lead.phone_number] + existing)
        if dnc_check or add_to_hopper:
            log.warning("selenium add_lead: dnc_check/add_to_hopper are not available in the admin UI; ignored")
        values = lead.fields()
        values.update(custom_fields or {})
        r = P.LeadAddPage(self.session).add(lead.list_id, values)
        return OpResult(ok=True, message="LEAD ADDED (ui)", id=r["lead_id"])

    @ui_step("update_lead")
    def update_lead(self, lead_id, fields, *, add_to_hopper=False, reset_lead=False) -> OpResult:
        if add_to_hopper or reset_lead:
            log.warning("selenium update_lead: add_to_hopper/reset_lead not available in the admin UI; ignored")
        P.LeadPage(self.session).update(str(lead_id), {k: v for k, v in fields.items()})
        return OpResult(ok=True, message="LEAD UPDATED (ui)", id=str(lead_id))

    @ui_step("delete_lead", retry=False)
    def delete_lead(self, lead_id) -> OpResult:
        P.LeadPage(self.session).delete(str(lead_id))
        return OpResult(ok=True, message="LEAD DELETED (ui)", id=str(lead_id))

    @ui_step("get_lead")
    def get_lead(self, lead_id) -> Optional[Lead]:
        data = P.LeadPage(self.session).load(str(lead_id))
        return Lead.from_row(data) if data else None

    @ui_step("search_leads")
    def search_leads(self, phone_numbers: Sequence[str]) -> List[LeadSearchResult]:
        page = P.LeadSearchPage(self.session)
        return [LeadSearchResult(phone_number=p, lead_ids=page.search(p)) for p in phone_numbers]

    # ---------------------------------------------------------------- lists
    @ui_step("add_list", retry=False)
    def add_list(self, list_id, list_name, campaign_id, *, active=False, **fields) -> OpResult:
        vals = {"list_id": str(list_id), "list_name": list_name, "campaign_id": campaign_id,
                "active": "Y" if active else "N", **fields}
        transient = RETRYABLE + ((WebDriverException,) if HAVE_SELENIUM else ())
        try:
            P.ListAddPage(self.session).add(vals)
        except transient as e:
            # verify-then-retry: only repeat the add if the list really does not exist yet
            log.warning("add_list %s: transient %s, verifying before retry", list_id, e.__class__.__name__)
            if P.ListPage(self.session).load(str(list_id)) is None:
                P.ListAddPage(self.session).add(vals)
        return OpResult(ok=True, message="LIST ADDED (ui)", id=str(list_id))

    # a plain field update is idempotent; reset_list is a one-shot action, so it is never replayed
    @ui_step("update_list", retry=lambda a, kw: not kw.get("reset_list"))
    def update_list(self, list_id, *, reset_list=False, **fields) -> OpResult:
        if reset_list:
            fields["reset_list"] = "Y"
        P.ListPage(self.session).update(str(list_id), fields)
        return OpResult(ok=True, message="LIST UPDATED (ui)", id=str(list_id))

    @ui_step("list_ids")
    def list_ids(self) -> List[str]:
        return P.ListsIndexPage(self.session).list_ids()

    @ui_step("list_info")
    def list_info(self, list_id, *, counts=True) -> Optional[ListInfo]:
        d = P.ListPage(self.session).load(str(list_id))
        if d is None:
            return None
        return ListInfo(list_id=str(list_id), list_name=d.get("list_name", ""), campaign_id=d.get("campaign_id", ""),
                        active=d.get("active", ""), expiration_date=d.get("expiration_date", ""),
                        all_leads_count=_num(d.get("all_leads_count")), new_leads_count=_num(d.get("new_leads_count")),
                        extra={"list_description": d.get("list_description", "")})

    # ------------------------------------------------------------ campaigns
    @ui_step("campaigns")
    def campaigns(self, campaign_id=None) -> List[Campaign]:
        ids = [campaign_id] if campaign_id else P.CampaignsIndexPage(self.session).campaign_ids()
        out = []
        page = P.CampaignPage(self.session)
        for cid in ids:
            d = page.load(cid)
            if not d:
                continue
            out.append(Campaign(campaign_id=cid, campaign_name=d.get("campaign_name", ""), active=d.get("active", ""),
                                dial_method=d.get("dial_method", ""), dial_level=_num(d.get("auto_dial_level"), float),
                                lead_order=d.get("lead_order", ""), hopper_level=_num(d.get("hopper_level")),
                                dial_statuses=[s for s in d.get("dial_statuses", "").split() if s and s != "-"]))
        return out

    # reset_hopper=Y is a one-shot action: never replay it after a half-finished submit
    @ui_step("update_campaign", retry=lambda a, kw: str(kw.get("reset_hopper", "")).upper() != "Y")
    def update_campaign(self, campaign_id, **fields) -> OpResult:
        vals = {_CAMPAIGN_ALIASES.get(k, k): v for k, v in fields.items()}
        P.CampaignPage(self.session).update(campaign_id, vals)
        return OpResult(ok=True, message="CAMPAIGN UPDATED (ui)", id=campaign_id)

    @ui_step("hopper")
    def hopper(self, campaign_id) -> List[HopperEntry]:
        rows = P.HopperPage(self.session).rows(campaign_id)
        known = {"lead_id", "list_id", "phone_number", "status", "priority"}
        return [HopperEntry(lead_id=r.get("lead_id", ""), list_id=r.get("list_id", ""),
                            phone_number=r.get("phone_number", ""), status=r.get("status", ""),
                            priority=_num(r.get("priority")), extra={k: v for k, v in r.items() if k not in known})
                for r in rows if r.get("lead_id")]

    # --------------------------------------------------------------- agents
    @ui_step("logged_in_agents")
    def logged_in_agents(self, campaigns=None) -> List[AgentStatus]:
        out = []
        for r in P.AgentsPage(self.session).rows():
            if not r.get("user") or r["user"].startswith("-"):
                continue
            if campaigns and r.get("campaign_id") not in campaigns:
                continue
            secs = None
            if r.get("mmss") and re.match(r"^\d+:\d{2}$", r["mmss"]):
                mm, ss = r["mmss"].split(":")
                secs = int(mm) * 60 + int(ss)
            user = re.sub(r"\s*\+$", "", r["user"]).strip()   # realtime grid appends " +" (info toggle)
            out.append(AgentStatus(user=user, status=r.get("status", "").upper(), campaign_id=r.get("campaign_id", ""),
                                   lead_id=r.get("lead_id", ""), calls_today=_num(r.get("calls_today")),
                                   full_name=r.get("full_name", ""), pause_code=r.get("pause_code", ""),
                                   session_id=r.get("session_id", ""), seconds_in_status=secs,
                                   extra={k: v for k, v in r.items() if k in ("station", "mmss")}))
        return out

    def agent_status(self, agent_user) -> Optional[AgentStatus]:
        return next((a for a in self.logged_in_agents() if a.user == str(agent_user)), None)

    def pause_agent(self, agent_user):
        raise NotSupported(self.name, "pause_agent", "pausing is an agent-session action (Agent API or the agent screen)")

    def resume_agent(self, agent_user):
        raise NotSupported(self.name, "resume_agent", "resuming is an agent-session action (Agent API or the agent screen)")

    @ui_step("logout_agent", retry=False)
    def logout_agent(self, agent_user) -> OpResult:
        P.AgentLogoutPage(self.session).logout(str(agent_user))
        return OpResult(ok=True, message="AGENT LOGGED OUT (ui emergency logout)", id=str(agent_user))

    # ----------------------------------------------------------- calls/DNC
    @ui_step("recordings")
    def recordings(self, *, lead_id=None, agent_user=None, date=None) -> List[Recording]:
        if not lead_id:
            raise NotSupported(self.name, "recordings by agent/date", "the admin UI lists recordings per lead; pass lead_id")
        rows = P.LeadPage(self.session).recordings(str(lead_id))
        return [Recording(recording_id=r.get("recording_id", ""), start_time=r.get("start_time", ""), user=r.get("user", ""),
                          lead_id=str(lead_id), location=r.get("location", ""), duration=_num(r.get("duration")))
                for r in rows]

    @ui_step("call_log")
    def call_log(self, phone_number) -> List[CallLogEntry]:
        out = []
        page = P.LeadPage(self.session)
        for lead_id in P.LeadSearchPage(self.session).search(phone_number):
            for r in page.call_log(lead_id):
                out.append(CallLogEntry(phone_number=phone_number, call_date=r.get("call_date", ""),
                                        list_id=r.get("list_id", ""), length_in_sec=_num(r.get("length_in_sec")),
                                        status=r.get("status", ""), user=r.get("user", ""),
                                        extra={"lead_id": lead_id, **{k: v for k, v in r.items()
                                               if k not in ("call_date", "list_id", "length_in_sec", "status", "user")}}))
        return out

    @ui_step("add_dnc")
    def add_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL") -> OpResult:
        P.DncPage(self.session).submit_numbers([phone_number], campaign_id, "add")
        return OpResult(ok=True, message="DNC ADDED (ui)", id=phone_number)

    @ui_step("delete_dnc")
    def delete_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL") -> OpResult:
        P.DncPage(self.session).submit_numbers([phone_number], campaign_id, "delete")
        return OpResult(ok=True, message="DNC DELETED (ui)", id=phone_number)

    def add_dnc_bulk(self, phone_numbers: Sequence[str], campaign_id="SYSTEM_INTERNAL") -> OpResult:
        """One form submit for many numbers (the DNC screen takes a textarea)."""
        P.DncPage(self.session).submit_numbers(list(phone_numbers), campaign_id, "add")
        return OpResult(ok=True, message=f"{len(phone_numbers)} DNC numbers submitted (ui)")

    def _http_credentials(self):
        return (self.session.user, self.session.password)

    # ------------------------------------------------- users & user groups
    @ui_step("users")
    def users(self) -> List[VUser]:
        return [VUser(user=r["id"], full_name=r.get("full_name", ""), user_group=r.get("user_group", ""),
                      user_level=_num(r.get("user_level")), active=r.get("active", ""))
                for r in P.UsersIndexPage(self.session).rows()]

    @ui_step("get_user")
    def get_user(self, user) -> Optional[VUser]:
        d = P.UserPage(self.session).load(str(user))
        if d is None:
            return None
        return VUser(user=str(user), full_name=d.get("full_name", ""), user_group=d.get("user_group", ""),
                     user_level=_num(d.get("user_level")), active=d.get("active", ""),
                     phone_login=d.get("phone_login", ""), email=d.get("email", ""))

    @ui_step("add_user", retry=False)
    def add_user(self, user, password, full_name, user_level, user_group, **fields) -> OpResult:
        vals = {"user": user, "pass": password, "full_name": full_name, "user_level": str(user_level),
                "user_group": user_group}
        vals.update({k: str(v) for k, v in fields.items() if k in ("phone_login", "phone_pass")})
        P.UserAddPage(self.session).add(vals)
        rest = {k: v for k, v in fields.items() if k not in ("phone_login", "phone_pass")}
        if rest:
            P.UserPage(self.session).update(str(user), {k: str(v) for k, v in rest.items()})
        return OpResult(ok=True, message="USER ADDED (ui)", id=str(user))

    @ui_step("update_user", retry=False)
    def update_user(self, user, **fields) -> OpResult:
        vals = {("pass" if k == "password" else k): str(v) for k, v in fields.items() if v is not None}
        P.UserPage(self.session).update(str(user), vals)
        return OpResult(ok=True, message="USER MODIFIED (ui)", id=str(user))

    @ui_step("delete_user", retry=False)
    def delete_user(self, user) -> OpResult:
        P.UserDeletePage(self.session).delete(str(user))
        return OpResult(ok=True, message="USER DELETED (ui)", id=str(user))

    @ui_step("copy_user", retry=False)
    def copy_user(self, user, source_user, full_name, password) -> OpResult:
        P.UserCopyPage(self.session).copy({"user": user, "pass": password, "full_name": full_name,
                                           "source_user": source_user})
        return OpResult(ok=True, message="USER COPIED (ui)", id=str(user))

    @ui_step("user_groups")
    def user_groups(self) -> List[UserGroup]:
        out = []
        page = P.UserGroupPage(self.session)
        for r in P.UserGroupsIndexPage(self.session).rows():
            d = page.load(r["id"]) or {}
            out.append(UserGroup(user_group=r["id"], group_name=d.get("group_name") or r.get("group_name", ""),
                                 allowed_campaigns=d.get("allowed_campaigns", []), users=_num(r.get("users")),
                                 extra={"campaign_choices": " ".join(d.get("campaign_choices", []))}))
        return out

    @ui_step("get_user_group")
    def get_user_group(self, group) -> Optional[UserGroup]:
        d = P.UserGroupPage(self.session).load(str(group))
        if d is None:
            return None
        return UserGroup(user_group=str(group), group_name=d.get("group_name", ""),
                         allowed_campaigns=d.get("allowed_campaigns", []),
                         extra={"campaign_choices": " ".join(d.get("campaign_choices", []))})

    @ui_step("add_user_group", retry=False)
    def add_user_group(self, group, group_name, allowed_campaigns=()) -> OpResult:
        P.UserGroupAddPage(self.session).add({"user_group": group, "group_name": group_name})
        if allowed_campaigns:
            P.UserGroupPage(self.session).update(str(group), allowed_campaigns=list(allowed_campaigns))
        return OpResult(ok=True, message="USER GROUP ADDED (ui)", id=str(group))

    @ui_step("update_user_group", retry=False)
    def update_user_group(self, group, *, group_name=None, allowed_campaigns=None) -> OpResult:
        P.UserGroupPage(self.session).update(str(group), group_name=group_name, allowed_campaigns=allowed_campaigns)
        return OpResult(ok=True, message="USER GROUP MODIFIED (ui)", id=str(group))

    @ui_step("delete_user_group", retry=False)
    def delete_user_group(self, group) -> OpResult:
        P.UserGroupDeletePage(self.session).delete(str(group))
        return OpResult(ok=True, message="USER GROUP DELETED (ui)", id=str(group))

    def close(self) -> None:
        self.session.close()
