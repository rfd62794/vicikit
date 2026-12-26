"""Mock VICIdial server for local tests and demos.

* ``/vicidial/non_agent_api.php`` and ``/agc/api.php`` emulate the documented
  response formats from NON-AGENT_API.txt / AGENT_API.txt for the functions
  vicikit uses.
* ``/vicidial/*.php`` admin pages are MINIMAL HTML stand-ins shaped like the
  default selector profile (field names = DB column names, HTTP basic auth,
  "NOT MODIFIED - Please go back..." style errors, a decoy second form, an
  AJAX-filled realtime table). They prove the Selenium mechanics work; they
  are not a copy of the real VICIdial UI.

Run standalone:  python -m vicikit.mock.server --port 8099
"""
from __future__ import annotations

import base64
import time
import copy
import csv
import html
import io
import itertools
import threading

from flask import Flask, Response, request

DEMO_USER, DEMO_PASS = "6666", "1234"

SEED = {
    "campaigns": {
        "TESTCAMP": {"campaign_id": "TESTCAMP", "campaign_name": "Test Campaign", "active": "Y", "user_group": "---ALL---",
                     "dial_method": "RATIO", "auto_dial_level": "1.0", "lead_order": "DOWN", "hopper_level": "100",
                     "dial_statuses": "NEW NA B", "dial_timeout": "26", "dial_prefix": "9"},
        "SALES2": {"campaign_id": "SALES2", "campaign_name": "Sales Outbound 2", "active": "N", "user_group": "---ALL---",
                   "dial_method": "MANUAL", "auto_dial_level": "0", "lead_order": "UP", "hopper_level": "50",
                   "dial_statuses": "NEW", "dial_timeout": "30", "dial_prefix": "9"},
    },
    "lists": {
        "101": {"list_id": "101", "list_name": "Fresh Leads A", "campaign_id": "TESTCAMP", "active": "Y",
                "list_description": "", "expiration_date": "2099-12-31", "resets_today": "0"},
        "102": {"list_id": "102", "list_name": "Fresh Leads B", "campaign_id": "TESTCAMP", "active": "N",
                "list_description": "", "expiration_date": "2099-12-31", "resets_today": "0"},
    },
    "leads": {
        "1001": {"lead_id": "1001", "list_id": "101", "status": "NEW", "phone_code": "1", "phone_number": "7275551001",
                 "first_name": "Ann", "last_name": "Lee", "vendor_lead_code": "V1", "city": "Tampa", "state": "FL",
                 "called_count": "0", "comments": ""},
        "1002": {"lead_id": "1002", "list_id": "101", "status": "NA", "phone_code": "1", "phone_number": "7275551002",
                 "first_name": "Bob", "last_name": "Ray", "vendor_lead_code": "V2", "city": "Miami", "state": "FL",
                 "called_count": "2", "comments": ""},
        "1003": {"lead_id": "1003", "list_id": "102", "status": "NEW", "phone_code": "1", "phone_number": "7275551003",
                 "first_name": "Cy", "last_name": "Diaz", "vendor_lead_code": "V3", "city": "Orlando", "state": "FL",
                 "called_count": "0", "comments": ""},
    },
    "hopper": {"TESTCAMP": ["1001", "1002"]},
    "agents": {
        "1000": {"user": "1000", "campaign_id": "TESTCAMP", "session_id": "8600051", "status": "READY", "lead_id": "0",
                 "callerid": "", "calls_today": "4", "full_name": "Agent One", "user_group": "AGENTS", "user_level": "1",
                 "pause_code": "", "sub_status": "", "mmss": "0:12"},
        "1001": {"user": "1001", "campaign_id": "TESTCAMP", "session_id": "8600052", "status": "INCALL", "lead_id": "1002",
                 "callerid": "M1", "calls_today": "7", "full_name": "Agent Two", "user_group": "AGENTS", "user_level": "1",
                 "pause_code": "", "sub_status": "", "mmss": "2:05"},
        "1002": {"user": "1002", "campaign_id": "TESTCAMP", "session_id": "8600053", "status": "PAUSED", "lead_id": "0",
                 "callerid": "", "calls_today": "1", "full_name": "Agent Three", "user_group": "AGENTS", "user_level": "1",
                 "pause_code": "BREAK", "sub_status": "", "mmss": "21:40"},
    },
    "dnc": {"SYSTEM_INTERNAL": set()},
    # users / user groups (v0.4). Groups restrict campaigns exactly like VICIdial's allowed_campaigns.
    "users": {
        "6666": {"user": "6666", "pass": "1234", "full_name": "Admin", "user_group": "ADMIN", "user_level": "9",
                 "active": "Y", "email": "", "phone_login": ""},
        "1000": {"user": "1000", "pass": "agentpw", "full_name": "Agent One", "user_group": "AGENTS", "user_level": "1",
                 "active": "Y", "email": "", "phone_login": "1000"},
        "1001": {"user": "1001", "pass": "agentpw", "full_name": "Agent Two", "user_group": "AGENTS", "user_level": "1",
                 "active": "Y", "email": "", "phone_login": "1001"},
        "1002": {"user": "1002", "pass": "agentpw", "full_name": "Agent Three", "user_group": "AGENTS",
                 "user_level": "1", "active": "Y", "email": "", "phone_login": "1002"},
    },
    "user_groups": {
        "ADMIN": {"user_group": "ADMIN", "group_name": "VICIDIAL ADMINISTRATORS", "allowed_campaigns": "-ALL-CAMPAIGNS-"},
        "AGENTS": {"user_group": "AGENTS", "group_name": "Agents", "allowed_campaigns": "-ALL-CAMPAIGNS-"},
    },
    "recordings": [{"start_time": "2026-11-28 10:00:01", "user": "1001", "recording_id": "534820", "lead_id": "1002",
                    "duration": "63", "location": "/RECORDINGS/MP3/20261128_100000_7275551002_1001-all.wav"}],
    "call_log": [{"phone_number": "7275551002", "call_date": "2026-11-28 10:00:00", "list_id": "101", "length_in_sec": "63",
                  "lead_status": "NA", "hangup_reason": "AGENT", "call_status": "NA", "source_id": "", "user": "1001",
                  "lead_id": "1002"}],
}

DIAL_LEVELS = ["0", "1.0", "1.25", "1.5", "1.75", "2.0", "2.25", "2.5", "2.75", "3.0", "3.5", "4.0", "5.0"]


class MockState:
    def __init__(self):
        self.reset()

    def reset(self):
        self.db = copy.deepcopy(SEED)
        self.ids = itertools.count(2000)
        self.calls = []          # log of (endpoint, function, params) for assertions


