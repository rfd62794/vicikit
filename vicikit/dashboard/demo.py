"""Demo mode: the dashboard against the bundled mock VICIdial server.

    vici dashboard --demo            # or: python -m vicikit.dashboard.demo

Starts the mock on a random localhost port, adds some extra synthetic demo
data (fictional 312-555-01xx numbers), and builds the dashboard on top of the
normal ApiBackend - the same code path as a real install. Logins are
``demo-admin`` and ``demo-viewer``; their passwords come from
VICI_DASH_DEMO_ADMIN_PASS / VICI_DASH_DEMO_VIEWER_PASS or are generated and
printed once.
"""
from __future__ import annotations

import os
import secrets
import tempfile
from typing import Dict, Optional, Tuple

from ..api import ApiBackend
from ..models import UserGroup
from ..mock.server import DEMO_PASS, DEMO_USER, MockServer
from .app import create_app
from .settings import load_settings

WINDOW = {"hours": "17:00-20:00", "days": "mon-fri", "timezone": "America/New_York"}

DEMO_JOBS = [
    dict(name="hopper-watch", type="hopper_watchdog", every="5m", params={"campaign_id": "TESTCAMP", "min_leads": 5,
                                                                          "action": "alert"}, **WINDOW),
    dict(name="dial-balance", type="dial_level_balancer", every="2m", enabled=False,
         params={"campaign_id": "TESTCAMP", "min_level": 1.0, "max_level": 3.0, "step": 0.25}, **WINDOW),
    dict(name="rotate-lists", type="list_rotation", every="15m", dry_run=True,
         params={"campaign_id": "TESTCAMP", "lists": ["101", "102", "103"], "min_dialable": 3}, **WINDOW),
    dict(name="long-pauses", type="pause_monitor", every="10m",
         params={"campaigns": ["TESTCAMP", "EVENING"], "max_pause_seconds": 900,
                 "allowed_codes": ["BREAK", "LUNCH"], "action": "report"}, **WINDOW),
]

DEMO_DASHBOARD = {
    "title": "Dialer Control",
    "users": [{"user": "demo-admin", "role": "admin", "pass_env": "VICI_DASH_DEMO_ADMIN_PASS"},
              {"user": "demo-viewer", "role": "viewer", "pass_env": "VICI_DASH_DEMO_VIEWER_PASS"},
              # a campaign/client admin: only SIMSALES and its two teams
              {"user": "demo-sales", "role": "admin", "pass_env": "VICI_DASH_DEMO_SALES_PASS",
               "campaigns": ["SIMSALES"], "user_groups": ["TEAM_A", "TEAM_B"]}],
    "lists": ["101", "102", "103", "201", "202", "301", "5001", "5002", "5003", "5004", "6001", "6002"],
    "guardrails": {"max_dial_level": 3.0, "protected_campaigns": ["QA_HOLD"], "protected_lists": [],
                   "protected_users": ["6666"], "max_drop_pct": 3.0},
    "refresh_seconds": 10,
}


