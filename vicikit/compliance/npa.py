"""Where is a number, and what local time is it there?

NANP area code (NPA) -> state, and state/NPA -> the IANA time zones that
may apply. Area codes are public NANPA data; the table below covers the
codes used by the lab's synthetic data plus a broad sample of real codes
for every state. Some area codes and states span two zones (e.g. 850 in the
Florida panhandle, 915 El Paso, most of the Dakotas): those map to *all*
the zones that may apply and the calling-window check uses the most
restrictive overlap. Unknown area codes fall back to the lead's state, and
then to every US zone (the strictest possible window).

The ``tcpa-hours`` library's own area-code data is read too, and the zones from
both are used together, so a gap in one is covered by the other.

Not legal advice: a production system should use a licensed, current
NPA-NXX / ported-number / time-zone source.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Dict, List, Optional, Sequence, Tuple

from tcpa_hours import location

ET, CT, MT, AZ, PT = "America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles"
AK, HI, PR = "America/Anchorage", "Pacific/Honolulu", "America/Puerto_Rico"
IN_ET, MI_ET, ID_MT, KY_ET = "America/Indiana/Indianapolis", "America/Detroit", "America/Boise", "America/Kentucky/Louisville"
MI_CT = "America/Menominee"

ALL_US_ZONES = [ET, CT, MT, AZ, PT, AK, HI]

STATE_ZONES: Dict[str, List[str]] = {
    "AL": [CT], "AK": [AK], "AZ": [AZ], "AR": [CT], "CA": [PT], "CO": [MT], "CT": [ET], "DE": [ET], "DC": [ET],
    "FL": [ET, CT], "GA": [ET], "HI": [HI], "ID": [ID_MT, PT], "IL": [CT], "IN": [IN_ET, CT], "IA": [CT],
    "KS": [CT, MT], "KY": [KY_ET, CT], "LA": [CT], "ME": [ET], "MD": [ET], "MA": [ET], "MI": [MI_ET, MI_CT],
    "MN": [CT], "MS": [CT], "MO": [CT], "MT": [MT], "NE": [CT, MT], "NV": [PT], "NH": [ET], "NJ": [ET],
    "NM": [MT], "NY": [ET], "NC": [ET], "ND": [CT, MT], "OH": [ET], "OK": [CT], "OR": [PT, ID_MT], "PA": [ET],
    "RI": [ET], "SC": [ET], "SD": [CT, MT], "TN": [ET, CT], "TX": [CT, MT], "UT": [MT], "VT": [ET], "VA": [ET],
    "WA": [PT], "WV": [ET], "WI": [CT], "WY": [MT], "PR": [PR],
}

# NPA -> state (public NANPA assignments; sample, not exhaustive)
_NPA_STATE = """
AL 205 251 256 334 659 938
AK 907
AZ 480 520 602 623 928
AR 479 501 870
CA 209 213 279 310 323 341 408 415 424 442 510 530 559 562 619 626 628 650 657 661 669 707 714 747 760 805 818 820 831 858 909 916 925 949 951
CO 303 719 720 970 983
CT 203 475 860 959
DE 302
DC 202 771
FL 239 305 321 352 386 407 448 561 656 689 727 754 772 786 813 850 863 904 941 954
GA 229 404 470 478 678 706 762 770 912 943
HI 808
ID 208 986
IL 217 224 309 312 331 447 464 618 630 708 773 779 815 847 872
IN 219 260 317 463 574 765 812 930
IA 319 515 563 641 712
KS 316 620 785 913
KY 270 364 502 606 859
LA 225 318 337 504 985
ME 207
MD 227 240 301 410 443 667
MA 339 351 413 508 617 774 781 857 978
MI 231 248 269 313 517 586 616 734 810 906 947 989
MN 218 320 507 612 651 763 952
MS 228 601 662 769
MO 314 417 573 636 660 816
MT 406
NE 308 402 531
NV 702 725 775
NH 603
NJ 201 551 609 640 732 848 856 862 908 973
NM 505 575
NY 212 315 332 347 516 518 585 607 631 646 680 716 718 838 845 914 917 929 934
NC 252 336 704 743 828 910 919 980 984
ND 701
OH 216 220 234 326 330 380 419 440 513 567 614 740 937
OK 405 539 572 580 918
OR 458 503 541 971
PA 215 223 267 272 412 445 484 570 582 610 717 724 814 835 878
RI 401
SC 803 839 843 854 864
SD 605
TN 423 615 629 731 865 901 931
TX 210 214 254 281 325 346 361 409 430 432 469 512 682 713 726 737 806 817 830 832 903 915 936 940 945 956 972 979
UT 385 435 801
VT 802
VA 276 434 540 571 703 757 804 826 948
WA 206 253 360 425 509 564
WV 304 681
WI 262 274 414 534 608 715 920
WY 307
PR 787 939
"""

NPA_STATE: Dict[str, str] = {}
for _line in _NPA_STATE.strip().splitlines():
    _st, *_codes = _line.split()
    for _c in _codes:
        NPA_STATE[_c] = _st

# Area codes in a multi-zone state that sit in one zone (or explicitly span two).
NPA_ZONES: Dict[str, List[str]] = {
    "850": [ET, CT], "305": [ET], "904": [ET], "813": [ET],
    "915": [MT], "432": [CT], "806": [CT],
    "219": [CT], "317": [IN_ET], "260": [IN_ET], "765": [IN_ET], "574": [IN_ET], "812": [IN_ET, CT], "930": [IN_ET, CT],
    "270": [CT, KY_ET], "364": [CT, KY_ET], "502": [KY_ET], "859": [KY_ET], "606": [KY_ET, CT],
    "615": [CT], "629": [CT], "901": [CT], "731": [CT], "931": [CT, ET], "865": [ET], "423": [ET, CT],
    "208": [ID_MT, PT], "986": [ID_MT, PT],
    "316": [CT], "913": [CT], "620": [CT, MT], "785": [CT, MT],
    "402": [CT], "531": [CT], "308": [CT, MT],
    "605": [CT, MT], "701": [CT, MT],
    "906": [MI_ET, MI_CT],
    "541": [PT, ID_MT], "458": [PT, ID_MT], "503": [PT], "971": [PT],
}


def npa(number: str) -> str:
    return number[:3] if len(number) >= 10 else ""


@lru_cache(maxsize=1024)
def _library_npa(code: str) -> Tuple[Optional[str], Tuple[str, ...]]:
    """The library's state and zones for an area code; nothing for codes with no US location."""
    try:
        found, _ = location.from_phone(code + "5550100")
    except location.LocationError:
        return None, ()
    return (found[0].state if found else None), tuple(c.timezone for c in found)


