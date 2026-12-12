"""Parsers for VICIdial's plain-text API responses.

Documented shapes (NON-AGENT_API.txt / AGENT_API.txt):

* status lines:  ``SUCCESS: add_lead LEAD HAS BEEN ADDED - 7275551111|6666|999|193715|-4``
                 ``NOTICE: update_lead ADDED TO HOPPER - ...``
                 ``ERROR: add_lead DUPLICATE PHONE NUMBER IN LIST - 7275551111|101|8765444``
* Agent API:     ``SUCCESS: external_pause function set - PAUSE|1232020456|6666``
* tables:        export functions print rows with no SUCCESS line, delimited by
                 ``stage`` (pipe default, csv, tab). We always send ``header=YES``
                 so columns are mapped by name, which survives version drift.
* version:       ``VERSION: 2.4-34|BUILD: 110424-0854|DATE: ...|EPOCH: ...``
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..errors import ApiError

_STATUS_RE = re.compile(r"^(SUCCESS|NOTICE|ERROR|NOTE):\s*(\S+)?\s*(.*?)\s*$")
# Details follow either " - " (as documented) or ": " (what live 2.14 builds
# often print, e.g. "ERROR: list_info LIST DOES NOT EXIST: |apiuser|9999").
_DETAILS_RE = re.compile(r"^(.*?)(?:\s+-\s+|:\s+|:$)(.*)$")


@dataclass
class StatusLine:
    kind: str                 # SUCCESS | NOTICE | ERROR
    function: str
    message: str
    details: List[str] = field(default_factory=list)
    raw: str = ""


def parse_status_line(line: str) -> Optional[StatusLine]:
    line = line.strip()
    m = _STATUS_RE.match(line)
    if not m:
        return None
    kind, func, rest = m.groups()
    func = func or ""
    msg, details = (rest or "").strip(), None
    dm = _DETAILS_RE.match(msg)
    if dm:
        msg, details = dm.group(1).strip(), dm.group(2)
    # Lines like "ERROR: NO FUNCTION SPECIFIED" have no function token.
    if not re.fullmatch(r"[a-z][a-z0-9_]*", func):
        # No function token (e.g. "ERROR: Invalid Username/Password: |x|"); re-split.
        whole = f"{func} {(rest or '').strip()}".strip()
        dm = _DETAILS_RE.match(whole)
        msg, details = (dm.group(1).strip(), dm.group(2)) if dm else (whole, None)
        func = ""
    det = [d.strip() for d in details.split("|")] if details is not None else []
    # Trailing pipe in VICIdial output yields an empty last element; drop it.
    while det and det[-1] == "":
        det.pop()
    return StatusLine(kind=kind, function=func, message=msg, details=det, raw=line)


def status_lines(text: str) -> List[StatusLine]:
    out = []
    for line in text.splitlines():
        s = parse_status_line(line)
        if s:
            out.append(s)
    return out


def raise_for_error(text: str, function: str = "") -> None:
    """Raise ApiError if any line in the response is an ERROR line."""
    for s in status_lines(text):
        if s.kind == "ERROR":
            raise ApiError(s.function or function, s.message, s.details, raw=text)


def is_error(text: str) -> bool:
    return any(s.kind == "ERROR" for s in status_lines(text))


_DELIMS = {"pipe": "|", "csv": ",", "tab": "\t"}


def parse_table(text: str, stage: str = "pipe", columns: Optional[List[str]] = None) -> List[Dict[str, str]]:
    """Parse an export table. If ``columns`` is None the first line is the header."""
    delim = _DELIMS.get(stage, "|")
    lines = [l for l in text.replace("\r\n", "\n").split("\n") if l.strip()]
    lines = [l for l in lines if not parse_status_line(l)]
    if not lines:
        return []
    reader = csv.reader(io.StringIO("\n".join(lines)), delimiter=delim, quotechar='"')
    rows = list(reader)
    if columns is None:
        columns, rows = [c.strip() for c in rows[0]], rows[1:]
    out = []
    for r in rows:
        while len(r) > len(columns) and r[-1] == "":
            r = r[:-1]
        rec = {columns[i]: (r[i].strip() if i < len(r) else "") for i in range(len(columns))}
        if len(r) > len(columns):  # unexpected extra columns: keep them
            for j, v in enumerate(r[len(columns):]):
                rec[f"_col{len(columns) + j}"] = v
        out.append(rec)
    return out


def parse_kv_pipe(text: str) -> Dict[str, str]:
    """``VERSION: 2.4-34|BUILD: 110424-0854|...`` -> dict."""
    out = {}
    for part in text.strip().split("|"):
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out
