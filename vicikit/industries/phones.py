"""Synthetic phone numbers that can never reach a real person.

Two modes:

``fictional`` (default, and the only mode allowed for lab lists)
    ``NPA-555-0100`` .. ``NPA-555-0199``. The 555-01xx block is reserved by the NANPA for fictional use.
    About 100 numbers per area code (roughly 10,500 over our area-code table). The lab's fake PSTN only
    dials ``NXXNXXXXXX`` patterns, which these satisfy.

``unassignable`` (bulk files: millions of unique rows)
    ``NPA-0XX-XXXX`` / ``NPA-1XX-XXXX``. NANP central-office codes must start with 2-9, so an exchange
    starting with 0 or 1 is not dialable on the public network. 2,000,000 unique numbers per area code.
    The lab dialplan pattern ``_NXXNXXXXXX`` does not match them, so they are never dialed even by mistake.

Every row we write carries ``synthetic=1`` and :func:`is_safe_synthetic` is checked before anything is loaded.
"""
from __future__ import annotations

import re
from typing import Iterator, List, Sequence

_FICTIONAL = re.compile(r"^[2-9]\d{2}55501\d{2}$")
_UNASSIGNABLE = re.compile(r"^[2-9]\d{2}[01]\d{6}$")

MODES = ("fictional", "unassignable")


def is_fictional(num: str) -> bool:
    return bool(_FICTIONAL.match(num or ""))


def is_unassignable(num: str) -> bool:
    return bool(_UNASSIGNABLE.match(num or ""))


def is_safe_synthetic(num: str) -> bool:
    """True only for 10-digit numbers in the 555-01xx fictional block or with a 0/1 exchange."""
    return is_fictional(num) or is_unassignable(num)


def fictional_pool(npas: Sequence[str]) -> List[str]:
    return [f"{npa}5550{n:03d}" for npa in npas for n in range(100, 200)]


def unassignable_iter(npa: str, start: int = 0) -> Iterator[str]:
    """Deterministic stream of unique unassignable numbers for one NPA (0000000..1999999 -> 0XX/1XX)."""
    for k in range(start, 2_000_000):
        yield f"{npa}{k:07d}"


def assert_all_safe(nums) -> int:
    bad = [n for n in nums if not is_safe_synthetic(n)]
    if bad:
        raise ValueError(f"refusing: {len(bad)} number(s) are not synthetic-safe, e.g. {bad[:3]}")
    return 0
