"""Create synthetic lab data through VICIdial's own admin form + Non-Agent API.
Phone numbers use the fictional 555-01xx range. Run after setup.sh."""
import os, re, sys, requests

def env():
    d = {}
    for line in open(os.path.join(os.environ.get("VICI_LAB_HOME", os.path.dirname(os.path.abspath(__file__))), "credentials.env")):
        if "=" in line and not line.startswith("#"):
            k, v = line.strip().split("=", 1); d[k] = v
    return d

E = env(); U = E["VICI_LAB_URL"]; A = (E["VICI_LAB_ADMIN_USER"], E["VICI_LAB_ADMIN_PASS"])
def admin(**data):
    r = requests.post(f"{U}/vicidial/admin.php", data=data, auth=A, timeout=60); r.raise_for_status(); return r.text
def api(fn, **p):
    p.update(source="labseed", user=E["VICI_LAB_USER"], pass_=None)
    p.pop("pass_"); p["pass"] = E["VICI_LAB_PASS"]; p["function"] = fn
    return requests.get(f"{U}/vicidial/non_agent_api.php", params=p, timeout=60).text.strip()

for cid, name in (("LABCAMP", "Lab Campaign One"), ("LABCAMP2", "Lab Campaign Two")):
    t = admin(ADD="21", campaign_id=cid, campaign_name=name, campaign_description="synthetic lab", active="Y",
              park_ext="8301", park_file_name="park", web_form_address="", allow_closers="Y", hopper_level="100",
              auto_dial_level="1.0", next_agent_call="longest_wait_time", local_call_time="24hours",
              voicemail_ext="", script_id="", get_call_launch="NONE", user_group="---ALL---", SUBMIT="SUBMIT")
    m = re.search(r"(CAMPAIGN ADDED[^<]*|CAMPAIGN NOT ADDED[^<]*)", t)
    print(cid, "->", m.group(1) if m else "?")
for lid, cid in (("1001", "LABCAMP"), ("1002", "LABCAMP"), ("1003", "LABCAMP2")):
    print(lid, api("add_list", list_id=lid, list_name=f"Lab List {lid}", campaign_id=cid, active="Y" if lid != "1002" else "N"))
for i in range(20):
    lid = "1001" if i < 12 else ("1002" if i < 17 else "1003")
    r = api("add_lead", phone_number=f"3125550{100+i:03d}", phone_code="1", list_id=lid,
            first_name=f"Test{i}", last_name="Synthetic", vendor_lead_code=f"LAB{i:03d}", state="IL", postal_code="60601")
    if not r.startswith("SUCCESS"):
        print("lead", i, r)
print("campaigns_list:", api("campaigns_list", header="YES"))
