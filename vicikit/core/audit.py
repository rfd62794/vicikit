"""Append-only audit log (JSON lines): who changed what, before/after, when."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


class AuditLog:
    def __init__(self, path):
        self.path = Path(path)
        self._lock = threading.Lock()

    def write(self, **rec: Any) -> Dict[str, Any]:
        rec = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **rec}
        line = json.dumps(rec, default=str)
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        return rec

    def read(self, limit: int = 200, action: Optional[str] = None) -> List[Dict[str, Any]]:
        if not self.path.exists():
            return []
        rows = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not action or r.get("action") == action:
                rows.append(r)
        return list(reversed(rows[-limit:]))
