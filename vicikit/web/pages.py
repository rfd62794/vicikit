"""Page objects for the VICIdial admin UI.

Each page object knows one screen: how to open it, which fields it has, how
to submit and how to read results. All URLs/selectors come from the profile
(``profiles/default.yaml``), so supporting a different VICIdial version or
skin means editing YAML, not this file.
"""
from __future__ import annotations

import re
from typing import Dict, List, Optional

from ..errors import NotSupported, UiError
from .session import WebSession


def _editable(el) -> bool:
    try:
        return (el.get_attribute("type") or "").lower() != "hidden" and el.is_enabled() and el.is_displayed()
    except Exception:
        return False


class Page:
    key = ""

    def __init__(self, session: WebSession):
        self.s = session
        try:
            self.cfg: Dict = session.profile["pages"][self.key]
        except KeyError:
            raise UiError(f"profile has no 'pages.{self.key}' section")

    def open(self, **fmt):
        self.s.open(self.cfg["url"], ready=self.cfg.get("ready"), **fmt)
        return self

    def open_if_exists(self, **fmt) -> bool:
        """Open the page; return False (quickly) if it shows ``not_found_text``
        or the ready element never appears, instead of raising."""
        from selenium.webdriver.support.ui import WebDriverWait
        self.s.ensure_login()
        self.s.driver.get(self.s.url(self.cfg["url"], **fmt))
        ready, nf = self.cfg.get("ready"), (self.cfg.get("not_found_text") or "").lower()
        if not ready:
            return True
        try:
            WebDriverWait(self.s.driver, self.s.timeout).until(
                lambda d: self.s.exists(ready) or (nf and nf in self.s.page_text().lower()))
        except Exception:
            return False
        if nf and nf in self.s.page_text().lower():
            return False
        if not self.s.exists(ready):
            return False
        # Some stock screens (campaign modify) render an empty form for an
        # unknown id instead of an error; treat an empty key field as "missing".
        empty = self.cfg.get("not_found_if_empty")
        if empty and not self.s.get_value(self.s.find(empty)).strip():
            return False
        return True

    def _selector(self, name: str):
        sel = (self.cfg.get("fields") or {}).get(name)
        if not sel and self.cfg.get("field_selector"):
            # field_aliases: API/model name -> the UI input name (e.g. vendor_lead_code -> vendor_id)
            ui = (self.cfg.get("field_aliases") or {}).get(name, name)
            sel = self.cfg["field_selector"].replace("{field}", ui)
        return sel

    def field(self, name: str):
        sel = self._selector(name)
        if not sel:
            raise UiError(f"pages.{self.key}: no selector for field '{name}'")
        els = self.s.find_all(sel)
        if not els:
            raise UiError(f"pages.{self.key}: field '{name}' not found ({sel})", self.s.capture(f"{self.key}-{name}"))
        # Prefer an editable element: stock pages repeat names in hidden inputs
        # (e.g. the NEW-lead form has a hidden list_id before the list <select>).
        return next((e for e in els if _editable(e)), els[0])

    def has_field(self, name: str, editable: bool = False) -> bool:
        sel = self._selector(name)
        els = self.s.find_all(sel) if sel else []
        return any(_editable(e) for e in els) if editable else bool(els)

    def read_text_fields(self) -> Dict[str, str]:
        """Values shown as plain text (not inputs), via ``text_fields: {name: regex}``."""
        text, out = self.s.page_text(), {}
        for name, rx in (self.cfg.get("text_fields") or {}).items():
            m = re.search(rx, text)
            if m:
                out[name] = m.group(1)
        return out

    def fill(self, values: Dict[str, str]):
        """Set each field; returns the first element (used to find its form)."""
        first = None
        for k, v in values.items():
            el = self.field(k)
            self.s.set_value(el, v)
            first = first or el
        return first

    def read(self, names) -> Dict[str, str]:
        return {n: self.s.get_value(self.field(n)) for n in names if self.has_field(n)}

    def submit(self, anchor_el, label: str) -> str:
        self.s.submit_form_of(anchor_el, self.cfg.get("submit", "css:input[type=submit]"))
        return self.s.check_errors(label, self.cfg.get("success_text", ""), self.cfg.get("ok_patterns") or (),
                                   self.cfg.get("error_patterns"))


