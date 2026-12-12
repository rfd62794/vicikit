"""How a VICIdial disposition status counts toward the metrics.

The defaults mirror the stock ``vicidial_statuses`` flags (``human_answered``,
``sale``, ``answering_machine``) in VICIdial 2.14. The DB collector refreshes
them from the client's own ``vicidial_statuses`` / ``vicidial_campaign_statuses``
so custom dispositions count correctly; ``analytics.sale_statuses`` (and the
other ``*_statuses`` keys) in the YAML override everything.

Definitions used everywhere:
  dial      one outbound call attempt (a ``vicidial_log`` row)
  answered  a human picked up: ``human_answered`` statuses (includes drops)
  contact   answered and reached an agent (answered minus drops)
  drop      answered but no agent was free (DROP/PDROP/...): the FTC/Ofcom abandon
  drop rate drops / answered         (the figure VICIdial's own drop % uses)
  AM rate   answering machines / dials
  sale      a ``sale`` status (configurable)
  appt      an appointment-set status (``appointment_statuses``; default APPT/APPTST/SETAPP/APPSET/SET)
  xfer      a transfer to a closer / client (``transfer_statuses``; default XFER/RQXFER/RAXFER/IVRXFR/LVXFER)
  xfer sale a sale on the closer leg of a transferred call (vicidial_closer_log), credited to the lead's list
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Set

HUMAN = {"DROP", "XDROP", "CALLBK", "CBHOLD", "DEC", "DNC", "SALE", "NI", "NP", "XFER", "RQXFER", "TIMEOT",
         "AFTHRS", "NANQUE", "IQNANQ", "PDROP", "IVRXFR", "SVYCLM", "MLINAT", "MAXCAL", "LRERR", "QCFAIL", "RAXFER"}
SALE = {"SALE"}
AM = {"A", "AA", "AM", "AL", "GVM", "PVM", "VAMMAC"}
DROP = {"DROP", "XDROP", "PDROP", "TIMEOT", "NANQUE", "IQNANQ", "MAXCAL", "AFTHRS"}
APPT = {"APPT", "APPTST", "SETAPP", "APPSET", "SET", "APPOINT"}
XFER = {"XFER", "RQXFER", "RAXFER", "IVRXFR", "LVXFER"}
# never count as a dial outcome (lead still in progress / not a call)
IGNORE = {"NEW", "QUEUE", "INCALL", "DISPO"}


@dataclass
class StatusMap:
    human: Set[str] = field(default_factory=lambda: set(HUMAN))
    sale: Set[str] = field(default_factory=lambda: set(SALE))
    am: Set[str] = field(default_factory=lambda: set(AM))
    drop: Set[str] = field(default_factory=lambda: set(DROP))
    appt: Set[str] = field(default_factory=lambda: set(APPT))
    xfer: Set[str] = field(default_factory=lambda: set(XFER))

    @property
    def contact(self) -> Set[str]:
        return (self.human - self.drop) | self.sale | self.appt | self.xfer

    def classify(self, status: Optional[str]) -> Dict[str, int]:
        s = (status or "").upper()
        drop = s in self.drop
        sale = s in self.sale
        appt, xfer = s in self.appt, s in self.xfer
        return {"contact": int((s in self.human and not drop) or sale or appt or xfer), "am": int(s in self.am),
                "drop": int(drop), "sale": int(sale), "appt": int(appt), "xfer": int(xfer)}

    @classmethod
    def from_config(cls, analytics_cfg: Optional[Dict] = None, db_flags: Optional[Iterable[Dict]] = None) -> "StatusMap":
        m = cls()
        if db_flags:
            rows = list(db_flags)
            m.human = {r["status"] for r in rows if r.get("human_answered") == "Y"}
            m.sale = {r["status"] for r in rows if r.get("sale") == "Y"}
            m.am = {r["status"] for r in rows if r.get("answering_machine") == "Y"} | {"AA"}
            m.drop = set(DROP) & (m.human | DROP)
            known = {r["status"] for r in rows}
            m.appt = set(APPT) & known or set(APPT)
            m.xfer = set(XFER) & known or set(XFER)
        cfg = analytics_cfg or {}
        for key, attr in (("human_statuses", "human"), ("sale_statuses", "sale"), ("am_statuses", "am"),
                          ("drop_statuses", "drop"), ("appointment_statuses", "appt"),
                          ("transfer_statuses", "xfer")):
            if cfg.get(key):
                setattr(m, attr, {str(s).upper() for s in cfg[key]})
        return m

    def to_dict(self):
        return {k: sorted(getattr(self, k)) for k in ("human", "sale", "am", "drop", "appt", "xfer")}
