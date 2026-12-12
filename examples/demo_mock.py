"""End-to-end demo against the bundled mock VICIdial - no live system needed.

    python examples/demo_mock.py            # API + Selenium (headless Chrome) + jobs
    python examples/demo_mock.py --no-web   # skip the browser part
    python examples/demo_mock.py --show     # watch Chrome do it (non-headless)

Shows the core idea: the SAME function runs on the API backend and on the
Selenium backend, then the job runner drives example automations.
"""
import argparse
import logging
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from vicikit.mock.server import DEMO_PASS, DEMO_USER, MockServer  # noqa: E402
from vicikit import Lead, NotSupported  # noqa: E402
from vicikit.api import ApiBackend  # noqa: E402
from vicikit.jobs import JobRunner  # noqa: E402


def banner(t):
    print(f"\n=== {t} " + "=" * max(0, 60 - len(t)))


def walkthrough(vici):
    """Written only against the core interface - backend-agnostic."""
    print("server:", vici.version())
    for c in vici.campaigns():
        print(f"campaign {c.campaign_id}: active={c.active} method={c.dial_method} level={c.dial_level}")
    print("hopper TESTCAMP:", vici.hopper_count("TESTCAMP"), "leads")
    r = vici.set_dial_level("TESTCAMP", 2.0)
    print("set dial level ->", r.message, "| now", vici.get_campaign("TESTCAMP").dial_level)
    r = vici.add_lead(Lead(phone_number="3125550142", list_id="101", first_name="Demo", last_name="Lead"))
    print("added lead", r.id, "| search finds", vici.find_lead_ids("3125550142"))
    vici.update_lead(r.id, {"status": "CALLBK", "comments": "demo follow-up"})
    print("lead after update:", vici.get_lead(r.id).status)
    info = vici.list_info("101")
    print(f"list 101: {info.list_name} active={info.active} leads={info.all_leads_count}")
    for a in vici.logged_in_agents():
        extra = f" ({a.seconds_in_status}s)" if a.seconds_in_status is not None else ""
        print(f"agent {a.user}: {a.status} {a.pause_code}{extra}")
    try:
        print("pause agent 1000 ->", vici.pause_agent("1000").message)
    except NotSupported as e:
        print("pause agent 1000 -> NotSupported:", e)
    recs = vici.recordings(lead_id="1002")
    print("recordings for lead 1002:", [(x.recording_id, x.duration) for x in recs])
    print("DNC add ->", vici.add_dnc("7275550911").message)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-web", action="store_true")
    ap.add_argument("--show", action="store_true", help="non-headless browser")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("vicikit.jobs").setLevel(logging.INFO)

    with MockServer() as srv:
        print("mock VICIdial at", srv.url)
        banner("API backend (non_agent_api.php + agc/api.php)")
        with ApiBackend(srv.url, DEMO_USER, DEMO_PASS, source="demo") as api:
            walkthrough(api)

        if not args.no_web:
            srv.state.reset()
            banner("Selenium backend (admin web UI)")
            from vicikit.web import SeleniumBackend
            with SeleniumBackend(srv.url, DEMO_USER, DEMO_PASS, headless=not args.show,
                                 artifacts_dir=os.path.join(tempfile.gettempdir(), "vicikit-demo")) as web:
                walkthrough(web)

        srv.state.reset()
        banner("Job runner: dry run, then live")
        jobs = [
            {"name": "hopper-watch", "type": "hopper_watchdog", "params": {"campaign_id": "TESTCAMP", "min_leads": 5, "action": "reset"}},
            {"name": "dial-balance", "type": "dial_level_balancer", "params": {"campaign_id": "TESTCAMP"}},
            {"name": "rotate-lists", "type": "list_rotation", "params": {"campaign_id": "TESTCAMP", "lists": ["101", "102"], "min_dialable": 5}},
            {"name": "long-pauses", "type": "pause_monitor", "params": {"allowed_codes": ["LUNCH"]}},
        ]
        state = tempfile.mkdtemp(prefix="vicikit-state-")
        with ApiBackend(srv.url, DEMO_USER, DEMO_PASS, source="demo") as api:
            for dry in (True, False):
                print(f"\n-- {'DRY RUN' if dry else 'LIVE'} --")
                for name, res in JobRunner(api, jobs, state_dir=state, dry_run=dry,
                                           alert_hook=lambda n, r: None).run_once().items():
                    print(f"{name}: {res.summary}")
                    for act in res.actions:
                        print("   ", act)
        print("\njob history:", os.path.join(state, "history.jsonl"))


if __name__ == "__main__":
    main()
