"""Backend for VICIdial's HTTP APIs.

* Non-Agent API: ``{base_url}/vicidial/non_agent_api.php`` (admin-side ops)
* Agent API:     ``{base_url}/agc/api.php`` (acts on a logged-in agent session)

Function names, parameters and response formats follow vicidial.org
``docs/NON-AGENT_API.txt`` (2026-11-02) and ``docs/AGENT_API.txt`` (2025-08-30),
published at https://vicidial.org/docs/. The API user needs "Agent API Access" (vdc_agent_api_access)
plus the per-function permissions listed in those docs (user_level 7/8+, modify_leads,
modify_lists, modify_campaigns, view reports ...).
"""
from __future__ import annotations

import logging
import ssl
import time
from typing import Dict, List, Optional, Sequence
from urllib.parse import urljoin

import requests

from ..backend import VicidialBackend
from ..errors import ApiError, TransportError, WriteOutcomeUnknown
from ..models import (LEAD_FIELDS, AgentStatus, CallLogEntry, Campaign, HopperEntry, Lead,
                      LeadSearchResult, ListInfo, OpResult, Recording, UserGroup, VUser, _num)
from ..redact import redact
from . import parser

log = logging.getLogger(__name__)

NON_AGENT_PATH = "/vicidial/non_agent_api.php"
AGENT_PATH = "/agc/api.php"

# API functions that only read. Every other function (add_lead, update_*, add_dnc_phone,
# external_dial, pause_code, logout ...) may change dialer state, so it is treated as a write.
READ_ONLY_FUNCTIONS = frozenset({
    "version", "agent_campaigns", "agent_status", "campaigns_list", "hopper_list", "lead_all_info",
    "lead_search", "list_info", "logged_in_agents", "phone_number_log", "recording_lookup",
    "user_details", "users_list", "call_dispo_report", "lead_field_info", "in_group_status",
    "callid_info", "did_log_export", "agent_stats_export", "call_status_stats",
    "user_group_status", "blind_monitor_list",
})


def _never_sent(exc: BaseException) -> bool:
    """True when the request certainly did not reach the server: the TCP
    connect timed out or was refused, the host name did not resolve, or the
    server's certificate was not accepted.
    A read timeout or a connection dropped mid-request returns False: the
    server may already have acted on it."""
    if isinstance(exc, requests.ConnectTimeout):
        return True
    if isinstance(exc, requests.Timeout):          # ReadTimeout: request was sent
        return False
    try:
        from urllib3.exceptions import NewConnectionError, NameResolutionError  # type: ignore
        pre = (NewConnectionError, NameResolutionError)
    except ImportError:  # pragma: no cover - urllib3 < 2
        from urllib3.exceptions import NewConnectionError  # type: ignore
        pre = (NewConnectionError,)
    seen, todo = set(), [exc]
    while todo:
        e = todo.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        if isinstance(e, (*pre, ssl.SSLCertVerificationError)):     # a bad certificate ends it before the request
            return True
        # reason is an exception in urllib3 but a plain string on ssl.SSLError
        todo += [x for x in (getattr(e, "reason", None), e.__cause__, *e.args) if isinstance(x, BaseException)]
    return False


def _lead_id(v) -> str:
    """VICIdial strips non-digits from lead_id ("-6" becomes 6!), so a bad id
    could silently hit a different lead. Refuse anything that isn't digits."""
    s = str(v).strip()
    if not s.isdigit():
        raise ValueError(f"lead_id must be digits, got {v!r}")
    return s


def _yn(v: bool) -> str:
    return "Y" if v else "N"


