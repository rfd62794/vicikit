"""US geography for synthetic leads: state -> area codes, a city, a ZIP and the IANA time zone.

Area codes are real NPAs (so state, time zone and caller-ID region line up), but every number we build
on them uses an exchange that can never ring a real person (see ``phones.py``). The NPAs used by the
original lab simulator lists 3001-3004 are deliberately left out so industry leads never collide with
them in ``lab_customer.agi``'s phone-number lookup.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
from typing import Dict, List, Tuple

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

# NPAs used by vicidial-lab/sim/gen_leads.py (lists 3001-3004). Never reuse them here.
SIM_RESERVED_NPAS = {"212", "617", "404", "305", "215", "704", "614", "313", "630", "214", "713", "612", "314",
                     "615", "303", "602", "801", "505", "213", "415", "206", "503", "702", "619"}

# state: (population weight in millions (approx, 2020s), IANA tz, [(npa, city, zip), ...])
STATES: Dict[str, Tuple[float, str, List[Tuple[str, str, str]]]] = {
    "AL": (5.1, "America/Chicago", [("205", "Birmingham", "35203"), ("334", "Montgomery", "36104")]),
    "AK": (0.7, "America/Anchorage", [("907", "Anchorage", "99501")]),
    "AZ": (7.4, "America/Phoenix", [("480", "Mesa", "85201"), ("520", "Tucson", "85701")]),
    "AR": (3.1, "America/Chicago", [("501", "Little Rock", "72201")]),
    "CA": (39.0, "America/Los_Angeles", [("916", "Sacramento", "95814"), ("818", "Burbank", "91502"),
                                         ("510", "Oakland", "94612"), ("714", "Anaheim", "92805"),
                                         ("951", "Riverside", "92501"), ("559", "Fresno", "93721")]),
    "CO": (5.9, "America/Denver", [("719", "Colorado Springs", "80903"), ("970", "Fort Collins", "80521")]),
    "CT": (3.6, "America/New_York", [("203", "New Haven", "06510"), ("860", "Hartford", "06103")]),
    "DE": (1.0, "America/New_York", [("302", "Wilmington", "19801")]),
    "DC": (0.7, "America/New_York", [("202", "Washington", "20001")]),
    "FL": (22.6, "America/New_York", [("407", "Orlando", "32801"), ("813", "Tampa", "33602"),
                                      ("904", "Jacksonville", "32202"), ("954", "Fort Lauderdale", "33301")]),
    "GA": (11.0, "America/New_York", [("678", "Marietta", "30060"), ("912", "Savannah", "31401")]),
    "HI": (1.4, "Pacific/Honolulu", [("808", "Honolulu", "96813")]),
    "ID": (1.9, "America/Boise", [("208", "Boise", "83702")]),
    "IL": (12.5, "America/Chicago", [("312", "Chicago", "60601"), ("217", "Springfield", "62701"),
                                     ("773", "Chicago", "60640")]),
    "IN": (6.8, "America/Indiana/Indianapolis", [("317", "Indianapolis", "46204"), ("260", "Fort Wayne", "46802")]),
    "IA": (3.2, "America/Chicago", [("515", "Des Moines", "50309")]),
    "KS": (2.9, "America/Chicago", [("316", "Wichita", "67202")]),
    "KY": (4.5, "America/Kentucky/Louisville", [("502", "Louisville", "40202")]),
    "LA": (4.6, "America/Chicago", [("504", "New Orleans", "70112"), ("225", "Baton Rouge", "70801")]),
    "ME": (1.4, "America/New_York", [("207", "Portland", "04101")]),
    "MD": (6.2, "America/New_York", [("410", "Baltimore", "21202"), ("301", "Rockville", "20850")]),
    "MA": (7.0, "America/New_York", [("508", "Worcester", "01608"), ("413", "Springfield", "01103")]),
    "MI": (10.0, "America/Detroit", [("616", "Grand Rapids", "49503"), ("517", "Lansing", "48933")]),
    "MN": (5.7, "America/Chicago", [("651", "St Paul", "55102"), ("507", "Rochester", "55902")]),
    "MS": (2.9, "America/Chicago", [("601", "Jackson", "39201")]),
    "MO": (6.2, "America/Chicago", [("816", "Kansas City", "64106"), ("417", "Springfield", "65806")]),
    "MT": (1.1, "America/Denver", [("406", "Billings", "59101")]),
    "NE": (2.0, "America/Chicago", [("402", "Omaha", "68102")]),
    "NV": (3.2, "America/Los_Angeles", [("775", "Reno", "89501")]),
    "NH": (1.4, "America/New_York", [("603", "Manchester", "03101")]),
    "NJ": (9.3, "America/New_York", [("201", "Jersey City", "07302"), ("609", "Trenton", "08608")]),
    "NM": (2.1, "America/Denver", [("575", "Las Cruces", "88001")]),
    "NY": (19.6, "America/New_York", [("718", "Brooklyn", "11201"), ("716", "Buffalo", "14202"),
                                      ("518", "Albany", "12207"), ("585", "Rochester", "14604")]),
    "NC": (10.8, "America/New_York", [("919", "Raleigh", "27601"), ("336", "Greensboro", "27401")]),
    "ND": (0.8, "America/Chicago", [("701", "Fargo", "58102")]),
    "OH": (11.8, "America/New_York", [("216", "Cleveland", "44113"), ("513", "Cincinnati", "45202")]),
    "OK": (4.0, "America/Chicago", [("405", "Oklahoma City", "73102"), ("918", "Tulsa", "74103")]),
    "OR": (4.2, "America/Los_Angeles", [("541", "Eugene", "97401"), ("971", "Salem", "97301")]),
    "PA": (13.0, "America/New_York", [("412", "Pittsburgh", "15222"), ("610", "Allentown", "18101"),
                                      ("717", "Harrisburg", "17101")]),
    "RI": (1.1, "America/New_York", [("401", "Providence", "02903")]),
    "SC": (5.4, "America/New_York", [("803", "Columbia", "29201"), ("843", "Charleston", "29401")]),
    "SD": (0.9, "America/Chicago", [("605", "Sioux Falls", "57104")]),
    "TN": (7.1, "America/Chicago", [("901", "Memphis", "38103")]),
    "TX": (30.5, "America/Chicago", [("512", "Austin", "78701"), ("210", "San Antonio", "78205"),
                                     ("817", "Fort Worth", "76102"), ("469", "Plano", "75074"),
                                     ("832", "Houston", "77002")]),
    "UT": (3.4, "America/Denver", [("385", "Provo", "84601"), ("435", "St George", "84770")]),
    "VT": (0.6, "America/New_York", [("802", "Burlington", "05401")]),
    "VA": (8.7, "America/New_York", [("804", "Richmond", "23219"), ("757", "Norfolk", "23510")]),
    "WA": (7.8, "America/Los_Angeles", [("509", "Spokane", "99201"), ("253", "Tacoma", "98402"),
                                        ("425", "Bellevue", "98004")]),
    "WV": (1.8, "America/New_York", [("304", "Charleston", "25301")]),
    "WI": (5.9, "America/Chicago", [("414", "Milwaukee", "53202"), ("608", "Madison", "53703")]),
    "WY": (0.6, "America/Denver", [("307", "Cheyenne", "82001")]),
}

assert not (SIM_RESERVED_NPAS & {n for _, _, a in STATES.values() for n, _, _ in a}), "NPA collides with sim lists"


def all_npas() -> List[str]:
    return [n for _, _, areas in STATES.values() for n, _, _ in areas]


@lru_cache(maxsize=None)
def tz_offset_hours(tz: str, at_epoch: int = 0) -> float:
    """UTC offset (hours) of ``tz`` at ``at_epoch`` (0 = now), e.g. -5.0 for New York in winter."""
    if ZoneInfo is None:  # pragma: no cover
        return -5.0
    when = datetime.fromtimestamp(at_epoch, timezone.utc) if at_epoch else datetime.now(timezone.utc)
    off = when.astimezone(ZoneInfo(tz)).utcoffset()
    return off.total_seconds() / 3600.0 if off is not None else -5.0


def npa_index() -> Dict[str, Tuple[str, str, str, str]]:
    """npa -> (state, city, zip, tz)."""
    out = {}
    for st, (_, tz, areas) in STATES.items():
        for npa, city, zp in areas:
            out[npa] = (st, city, zp, tz)
    return out
