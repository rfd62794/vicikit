"""Print raw Non-Agent/Agent API responses from the lab (for format checks)."""
import os, sys, requests
E = dict(l.strip().split("=", 1) for l in open(os.path.join(os.environ.get("VICI_LAB_HOME", os.path.dirname(os.path.abspath(__file__))), "credentials.env")) if "=" in l and not l.startswith("#"))
U = E["VICI_LAB_URL"]
def call(path, fn, **p):
    p.update(source="probe", user=E["VICI_LAB_USER"], function=fn); p["pass"] = E["VICI_LAB_PASS"]
    t = requests.get(U + path, params=p, timeout=60).text.strip()
    print(f"--- {fn} {dict((k,v) for k,v in p.items() if k not in ('pass','user','source','function'))}\n{t[:700]}")
NA = "/vicidial/non_agent_api.php"
for spec in sys.argv[1:]:
    parts = spec.split("&"); fn = parts[0]; kw = dict(x.split("=", 1) for x in parts[1:])
    path = "/agc/api.php" if kw.pop("_agent", None) else NA
    call(path, fn, **kw)
