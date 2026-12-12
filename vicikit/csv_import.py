"""CSV -> Lead objects, with column mapping and phone normalisation."""
from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Dict, Iterator, Optional

from .models import LEAD_FIELDS, Lead

# Common header spellings -> VICIdial field names.
DEFAULT_ALIASES = {
    "phone": "phone_number", "phone number": "phone_number", "phonenumber": "phone_number", "mobile": "phone_number",
    "first": "first_name", "first name": "first_name", "firstname": "first_name",
    "last": "last_name", "last name": "last_name", "lastname": "last_name",
    "zip": "postal_code", "zipcode": "postal_code", "zip code": "postal_code", "postal": "postal_code",
    "address": "address1", "email address": "email", "vendor id": "vendor_lead_code", "vendor_id": "vendor_lead_code",
    "alt phone": "alt_phone", "notes": "comments",
}


def normalize_phone(raw: str, country_code: str = "1") -> str:
    digits = re.sub(r"\D", "", raw or "")
    if country_code == "1" and len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    return digits


def read_leads(path, *, list_id: Optional[str] = None, mapping: Optional[Dict[str, str]] = None,
               phone_code: str = "1", keep_unmapped_as_custom: bool = False) -> Iterator[Lead]:
    """Yield Leads from a CSV. ``mapping`` maps CSV header -> VICIdial field and
    wins over the built-in aliases. Rows without a usable phone are skipped."""
    mapping = {k.strip().lower(): v for k, v in (mapping or {}).items()}
    with open(Path(path), newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            fields: Dict[str, str] = {}
            for col, val in row.items():
                if col is None:
                    continue
                key = col.strip().lower()
                target = mapping.get(key) or DEFAULT_ALIASES.get(key) or key.replace(" ", "_")
                if target in LEAD_FIELDS or keep_unmapped_as_custom:
                    fields[target] = (val or "").strip()
            phone = normalize_phone(fields.get("phone_number", ""), phone_code)
            if len(phone) < 6:
                continue
            fields["phone_number"] = phone
            fields.setdefault("phone_code", phone_code)
            if list_id:
                fields["list_id"] = str(list_id)
            yield Lead.from_row(fields)
