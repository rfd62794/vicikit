"""A small, dependency-free job runner for recurring VICIdial automations.

* Jobs are plain functions registered with ``@job("name")``; they receive the
  backend, a ``JobContext`` and their params, and return a ``JobResult``.
* Every side effect goes through ``ctx.act(...)`` so ``--dry-run`` shows what
  would happen without touching the dialer.
* Schedules are intervals ("30s", "5m", "1h") with optional active windows
  ("08:00-21:00", "mon-fri") so nothing fires outside dialing hours.
* Results are logged and appended as JSON lines to ``state_dir/history.jsonl``;
  jobs can persist small state between runs via ``ctx.state``.

For cron-style scheduling, run ``vici jobs run <name>`` from cron/systemd instead
of the built-in loop; the behaviour is identical.
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..backend import VicidialBackend
from ..errors import ConfigError

log = logging.getLogger("vicikit.jobs")

JOBS: Dict[str, Callable] = {}


def job(name: str):
    """Register a job function: ``fn(backend, ctx, **params) -> JobResult``."""
    def deco(fn):
        JOBS[name] = fn
        return fn
    return deco


def parse_interval(s) -> int:
    if isinstance(s, (int, float)):
        return int(s)
    m = re.fullmatch(r"\s*(\d+)\s*([smhd]?)\s*", str(s))
    if not m:
        raise ConfigError(f"bad interval: {s!r} (use e.g. 30s, 5m, 1h)")
    return int(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[m.group(2)]


_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def now_in(tz: Optional[str] = None) -> datetime:
    """Current time, in ``tz`` (IANA name such as "America/New_York") if given."""
    if not tz:
        return datetime.now()
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo(tz)).replace(tzinfo=None)


def in_window(now: datetime, hours: Optional[str] = None, days: Optional[str] = None) -> bool:
    if days:
        allowed = set()
        for part in days.lower().split(","):
            part = part.strip()
            if "-" in part:
                a, b = (_DAYS.index(x) for x in part.split("-"))
                allowed.update(range(a, b + 1) if a <= b else list(range(a, 7)) + list(range(0, b + 1)))
            else:
                allowed.add(_DAYS.index(part))
        if now.weekday() not in allowed:
            return False
    if hours:
        a, b = hours.split("-")
        start = datetime.strptime(a.strip(), "%H:%M").time()
        end = datetime.strptime(b.strip(), "%H:%M").time()
        t = now.time()
        return start <= t <= end if start <= end else (t >= start or t <= end)
    return True


@dataclass
class JobResult:
    ok: bool = True
    summary: str = ""
    actions: List[str] = field(default_factory=list)
    data: Dict[str, Any] = field(default_factory=dict)
    alert: bool = False          # job wants a human to look


@dataclass
class JobContext:
    name: str
    dry_run: bool = False
    state: Dict[str, Any] = field(default_factory=dict)
    actions: List[str] = field(default_factory=list)
    defaults: Dict[str, Any] = field(default_factory=dict)

    def act(self, description: str, fn: Callable, *a, **kw):
        """Perform (or, in dry-run, just record) a side effect."""
        self.actions.append(("[dry-run] " if self.dry_run else "") + description)
        log.info("%s: %s%s", self.name, "[dry-run] " if self.dry_run else "", description)
        if self.dry_run:
            return None
        return fn(*a, **kw)


@dataclass
class ScheduledJob:
    name: str
    type: str
    every: int
    params: Dict[str, Any]
    hours: Optional[str] = None
    days: Optional[str] = None
    enabled: bool = True
    dry_run: bool = False          # per-job dry-run (config or dashboard override)
    tz: Optional[str] = None       # window timezone, e.g. America/New_York
    next_run: float = 0.0

    def in_window(self) -> bool:
        return in_window(now_in(self.tz), self.hours, self.days)


class JobRunner:
    def __init__(self, backend: VicidialBackend, job_configs: List[Dict[str, Any]], *,
                 state_dir: str = "state", dry_run: bool = False, defaults: Optional[Dict] = None,
                 alert_hook: Optional[Callable[[str, JobResult], None]] = None, timezone: Optional[str] = None):
        self.backend = backend
        self.dry_run = dry_run
        self.defaults = defaults or {}
        self.state_dir = Path(state_dir)
        self.alert_hook = alert_hook or (lambda name, r: log.warning("ALERT %s: %s", name, r.summary))
        self.jobs: List[ScheduledJob] = []
        for jc in job_configs:
            t = jc.get("type") or jc.get("name")
            if t not in JOBS:
                raise ConfigError(f"unknown job type '{t}' (known: {', '.join(sorted(JOBS))})")
            self.jobs.append(ScheduledJob(name=jc.get("name", t), type=t, every=parse_interval(jc.get("every", "5m")),
                                          params=jc.get("params") or {}, hours=jc.get("hours"), days=jc.get("days"),
                                          enabled=jc.get("enabled", True), dry_run=bool(jc.get("dry_run", False)),
                                          tz=jc.get("timezone") or timezone))
        self._config_flags = {j.name: (j.enabled, j.dry_run) for j in self.jobs}
        self.apply_overrides()

    # ----------------------------------------------------------- overrides
    # The dashboard (or an operator) can enable/disable jobs and force
    # dry-run without editing YAML: state_dir/job_overrides.json
    #   {"hopper-watch": {"enabled": false, "dry_run": true}}
    # A running scheduler re-reads it every tick.
    @property
    def overrides_path(self) -> Path:
        return self.state_dir / "job_overrides.json"

    def load_overrides(self) -> Dict[str, Dict[str, bool]]:
        try:
            return json.loads(self.overrides_path.read_text()) if self.overrides_path.exists() else {}
        except (OSError, ValueError):
            log.warning("ignoring unreadable %s", self.overrides_path)
            return {}

    def apply_overrides(self) -> None:
        ov = self.load_overrides()
        for j in self.jobs:
            en, dr = self._config_flags[j.name]
            o = ov.get(j.name, {})
            j.enabled = bool(o.get("enabled", en))
            j.dry_run = bool(o.get("dry_run", dr))

    def set_override(self, name: str, **flags: bool) -> Dict[str, bool]:
        self.get(name)   # validates the name
        ov = self.load_overrides()
        ov.setdefault(name, {}).update({k: bool(v) for k, v in flags.items()})
        self.state_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.overrides_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(ov, indent=2))
        tmp.replace(self.overrides_path)
        self.apply_overrides()
        return ov[name]

    def history(self, limit: int = 50, job: Optional[str] = None) -> List[Dict[str, Any]]:
        p = self.state_dir / "history.jsonl"
        if not p.exists():
            return []
        rows = []
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not job or r.get("job") == job:
                rows.append(r)
        return list(reversed(rows[-limit:]))

    # --------------------------------------------------------------- state
    def _state_path(self, name: str) -> Path:
        return self.state_dir / f"{re.sub(r'[^A-Za-z0-9_-]', '_', name)}.json"

    def _load_state(self, name: str) -> Dict[str, Any]:
        p = self._state_path(name)
        return json.loads(p.read_text()) if p.exists() else {}

    def _save(self, name: str, state: Dict[str, Any], result: JobResult, dry_run: Optional[bool] = None,
              trigger: str = "schedule") -> None:
        dry_run = self.dry_run if dry_run is None else dry_run
        self.state_dir.mkdir(parents=True, exist_ok=True)
        if not dry_run:
            self._state_path(name).write_text(json.dumps(state, indent=2, default=str))
        with open(self.state_dir / "history.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": datetime.now().isoformat(timespec="seconds"), "job": name, "dry_run": dry_run,
                                "trigger": trigger,
                                "ok": result.ok, "summary": result.summary, "actions": result.actions,
                                "data": result.data}, default=str) + "\n")

    # ----------------------------------------------------------------- run
    def get(self, name: str) -> ScheduledJob:
        for j in self.jobs:
            if j.name == name:
                return j
        raise ConfigError(f"no job named '{name}'")

    def run_job(self, sj: ScheduledJob, *, dry_run: Optional[bool] = None, trigger: str = "schedule") -> JobResult:
        dry = bool(self.dry_run or sj.dry_run or dry_run)
        ctx = JobContext(name=sj.name, dry_run=dry, state=self._load_state(sj.name), defaults=self.defaults)
        started = time.time()
        try:
            result = JOBS[sj.type](self.backend, ctx, **sj.params) or JobResult()
        except Exception as e:  # a failing job must not kill the loop
            log.exception("job %s failed", sj.name)
            result = JobResult(ok=False, summary=f"{e.__class__.__name__}: {e}", alert=True)
        result.actions = ctx.actions
        result.data.setdefault("elapsed_s", round(time.time() - started, 2))
        log.info("job %s -> %s: %s", sj.name, "ok" if result.ok else "FAILED", result.summary)
        self._save(sj.name, ctx.state, result, dry_run=dry, trigger=trigger)
        if result.alert or not result.ok:
            self.alert_hook(sj.name, result)
        return result

    def run_once(self, name: Optional[str] = None, respect_windows: bool = False) -> Dict[str, JobResult]:
        out = {}
        for sj in self.jobs:
            if (name and sj.name != name) or (not name and not sj.enabled):
                continue
            if respect_windows and not sj.in_window():
                continue
            out[sj.name] = self.run_job(sj)
        if name and not out:
            raise ConfigError(f"no job named '{name}'")
        return out

    def run_forever(self, tick: float = 1.0, max_loops: Optional[int] = None) -> None:
        log.info("job runner started with %d job(s)%s", len(self.jobs), " [dry-run]" if self.dry_run else "")
        loops = 0
        while max_loops is None or loops < max_loops:
            now = time.time()
            self.apply_overrides()
            for sj in self.jobs:
                if sj.enabled and now >= sj.next_run:
                    sj.next_run = now + sj.every
                    if sj.in_window():
                        self.run_job(sj)
            loops += 1
            if max_loops is None or loops < max_loops:
                time.sleep(tick)
