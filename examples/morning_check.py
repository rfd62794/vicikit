"""A typical client script: written once against the core, runs on whichever
backend the client's YAML selects.

    export VICI_CONFIG=config/acme.yaml VICI_ACME_USER=... VICI_ACME_PASS=...
    python examples/morning_check.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from vicikit import connect  # noqa: E402

CAMPAIGNS = os.environ.get("VICI_CAMPAIGNS", "TESTCAMP").split(",")

with connect(os.environ["VICI_CONFIG"]) as vici:
    print("connected:", vici.name, vici.version().get("version"))
    for cid in CAMPAIGNS:
        c = vici.get_campaign(cid)
        if not c:
            print(f"!! {cid}: not found")
            continue
        hop = vici.hopper_count(cid)
        agents = vici.logged_in_agents([cid])
        paused = [a.user for a in agents if a.status == "PAUSED"]
        flag = "  <-- hopper low" if hop < 50 and c.is_active else ""
        print(f"{cid}: active={c.active} level={c.dial_level} hopper={hop} agents={len(agents)} paused={paused}{flag}")
