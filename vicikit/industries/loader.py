"""Load an industry preset into a dialer (the mock simulator or the localhost lab) by lab slot.

A preset's ``lab.slot`` (0..19) fixes its campaign id and list ids (``LIST_BASE + 4*slot + tier``), so loading the same slot
twice is idempotent and two industries never collide. The loader needs only the :class:`~vicikit.backend.VicidialBackend`
interface (``add_list`` / ``add_lead`` / ``update_campaign`` / ``list_info``), so the same call works against the mock server
and a real lab VICIdial.

Safety: **synthetic only, localhost only.** Every phone number must pass :func:`phones.is_safe_synthetic`, and the target base
URL must be loopback unless ``allow_remote`` is set (it never should be). ``plan`` is read-only; ``load`` writes only when
``apply=True``.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

from ..errors import ApiError
from ..models import Lead
from . import phones, registry
from .leadgen import LeadGenerator

CAMPAIGN_SETTING_KEYS = ("dial_method", "auto_dial_level", "hopper_level", "dial_timeout")
LOOPBACK = ("127.0.0.1", "localhost", "::1")
LEAD_COLUMNS = ("first_name", "last_name", "email", "address1", "city", "state", "postal_code", "gmt_offset_now", "rank")


class LoadError(RuntimeError):
    pass


def by_slot(slot: int, extra=None) -> Dict[str, Any]:
    """The preset occupying lab slot ``slot``."""
    for p in registry.presets(extra).values():
        if p["lab"]["slot"] == int(slot):
            return p
    raise LoadError(f"no industry preset in lab slot {slot} (slots in use: "
                    f"{sorted(p['lab']['slot'] for p in registry.presets(extra).values())})")


def resolve(ref: Any, extra=None) -> Dict[str, Any]:
    """``ref`` is a slot number (``3``, ``"3"``, ``"slot:3"``) or a preset name / unique prefix."""
    if isinstance(ref, int):
        return by_slot(ref, extra)
    s = str(ref).strip()
    if s.lower().startswith("slot:"):
        s = s[5:]
    if s.isdigit():
        return by_slot(int(s), extra)
    return registry.get(s, extra)


def campaign_settings(p: Dict[str, Any]) -> Dict[str, str]:
    c = p["campaign"]
    out = {"dial_method": str(c["dial_method"]), "auto_dial_level": str(c["auto_dial_level"]),
           "hopper_level": str(c["hopper_level"]), "dial_timeout": str(c["dial_timeout"])}
    return {k: v for k, v in out.items() if k in CAMPAIGN_SETTING_KEYS}


LIST_NAME_MAX = 30   # VICIdial vicidial_lists.list_name; add_list answers "YOU MUST USE ALL REQUIRED FIELDS" when longer


def list_name(campaign_id: str, tier: str, list_type: str) -> str:
    """``<campaign> <tier> <list_type>`` cut to VICIdial's 30 characters (the API also strips parentheses)."""
    return f"{campaign_id} {tier} {list_type}"[:LIST_NAME_MAX].rstrip()


def plan(p: Dict[str, Any], *, leads: int = 20, seed: int = 20261129, activate: bool = False) -> Dict[str, Any]:
    """What ``load`` would do. Read-only; no backend needed."""
    ids = registry.list_ids(p)
    return {"industry": p["name"], "slot": p["lab"]["slot"], "campaign_id": p["lab"]["campaign_id"],
            "campaign_name": p["campaign"].get("campaign_name", p["title"]), "settings": campaign_settings(p),
            "lists": [{"list_id": ids[t["tier"]], "tier": t["tier"], "list_type": t["list_type"],
                       "name": list_name(p['lab']['campaign_id'], t['tier'], t['list_type']), "active": bool(activate)}
                      for t in p["lists"]],
            "leads": int(leads), "seed": seed, "synthetic_only": True}


def _lead(row: Dict[str, Any], list_id: str) -> Lead:
    extra = {k: str(row[k]) for k in LEAD_COLUMNS if row.get(k) not in (None, "")}
    extra["source_id"] = str(row.get("industry", ""))[:50]
    extra["comments"] = f"synthetic {row.get('industry', '')}/{row.get('tier', '')} {row.get('lead_uid', '')}"[:250]
    return Lead(phone_number=str(row["phone_number"]), list_id=list_id, phone_code=str(row.get("phone_code") or "1"),
                first_name=str(row.get("first_name", "")), last_name=str(row.get("last_name", "")),
                vendor_lead_code=str(row.get("lead_uid", ""))[:20], extra=extra)


def _check_local(backend, allow_remote: bool) -> None:
    url = getattr(backend, "base_url", "") or ""
    host = urlparse(url).hostname if url else None
    if host is None:
        raise LoadError("backend has no base_url; refusing to load without knowing the target is localhost")
    if host not in LOOPBACK and not allow_remote:
        raise LoadError(f"refusing to load synthetic industry data into non-local host {host!r}")


