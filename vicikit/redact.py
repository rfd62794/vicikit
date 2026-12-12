"""Keep credentials out of exception text, logs and audit records."""
from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import quote, quote_plus

MASK = "***"
_PARAMS = re.compile(r"((?:agent_|phone_)?pass=)[^&\s'\"<>)]*", re.I)
_USERINFO = re.compile(r"(://)[^/\s'\"]*@")


def redact(text, secrets: Iterable[str] = ()) -> str:
    """``text`` with password query parameters, URL user:password@ parts and every known secret masked
    (also in URL-encoded form)."""
    out = _USERINFO.sub(r"\1" + MASK + "@", _PARAMS.sub(r"\1" + MASK, str(text)))
    forms = set()
    for s in secrets:
        s = str(s or "")
        if len(s) >= 3:          # shorter strings would mangle unrelated text
            forms.update((s, quote(s, safe=""), quote_plus(s), quote(s)))
    for f in sorted(forms, key=len, reverse=True):
        out = out.replace(f, MASK)
    return out