class ApiBackend(VicidialBackend):
    name = "api"

    def __init__(self, base_url: str, user: str, password: str, *, source: str = "vicikit",
                 timeout: float = 30, verify_tls: bool = True, retries: int = 2,
                 non_agent_path: str = NON_AGENT_PATH, agent_path: str = AGENT_PATH,
                 method: str = "POST", session: Optional[requests.Session] = None):
        self.base_url = base_url.rstrip("/") + "/"
        self.user = user
        self.password = password
        self.source = source[:20]          # documented max 20 chars
        self.timeout = timeout
        self.verify_tls = verify_tls
        self.retries = retries
        # VICIdial's API scripts read GET or POST variables. POST (the default)
        # keeps passwords out of URLs, so out of web-server access logs and
        # proxies; GET matches the documented examples, for an install that needs it.
        self.method = method.upper()
        self.non_agent_url = urljoin(self.base_url, non_agent_path.lstrip("/"))
        self.agent_url = urljoin(self.base_url, agent_path.lstrip("/"))
        self.session = session or requests.Session()

    # ------------------------------------------------------------ transport
    def _get(self, url: str, params: Dict[str, str]) -> str:
        params = {k: v for k, v in params.items() if v is not None}
        full = {"source": self.source, "user": self.user, "pass": self.password, **params}
        secret_keys = ("pass", "agent_pass", "phone_pass")
        safe = {k: ("***" if k in secret_keys else v) for k, v in full.items()}
        secrets = [str(full[k]) for k in secret_keys if full.get(k)]
        # add_user/copy_user echo the new password in their SUCCESS line: never let it reach logs or results
        echoed = [str(full[k]) for k in ("agent_pass", "phone_pass") if full.get(k) and len(str(full[k])) >= 3]
        function = str(params.get("function") or "")
        read_only = function in READ_ONLY_FUNCTIONS
        shown = redact(url, secrets)
        attempt = 0
        while True:
            attempt += 1
            failure = None
            try:
                log.debug("%s %s %s", self.method, shown, safe)
                if self.method == "POST":
                    r = self.session.post(url, data=full, timeout=self.timeout, verify=self.verify_tls)
                else:
                    r = self.session.get(url, params=full, timeout=self.timeout, verify=self.verify_tls)
            except requests.RequestException as e:
                # Reads are retried on any connection failure or timeout. A write
                # (every function not in READ_ONLY_FUNCTIONS) is retried only when
                # the request never reached the server; after a read timeout or a
                # dropped connection it may already be applied, so a replay could
                # add a second lead or place a second dial.
                kind = type(e).__name__
                replay_safe = read_only or _never_sent(e)
                if isinstance(e, (requests.ConnectionError, requests.Timeout)) and replay_safe and attempt <= self.retries:
                    time.sleep(min(2 ** attempt, 10) * 0.25)
                    continue
                if replay_safe:
                    failure = TransportError(f"{shown}: {kind}: {redact(e, secrets)}")
                else:
                    log.warning("%s %s: no answer after sending; not retried (may have been applied)",
                                function or "?", kind)
                    failure = WriteOutcomeUnknown(function or "?", f"{shown}: {function or '?'} outcome unknown "
                                                  f"({kind}); not retried, check the dialer before trying again")
            if failure:
                # Raised outside the except block on purpose: the requests exception holds the URL and body,
                # so it must not travel along as __cause__ or __context__.
                raise failure
            if r.status_code == 401:
                raise TransportError(f"{shown}: HTTP 401 (bad API user/pass?)")
            if r.status_code >= 400:
                raise TransportError(f"{shown}: HTTP {r.status_code}")
            text = r.text.strip()
            for sec in echoed:
                text = text.replace(sec, "***")
            # a rejected login is echoed back as |user|password|
            text = "\n".join(redact(line, secrets) if line.startswith("ERROR") else line for line in text.split("\n"))
            log.debug("<- %s", text[:500])
            return text

    def non_agent(self, function: str, **params) -> str:
        """Call any Non-Agent API function and return raw text (raises on ERROR lines).

        Escape hatch for functions without a typed wrapper, e.g.
        ``backend.non_agent("call_dispo_report", campaigns="TESTCAMP")``.
        """
        text = self._get(self.non_agent_url, {"function": function, **params})
        parser.raise_for_error(text, function)
        return text

    def agent(self, function: str, agent_user: str, **params) -> str:
        """Call any Agent API function for ``agent_user`` (raises on ERROR)."""
        text = self._get(self.agent_url, {"function": function, "agent_user": agent_user, **params})
        if text.startswith("ERROR"):
            msg = text.split(":", 1)[1].strip() if ":" in text else text
            body, _, det = msg.partition(" - ")
            raise ApiError(function, body.strip(), det.split("|") if det else [], raw=text)
        return text

    def _table(self, function: str, *, empty_on: Optional[Sequence[str]] = None, **params) -> List[Dict[str, str]]:
        """Fetch an export table. "Nothing found" errors become ``[]``; pass
        ``empty_on`` to restrict which messages count as empty (so e.g. a
        missing campaign still raises)."""
        try:
            text = self.non_agent(function, stage="pipe", header="YES", **params)
        except ApiError as e:
            empty = any(m in e.message for m in empty_on) if empty_on is not None else e.is_not_found
            if empty:
                return []
            raise
        return parser.parse_table(text, "pipe")

    @staticmethod
    def _op(text: str) -> OpResult:
        """Write-call result. OK unless an ERROR line is present: some real
        calls answer only with NOTICE lines (e.g. update_campaign with just
        reset_hopper=Y -> "NO UPDATES DEFINED" + "HOPPER HAS BEEN RESET")."""
        lines = parser.status_lines(text)
        success = [s for s in lines if s.kind == "SUCCESS"]
        notices = [s.raw for s in lines if s.kind == "NOTICE"]
        meaningful = [s for s in lines if s.kind == "NOTICE" and "NO UPDATES DEFINED" not in s.message]
        head = (success or meaningful or lines or [None])[0]
        msg = (f"{head.function} {head.message}".strip() if head else text)
        ok = not any(s.kind == "ERROR" for s in lines)
        return OpResult(ok=ok, message=msg, notices=notices, raw=text)

    # --------------------------------------------------------------- system
    def version(self) -> Dict[str, str]:
        text = self._get(self.non_agent_url, {"function": "version"})
        parser.raise_for_error(text, "version")
        return parser.parse_kv_pipe(text)

    # ---------------------------------------------------------------- leads
    def add_lead(self, lead, *, dnc_check=False, duplicate_check=None, add_to_hopper=False,
                 campaign_id=None, custom_fields=None) -> OpResult:
        params = lead.fields()
        params.setdefault("phone_code", "1")
        if dnc_check:
            params["dnc_check"] = "Y"
        if duplicate_check:
            params["duplicate_check"] = duplicate_check
        if add_to_hopper:
            params["add_to_hopper"] = "Y"
        if campaign_id:
            params["campaign_id"] = campaign_id
            if dnc_check:
                params["campaign_dnc_check"] = "Y"
        if custom_fields:
            params["custom_fields"] = "Y"
            params.update(custom_fields)
        text = self.non_agent("add_lead", **params)
        res = self._op(text)
        res.id = self._added_lead_id(text, str(params.get("list_id", "")))
        return res

    @staticmethod
    def _added_lead_id(text: str, list_id: str) -> Optional[str]:
        """lead_id from an add_lead SUCCESS line.

        The docs show ``phone|user|list_id|lead_id|gmt`` but a live 2.14-969a
        (API 2.14-212) returns ``phone|list_id|lead_id|gmt|user``. Locate the
        list_id and take the field after it; fall back to either layout.
        """
        for s in parser.status_lines(text):
            if s.kind != "SUCCESS" or s.function != "add_lead":
                continue
            d = s.details
            for i in (1, 2):
                if len(d) > i + 1 and d[i] == list_id and d[i + 1].isdigit():
                    return d[i + 1]
            for i in (2, 3):
                if len(d) > i and d[i].isdigit():
                    return d[i]
        return None

    def update_lead(self, lead_id, fields, *, add_to_hopper=False, reset_lead=False) -> OpResult:
        lead_id = _lead_id(lead_id)
        params = dict(fields)
        params["lead_id"] = lead_id
        if add_to_hopper:
            params["add_to_hopper"] = "Y"
        if reset_lead:
            params["reset_lead"] = "Y"
        control = {"lead_id", "add_to_hopper", "reset_lead"}
        if any(k not in LEAD_FIELDS and k not in control for k in params):
            params["custom_fields"] = "Y"   # non-standard names are custom-field labels
        res = self._op(self.non_agent("update_lead", **params))
        res.id = str(lead_id)
        return res

    def delete_lead(self, lead_id) -> OpResult:
        lead_id = _lead_id(lead_id)
        res = self._op(self.non_agent("update_lead", lead_id=lead_id, delete_lead="Y"))
        res.id = str(lead_id)
        return res

    def get_lead(self, lead_id) -> Optional[Lead]:
        lead_id = _lead_id(lead_id)
        rows = self._table("lead_all_info", lead_id=lead_id)
        return Lead.from_row(rows[0]) if rows else None

    def search_leads(self, phone_numbers: Sequence[str]) -> List[LeadSearchResult]:
        rows = self._table("lead_search", phone_number=",".join(phone_numbers))
        out = []
        for r in rows:
            ids = [i for i in (r.get("lead_ids") or "").split("-") if i]
            out.append(LeadSearchResult(phone_number=r.get("search_key", ""), lead_ids=ids))
        if not rows:
            out = [LeadSearchResult(phone_number=p) for p in phone_numbers]
        return out

    # ---------------------------------------------------------------- lists
    def add_list(self, list_id, list_name, campaign_id, *, active=False, **fields) -> OpResult:
        res = self._op(self.non_agent("add_list", list_id=list_id, list_name=list_name,
                                      campaign_id=campaign_id, active=_yn(active), **fields))
        res.id = str(list_id)
        return res

    def update_list(self, list_id, *, reset_list=False, **fields) -> OpResult:
        if reset_list:
            fields["reset_list"] = "Y"
        res = self._op(self.non_agent("update_list", list_id=list_id, **fields))
        res.id = str(list_id)
        return res

    def delete_list(self, list_id, *, delete_leads=True) -> OpResult:
        """update_list delete_list=Y (verified on API 2.14-212: replies NOTICE-only,
        "LIST HAS BEEN DELETED" / "LEADS IN LIST HAVE BEEN DELETED")."""
        params = {"delete_list": "Y"}
        if delete_leads:
            params["delete_leads"] = "Y"
        res = self._op(self.non_agent("update_list", list_id=list_id, **params))
        res.id = str(list_id)
        if not any("LIST HAS BEEN DELETED" in n for n in res.notices):
            res.ok = False
        return res

    def list_info(self, list_id, *, counts=True) -> Optional[ListInfo]:
        params = {"list_id": list_id}
        if counts:
            params.update(leads_counts="Y", dialable_count="Y")
        rows = self._table("list_info", **params)
        if not rows:
            return None
        r = rows[0]
        known = {"list_id", "list_name", "campaign_id", "active", "expiration_date", "resets_today",
                 "all_leads_count", "new_leads_count", "dialable_count"}
        return ListInfo(list_id=r.get("list_id", str(list_id)), list_name=r.get("list_name", ""),
                        campaign_id=r.get("campaign_id", ""), active=r.get("active", ""),
                        expiration_date=r.get("expiration_date", ""),
                        resets_today=_num(r.get("resets_today")),
                        all_leads_count=_num(r.get("all_leads_count")),
                        new_leads_count=_num(r.get("new_leads_count")),
                        dialable_count=_num(r.get("dialable_count")),
                        extra={k: v for k, v in r.items() if k not in known})

    # ------------------------------------------------------------ campaigns
    def campaigns(self, campaign_id=None) -> List[Campaign]:
        rows = self._table("campaigns_list", campaign_id=campaign_id)
        out = []
        known = {"campaign_id", "campaign_name", "active", "dial_method", "dial_level",
                 "auto_dial_level", "lead_order", "hopper_level", "dial_statuses"}
        for r in rows:
            out.append(Campaign(
                campaign_id=r.get("campaign_id", ""), campaign_name=r.get("campaign_name", ""),
                active=r.get("active", ""), dial_method=r.get("dial_method", ""),
                dial_level=_num(r.get("dial_level") or r.get("auto_dial_level"), float),
                lead_order=r.get("lead_order", ""), hopper_level=_num(r.get("hopper_level")),
                dial_statuses=[s for s in (r.get("dial_statuses") or "").split() if s and s != "-"],
                extra={k: v for k, v in r.items() if k not in known}))
        return out

    def update_campaign(self, campaign_id, **fields) -> OpResult:
        res = self._op(self.non_agent("update_campaign", campaign_id=campaign_id, **fields))
        res.id = str(campaign_id)
        return res

    def hopper(self, campaign_id) -> List[HopperEntry]:
        rows = self._table("hopper_list", campaign_id=campaign_id, empty_on=("NO LEADS IN THE HOPPER",))
        known = {"lead_id", "list_id", "phone_number", "status", "priority"}
        return [HopperEntry(lead_id=r.get("lead_id", ""), list_id=r.get("list_id", ""),
                            phone_number=r.get("phone_number", ""), status=r.get("status", ""),
                            priority=_num(r.get("priority")),
                            extra={k: v for k, v in r.items() if k not in known}) for r in rows]

    # --------------------------------------------------------------- agents
    @staticmethod
    def _agent_from_row(r: Dict[str, str], user: str = "") -> AgentStatus:
        known = {"user", "status", "campaign_id", "lead_id", "calls_today", "full_name", "user_group",
                 "pause_code", "sub_status", "real_time_sub_status", "session_id"}
        return AgentStatus(user=r.get("user") or user, status=r.get("status", ""),
                           campaign_id=r.get("campaign_id", ""), lead_id=r.get("lead_id", ""),
                           calls_today=_num(r.get("calls_today")), full_name=r.get("full_name", ""),
                           user_group=r.get("user_group", ""), pause_code=r.get("pause_code", ""),
                           sub_status=r.get("sub_status") or r.get("real_time_sub_status", ""),
                           session_id=r.get("session_id", ""),
                           extra={k: v for k, v in r.items() if k not in known})

    def logged_in_agents(self, campaigns=None) -> List[AgentStatus]:
        rows = self._table("logged_in_agents", show_sub_status="YES",
                           campaigns="|".join(campaigns) if campaigns else None)
        return [self._agent_from_row(r) for r in rows]

    def agent_status(self, agent_user) -> Optional[AgentStatus]:
        rows = self._table("agent_status", agent_user=agent_user)
        return self._agent_from_row(rows[0], agent_user) if rows else None

    def pause_agent(self, agent_user) -> OpResult:
        return self._op(self.agent("external_pause", agent_user, value="PAUSE"))

    def resume_agent(self, agent_user) -> OpResult:
        return self._op(self.agent("external_pause", agent_user, value="RESUME"))

    def logout_agent(self, agent_user) -> OpResult:
        return self._op(self.agent("logout", agent_user, value="LOGOUT"))

    def set_pause_code(self, agent_user, code) -> OpResult:
        if len(code) > 6:
            raise ValueError("pause codes are at most 6 characters")
        return self._op(self.agent("pause_code", agent_user, value=code))

    def dispo_agent(self, agent_user, status) -> OpResult:
        return self._op(self.agent("external_status", agent_user, value=status))

    def hangup_agent(self, agent_user) -> OpResult:
        return self._op(self.agent("external_hangup", agent_user, value="1"))

    def external_dial(self, agent_user, phone_number, *, phone_code="1", search=True, preview=False) -> OpResult:
        return self._op(self.agent("external_dial", agent_user, value=phone_number, phone_code=phone_code,
                                   search="YES" if search else "NO", preview="YES" if preview else "NO",
                                   focus="NO"))

    # ----------------------------------------------------------- calls/DNC
    def recordings(self, *, lead_id=None, agent_user=None, date=None) -> List[Recording]:
        rows = self._table("recording_lookup", lead_id=lead_id, agent_user=agent_user, date=date, duration="Y")
        return [Recording(recording_id=r.get("recording_id", ""), start_time=r.get("start_time", ""),
                          user=r.get("user", ""), lead_id=r.get("lead_id", ""), location=r.get("location", ""),
                          duration=_num(r.get("duration"))) for r in rows]

    def call_log(self, phone_number) -> List[CallLogEntry]:
        rows = self._table("phone_number_log", phone_number=phone_number, type="ALL")
        known = {"phone_number", "call_date", "list_id", "length_in_sec", "call_status", "user"}
        return [CallLogEntry(phone_number=r.get("phone_number", ""), call_date=r.get("call_date", ""),
                             list_id=r.get("list_id", ""), length_in_sec=_num(r.get("length_in_sec")),
                             status=r.get("call_status", ""), user=r.get("user", ""),
                             extra={k: v for k, v in r.items() if k not in known}) for r in rows]

    def add_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL") -> OpResult:
        try:
            return self._op(self.non_agent("add_dnc_phone", phone_number=phone_number, campaign_id=campaign_id))
        except ApiError as e:
            if "ALREADY EXISTS" in e.message:   # idempotent
                return OpResult(ok=True, message=e.message, raw=e.raw)
            raise

    def delete_dnc(self, phone_number, campaign_id="SYSTEM_INTERNAL") -> OpResult:
        return self._op(self.non_agent("delete_dnc_phone", phone_number=phone_number, campaign_id=campaign_id))

    def _http_credentials(self):
        return (self.user, self.password)

    # ------------------------------------------------- users & user groups
    def users(self) -> List[VUser]:
        rows = self._table("users_list", empty_on=("NO USERS FOUND",))
        return [_vuser(r) for r in rows]

    def get_user(self, user) -> Optional[VUser]:
        rows = self._table("user_details", agent_user=user, empty_on=("USER NOT FOUND",))
        return _vuser(rows[0]) if rows else None

    def add_user(self, user, password, full_name, user_level, user_group, **fields) -> OpResult:
        res = self._op(self.non_agent("add_user", agent_user=user, agent_pass=password, agent_full_name=full_name,
                                      agent_user_level=str(user_level), agent_user_group=user_group,
                                      **_user_params(fields)))
        res.id = str(user)
        return res

    def update_user(self, user, **fields) -> OpResult:
        res = self._op(self.non_agent("update_user", agent_user=user, **_user_params(fields)))
        res.id = str(user)
        return res

    def delete_user(self, user) -> OpResult:
        res = self._op(self.non_agent("update_user", agent_user=user, delete_user="Y"))
        res.id = str(user)
        if "DELETED" not in (res.message or "") and not any("DELETED" in n for n in res.notices):
            res.ok = False
        return res

    def copy_user(self, user, source_user, full_name, password) -> OpResult:
        res = self._op(self.non_agent("copy_user", agent_user=user, agent_pass=password, agent_full_name=full_name,
                                      source_user=source_user))
        res.id = str(user)
        return res

    def agent_campaigns(self, agent_user: str) -> List[str]:
        rows = self._table("agent_campaigns", agent_user=agent_user, empty_on=("NO AVAILABLE CAMPAIGNS",))
        if not rows:
            return []
        return [c for c in (rows[0].get("allowed_campaigns_list") or "").split("-") if c]

    def close(self) -> None:
        self.session.close()


_USER_PARAM = {"full_name": "agent_full_name", "pass": "agent_pass", "password": "agent_pass",
               "user_level": "agent_user_level", "user_group": "agent_user_group"}


def _user_params(fields: Dict[str, str]) -> Dict[str, str]:
    return {_USER_PARAM.get(k, k): str(v) for k, v in fields.items() if v is not None}


def _vuser(r: Dict[str, str]) -> VUser:
    known = {"user", "full_name", "user_group", "user_level", "active", "email"}
    return VUser(user=r.get("user", ""), full_name=r.get("full_name", ""), user_group=r.get("user_group", ""),
                 user_level=_num(r.get("user_level")), active=r.get("active", ""), email=r.get("email", ""),
                 extra={k: v for k, v in r.items() if k not in known})