def seed_demo(db: Dict) -> None:
    """Add demo-only campaigns, lists, leads and agents to a MockState db."""
    db["campaigns"]["EVENING"] = {"campaign_id": "EVENING", "campaign_name": "Evening Outbound", "active": "Y",
                                  "user_group": "---ALL---", "dial_method": "RATIO", "auto_dial_level": "1.5",
                                  "lead_order": "DOWN COUNT", "hopper_level": "200", "dial_statuses": "NEW NA B",
                                  "dial_timeout": "26", "dial_prefix": "9"}
    db["campaigns"]["QA_HOLD"] = {"campaign_id": "QA_HOLD", "campaign_name": "QA / Compliance hold", "active": "N",
                                  "user_group": "ADMIN", "dial_method": "MANUAL", "auto_dial_level": "0",
                                  "lead_order": "DOWN", "hopper_level": "10", "dial_statuses": "NEW",
                                  "dial_timeout": "30", "dial_prefix": "9"}
    for lid, name, camp, active in [("103", "Web Leads Nov", "TESTCAMP", "N"), ("201", "Evening Callbacks", "EVENING", "Y"),
                                    ("202", "Evening Fresh", "EVENING", "Y"), ("301", "QA Sample", "QA_HOLD", "N")]:
        db["lists"][lid] = {"list_id": lid, "list_name": name, "campaign_id": camp, "active": active,
                            "list_description": "demo", "expiration_date": "2099-12-31", "resets_today": "0"}
    statuses = ["NEW", "NEW", "NA", "B", "NEW", "SALE", "DNC", "NEW", "NA", "NEW"]
    per_list = {"101": 6, "102": 9, "103": 14, "201": 11, "202": 18, "301": 4}
    n = 0
    for lid, count in per_list.items():
        for i in range(count):
            lead_id = str(5000 + n)
            db["leads"][lead_id] = {"lead_id": lead_id, "list_id": lid, "status": statuses[n % len(statuses)],
                                    "phone_code": "1", "phone_number": f"31255501{n % 100:02d}",
                                    "first_name": f"Demo{n}", "last_name": "Lead", "vendor_lead_code": f"D{n}",
                                    "city": "Chicago", "state": "IL", "called_count": str(n % 4), "comments": ""}
            n += 1
    db["hopper"]["EVENING"] = [k for k, v in db["leads"].items() if v["list_id"] in ("201", "202")][:14]
    db["hopper"]["TESTCAMP"] = db["hopper"].get("TESTCAMP", []) + [k for k, v in db["leads"].items()
                                                                     if v["list_id"] == "101"][:4]
    for u, camp, st, code, calls, mmss in [("1003", "EVENING", "READY", "", "9", "0:04"),
                                           ("1004", "EVENING", "INCALL", "", "12", "3:41"),
                                           ("1005", "EVENING", "INCALL", "", "10", "0:58"),
                                           ("1006", "EVENING", "PAUSED", "LUNCH", "6", "11:02"),
                                           ("1007", "TESTCAMP", "QUEUE", "", "5", "0:02")]:
        db["agents"][u] = {"user": u, "campaign_id": camp, "session_id": f"86001{u[-2:]}", "status": st, "lead_id": "0",
                           "callerid": "", "calls_today": calls, "full_name": f"Demo Agent {u[-1]}",
                           "user_group": "AGENTS", "user_level": "1", "pause_code": code, "sub_status": "", "mmss": mmss}


SIM_CAMPAIGNS = {"SIMSALES": ("Sales outbound (synthetic)", "RATIO", "2.5"),
                 "SIMRETN": ("Retention outbound (synthetic)", "RATIO", "2.0")}


def seed_analytics_demo(db: Dict) -> None:
    """Campaigns, lists, users and teams matching the synthetic analytics scenario."""
    from ..analytics.synthetic import default_scenario
    sc = default_scenario()
    for cid, (name, method, level) in SIM_CAMPAIGNS.items():
        db["campaigns"][cid] = {"campaign_id": cid, "campaign_name": name, "active": "Y", "user_group": "---ALL---",
                                "dial_method": method, "auto_dial_level": level, "lead_order": "DOWN COUNT",
                                "hopper_level": "500", "dial_statuses": "NEW NA B", "dial_timeout": "26",
                                "dial_prefix": "9"}
    n = 0
    for i, li in enumerate(sc.lists):
        db["lists"][li.list_id] = {"list_id": li.list_id, "list_name": li.name, "campaign_id": li.campaign_id,
                                   "active": "Y" if i % 3 != 2 else "N", "list_description": "synthetic",
                                   "expiration_date": "2099-12-31", "resets_today": "0"}
        for k in range(12 + 3 * i):
            lead_id = str(70000 + n)
            db["leads"][lead_id] = {"lead_id": lead_id, "list_id": li.list_id, "status": "NEW" if k % 4 else "NA",
                                    "phone_code": "1", "phone_number": f"31255501{n % 100:02d}",
                                    "first_name": f"Synth{n}", "last_name": "Lead", "vendor_lead_code": f"S{n}",
                                    "city": "Chicago", "state": "IL", "called_count": str(k % 3), "comments": ""}
            n += 1
    teams = {"TEAM_A": ("Sales team A", "SIMSALES"), "TEAM_B": ("Sales team B", "SIMSALES"),
             "TEAM_C": ("Sales team C", "SIMSALES"), "TEAM_R": ("Retention", "SIMRETN")}
    for g, (name, camp) in teams.items():
        db["user_groups"][g] = {"user_group": g, "group_name": name, "allowed_campaigns": camp}
    for a in sc.agents:
        db["users"][a.user] = {"user": a.user, "pass": secrets.token_urlsafe(8), "full_name": a.full_name,
                               "user_group": a.user_group, "user_level": "1", "active": "Y", "email": "",
                               "phone_login": ""}
    db["users"]["sup01"] = {"user": "sup01", "pass": secrets.token_urlsafe(8), "full_name": "Sam Supervisor",
                            "user_group": "TEAM_A", "user_level": "7", "active": "Y", "email": "", "phone_login": ""}