def state_for(number: str) -> Optional[str]:
    code = npa(number)
    return NPA_STATE.get(code) or _library_npa(code)[0]


def zones_for(number: str, lead_state: Optional[str] = None) -> Dict[str, object]:
    """Candidate time zones for a number (+ the lead's address state, if known).

    Returns ``{"zones": [...], "npa_state": ST|None, "basis": str}``. When the
    area-code state and the address state differ, both sets of zones apply
    (the stricter overlap wins), which is the conservative reading.
    """
    code = npa(number)
    st = state_for(number)
    zones: List[str] = []
    basis = []
    if code in NPA_ZONES:
        zones += NPA_ZONES[code]
        basis.append(f"area code {code}")
    elif st:
        zones += STATE_ZONES.get(st, [])
        basis.append(f"area code {code} ({st})")
    zones += _library_npa(code)[1]
    ls = (lead_state or "").upper().strip()
    address_zones = STATE_ZONES.get(ls, []) + sorted(location.state_zones().get(ls, ()))
    if address_zones and ls != st:
        zones += address_zones
        basis.append(f"address state {ls}")
    if not zones:
        zones = list(ALL_US_ZONES)
        basis.append("unknown area code: every US zone (strictest window)")
    seen: List[str] = []
    for z in zones:
        if z not in seen:
            seen.append(z)
    return {"zones": seen, "npa_state": st, "basis": "; ".join(basis)}


def states_for(number: str, lead_state: Optional[str] = None) -> List[str]:
    """States whose rules may apply: area-code state and address state (both, if they differ)."""
    out: List[str] = []
    for s in (state_for(number), (lead_state or "").upper().strip() or None):
        if s and s not in out:
            out.append(s)
    return out


def npas_for_state(state: str) -> Sequence[str]:
    return [c for c, s in NPA_STATE.items() if s == state]