class CampaignsIndexPage(Page):
    key = "campaigns_index"

    def campaign_ids(self) -> List[str]:
        self.open()
        rx = re.compile(self.cfg.get("id_regex", r"campaign_id=([A-Za-z0-9_\-]+)"))
        ids: List[str] = []
        for a in self.s.find_all(self.cfg["item_links"]):
            m = rx.search(a.get_attribute("href") or "")
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        return ids


class ListsIndexPage(Page):
    key = "lists_index"

    def list_ids(self) -> List[str]:
        self.open()
        rx = re.compile(self.cfg.get("id_regex", r"list_id=(\d+)"))
        ids: List[str] = []
        for a in self.s.find_all(self.cfg["item_links"]):
            m = rx.search(a.get_attribute("href") or "")
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        return ids


class CampaignPage(Page):
    key = "campaign_modify"
    READ = ["campaign_name", "active", "dial_method", "auto_dial_level", "hopper_level", "lead_order",
            "dial_timeout", "dial_statuses"]

    def load(self, campaign_id: str) -> Dict[str, str]:
        if not self.open_if_exists(campaign_id=campaign_id):
            return {}
        data = self.read(self.READ)
        data.update(self.read_text_fields())
        text = self.s.page_text()
        # text_lists: {name: regex} -> space-joined findall (e.g. "Dial Status 1: NEW")
        for name, rx in (self.cfg.get("text_lists") or {}).items():
            data[name] = " ".join(re.findall(rx, text))
        return data

    def update(self, campaign_id: str, values: Dict[str, str]) -> str:
        values = dict(values)
        # The dial-level <select> only offers levels valid for the SAVED dial
        # method (MANUAL => only "0"), so a method change is submitted first.
        first_pass = {k: values.pop(k) for k in self.cfg.get("submit_first", []) if k in values}
        if first_pass and values:
            self.open(campaign_id=campaign_id)
            self.submit(self.fill(first_pass), f"update_campaign {campaign_id}")
        else:
            values.update(first_pass)
        self.open(campaign_id=campaign_id)
        anchor = self.fill(values)
        return self.submit(anchor, f"update_campaign {campaign_id}")


class ListAddPage(Page):
    key = "list_add"

    def add(self, values: Dict[str, str]) -> str:
        self.open()
        anchor = self.fill(values)
        return self.submit(anchor, f"add_list {values.get('list_id')}")


class ListPage(Page):
    key = "list_modify"
    READ = ["list_name", "campaign_id", "active", "expiration_date", "list_description"]

    def load(self, list_id: str) -> Optional[Dict[str, str]]:
        if not self.open_if_exists(list_id=list_id):
            return None
        data = self.read(self.READ)
        text = self.s.page_text()
        for key, rx in (("all_leads_count", "total_row_regex"), ("new_leads_count", "new_row_regex")):
            if self.cfg.get(rx):
                m = re.search(self.cfg[rx], text)
                if m:  # several groups (e.g. CALLED + NOT CALLED) are summed
                    data[key] = str(sum(int(g) for g in m.groups() if g and g.isdigit()))
        return data

    def update(self, list_id: str, values: Dict[str, str]) -> str:
        self.open(list_id=list_id)
        anchor = self.fill(values)
        return self.submit(anchor, f"update_list {list_id}")


class LeadPage(Page):
    key = "lead_modify"

    def load(self, lead_id: str) -> Optional[Dict[str, str]]:
        if not self.open_if_exists(lead_id=lead_id):
            return None
        data = self.read(self.cfg.get("readable_fields", []))
        for k, v in self.read_text_fields().items():
            data.setdefault(k, v)
        data.setdefault("lead_id", str(lead_id))
        return data

    def update(self, lead_id: str, values: Dict[str, str]) -> str:
        if not self.open_if_exists(lead_id=lead_id):
            raise UiError(f"update_lead {lead_id}: lead not found", self.s.capture("lead_missing"))
        anchor = self.fill(values)
        return self.submit(anchor, f"update_lead {lead_id}")

    def delete(self, lead_id: str) -> str:
        if not self.cfg.get("delete_link"):
            raise NotSupported("selenium", "delete_lead",
                               "this admin UI has no per-lead delete (stock 2.14: use the API, or move the "
                               "lead to an archive list / set a dead status)")
        self.open(lead_id=lead_id)
        self.s.click_and_wait(self.s.find(self.cfg["delete_link"]), accept_alert=True)
        return self.s.check_errors(f"delete_lead {lead_id}")

    def recordings(self, lead_id: str) -> List[Dict[str, str]]:
        self.open(lead_id=lead_id)
        return self.s.read_table(self.cfg.get("recordings_columns", {}),
                                 must_have_any=["LOCATION", "FILENAME", "RECORDING ID", "RECID"])

    def call_log(self, lead_id: str) -> List[Dict[str, str]]:
        self.open(lead_id=lead_id)
        rows = self.s.read_table(self.cfg.get("call_log_columns", {}))
        # The recordings table can also match; drop rows that look like recordings.
        return [r for r in rows if "location" not in r]