class DemoBackend(ApiBackend):
    """Demo only: the mock's user-group admin pages, read straight from its state.

    Real installs use the Selenium admin-page implementation (or a login with ``ui_fallback``) for user groups,
    because the Non-Agent API has no user-group functions."""

    def __init__(self, *a, mock=None, **kw):
        super().__init__(*a, **kw)
        self._db = mock.state.db

    def _g(self, g) -> UserGroup:
        allowed = g["allowed_campaigns"].split()
        return UserGroup(user_group=g["user_group"], group_name=g["group_name"], allowed_campaigns=allowed,
                         users=sum(u["user_group"] == g["user_group"] for u in self._db["users"].values()))

    def user_groups(self):
        return [self._g(g) for g in self._db["user_groups"].values()]

    def get_user_group(self, group):
        g = self._db["user_groups"].get(group)
        return self._g(g) if g else None

    def add_user_group(self, group, group_name, allowed_campaigns=()):
        self._db["user_groups"][group] = {"user_group": group, "group_name": group_name,
                                          "allowed_campaigns": " ".join(allowed_campaigns)}
        return {"message": f"USER GROUP ADDED: {group}"}

    def update_user_group(self, group, *, group_name=None, allowed_campaigns=None):
        g = self._db["user_groups"][group]
        if group_name is not None:
            g["group_name"] = group_name
        if allowed_campaigns is not None:
            g["allowed_campaigns"] = " ".join(allowed_campaigns)
        return {"message": f"USER GROUP MODIFIED: {group}"}

    def delete_user_group(self, group):
        self._db["user_groups"].pop(group)
        return {"message": f"USER GROUP DELETION COMPLETED: {group}"}


DEMO_ANALYTICS = {"list_types": {"Web leads": ["5004"]},
                  "list_type_rules": [{"match": "(?i)aged|lapsed", "type": "Aged"},
                                      {"match": "(?i)mobile", "type": "Mobile"},
                                      {"match": "(?i)landline", "type": "Landline"},
                                      {"match": "(?i)renewal", "type": "Renewals"}]}


def build_demo_analytics(state_dir: str, days: int = 150):
    """Synthetic history ending now + a trained, backtested model (fictional data)."""
    from datetime import datetime, timedelta
    from ..analytics.model import ModelRegistry, backtest, train
    from ..analytics.store import AnalyticsStore
    from ..analytics.synthetic import Generator
    store = AnalyticsStore(os.path.join(state_dir, "analytics.sqlite"))
    if not store.counts()["list_daily"]:
        end = datetime.now().replace(minute=0, second=0, microsecond=0)
        mid = (end - timedelta(days=3)).replace(hour=0)
        g = Generator(seed=11)
        l, a = g.hourly(end - timedelta(days=days), mid)
        store.ingest_hourly(l, a, source="synthetic")
        c, ag = g.raw(mid, end)
        store.ingest(c, ag, source="synthetic")
        store.snapshot_inventory(g.inventory())
    reg = ModelRegistry(os.path.join(state_dir, "models"))
    if reg.index().get("active") is None:
        m = train(store, lookback_days=150)
        bt = backtest(store, weeks=4, lookback_days=150, params=m.params)
        reg.save(m, bt, promote="always")
    return store, reg