def create_app(state: MockState = None, user: str = DEMO_USER, password: str = DEMO_PASS,
               api_enabled: bool = True) -> Flask:
    state = state or MockState()
    app = Flask(__name__)
    app.config["STATE"] = state
    db = lambda: state.db  # noqa: E731

    # ------------------------------------------------------------ helpers
    def table(rows, columns, stage, header):
        delim = {"csv": ",", "tab": "\t"}.get(stage, "|")
        buf = io.StringIO()
        w = csv.writer(buf, delimiter=delim, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        if header == "YES":
            w.writerow(columns)
        for r in rows:
            w.writerow([r.get(c, "") for c in columns])
        return buf.getvalue()

    def text(body):
        return Response(body, mimetype="text/plain")

    # ------------------------------------------------------ users / scope
    def login_ok(u, p):
        if u == user and p == password:
            return True
        r = state.db.get("users", {}).get(u or "")
        return bool(r and r["pass"] == p and r["active"] == "Y" and int(r["user_level"]) >= 8)

    def allowed_campaigns(u):
        """None = every campaign (like -ALL-CAMPAIGNS-), else the set the login's user group allows."""
        r = state.db.get("users", {}).get(u or "")
        if not r:
            return None
        g = state.db.get("user_groups", {}).get(r["user_group"], {})
        camps = (g.get("allowed_campaigns") or "").split()
        return None if any("ALL" in c for c in camps) else set(camps)

    USER_COLS = ["user", "full_name", "user_group", "user_level", "active", "email"]

    def users_api(fn, a, d, actor, stage, header):
        us, gs = d["users"], d["user_groups"]
        actor_level = int(us.get(actor, {}).get("user_level", 9))
        if fn == "users_list":
            rows = [u for u in us.values() if int(u["user_level"]) <= actor_level]
            if not rows:
                return text(f"ERROR: users_list NO USERS FOUND - {actor}|")
            return text(table(rows, USER_COLS, stage, header))
        if fn == "user_details":
            u = us.get(a.get("agent_user", ""))
            if not u:
                return text(f"ERROR: user_details USER NOT FOUND - {actor}||")
            return text(table([u], USER_COLS[:5], stage, header))
        if fn == "agent_campaigns":
            u = us.get(a.get("agent_user", ""))
            if not u:
                return text(f"ERROR: agent_campaigns AGENT USER DOES NOT EXIST - {a.get('agent_user')}|{actor}")
            camps = gs.get(u["user_group"], {}).get("allowed_campaigns", "")
            lst = list(d["campaigns"]) if "ALL" in camps else camps.split()
            return text(table([{"user": u["user"], "allowed_campaigns_list": "-".join(lst), "allowed_ingroups_list": ""}],
                              ["user", "allowed_campaigns_list", "allowed_ingroups_list"], stage, header))
        if fn in ("add_user", "copy_user"):
            new = a.get("agent_user", "")
            if not new or not a.get("agent_pass") or not a.get("agent_full_name"):
                return text(f"ERROR: {fn} YOU MUST USE ALL REQUIRED FIELDS - {actor}|{new}||||")
            if new in us:
                return text(f"ERROR: {fn} USER ALREADY EXISTS - {actor}|{new}")
            if fn == "copy_user":
                src = us.get(a.get("source_user", ""))
                if not src:
                    return text(f"ERROR: copy_user SOURCE USER DOES NOT EXIST - {actor}|{a.get('source_user')}")
                rec = dict(src, user=new, pass_=None)
                rec.pop("pass_", None)
                rec.update(user=new, full_name=a["agent_full_name"], **{"pass": a["agent_pass"]})
                us[new] = rec
                return text(f"SUCCESS: copy_user USER HAS BEEN COPIED - {actor}|{new}|{a['agent_pass']}|"
                            f"{a['agent_full_name']}|{src['user']}")
            lvl, grp = a.get("agent_user_level", ""), a.get("agent_user_group", "")
            if not lvl or not grp:
                return text(f"ERROR: add_user YOU MUST USE ALL REQUIRED FIELDS - {actor}|{new}||||")
            if int(lvl) > actor_level:
                return text(f"ERROR: add_user USER DOES NOT HAVE PERMISSION TO ADD USERS IN THIS USER LEVEL - {actor}|{lvl}")
            if grp not in gs:
                return text(f"ERROR: add_user USER GROUP DOES NOT EXIST - {actor}|{grp}")
            us[new] = {"user": new, "pass": a["agent_pass"], "full_name": a["agent_full_name"], "user_group": grp,
                       "user_level": lvl, "active": "Y", "email": a.get("email", ""), "phone_login": a.get("phone_login", "")}
            return text(f"SUCCESS: add_user USER HAS BEEN ADDED - {actor}|{new}|{a['agent_pass']}|{lvl}|"
                        f"{a['agent_full_name']}|{grp}")
        if fn == "update_user":
            target = a.get("agent_user", "")
            u = us.get(target)
            if not u:
                return text(f"ERROR: update_user USER DOES NOT EXIST - {actor}|{target}")
            if a.get("delete_user") == "Y":
                del us[target]
                return text(f"SUCCESS: update_user USER HAS BEEN DELETED - {actor}|{target}|")
            if a.get("agent_user_group") and a["agent_user_group"] not in gs:
                return text(f"ERROR: update_user YOU MUST USE A VALID USER GROUP, THIS IS AN OPTIONAL FIELD - {actor}|"
                            f"{a['agent_user_group']}|0")
            if a.get("active") and a["active"] not in ("Y", "N"):
                return text(f"ERROR: update_user ACTIVE MUST BE Y OR N, THIS IS AN OPTIONAL FIELD - {actor}")
            m = {"agent_pass": "pass", "agent_full_name": "full_name", "agent_user_level": "user_level",
                 "agent_user_group": "user_group", "active": "active", "phone_login": "phone_login", "email": "email"}
            changed = False
            for k, f in m.items():
                if a.get(k):
                    u[f] = a[k]
                    changed = True
            if not changed:
                return text(f"ERROR: update_user NO UPDATES DEFINED - {actor}|0")
            return text(f"SUCCESS: update_user USER HAS BEEN UPDATED - {actor}|{target}|")
        return None

    # ------------------------------------------------------ non-agent API
    @app.route("/vicidial/non_agent_api.php", methods=["GET", "POST"])
    def non_agent():
        a = request.values
        fn = a.get("function", "")
        state.calls.append(("non_agent", fn, dict(a)))
        if not api_enabled:
            return text(f"ERROR: {fn} USER DOES NOT HAVE API ACCESS")
        if fn == "version":
            return text("VERSION: 2.14-917a|BUILD: 251205-1456|DATE: 2026-11-29 10:00:00|EPOCH: 1795964400|DST: 0|TZ: -5|TZNOW: -5|")
        if fn == "":
            return text("ERROR: NO FUNCTION SPECIFIED")
        if not login_ok(a.get("user"), a.get("pass")):
            return text(f"ERROR: Invalid Username/Password: |{a.get('user')}|")
        stage, header = a.get("stage", "pipe"), a.get("header", "NO")
        d = db()
        user = a.get("user")                       # noqa: F841 - the acting login (shadows the default admin)
        allowed = allowed_campaigns(user)

        def camp_ok(cid):
            return allowed is None or cid in allowed

        def list_ok(lid):
            lst = d["lists"].get(lid)
            return lst is not None and camp_ok(lst["campaign_id"])

        r = users_api(fn, a, d, user, stage, header)
        if r is not None:
            return r

        if fn == "add_lead":
            phone, list_id = a.get("phone_number", ""), a.get("list_id", "999")
            if not phone.isdigit() or not 6 <= len(phone) <= 16:
                return text(f"ERROR: add_lead INVALID PHONE NUMBER LENGTH - {phone}|{user}")
            dup = a.get("duplicate_check", "")
            if "DUPLIST" in dup:
                for l in d["leads"].values():
                    if l["phone_number"] == phone and l["list_id"] == list_id:
                        return text(f"ERROR: add_lead DUPLICATE PHONE NUMBER IN LIST - {phone}|{list_id}|{l['lead_id']}")
            if "DUPSYS" in dup:
                for l in d["leads"].values():
                    if l["phone_number"] == phone:
                        return text(f"ERROR: add_lead DUPLICATE PHONE NUMBER IN SYSTEM - {phone}|{list_id}|{l['lead_id']}|{l['list_id']}")
            if a.get("dnc_check") == "Y" and phone in d["dnc"]["SYSTEM_INTERNAL"]:
                return text(f"ERROR: add_lead PHONE NUMBER IN DNC - {phone}|{user}")
            lid = str(next(state.ids))
            skip = {"function", "user", "pass", "source", "duplicate_check", "dnc_check", "add_to_hopper", "custom_fields",
                    "campaign_id", "campaign_dnc_check", "hopper_priority"}
            lead = {k: v for k, v in a.items() if k not in skip}
            lead.update(lead_id=lid, list_id=list_id, status=a.get("status", "NEW"), phone_code=a.get("phone_code", "1"),
                        called_count="0")
            d["leads"][lid] = lead
            # live 2.14-969a order (docs show phone|user|list_id|lead_id|gmt)
            out = f"SUCCESS: add_lead LEAD HAS BEEN ADDED - {phone}|{list_id}|{lid}|-5|{user}\n"
            if a.get("add_to_hopper") == "Y":
                camp = d["lists"].get(list_id, {}).get("campaign_id", "")
                d["hopper"].setdefault(camp, []).append(lid)
                out += f"NOTICE: add_lead ADDED TO HOPPER - {phone}|{user}|{lid}|1\n"
            return text(out)

        if fn == "update_lead":
            lid = a.get("lead_id", "")
            lead = d["leads"].get(lid)
            if not lead:
                return text(f"ERROR: update_lead NO MATCHES FOUND IN THE SYSTEM - {user}|{lid}||")
            if a.get("delete_lead") == "Y":
                del d["leads"][lid]
                return text(f"SUCCESS: update_lead LEAD HAS BEEN DELETED - {lead['phone_number']}|{user}|{lead['list_id']}|{lid}|-5")
            skip = {"function", "user", "pass", "source", "lead_id", "add_to_hopper", "reset_lead", "custom_fields"}
            for k, v in a.items():
                if k not in skip:
                    lead[k] = v
            if a.get("reset_lead") == "Y":
                lead["called_since_last_reset"] = "N"
            return text(f"SUCCESS: update_lead LEAD HAS BEEN UPDATED - {user}|{lid}")

        if fn == "lead_all_info":
            lead = d["leads"].get(a.get("lead_id", ""))
            if not lead:
                return text(f"ERROR: lead_all_info LEAD NOT FOUND: {user}|{a.get('lead_id')}|")
            cols = ["status", "user", "vendor_lead_code", "source_id", "list_id", "gmt_offset_now", "phone_code",
                    "phone_number", "title", "first_name", "middle_initial", "last_name", "address1", "city", "state",
                    "postal_code", "alt_phone", "email", "comments", "called_count", "rank", "owner", "entry_list_id", "lead_id"]
            return text(table([lead], cols, stage, header))

        if fn == "lead_search":
            phones = [p for p in a.get("phone_number", "").split(",") if p]
            if not phones:
                return text("ERROR: lead_search NO VALID SEARCH METHOD - ||||")
            rows, any_found = [], False
            for p in phones:
                ids = sorted((l["lead_id"] for l in d["leads"].values() if l["phone_number"] == p), reverse=True)
                any_found |= bool(ids)
                rows.append({"search_key": p, "records_found": str(len(ids)), "lead_ids": "-".join(ids)})
            if not any_found:
                return text("ERROR: lead_search NO MATCHES FOUND IN THE SYSTEM - ||||")
            return text(table(rows, ["search_key", "records_found", "lead_ids"], stage, header))

        if fn == "add_list":
            lid = a.get("list_id", "")
            if not (2 <= len(a.get("list_name", "")) <= 30):   # matches the lab: list_name is 2..30 characters
                return text(f"ERROR: add_list YOU MUST USE ALL REQUIRED FIELDS - {user}|{lid}|{a.get('list_name', '')}")
            if lid in d["lists"]:
                return text(f"ERROR: add_list LIST ALREADY EXISTS - {user}|{lid}")
            if a.get("campaign_id") not in d["campaigns"]:
                return text(f"ERROR: add_list CAMPAIGN DOES NOT EXIST - {user}|{a.get('campaign_id')}")
            d["lists"][lid] = {"list_id": lid, "list_name": a.get("list_name", ""), "campaign_id": a.get("campaign_id"),
                               "active": a.get("active", "N"), "list_description": a.get("list_description", ""),
                               "expiration_date": "2099-12-31", "resets_today": "0"}
            return text(f"SUCCESS: add_list LIST HAS BEEN ADDED - {user}|{lid}|{a.get('campaign_id')}")

        if fn == "update_list":
            lid = a.get("list_id", "")
            lst = d["lists"].get(lid)
            if not lst or not list_ok(lid):
                return text(f"ERROR: update_list LIST DOES NOT EXIST: |{user}|{lid}")
            if a.get("active") and a["active"] not in ("Y", "N"):
                return text(f"ERROR: update_list ACTIVE MUST BE Y OR N - {user}|{a['active']}")
            changed = [k for k in ("list_name", "campaign_id", "active", "list_description", "expiration_date") if k in a]
            for k in changed:
                lst[k] = a[k]
            out = ""
            if a.get("reset_list") == "Y":
                lst["resets_today"] = str(int(lst["resets_today"]) + 1)
                out += f"NOTICE: update_list LEADS IN LIST HAVE BEEN RESET - {user}|{lid}|0\n"
            if a.get("delete_list") == "Y":
                del d["lists"][lid]
                out += f"NOTICE: update_list LIST HAS BEEN DELETED - {user}|{lid}|1\n"
                if a.get("delete_leads") == "Y":
                    gone = [k for k, l in d["leads"].items() if l["list_id"] == lid]
                    for k in gone:
                        del d["leads"][k]
                    out += f"NOTICE: update_list LEADS IN LIST HAVE BEEN DELETED - {user}|{lid}|{len(gone)}\n"
            if not changed:   # live 2.14 behaviour: NOTICE-only reply
                return text(f"NOTICE: update_list NO UPDATES DEFINED: |{user}|\n" + out)
            return text(out + f"SUCCESS: update_list LIST HAS BEEN UPDATED - {user}|{lid}")

        if fn == "list_info":
            lst = d["lists"].get(a.get("list_id", ""))
            if not lst or not list_ok(lst["list_id"]):
                return text(f"ERROR: list_info LIST DOES NOT EXIST: |{user}|{a.get('list_id')}")
            row = dict(lst, list_changedate="2026-11-01 00:00:00", list_lastcalldate="2026-11-28 10:00:00")
            cols = ["list_id", "list_name", "campaign_id", "active", "list_changedate", "list_lastcalldate",
                    "expiration_date", "resets_today"]
            leads = [l for l in d["leads"].values() if l["list_id"] == lst["list_id"]]
            if a.get("leads_counts") == "Y":
                row.update(all_leads_count=str(len(leads)), new_leads_count=str(sum(l["status"] == "NEW" for l in leads)))
                cols += ["all_leads_count", "new_leads_count"]
            if a.get("dialable_count") == "Y":
                camp = d["campaigns"].get(lst["campaign_id"], {})
                st = camp.get("dial_statuses", "").split()
                row["dialable_count"] = str(sum(l["status"] in st for l in leads))
                cols += ["dialable_count"]
            return text(table([row], cols, stage, header))

        if fn == "campaigns_list":
            cid = a.get("campaign_id")
            camps = [c for c in d["campaigns"].values() if (not cid or c["campaign_id"] == cid) and camp_ok(c["campaign_id"])]
            if not camps:
                return text(f"ERROR: campaigns_list THIS USER HAS NO VIEWABLE CAMPAIGNS: {user}|")
            rows = [dict(c, dial_level=c["auto_dial_level"]) for c in camps]
            cols = ["campaign_id", "campaign_name", "active", "user_group", "dial_method", "dial_level", "lead_order",
                    "dial_statuses", "dial_timeout", "dial_prefix", "manual_dial_prefix", "three_way_dial_prefix"]
            return text(table(rows, cols, stage, header))

        if fn == "update_campaign":
            cid = a.get("campaign_id", "")
            camp = d["campaigns"].get(cid)
            if not camp or not camp_ok(cid):     # live 2.14: out-of-scope campaigns "do not exist"
                return text(f"ERROR: update_campaign CAMPAIGN DOES NOT EXIST: |{user}|{cid}")
            if "auto_dial_level" in a:
                try:
                    ok = 0 <= float(a["auto_dial_level"]) <= 18
                except ValueError:
                    ok = False
                if not ok:
                    return text(f"ERROR: update_campaign AUTO DIAL LEVEL MUST BE FROM 0 TO 18, THIS IS AN OPTIONAL FIELD - {user}|{a['auto_dial_level']}")
            if "active" in a and a["active"] not in ("Y", "N"):
                return text(f"ERROR: update_campaign ACTIVE MUST BE Y OR N, THIS IS AN OPTIONAL FIELD - {user}|{a['active']}")
            if "dial_method" in a and a["dial_method"] not in ("MANUAL", "RATIO", "INBOUND_MAN", "ADAPT_AVERAGE",
                                                               "ADAPT_HARD_LIMIT", "ADAPT_TAPERED", "ADAPT_PERCENTMAX"):
                return text(f"ERROR: update_campaign DIAL METHOD IS NOT VALID, THIS IS AN OPTIONAL FIELD: |{user}|{a['dial_method']}")
            out, changed = "", False
            if a.get("reset_hopper") == "Y":
                n = len(d["hopper"].get(cid, []))
                d["hopper"][cid] = []
                out += f"NOTICE: update_campaign HOPPER HAS BEEN RESET - {user}|{cid}|{n}\n"
            mapping = {"list_order": "lead_order"}
            for k in ("campaign_name", "active", "auto_dial_level", "dial_method", "hopper_level", "list_order", "dial_timeout"):
                if k in a:
                    camp[mapping.get(k, k)] = a[k]
                    changed = True
            if not changed:   # live behaviour: NOTICE-only reply when only reset_hopper was sent
                return text(f"NOTICE: update_campaign NO UPDATES DEFINED: |{user}|\n" + out)
            return text(out + f"SUCCESS: update_campaign CAMPAIGN HAS BEEN UPDATED - {user}|{cid}")

        if fn == "hopper_list":
            cid = a.get("campaign_id", "")
            if cid not in d["campaigns"] or not camp_ok(cid):
                return text(f"ERROR: hopper_list THIS CAMPAIGN DOES NOT EXIST: |{user}|{cid}")
            ids = d["hopper"].get(cid, [])
            if not ids:
                return text(f"ERROR: hopper_list THERE ARE NO LEADS IN THE HOPPER FOR THIS CAMPAIGN: {user}|{cid}")
            rows = []
            for i, lid in enumerate(ids):
                l = d["leads"].get(lid, {})
                rows.append({"hopper_order": i, "priority": 0, "lead_id": lid, "list_id": l.get("list_id"),
                             "phone_number": l.get("phone_number"), "phone_code": "1", "state": l.get("state"),
                             "status": l.get("status"), "count": l.get("called_count"), "gmt_offset": "-5.00"})
            cols = ["hopper_order", "priority", "lead_id", "list_id", "phone_number", "phone_code", "state", "status",
                    "count", "gmt_offset", "rank", "alt", "hopper_source", "vendor_lead_code", "source_id", "age_days",
                    "last_call_time"]
            return text(table(rows, cols, stage, header))

        if fn == "logged_in_agents":
            camps = [c for c in a.get("campaigns", "").split("|") if c]
            rows = [ag for ag in d["agents"].values() if (not camps or ag["campaign_id"] in camps)
                    and camp_ok(ag["campaign_id"])]
            if not rows:
                return text(f"ERROR: logged_in_agents NO LOGGED IN AGENTS: {user}|")
            cols = ["user", "campaign_id", "session_id", "status", "lead_id", "callerid", "calls_today", "full_name",
                    "user_group", "user_level"]
            if a.get("show_sub_status") == "YES":
                cols += ["pause_code", "sub_status"]
            return text(table(rows, cols, stage, header))

        if fn == "agent_status":
            ag = d["agents"].get(a.get("agent_user", ""))
            if not ag:
                return text(f"ERROR: agent_status AGENT NOT LOGGED IN: {user}|{a.get('agent_user', '')}")
            row = dict(ag, call_id=ag["callerid"], real_time_sub_status=ag["sub_status"], phone_number="", vendor_lead_code="")
            cols = ["status", "call_id", "lead_id", "campaign_id", "calls_today", "full_name", "user_group", "user_level",
                    "pause_code", "real_time_sub_status", "phone_number", "vendor_lead_code", "session_id"]
            return text(table([row], cols, stage, header))

        if fn == "recording_lookup":
            if not (a.get("lead_id") or a.get("agent_user")):
                return text(f"ERROR: recording_lookup INVALID SEARCH PARAMETERS - {user}||||")
            recs = [r for r in d["recordings"] if (not a.get("lead_id") or r["lead_id"] == a["lead_id"]) and
                    (not a.get("agent_user") or r["user"] == a["agent_user"]) and
                    (not a.get("date") or r["start_time"].startswith(a["date"]))]
            if not recs:
                return text(f"ERROR: recording_lookup NO RECORDINGS FOUND - {user}||||")
            cols = ["start_time", "user", "recording_id", "lead_id"] + (["duration"] if a.get("duration") == "Y" else []) + ["location"]
            recs = [dict(r, location=request.host_url.rstrip("/") + r["location"]) for r in recs]
            return text(table(recs, cols, stage, header))

        if fn == "phone_number_log":
            phones = a.get("phone_number", "").split(",")
            rows = [r for r in d["call_log"] if r["phone_number"] in phones]
            if not rows:
                return text(f"ERROR: phone_number_log NO RECORDS FOUND - {user}|{a.get('phone_number')}|")
            cols = ["phone_number", "call_date", "list_id", "length_in_sec", "lead_status", "hangup_reason", "call_status",
                    "source_id", "user"]
            return text(table(rows, cols, stage, header))

        if fn in ("add_dnc_phone", "delete_dnc_phone"):
            phone, cid = a.get("phone_number", ""), a.get("campaign_id", "")
            if not phone or not cid:
                return text(f"ERROR: {fn} YOU MUST USE ALL REQUIRED FIELDS - {user}|||")
            s = d["dnc"].setdefault(cid, set())
            if fn == "add_dnc_phone":
                if phone in s:
                    return text(f"ERROR: add_dnc_phone DNC NUMBER ALREADY EXISTS: |{user}|{phone}|{cid}")
                s.add(phone)
                return text(f"SUCCESS: add_dnc_phone DNC NUMBER HAS BEEN ADDED - {user}|{phone}|{cid}")
            if phone not in s:
                return text(f"ERROR: delete_dnc_phone DNC NUMBER DOES NOT EXIST - {user}|{phone}")
            s.discard(phone)
            return text(f"SUCCESS: delete_dnc_phone DNC NUMBER HAS BEEN DELETED - {user}|{phone}|{cid}")

        return text(f"ERROR: {fn} FUNCTION NOT SUPPORTED BY MOCK")

    # ---------------------------------------------------------- agent API
    @app.route("/agc/api.php", methods=["GET", "POST"])
    def agent_api():
        a = request.values
        fn, au = a.get("function", ""), a.get("agent_user", "")
        state.calls.append(("agent", fn, dict(a)))
        if a.get("user") != user or a.get("pass") != password:
            return text(f"ERROR: Invalid Username/Password - {a.get('user')}")
        ag = db()["agents"].get(au)
        if not ag:
            return text(f"ERROR: agent_user is not logged in - {user}")
        v = a.get("value", "")
        if fn == "external_pause":
            if v not in ("PAUSE", "RESUME"):
                return text(f"ERROR: external_pause not valid - {v}|{user}")
            ag["status"] = "PAUSED" if v == "PAUSE" else "READY"
            return text(f"SUCCESS: external_pause function set - {v}|1795964400|{user}")
        if fn == "logout":
            del db()["agents"][au]
            return text(f"SUCCESS: logout function set - LOGOUT|1795964400|{user}")
        if fn == "pause_code":
            if ag["status"] != "PAUSED":
                return text(f"ERROR: pause_code error - agent is not paused - {user}")
            ag["pause_code"] = v
            return text(f"SUCCESS: pause_code function sent - {user}")
        if fn == "external_status":
            return text(f"SUCCESS: external_status function set - {v}|{user}")
        if fn == "external_hangup":
            return text(f"SUCCESS: external_hangup function set - 1|{user}")
        if fn == "external_dial":
            db().setdefault("external_dials", []).append({"agent_user": a.get("agent_user", ""), "phone_number": v,
                                                        "phone_code": a.get("phone_code", "1"), "preview": a.get("preview", "NO"),
                                                        "ts": time.time()})
            return text(f"SUCCESS: external_dial function set - {v}|{user}|1|YES|NO|NO|0|1795964400||||")
        return text(f"ERROR: {fn} not valid - {user}")

    # ------------------------------------------------------- admin pages
    def authed():
        h = request.headers.get("Authorization", "")
        if h.startswith("Basic "):
            try:
                u, _, p = base64.b64decode(h[6:]).decode().partition(":")
                return login_ok(u, p)
            except ValueError:   # bad base64 (binascii.Error) or non-UTF-8 bytes (UnicodeDecodeError)
                return False
        auth = request.authorization
        return bool(auth and login_ok(auth.username, auth.password))

    def page(body, title="VICIDIAL ADMIN"):
        return Response(f"""<html><head><title>{title}</title></head><body>
<div id="menu"><a href="admin.php?ADD=10">Campaigns</a> | <a href="admin.php?ADD=100">Lists</a></div>
{body}
<div id="footer"><font size=1>VERSION: 2.14-917a &nbsp; BUILD: 251205-1456</font></div>
</body></html>""", mimetype="text/html")

    def need_auth():
        return Response("Unauthorized", 401, {"WWW-Authenticate": 'Basic realm="VICI-PROJECTS"'})

    def esc(v):
        return html.escape(str(v or ""), quote=True)

    def select(name, options, current):
        opts = "".join(f'<option value="{esc(o)}"{" selected" if str(o) == str(current) else ""}>{esc(o)}</option>' for o in options)
        return f'<select name="{name}">{opts}</select>'

    def group_pages(add, a, d):
        gs, us = d["user_groups"], d["users"]
        if add == "100000":
            rows = "".join(f'<tr><td><a href="/vicidial/admin.php?ADD=311111&user_group={g}">{g}</a></td>'
                           f'<td>{esc(v["group_name"])}</td><td>{sum(u["user_group"] == g for u in us.values())}</td>'
                           f'<td><a href="/vicidial/admin.php?ADD=311111&user_group={g}">MODIFY</a></td></tr>'
                           for g, v in gs.items())
            return page(f"USER GROUPS LISTINGS:<table><tr><td>USER GROUP</td><td>GROUP NAME</td><td>USERS</td></tr>{rows}</table>")
        if add == "111111":
            return page('<form action=/vicidial/admin.php method=POST><input type=hidden name=ADD value=211111>'
                        'Group: <input type=text name=user_group> Description: <input type=text name=group_name>'
                        "<input type=submit name=SUBMIT value='SUBMIT'></form>")
        if add == "211111":
            g = a.get("user_group", "")
            if not g or " " in g or g in gs or len(a.get("group_name", "")) < 2:
                return page("USER GROUP NOT ADDED - Please go back and look at the data you entered")
            gs[g] = {"user_group": g, "group_name": a.get("group_name", ""), "allowed_campaigns": ""}
            return page(f"USER GROUP ADDED: {esc(g)}")
        if add == "311111":
            g = gs.get(a.get("user_group", ""))
            if not g:
                g = {"user_group": a.get("user_group", ""), "group_name": "", "allowed_campaigns": ""}
            allowed = g["allowed_campaigns"].split()
            boxes = "".join(f'<input type="checkbox" name="campaigns[]" value="{c}"{" CHECKED" if c in allowed else ""}> {c}<BR>'
                            for c in ["-ALL-CAMPAIGNS-"] + list(d["campaigns"]))
            return page(f"""<form action=/vicidial/admin.php method=POST><input type=hidden name=ADD value=411111>
<input type=hidden name=user_group value="{esc(g['user_group'])}">
Description: <input type=text name=group_name value="{esc(g['group_name'])}"><br>Allowed Campaigns:<br>{boxes}
<input type=submit name=SUBMIT value='SUBMIT'></form>
<a href="/vicidial/admin.php?ADD=511111&user_group={esc(g['user_group'])}">DELETE THIS USER GROUP</a>""")
        if add == "411111":
            g = gs.get(a.get("user_group", ""))
            if not g:
                return page("USER GROUP NOT MODIFIED - Please go back and look at the data you entered")
            g["group_name"] = a.get("group_name", g["group_name"])
            g["allowed_campaigns"] = " ".join(request.values.getlist("campaigns[]"))
            return page(f"USER GROUP MODIFIED: {esc(g['user_group'])}")
        if add == "611111":
            g = a.get("user_group", "")
            if g not in gs or a.get("CoNfIrM") != "YES":
                return page("USER GROUP NOT DELETED")
            del gs[g]
            return page(f"USER GROUP DELETION COMPLETED: {esc(g)}")

    @app.route("/vicidial/admin.php", methods=["GET", "POST"])
    def admin():
        if not authed():
            return need_auth()
        a, d = request.values, db()
        add = a.get("ADD", "")
        if add == "":
            return page("<h3>Welcome to the admin</h3>")
        if add in ("100000", "111111", "211111", "311111", "411111", "611111"):
            return group_pages(add, a, d)
        if add == "10":
            rows = "".join(f'<tr><td><a href="admin.php?ADD=34&campaign_id={c}">{c}</a></td><td>{esc(v["campaign_name"])}</td>'
                           f'<td>{v["active"]}</td></tr>' for c, v in d["campaigns"].items())
            return page(f"<table><tr><th>CAMPAIGN ID</th><th>NAME</th><th>ACTIVE</th></tr>{rows}</table>")
        if add in ("31", "34"):
            c = d["campaigns"].get(a.get("campaign_id", ""))
            if not c:   # real 2.14: unknown id renders an EMPTY modify form, no error text
                c = {"campaign_id": a.get("campaign_id", ""), "campaign_name": "", "active": "N", "dial_method": "MANUAL",
                     "auto_dial_level": "0", "hopper_level": "1", "lead_order": "DOWN", "dial_timeout": "",
                     "dial_statuses": ""}
            levels = ["0"] if c["dial_method"] == "MANUAL" else DIAL_LEVELS
            return page(f"""
<form action="admin.php" method="post" name="admin_form">
<input type=hidden name=ADD value=41><input type=hidden name=campaign_id value="{c['campaign_id']}">
<table>
<tr><td>Campaign Name:</td><td><input type=text name=campaign_name value="{esc(c['campaign_name'])}"></td></tr>
<tr><td>Active:</td><td>{select('active', ['Y', 'N'], c['active'])}</td></tr>
<tr><td>Dial Method:</td><td>{select('dial_method', ['MANUAL', 'RATIO', 'INBOUND_MAN', 'ADAPT_AVERAGE', 'ADAPT_HARD_LIMIT', 'ADAPT_TAPERED'], c['dial_method'])}</td></tr>
<tr><td>Auto Dial Level:</td><td>{select('auto_dial_level', levels, c['auto_dial_level'] if c['auto_dial_level'] in levels else levels[0])}</td></tr>
<tr><td>Hopper Level:</td><td>{select('hopper_level', ['1', '5', '10', '50', '100', '200', '500', '1000', '2000'], c['hopper_level'])}</td></tr>
<tr><td>List Order:</td><td>{select('lead_order', ['DOWN', 'UP', 'DOWN COUNT', 'UP COUNT', 'RANDOM'], c['lead_order'])}</td></tr>
<tr><td>Lead Filter:</td><td>{select('lead_filter_id', ['---NONE---', 'FILTER1'], '---NONE---')}</td></tr>
<tr><td>Dial Timeout:</td><td><input type=text name=dial_timeout value="{c['dial_timeout']}"></td></tr>
<tr><td>Reset Hopper:</td><td>{select('reset_hopper', ['N', 'Y'], 'N')}</td></tr>
{''.join(f"<tr><td>Dial Status {i}: </td><td><b>{st}</b> - status &nbsp; <a href='admin.php?ADD=68&status={st}'>REMOVE</a></td></tr>" for i, st in enumerate(c['dial_statuses'].split(), 1) if st != '-')}
<tr><td>Dial Status to Call:</td><td>{select('dial_status', ['', 'NEW', 'NA', 'B'], '')} <input type=submit name=submit value='ADD'></td></tr>
<tr><td colspan=2><input type=submit name=SUBMIT value=SUBMIT></td></tr>
</table></form>
<!-- decoy: a second form on the page, as real campaign screens have -->
<form action="admin.php" method="post" name="status_form"><input type=hidden name=ADD value=499>
<input type=text name=status_add value=""><input type=submit name=SUBMIT value="ADD STATUS"></form>""")
        if add == "41":
            c = d["campaigns"].get(a.get("campaign_id", ""))
            if not c:
                return page("CAMPAIGN NOT MODIFIED - Please go back and look at the data you entered")
            try:
                t = int(a.get("dial_timeout", c["dial_timeout"]))
                assert 1 <= t <= 120
            except (ValueError, AssertionError):
                return page("<b>CAMPAIGN NOT MODIFIED - Please go back and look at the data you entered</b><br>dial timeout must be 1-120")
            for k in ("campaign_name", "active", "dial_method", "auto_dial_level", "hopper_level", "lead_order", "dial_timeout"):
                if k in a:
                    c[k] = a[k]
            if c["dial_method"] == "MANUAL":
                c["auto_dial_level"] = "0"      # real 2.14 forces 0 for MANUAL
            if a.get("reset_hopper") == "Y":
                d["hopper"][c["campaign_id"]] = []
            return page(f"<b>CAMPAIGN MODIFIED: {c['campaign_id']}</b>")
        if add == "499":
            return page("<b>ERROR: wrong form submitted (decoy)</b>")
        if add == "100":
            rows = "".join(f'<tr><td><a href="admin.php?ADD=311&list_id={l}">{l}</a></td><td>{esc(v["list_name"])}</td>'
                           f'<td>{v["active"]}</td><td>{v["campaign_id"]}</td></tr>' for l, v in d["lists"].items())
            return page(f"<table><tr><th>LIST ID</th><th>LIST NAME</th><th>ACTIVE</th><th>CAMPAIGN</th></tr>{rows}</table>")
        if add == "111":
            camps = list(d["campaigns"])
            return page(f"""<form action="admin.php" method="post"><input type=hidden name=ADD value=211>
List ID: <input type=text name=list_id><br>List Name: <input type=text name=list_name><br>
Campaign: {select('campaign_id', camps, camps[0])}<br>Active: {select('active', ['Y', 'N'], 'N')}<br>
Description: <input type=text name=list_description><br><input type=submit name=SUBMIT value=SUBMIT></form>""")
        if add == "211":
            lid = a.get("list_id", "")
            if lid in d["lists"]:
                return page("<b>LIST NOT ADDED - there is already a list in the system with this ID</b>")
            if not lid.isdigit() or len(a.get("list_name", "")) < 2:
                return page("<b>LIST NOT ADDED - Please go back and look at the data you entered</b>")
            d["lists"][lid] = {"list_id": lid, "list_name": a["list_name"], "campaign_id": a.get("campaign_id"),
                               "active": a.get("active", "N"), "list_description": a.get("list_description", ""),
                               "expiration_date": "2099-12-31", "resets_today": "0"}
            return page(f"<b>LIST ADDED: {lid}</b>")
        if add == "311":
            l = d["lists"].get(a.get("list_id", ""))
            if not l:
                return page(f"List ID {esc(a.get('list_id', ''))} does not exist")
            leads = [x for x in d["leads"].values() if x["list_id"] == l["list_id"]]
            statuses = {}
            for x in leads:
                statuses[x["status"]] = statuses.get(x["status"], 0) + 1
            # real 2.14 status summary (rendered as text rows): STATUS NAME CALLED NOT-CALLED DIALABLE PEN.
            srows = "".join(f"<br>\n{s} {'New Lead' if s == 'NEW' else s} 0 {n} {n} 0%" for s, n in sorted(statuses.items()))
            return page(f"""<form action="admin.php" method="post"><input type=hidden name=ADD value=411>
<input type=hidden name=list_id value="{l['list_id']}">
List Name: <input type=text name=list_name value="{esc(l['list_name'])}"><br>
Campaign: {select('campaign_id', list(d['campaigns']), l['campaign_id'])}<br>
Active: {select('active', ['Y', 'N'], l['active'])}<br>
Description: <input type=text name=list_description value="{esc(l['list_description'])}"><br>
Expiration: <input type=text name=expiration_date value="{l['expiration_date']}"><br>
Reset Lead-Called-Status for this list: {select('reset_list', ['N', 'Y'], 'N')}<br>
<input type=submit name=SUBMIT value=SUBMIT></form>
<div>STATUSES WITHIN THIS LIST:<br>
STATUS STATUS NAME CALLED NOT CALLED DIALABLE PENETRATION{srows}<br>
SUBTOTALS 0 {len(leads)}<br>
TOTAL {len(leads)} {len(leads)} 0%</div>""")
        if add == "411":
            l = d["lists"].get(a.get("list_id", ""))
            if not l or len(a.get("list_name", l["list_name"])) < 2:
                return page("<b>LIST NOT MODIFIED - Please go back and look at the data you entered</b>")
            for k in ("list_name", "campaign_id", "active", "list_description", "expiration_date"):
                if k in a:
                    l[k] = a[k]
            if a.get("reset_list") == "Y":
                l["resets_today"] = str(int(l["resets_today"]) + 1)
            return page(f"<b>LIST MODIFIED: {l['list_id']}</b>")
        if add == "121":
            camps = ["SYSTEM_INTERNAL"] + list(d["campaigns"])
            if "phone_numbers" not in a:
                return page(f"""<form action="admin.php" method="post"><input type=hidden name=ADD value=121>
Numbers:<br><textarea name=phone_numbers rows=10 cols=20></textarea><br>
List: {select('campaign_id', camps, 'SYSTEM_INTERNAL')} Action: {select('stage', ['add', 'delete'], 'add')}<br>
<input type=submit name=SUBMIT value=SUBMIT></form>
<form action="admin.php" method="post"><input type=hidden name=ADD value=121>DNC LOG SEARCH <input type=text name=phone>
<input type=submit name=SUBMIT value=SEARCH></form>""")
            s = d["dnc"].setdefault(a.get("campaign_id", "SYSTEM_INTERNAL"), set())
            nums = [n.strip() for n in a.get("phone_numbers", "").split() if n.strip()]
            out, bad = [], 0
            if a.get("stage") == "delete":
                for n in nums:
                    if n in s:
                        s.discard(n); out.append(f"<b>DNC DELETED: {n}</b>")
                    else:
                        bad += 1; out.append(f"DNC NOT DELETED - This phone number is not in the Do Not Call List: {n}")
                return page("<br>".join(out) + f"<br>TOTAL NUMBERS DELETED FROM DNC LIST: {len(nums) - bad}"
                            f"<br>TOTAL NUMBERS NOT DELETED FROM DNC LIST: {bad}")
            for n in nums:
                if n in s:
                    bad += 1; out.append(f"DNC NOT ADDED - This phone number is already in the Do Not Call List: {n}")
                else:
                    s.add(n); out.append(f"<b>DNC ADDED: {n}</b>")
            return page("<br>".join(out) + f"<br>TOTAL NUMBERS ADDED TO DNC LIST: {len(nums) - bad}"
                        f"<br>TOTAL NUMBERS NOT ADDED TO DNC LIST: {bad}")
        return page(f"<b>unknown ADD={esc(add)}</b>")

    # real 2.14 input names: vendor_id (= vendor_lead_code), security (= security_phrase)
    LEAD_INPUTS = ["vendor_id", "phone_code", "phone_number", "title", "first_name", "middle_initial", "last_name",
                   "address1", "city", "state", "postal_code", "alt_phone", "email", "comments", "status"]
    UI2DB = {"vendor_id": "vendor_lead_code", "security": "security_phrase"}

    @app.route("/vicidial/admin_modify_lead.php", methods=["GET", "POST"])
    def modify_lead():
        if not authed():
            return need_auth()
        a, d = request.values, db()
        lid = a.get("lead_id", "")
        if request.method == "POST":
            if lid == "NEW":
                phone = a.get("phone_number", "")
                if not phone.isdigit() or len(phone) < 6:
                    return page("<b>LEAD NOT ADDED - Please go back and look at the data you entered</b>")
                nid = str(next(state.ids))
                list_id = a.getlist("list_id")[-1] if a.getlist("list_id") else "999"   # the <select> wins
                d["leads"][nid] = {UI2DB.get(k, k): a.get(k, "") for k in LEAD_INPUTS}
                d["leads"][nid].update(lead_id=nid, list_id=list_id, status=a.get("status") or "NEW", called_count="0")
                return page(f"Lead has been added: {nid} (-5.00)<br>")
            lead = d["leads"].get(lid)
            if not lead:
                return page("<b>lead does not exist</b>")
            for k in LEAD_INPUTS:
                if k in a:
                    lead[UI2DB.get(k, k)] = a[k]
            return page("information modified &nbsp; Go back to the lead modification page")
        if lid in ("", "NEW"):   # Lists > "Add A New Lead" (no params)
            inputs = "".join(f'{k}: <input type=text name={k} value=""><br>' for k in LEAD_INPUTS if k != "status")
            lists = "".join(f"<option value='{x}'>{x}</option>" for x in d["lists"])
            return page(f"""<b>Add A New Lead</b><form method=post action="admin_modify_lead.php">
<input type=hidden name=lead_id value=NEW><input type=hidden name=list_id value="&lt;select&gt;">
List ID: <select size=1 name=list_id>{lists}</select><br>{inputs}<input type=hidden name=status value=NEW>
<input type=submit name=submit value="SUBMIT"></form>""")
        lead = d["leads"].get(lid)
        if not lead:
            return page(f"lead does not exist: {esc(lid)}")
        inputs = "".join(f'{k}: <input type=text name={k} value="{esc(lead.get(UI2DB.get(k, k)))}"><br>' for k in LEAD_INPUTS)
        recs = "".join(f'<tr><td>{r["recording_id"]}</td><td>{r["start_time"]}</td><td>{r["duration"]}</td><td>{r["user"]}</td>'
                       f'<td><a href="{r["location"]}">{r["location"].rsplit("/", 1)[-1]}</a></td></tr>'
                       for r in d["recordings"] if r["lead_id"] == lid)
        calls = "".join(f'<tr><td>{c["call_date"]}</td><td>{c["length_in_sec"]}</td><td>{c["call_status"]}</td><td>{c["user"]}</td>'
                        f'<td>{c["list_id"]}</td></tr>' for c in d["call_log"] if c["lead_id"] == lid)
        return page(f"""<form method=post action="admin_modify_lead.php"><input type=hidden name=lead_id value="{lid}">
Lead ID: {lid} &nbsp; List ID: {lead['list_id']} &nbsp; Timezone: -5.00<input type=hidden name=list_id value="{lead['list_id']}"><br>
User: VDAD &nbsp; Called Count: {lead.get('called_count', '0')} (today: 0)<br>{inputs}
<input type=submit name=submit value="SUBMIT"></form>
<br><b>CALLS TO THIS LEAD:</b>
<table border=1><tr><td>DATE/TIME</td><td>LENGTH</td><td>STATUS</td><td>TSR</td><td>LIST</td></tr>{calls}</table>
<br><b>RECORDINGS FOR THIS LEAD:</b>
<table border=1><tr><td>RECID</td><td>DATE/TIME</td><td>SECONDS</td><td>TSR</td><td>LOCATION</td></tr>{recs}</table>""")

    @app.route("/RECORDINGS/MP3/<path:name>")
    def recording_file(name):
        if not authed():
            return need_auth()
        if not any(r["location"].endswith("/" + name) for r in db()["recordings"]):
            return Response("not found", 404)
        return Response(b"RIFF\x24\x00\x00\x00WAVEfmt " + name.encode(), mimetype="audio/wav")

    @app.route("/vicidial/admin_search_lead.php", methods=["GET", "POST"])
    def search_lead():
        if not authed():
            return need_auth()
        phone = request.values.get("phone", "")
        # real 2.14: ONE form, a SUBMIT button per search row
        form = """<form method=post action="admin_search_lead.php" name=search><table>
<tr><td>Vendor ID:</td><td><input type=text name=vendor_id></td><td><INPUT TYPE=SUBMIT NAME=SUBMIT VALUE='SUBMIT'></td></tr>
<tr><td>Phone:</td><td><input type=text name=phone></td><td><INPUT TYPE=SUBMIT NAME=SUBMIT VALUE='SUBMIT'></td></tr>
<tr><td>Lead ID:</td><td><input type=text name=lead_id></td><td><INPUT TYPE=SUBMIT NAME=SUBMIT VALUE='SUBMIT'></td></tr>
</table></form>"""
        if not phone:
            return page(form)
        hits = [l for l in db()["leads"].values() if l["phone_number"] == phone]
        rows = "".join(f'<tr><td><a href="admin_modify_lead.php?lead_id={l["lead_id"]}">{l["lead_id"]}</a></td>'
                       f'<td>{l["phone_number"]}</td><td>{l["status"]}</td></tr>' for l in hits)
        return page(form + (f"<table><tr><th>LEAD ID</th><th>PHONE</th><th>STATUS</th></tr>{rows}</table>" if hits
                            else "<b>The search variables you entered are not active in the system</b>"))

    @app.route("/vicidial/AST_VICIDIAL_hopperlist.php")
    def hopper_page():
        if not authed():
            return need_auth()
        d = db()
        ids = d["hopper"].get(request.values.get("group", ""), [])
        # real 2.14 prints an ASCII table inside <pre>
        sep = "+------+--------+-----------+------------+-------------+--------+"
        rows = "".join(f'\n|{i:<6}|{0:<8}| {lid:<10}| {d["leads"].get(lid, {}).get("list_id", ""):<11}| '
                       f'{d["leads"].get(lid, {}).get("phone_number", ""):<12}| {d["leads"].get(lid, {}).get("status", ""):<7}|'
                       for i, lid in enumerate(ids))
        return page(f"<pre>Live Current Hopper List\nTotal leads in hopper right now: {len(ids)}\n{sep}\n"
                    f"|ORDER |PRIORITY| LEAD ID   | LIST ID    | PHONE NUM   | STATUS |\n{sep}{rows}\n{sep}\n</pre>")

    @app.route("/vicidial/realtime_report.php")
    def realtime():
        if not authed():
            return need_auth()
        by_id = request.values.get("UidORname", "1") == "0"   # real: 0=user id, 1=full name
        sep = "+----------------+------------------------+-----------+----------+---------+------------+-------+"
        rows = "".join(f'\\n| SIP/{ag["user"]:<11}| {(ag["user"] if by_id else "Agent " + ag["user"]):<20} + | {ag["session_id"]:<10}| '
                       f'{ag["status"]:<9}| {ag["mmss"]:>7} | {ag["campaign_id"]:<11}| {ag["calls_today"]:<6}|'
                       for ag in db()["agents"].values())
        grid = (f"Agents Time On Calls Campaign: |ALL-ACTIVE|\\n{sep}\\n| STATION        | USER  SHOW ID   INFO   | "
                f"SESSIONID | STATUS   | MM:SS   | CAMPAIGN   | CALLS |\\n{sep}{rows}\\n{sep}")
        # The grid arrives "via AJAX" after a delay, like the real screen.
        return page(f"""<pre id=realtime_content>Loading...</pre>
<script>setTimeout(function(){{document.getElementById('realtime_content').textContent = "{grid}";}}, 400);</script>""")

    @app.route("/vicidial/user_status.php", methods=["GET", "POST"])
    def user_status():
        if not authed():
            return need_auth()
        u, d = request.values.get("user", ""), db()
        if request.values.get("stage") == "log_agent_out":
            d["agents"].pop(u, None)
            return page(f"Agent {esc(u)} - has been emergency logged out, all calls in their session have been hung up")
        ag = d["agents"].get(u)
        if not ag:
            return page(f"User Status for {esc(u)}<br>User {esc(u)} - is NOT logged in to the timeclock.")
        return page(f"""Agent is in campaign: {ag['campaign_id']} status: {ag['status']}<br>
<form action="user_status.php" method=POST><input type=hidden name=user value="{u}">
<input type=hidden name=stage value="log_agent_out">
<input type=submit name=submit value="EMERGENCY LOG AGENT OUT"> NOTE: this will hang up all calls</form>""")

    return app


class MockServer:
    """Run the mock in a background thread (used by pytest and the demo)."""

    def __init__(self, port: int = 0, **kw):
        import logging
        from werkzeug.serving import make_server
        logging.getLogger("werkzeug").setLevel(logging.ERROR)   # quiet (and keeps mock creds out of logs)
        self.state = MockState()
        self.app = create_app(self.state, **kw)
        self.server = make_server("127.0.0.1", port, self.app, threaded=True)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()


if __name__ == "__main__":  # pragma: no cover
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8099)
    ap.add_argument("--no-api", action="store_true", help="simulate an install with API access disabled")
    args = ap.parse_args()
    create_app(api_enabled=not args.no_api).run(port=args.port, threaded=True)
