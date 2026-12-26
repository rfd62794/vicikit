"""CrmService: the one object the dashboard, CLI, MCP tools and event handlers all call.

Responsibilities: accounts / contacts / leads, dispositions, callbacks, pipelines (per industry preset), lead history
(activities, including every ``call.*`` event of the shared bus), the screen-pop record for agents, and compliant
click-to-dial (every outbound CRM action goes through the platform ``predial`` gate and fails closed).

Mixins: ``_CrmDialing`` (callbacks, compliance, screen-pop) and ``_CrmReports`` (stats) live in sibling modules.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

from ...dnc import normalize as _norm_phone
from ...platform.events import Event
from . import dispositions as D
from . import pipelines as P
from . import presets as PR
from .store import CrmStore

log = logging.getLogger(__name__)

LEAD_SORTS = {"recent": "l.updated_at DESC", "created": "l.created_at DESC", "score": "l.score DESC, l.id",
              "next": "COALESCE(l.next_action_at, 9e15), l.id", "value": "l.value DESC", "id": "l.id"}

STATE_TZ = {"CT": "America/New_York", "DE": "America/New_York", "FL": "America/New_York", "GA": "America/New_York",
            "MA": "America/New_York", "MD": "America/New_York", "ME": "America/New_York", "NC": "America/New_York",
            "NH": "America/New_York", "NJ": "America/New_York", "NY": "America/New_York", "OH": "America/New_York",
            "PA": "America/New_York", "RI": "America/New_York", "SC": "America/New_York", "VA": "America/New_York",
            "VT": "America/New_York", "WV": "America/New_York", "KY": "America/New_York", "MI": "America/Detroit",
            "IN": "America/Indiana/Indianapolis", "AL": "America/Chicago", "AR": "America/Chicago",
            "IA": "America/Chicago", "IL": "America/Chicago", "KS": "America/Chicago", "LA": "America/Chicago",
            "MN": "America/Chicago", "MO": "America/Chicago", "MS": "America/Chicago", "ND": "America/Chicago",
            "NE": "America/Chicago", "OK": "America/Chicago", "SD": "America/Chicago", "TN": "America/Chicago",
            "TX": "America/Chicago", "WI": "America/Chicago", "AZ": "America/Phoenix", "CO": "America/Denver",
            "ID": "America/Boise", "MT": "America/Denver", "NM": "America/Denver", "UT": "America/Denver",
            "WY": "America/Denver", "CA": "America/Los_Angeles", "NV": "America/Los_Angeles",
            "OR": "America/Los_Angeles", "WA": "America/Los_Angeles", "AK": "America/Anchorage",
            "HI": "Pacific/Honolulu"}


class CrmError(ValueError):
    pass


def norm_phone(p: Any) -> str:
    return _norm_phone(p)


class CrmCore:
    """Data layer + dispositions + pipelines + history."""

    def __init__(self, ctx, config: Optional[Dict[str, Any]] = None, *, store: Optional[CrmStore] = None,
                 clock: Callable[[], float] = time.time):
        self.ctx = ctx
        self.cfg = dict(config or {})
        self.clock = clock
        self.store = store or CrmStore(ctx.module_state("crm") / "crm.sqlite")
        self.tz = ZoneInfo(ctx.timezone)
        dirs = self.cfg.get("presets_dir") or []
        self._preset_dirs = [dirs] if isinstance(dirs, str) else list(dirs)
        self._presets: Optional[Dict[str, Dict[str, Any]]] = None
        self._lock = threading.RLock()

    # ================================================================== presets / pipelines / dispositions
    def presets(self, refresh: bool = False) -> Dict[str, Dict[str, Any]]:
        if self._presets is None or refresh:
            self._presets = PR.load_all(self._preset_dirs, use_industries=self.cfg.get("use_industries", True))
            only = self.cfg.get("industries")
            if only:
                self._presets = {k: v for k, v in self._presets.items() if k in only or k == "generic"}
        return self._presets

    def preset(self, industry: Optional[str]) -> Dict[str, Any]:
        return self.presets().get(industry or "generic") or PR.GENERIC

    def industries(self) -> List[Dict[str, Any]]:
        out = []
        for n, p in sorted(self.presets().items()):
            out.append({"name": n, "title": p.get("title", n), "vertical": p.get("vertical", ""),
                        "stages": P.from_preset(p)["stages"], "statuses": len(p.get("statuses") or []),
                        "ruleset": (p.get("compliance") or {}).get("ruleset", ""),
                        "leads": self.store.scalar("SELECT COUNT(*) FROM leads WHERE industry=?", [n], 0)})
        return out

    def pipeline(self, industry: Optional[str]) -> Dict[str, Any]:
        ws = (self.cfg.get("won_stage") or {}).get(industry or "generic")
        return P.from_preset(self.preset(industry) if (industry or "generic") in self.presets() else None, ws)

    def pipelines(self) -> List[Dict[str, Any]]:
        return [self.pipeline(n) for n in sorted(self.presets())]

    def dispositions(self, industry: Optional[str] = None) -> List[Dict[str, Any]]:
        custom = self.store.q("SELECT * FROM custom_dispositions WHERE industry IN ('*', ?)", [industry or "*"])
        return D.build(self.preset(industry) if industry else None, custom)

    def _disposition(self, industry: Optional[str], code: str) -> Dict[str, Any]:
        code = (code or "").upper()
        for d in self.dispositions(industry):
            if d["code"] == code:
                return d
        raise CrmError(f"unknown disposition {code!r} for industry {industry or 'generic'}; "
                       f"known: {', '.join(d['code'] for d in self.dispositions(industry))}")

    def add_disposition(self, actor, code: str, name: str, category: str, industry: str = "*") -> Dict[str, Any]:
        if category not in D.CATEGORIES:
            raise CrmError(f"category must be one of {sorted(D.CATEGORIES)}")
        if not re.fullmatch(r"[A-Z0-9]{1,8}", code.upper()):
            raise CrmError("code: 1-8 letters/digits")
        self.store.exec("INSERT OR REPLACE INTO custom_dispositions(code, industry, name, category) VALUES (?,?,?,?)",
                        [code.upper(), industry, name, category])
        self._audit(actor, "crm.disposition.add", code=code.upper(), industry=industry, category=category)
        return {"code": code.upper(), "industry": industry, "name": name, "category": category}

    # ================================================================== helpers
    def _audit(self, actor, action: str, **kw):
        try:
            self.ctx.audit.write(action=action, user=self._who(actor), **kw)
        except Exception:   # an audit-file problem must not undo a CRM action, but it must be visible
            log.warning("crm audit write failed for %s", action, exc_info=True)

    def _who(self, actor) -> str:
        return actor.label() if hasattr(actor, "label") else str(actor or "system")

    def now(self) -> float:
        return float(self.clock())

    def _scope_sql(self, actor, alias: str = "l") -> Tuple[str, List[Any]]:
        if actor is None or not hasattr(actor, "campaigns") or "*" in actor.campaigns:
            return "", []
        cs = list(actor.campaigns)
        if not cs:
            return " AND 0", []
        return f" AND {alias}.campaign IN ({','.join('?' * len(cs))})", cs

    def _check_scope(self, actor, lead: Dict[str, Any]):
        if hasattr(actor, "can_campaign") and not actor.can_campaign(lead.get("campaign")):
            raise PermissionError(f"lead {lead['id']} is outside your campaign scope")

    def _check_campaign(self, actor, campaign: Optional[str]):
        """A scoped actor may not put a lead into a campaign outside its scope (or into none)."""
        if hasattr(actor, "can_campaign") and not actor.can_campaign(campaign):
            raise PermissionError(f"campaign {campaign or '(none)'} is outside your campaign scope")

    def fmt_ts(self, ts: Optional[float]) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime("%Y-%m-%d %H:%M") if ts else ""

    def _publish(self, ev: Event) -> Optional[Event]:
        try:
            return self.ctx.bus.publish(ev)
        except Exception:   # the CRM row is already saved; report the lost event instead of hiding it
            log.warning("crm could not publish %s", ev.type, exc_info=True)
            return None

    # ================================================================== accounts
    def create_account(self, actor, name: str, *, industry: str = None, tenant: str = None, kind: str = "household",
                       city: str = None, state: str = None, notes: str = None) -> Dict[str, Any]:
        if not name.strip():
            raise CrmError("account name required")
        t = self.now()
        i = self.store.insert("accounts", dict(name=name.strip(), industry=industry, tenant=tenant, kind=kind, city=city,
                                               state=state, notes=notes, created_at=t, updated_at=t))
        self._audit(actor, "crm.account.create", id=i, name=name)
        return self.account(i)

    def account(self, account_id: int) -> Dict[str, Any]:
        a = self.store.one("SELECT * FROM accounts WHERE id=?", [account_id])
        if not a:
            raise CrmError(f"no account {account_id}")
        a["contacts"] = self.store.q("SELECT id, first_name, last_name, email FROM contacts WHERE account_id=?",
                                     [account_id])
        a["leads"] = self.store.q("SELECT id, industry, status, stage, value, disposition FROM leads WHERE account_id=?",
                                  [account_id])
        return a

    def accounts(self, q: str = "", limit: int = 100) -> List[Dict[str, Any]]:
        return self.store.q("""SELECT a.*, (SELECT COUNT(*) FROM contacts c WHERE c.account_id=a.id) AS n_contacts,
                               (SELECT COUNT(*) FROM leads l WHERE l.account_id=a.id) AS n_leads
                               FROM accounts a WHERE a.name LIKE ? ORDER BY a.name LIMIT ?""", [f"%{q}%", limit])

    # ================================================================== contacts
    def _find_contact_by_phone(self, phone: str) -> Optional[Dict[str, Any]]:
        p = norm_phone(phone)
        if not p:
            return None
        return self.store.one("""SELECT c.* FROM contacts c JOIN contact_phones ph ON ph.contact_id=c.id
                                 WHERE ph.phone=? ORDER BY ph.is_primary DESC, c.id LIMIT 1""", [p])

    def create_contact(self, actor, *, first_name: str = "", last_name: str = "", phones: Iterable[str] = (),
                       email: str = None, state: str = None, tz: str = None, city: str = None, postal_code: str = None,
                       address1: str = None, account_id: int = None, line_type: str = None, tags: Iterable[str] = (),
                       fields: Dict[str, Any] = None, synthetic: bool = True, dedupe: bool = True) -> Dict[str, Any]:
        ph = [norm_phone(p) for p in phones if norm_phone(p)]
        if dedupe:
            for p in ph:
                ex = self._find_contact_by_phone(p)
                if ex:
                    return self.contact(ex["id"])
        if not (first_name or last_name or ph or email):
            raise CrmError("contact needs a name, phone or email")
        t = self.now()
        i = self.store.insert("contacts", dict(
            account_id=account_id, first_name=first_name, last_name=last_name, email=email, address1=address1,
            city=city, state=state, postal_code=postal_code, tz=tz or STATE_TZ.get((state or "").upper()),
            line_type=line_type, tags=list(tags), fields=fields or {}, synthetic=int(synthetic),
            created_at=t, updated_at=t))
        for n, p in enumerate(ph):
            self.store.insert("contact_phones", dict(contact_id=i, phone=p, kind=line_type or "mobile",
                                                     is_primary=int(n == 0)), or_ignore=True)
        self._audit(actor, "crm.contact.create", id=i)
        return self.contact(i)

    def contact(self, contact_id: int) -> Dict[str, Any]:
        c = self.store.one("SELECT * FROM contacts WHERE id=?", [contact_id])
        if not c:
            raise CrmError(f"no contact {contact_id}")
        c["phones"] = self.store.q("SELECT phone, kind, is_primary FROM contact_phones WHERE contact_id=? "
                                   "ORDER BY is_primary DESC", [contact_id])
        c["name"] = f"{c.get('first_name') or ''} {c.get('last_name') or ''}".strip() or "(unknown)"
        c["account"] = (self.store.one("SELECT id, name FROM accounts WHERE id=?", [c["account_id"]])
                        if c.get("account_id") else None)
        c["leads"] = self.store.q("SELECT id, industry, status, stage, disposition, campaign FROM leads "
                                  "WHERE contact_id=? ORDER BY id DESC", [contact_id])
        return c

    def search_contacts(self, q: str, limit: int = 25) -> List[Dict[str, Any]]:
        q = (q or "").strip()
        digits = norm_phone(q)
        if digits.isdigit() and len(digits) >= 4:
            rows = self.store.q("""SELECT DISTINCT c.id FROM contacts c JOIN contact_phones p ON p.contact_id=c.id
                                   WHERE p.phone LIKE ? LIMIT ?""", [f"%{digits}%", limit])
        else:
            like = f"%{q}%"
            rows = self.store.q("""SELECT id FROM contacts WHERE first_name LIKE ? OR last_name LIKE ?
                                   OR email LIKE ? OR (first_name || ' ' || last_name) LIKE ? ORDER BY last_name LIMIT ?""",
                                [like, like, like, like, limit])
        return [self.contact(r["id"]) for r in rows]


# ---------------------------------------------------------------------- fallback generator (no industries module)
_FIRST = "Avery Blake Casey Devon Emery Finley Harper Jordan Logan Morgan Parker Quinn Riley Sawyer Taylor Reese".split()
_LAST = "Synthfield Testwood Mockley Sampleton Demoir Fakeworth Placeholder Labson Dryrun Stubbins Notreal Specimen".split()
_CITY = [("NY", "New York", "212", "America/New_York"), ("IL", "Chicago", "312", "America/Chicago"),
         ("TX", "Houston", "713", "America/Chicago"), ("CA", "Los Angeles", "213", "America/Los_Angeles"),
         ("FL", "Miami", "305", "America/New_York"), ("AZ", "Phoenix", "602", "America/Phoenix"),
         ("CO", "Denver", "303", "America/Denver"), ("GA", "Atlanta", "404", "America/New_York")]


def fallback_rows(preset: Dict[str, Any], n: int, seed: int, now: float):
    """Small built-in generator: fake names, 555-01xx numbers, RFC 2606 e-mail domains."""
    import random
    rng = random.Random(seed)
    tiers = preset.get("lists") or PR.GENERIC["lists"]
    cum, acc = [], 0.0
    for t in tiers:
        acc += float(t.get("share", 1))
        cum.append(acc)
    for i in range(n):
        x = rng.random() * acc
        t = tiers[next(k for k, c in enumerate(cum) if x <= c)]
        st, city, npa, tz = rng.choice(_CITY)
        age = rng.randint(*(t.get("age_days") or [0, 14]))
        fn, ln = rng.choice(_FIRST), rng.choice(_LAST)
        created = datetime.fromtimestamp(now - age * 86400 - rng.randint(0, 3600), timezone.utc)
        consent = rng.random() < float(t.get("consent_rate", 1))
        yield {"lead_uid": f"SYN-{preset['name']}-{seed}-{i:07d}", "industry": preset["name"], "tier": t["tier"],
               "list_type": t.get("list_type"), "list_id": "", "lead_source": t.get("source"),
               "lead_age_days": age, "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
               "rank": rng.randint(*(t.get("rank") or [30, 90])), "first_name": fn, "last_name": ln,
               "phone_number": f"{npa}5550{100 + (i % 100):03d}", "line_type": rng.choice(["mobile", "landline"]),
               "email": f"{fn.lower()}.{ln.lower()}{i}@example.com", "city": city, "state": st, "timezone": tz,
               "consent_type": t.get("consent_type", "pewc") if consent else "none",
               "consent_ts": created.strftime("%Y-%m-%dT%H:%M:%SZ") if consent else "",
               "dnc_flag": int(rng.random() < 0.02), "synthetic": 1}