def demo_env(env: Optional[Dict[str, str]] = None) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Return (env for the app, {user: generated password} for printing)."""
    env = dict(os.environ if env is None else env)
    generated = {}
    for u in DEMO_DASHBOARD["users"]:
        if not env.get(u["pass_env"]):
            env[u["pass_env"]] = secrets.token_urlsafe(9)
            generated[u["user"]] = env[u["pass_env"]]
    return env, generated


def build_demo(*, state_dir: Optional[str] = None, env=None, seed_history: bool = True, mock_port: int = 0,
               analytics: bool = True, platform=None):
    """Start the mock and return (flask_app, mock_server, generated_passwords). ``platform``: optional PlatformContext."""
    mock = MockServer(port=mock_port)
    seed_demo(mock.state.db)
    seed_analytics_demo(mock.state.db)
    mock.__enter__()
    backend = DemoBackend(mock.url, DEMO_USER, DEMO_PASS, source="vicikit-demo", timeout=10, mock=mock)
    settings = load_settings(DEMO_DASHBOARD, timezone="America/New_York")
    settings.demo = True
    env, generated = demo_env(env)
    state_dir = state_dir or tempfile.mkdtemp(prefix="vicikit-demo-")
    store, reg = build_demo_analytics(state_dir) if analytics else (None, None)
    app = create_app(backend, settings, state_dir=state_dir, jobs=DEMO_JOBS, job_defaults={"campaign_id": "TESTCAMP"},
                     client_name="demo", env=env, analytics=store, models=reg, balancer={"min_dialable": 5},
                     platform=platform)
    if seed_history:
        runner = app.extensions["vicikit"]["runner"]
        for j in runner.jobs:
            runner.run_job(j, dry_run=True, trigger="demo-seed")
    from ..analytics.reports import ListTypes
    app.extensions["vicikit"]["service"].list_types = ListTypes.from_config(DEMO_ANALYTICS)
    app.extensions["vicikit"]["mock"] = mock
    return app, mock, generated


def main(argv=None):  # pragma: no cover - interactive
    import argparse
    ap = argparse.ArgumentParser(description="vicikit dashboard demo (mock dialer)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8090)
    ap.add_argument("--modules", default="", help="comma list of platform modules to enable, e.g. speechqa")
    ap.add_argument("--platform-state", default="state/demo-platform", help="platform state dir (events, warehouse, module data)")
    args = ap.parse_args(argv)
    platform = None
    if args.modules:
        from ..platform import PlatformContext
        platform = PlatformContext(state_dir=args.platform_state, modules={m: {} for m in args.modules.split(",") if m})
    serve_demo(args.host, args.port, platform=platform)


def serve_demo(host: str, port: int, state_dir: Optional[str] = None, platform=None):  # pragma: no cover - interactive
    app, mock, generated = build_demo(state_dir=state_dir, platform=platform)
    settings = app.extensions["vicikit"]["settings"]
    settings.check_bind(host)
    print(f"vicikit dashboard DEMO on http://{host}:{port}  (mock dialer at {mock.url})")
    for u in DEMO_DASHBOARD["users"]:
        pw = generated.get(u["user"])
        print(f"  {u['role']:6} login: {u['user']:12} password: {pw if pw else '(from $' + u['pass_env'] + ')'}")
    try:
        app.run(host=host, port=port, threaded=True, use_reloader=False)
    finally:
        mock.__exit__(None, None, None)


if __name__ == "__main__":  # pragma: no cover
    main()