class LeadAddPage(Page):
    key = "lead_add"

    def add(self, list_id: str, values: Dict[str, str]) -> Dict[str, Optional[str]]:
        self.open(list_id=list_id)
        vals = {k: v for k, v in values.items() if k != "list_id" and v not in (None, "")}
        if self.has_field("list_id", editable=True):   # stock 2.14 NEW-lead form: list <select>
            vals = {"list_id": list_id, **vals}
        skipped = [k for k in vals if not self.has_field(k, editable=True)]
        if skipped:
            import logging
            logging.getLogger(__name__).info("lead_add: no UI field for %s; skipped", ", ".join(skipped))
        anchor = self.fill({k: v for k, v in vals.items() if k not in skipped})
        text = self.submit(anchor, f"add_lead {values.get('phone_number')}")
        m = re.search(self.cfg.get("lead_id_regex", r"lead_id[=:\s]+(\d+)"), text)
        return {"lead_id": m.group(1) if m else None, "text": text}


class LeadSearchPage(Page):
    key = "lead_search"

    def search(self, phone: str) -> List[str]:
        self.open()
        el = self.s.find(self.cfg["phone_field"])
        self.s.set_value(el, phone)
        self.s.submit_form_of(el, self.cfg["submit"])
        rx = re.compile(self.cfg.get("id_regex", r"lead_id=(\d+)"))
        ids: List[str] = []
        for a in self.s.find_all(self.cfg["result_links"]):
            m = rx.search(a.get_attribute("href") or "")
            if m and m.group(1) not in ids:
                ids.append(m.group(1))
        return ids


class DncPage(Page):
    key = "dnc"

    def submit_numbers(self, phones: List[str], campaign_id: str, action: str) -> str:
        self.open()
        el = self.s.find(self.cfg["phone_field"])
        self.s.set_value(el, "\n".join(phones))
        self.s.set_value(self.s.find(self.cfg["campaign_field"]), campaign_id)
        if self.cfg.get("action_field"):
            self.s.set_value(self.s.find(self.cfg["action_field"]), self.cfg["action_values"][action])
        self.s.submit_form_of(el, self.cfg["submit"])
        return self.s.check_errors(f"dnc {action}", self.cfg.get("success_text", ""), self.cfg.get("ok_patterns") or (),
                                   self.cfg.get("error_patterns"))


class HopperPage(Page):
    key = "hopper"

    def rows(self, campaign_id: str) -> List[Dict[str, str]]:
        self.open(campaign_id=campaign_id)
        return self.s.read_table(self.cfg["columns"], self.cfg.get("table", "auto"))


class AgentsPage(Page):
    key = "agents"

    def rows(self) -> List[Dict[str, str]]:
        self.open()
        rows = self.s.read_table(self.cfg["columns"], self.cfg.get("table", "auto"))
        if not rows and self.cfg.get("wait_for_rows"):
            # realtime screens populate via AJAX; give them one refresh cycle
            import time
            time.sleep(min(self.s.timeout, 4))
            rows = self.s.read_table(self.cfg["columns"], self.cfg.get("table", "auto"))
        return rows


class AgentLogoutPage(Page):
    key = "agent_logout"

    def logout(self, agent_user: str) -> str:
        self.open(agent_user=agent_user)
        links = self.s.find_all(self.cfg["logout_link"])
        if not links:
            raise UiError(f"no logout action for {agent_user} (not logged in?)", self.s.capture("agent_logout"))
        self.s.click_and_wait(links[0], accept_alert=bool(self.cfg.get("confirm_alert")))
        return self.s.check_errors(f"logout_agent {agent_user}", self.cfg.get("success_text", ""))

    def is_logged_in(self, agent_user: str) -> bool:
        self.open(agent_user=agent_user)
        return bool(self.s.find_all(self.cfg["logout_link"]))