def load(backend, ref: Any, *, leads: int = 20, seed: int = 20261129, apply: bool = False, activate: bool = False,
         apply_settings: bool = True, campaign: Optional[str] = None,
         create_campaign: Optional[Callable[[Dict[str, Any]], Any]] = None, allow_remote: bool = False,
         extra_presets=None) -> Dict[str, Any]:
    """Create the preset's lists (and optionally campaign) and add ``leads`` synthetic leads spread over its tiers.

    ``campaign`` overrides the target campaign id (for example ``LABCAMP`` when the lab has no admin form access to create
    ``ISOLAR``); list ids stay slot-derived so a re-run is idempotent. ``create_campaign(preset)`` is called only when the
    campaign is missing. Returns a report; with ``apply=False`` nothing is written and the report is just the plan."""
    p = resolve(ref, extra_presets)
    pl = plan(p, leads=leads, seed=seed, activate=activate)
    cid = campaign or p["lab"]["campaign_id"]
    pl["campaign_id"] = cid
    rep: Dict[str, Any] = {"applied": False, "plan": pl, "created_lists": [], "existing_lists": [], "leads_added": 0,
                           "leads_failed": 0, "leads_skipped_duplicate": 0, "settings_applied": False, "campaign_created": False, "notes": []}
    if not apply:
        rep["notes"].append("dry run: pass apply=True (CLI --apply) to write")
        return rep
    _check_local(backend, allow_remote)
    if backend.get_campaign(cid) is None:
        if create_campaign is None:
            raise LoadError(f"campaign {cid} does not exist on the target and the API cannot create campaigns; "
                            f"create it in the admin UI, pass --create-campaign (lab admin form), or load into an existing one "
                            f"with campaign=<id>")
        create_campaign(p)
        rep["campaign_created"] = True
        if backend.get_campaign(cid) is None:
            raise LoadError(f"campaign {cid} still missing after create")
    if apply_settings and campaign is None:
        res = backend.update_campaign(cid, **campaign_settings(p))
        rep["settings_applied"] = bool(res.ok)
    ids = registry.list_ids(p)
    for item in pl["lists"]:
        if backend.list_info(item["list_id"], counts=False) is not None:
            rep["existing_lists"].append(item["list_id"])
            continue
        r = backend.add_list(item["list_id"], item["name"], cid, active=activate)
        if not r.ok:
            raise LoadError(f"add_list {item['list_id']} failed: {r.message}")
        rep["created_lists"].append(item["list_id"])
    if leads > 0:
        for row in LeadGenerator(p, seed=seed).rows(int(leads)):
            if not phones.is_safe_synthetic(str(row["phone_number"])):      # belt and braces: never load a dialable number
                raise LoadError(f"refusing non-synthetic number in generated row {row.get('lead_uid')}")
            lid = ids[row["tier"]]
            try:
                r = backend.add_lead(_lead(row, lid), duplicate_check="DUPLIST")
            except ApiError as e:
                if "DUPLICATE" not in str(e).upper():
                    raise
                rep["leads_skipped_duplicate"] += 1          # a re-run with the same seed lands here, harmlessly
                continue
            if r.ok:
                rep["leads_added"] += 1
            else:
                rep["leads_failed"] += 1
    rep["applied"] = True
    return rep


def unload(backend, ref: Any, *, apply: bool = False, allow_remote: bool = False, extra_presets=None) -> Dict[str, Any]:
    """Delete the slot's lists and their leads (never the campaign). Dry run unless ``apply``."""
    p = resolve(ref, extra_presets)
    ids = list(registry.list_ids(p).values())
    rep = {"applied": False, "lists": ids, "deleted": []}
    if not apply:
        return rep
    _check_local(backend, allow_remote)
    for lid in ids:
        if backend.list_info(lid, counts=False) is not None:
            if backend.delete_list(lid, delete_leads=True).ok:
                rep["deleted"].append(lid)
    rep["applied"] = True
    return rep


# ----------------------------------------------------------------------------------- campaign creation (simulators only)
def mock_campaign_factory(mock_db: Dict[str, Any]) -> Callable[[Dict[str, Any]], None]:
    """Create the campaign directly in a :class:`vicikit.mock.server.MockServer` state dict (``mock.state.db``)."""
    def make(p: Dict[str, Any]) -> None:
        cid = p["lab"]["campaign_id"]
        s = campaign_settings(p)
        mock_db["campaigns"].setdefault(cid, {
            "campaign_id": cid, "campaign_name": p["campaign"].get("campaign_name", p["title"])[:40], "active": "N",
            "user_group": "---ALL---", "lead_order": "DOWN", "dial_statuses": " ".join(p["campaign"].get("dial_statuses", ["NEW"])),
            "dial_prefix": "9", **s})
    return make


def lab_campaign_factory(base_url: str, admin_user: str, admin_password: str) -> Callable[[Dict[str, Any]], None]:
    """Create the campaign through VICIdial's own admin form (the Non-Agent API cannot). Loopback lab only."""
    def make(p: Dict[str, Any]) -> None:
        import requests
        if urlparse(base_url).hostname not in LOOPBACK:
            raise LoadError("lab campaign creation is for the localhost lab only")
        c, s = p["campaign"], campaign_settings(p)
        r = requests.post(f"{base_url.rstrip('/')}/vicidial/admin.php", auth=(admin_user, admin_password), timeout=60, data=dict(
            ADD="21", campaign_id=p["lab"]["campaign_id"], campaign_name=str(c.get("campaign_name", p["title"]))[:40],
            campaign_description=f"synthetic industry preset {p['name']}", active="N", park_ext="8301", park_file_name="park",
            web_form_address="", allow_closers="Y", hopper_level=s["hopper_level"], auto_dial_level="1.0",
            next_agent_call="longest_wait_time", local_call_time="24hours", voicemail_ext="", script_id="",
            get_call_launch="NONE", user_group="---ALL---", SUBMIT="SUBMIT"))
        r.raise_for_status()
        if "CAMPAIGN ADDED" not in r.text and "ALREADY" not in r.text.upper():
            raise LoadError("lab admin form did not confirm CAMPAIGN ADDED")
    return make