# ------------------------------------------------------------ users & groups
_ROWS_JS = """
var sel = arguments[0], out = [];
document.querySelectorAll('tr').forEach(function (tr) {
  var a = tr.querySelector(sel);
  if (!a || tr.querySelector('tr')) return;     // innermost row only (stock pages nest tables)
  var cells = Array.prototype.map.call(tr.querySelectorAll('td'), function (td) { return td.innerText.trim(); });
  out.push({href: a.getAttribute('href'), cells: cells});
});
return out;"""


class _IndexRows(Page):
    def rows(self) -> List[Dict[str, str]]:
        self.open()
        rx = re.compile(self.cfg["id_regex"])
        cols = self.cfg.get("columns") or {}
        out, seen = [], set()
        for r in self.s.driver.execute_script(_ROWS_JS, self.cfg["row_link"].replace("css:", "")) or []:
            m = rx.search(r.get("href") or "")
            if not m or m.group(1) in seen:
                continue
            seen.add(m.group(1))
            cells = r.get("cells") or []
            row = {"id": m.group(1)}
            for name, idx in cols.items():
                row[name] = cells[idx] if idx < len(cells) else ""
            out.append(row)
        return out


class UsersIndexPage(_IndexRows):
    key = "users_index"


class UserGroupsIndexPage(_IndexRows):
    key = "user_groups_index"


class UserAddPage(Page):
    key = "user_add"

    def add(self, values: Dict[str, str]) -> str:
        self.open()
        return self.submit(self.fill(values), f"add_user {values.get('user')}")


class UserCopyPage(Page):
    key = "user_copy"

    def copy(self, values: Dict[str, str]) -> str:
        self.open()
        return self.submit(self.fill(values), f"copy_user {values.get('user')}")


class UserPage(Page):
    key = "user_modify"
    READ = ["full_name", "user_level", "user_group", "active", "phone_login", "email"]

    def load(self, user: str) -> Optional[Dict[str, str]]:
        if not self.open_if_exists(user=user):
            return None
        return self.read(self.READ)

    def update(self, user: str, values: Dict[str, str]) -> str:
        self.open(user=user)
        return self.submit(self.fill(values), f"update_user {user}")


class UserDeletePage(Page):
    key = "user_delete"

    def delete(self, user: str) -> str:
        self.s.open(self.cfg["url"], user=user)
        return self.s.check_errors(f"delete_user {user}", self.cfg.get("success_text", ""), (),
                                   self.cfg.get("error_patterns"))


class UserGroupAddPage(Page):
    key = "user_group_add"

    def add(self, values: Dict[str, str]) -> str:
        self.open()
        return self.submit(self.fill(values), f"add_user_group {values.get('user_group')}")


class UserGroupPage(Page):
    key = "user_group_modify"

    def _boxes(self):
        return self.s.find_all(self.cfg["campaign_boxes"])

    def load(self, group: str) -> Optional[Dict]:
        if not self.open_if_exists(user_group=group):
            return None
        data = self.read(["group_name"])
        data["allowed_campaigns"] = [b.get_attribute("value") for b in self._boxes() if b.is_selected()]
        data["campaign_choices"] = [b.get_attribute("value") for b in self._boxes()]
        return data

    def update(self, group: str, group_name: Optional[str] = None, allowed_campaigns=None) -> str:
        self.open(user_group=group)
        anchor = None
        if group_name is not None:
            anchor = self.fill({"group_name": group_name})
        if allowed_campaigns is not None:
            want = set(allowed_campaigns)
            boxes = self._boxes()
            known = {b.get_attribute("value") for b in boxes}
            missing = want - known
            if missing:
                raise UiError(f"user group {group}: unknown campaign(s) {sorted(missing)}; choices {sorted(known)}")
            for b in boxes:
                if b.is_selected() != (b.get_attribute("value") in want):
                    self.s.driver.execute_script("arguments[0].scrollIntoView({block:'center'});", b)
                    b.click()
            anchor = anchor or boxes[0]
        if anchor is None:
            return "nothing to change"
        return self.submit(anchor, f"update_user_group {group}")


class UserGroupDeletePage(Page):
    key = "user_group_delete"

    def delete(self, group: str) -> str:
        self.s.open(self.cfg["url"], user_group=group)
        return self.s.check_errors(f"delete_user_group {group}", self.cfg.get("success_text", ""), (),
                                   self.cfg.get("error_patterns"))
