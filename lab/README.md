# Local VICIdial lab (test target for vicikit)
<!-- credentials.env, src/ and downloads/ are generated. Paths below assume the lab lives at /workspace/vicidial-lab; set VICI_LAB_HOME to use another directory. -->

A real VICIdial **web + API + database** install on this box, for testing the
framework. It is **localhost only**: Apache listens on `127.0.0.1:8088` with
`Require local`, and MariaDB is bound to `127.0.0.1`. It holds synthetic data
only. It is not a production dialer and has no telephony.

## What's installed
| Piece | Version |
|---|---|
| VICIdial | official svn trunk nightly `vicidial-trunk-2026-11-29.zip` (sha256 `ad4b253c…19334dd`). Admin `VERSION 2.14-969a`, `BUILD 261102-0125`, DB schema 1748. Non-Agent API `2.14-212`, build `261101-1200` |
| OS | Debian 13 (trixie) box, no systemd, so daemons are started by `start.sh` |
| Web | Apache 2.4 + PHP 8.4 (mod_php), vhost `vicilab` → `/var/www/vicilab` |
| DB | MariaDB 11.8, database `asterisk`, `sql_mode=NO_ENGINE_SUBSTITUTION` (VICIdial breaks under STRICT mode) |
| Not installed | **Asterisk** and the VICIdial perl/cron daemons (no calls, recordings, agent phones or auto hopper fill) |

The `svn://` checkout is blocked from this network, so `setup.sh` downloads the official HTTPS nightly snapshot instead. Phone and postal codes are loaded from `https://phonecodes.vicidial.com`. Without them, `add_lead` fails.

## Use it
```bash
bash /workspace/vicidial-lab/start.sh            # after any box restart (db + web)
set -a; . /workspace/vicidial-lab/credentials.env; set +a
```
- **Admin UI:** http://127.0.0.1:8088/vicidial/admin.php. Open it in the box's desktop browser and log in with `VICI_LAB_ADMIN_USER` / `VICI_LAB_ADMIN_PASS` (HTTP basic auth).
- **APIs:** `/vicidial/non_agent_api.php` and `/agc/api.php`, as `VICI_LAB_USER` / `VICI_LAB_PASS`.
- **Credentials:** throwaway random passwords in `credentials.env` (mode 600). They are generated on the first setup and never printed.
- **Raw API probe:** `python3 probe_api.py "campaigns_list&stage=pipe&header=YES" "agent_status&agent_user=labagent1"`. Add `&_agent=1` to an argument to use the Agent API.

## Synthetic data (`seed.sh`, `lab_seed.py`, `fake_live_agents.sh`)
- **Users:**
  - `6666`: admin, level 9, modify_leads, change_agent_campaign.
  - `apiuser`: a copy of the admin with its own password, for API and UI.
  - `labagent1`, `labagent2`: level 1 agents.
- **Campaigns:** `LABCAMP` and `LABCAMP2`, created through the real admin form (ADD=21).
- **Lists:** `1001` (LABCAMP, active), `1002` (LABCAMP), `1003` (LABCAMP2), created through the API.
- **Leads:** 20 leads with fictional numbers 312-555-0100 … 0119.
- **Live agents:** `fake_live_agents.sh` inserts **synthetic** `vicidial_live_agents` rows: labagent1 READY and labagent2 PAUSED on LABCAMP. This makes the real-time screen, `logged_in_agents`, `agent_status`, emergency logout and Agent API calls testable without Asterisk. Run `fake_live_agents.sh clear` to remove them.

## Rebuild
```bash
bash /workspace/vicidial-lab/setup.sh            # idempotent: packages, source, DB, Apache, seed
RESET_DB=1 bash /workspace/vicidial-lab/setup.sh # drop and re-seed the database
```
Files:
- `setup.sh`: the full build.
- `start.sh`: starts the services.
- `seed.sh`: SQL users and server settings.
- `lab_seed.py`: campaigns, lists and leads.
- `fake_live_agents.sh`: synthetic live agents.
- `probe_api.py`: raw API probe.

`src/` and `downloads/` are caches that can be rebuilt. The scripts honour `VICI_LAB_HOME` if you move the directory.

## Run the framework against it
```bash
cd /workspace/vicidial-framework && . .venv/bin/activate
vici -c config/lab.yaml campaign list               # API backend
vici -c config/lab.yaml -b selenium campaign list   # admin-UI backend
vici -c config/lab.yaml -b selenium web check --campaign LABCAMP --list 1001 --lead 8 --agent labagent1
VICI_LIVE=1 VICI_LIVE_CREDENTIALS=/workspace/vicidial-lab/credentials.env \
  VICI_LIVE_SEED_AGENTS="bash /workspace/vicidial-lab/fake_live_agents.sh" VICI_LIVE_LOGOUT_AGENT=labagent2 \
  pytest -m live -v
```

## Limits (no Asterisk)
- **Not testable:**
  - Real calls, recordings and call logs.
  - Agent screen (`vicidial.php`) sessions.
  - The effect of Agent API pause, resume and dispo. The API accepts and queues the command, for example `external_pause='PAUSE!<epoch>'`, but nothing consumes it.
  - Auto hopper fill (VDhopper), and predictive dialing and pacing.
- **Next step for those:** Asterisk plus the VICIdial perl services, ideally on a separate VM.

## Gotchas found while building
- MariaDB ignores config files that are not world-readable. With `umask 077` the lab's `99-vicilab.cnf` was skipped, and STRICT mode broke `add_lead` with a PHP fatal error.
- `GET admin_modify_lead.php?lead_id=NEW` **inserts an empty lead** (list 0). The "Add A New Lead" menu link is `admin_modify_lead.php` with no parameters.
- The emergency logout button on `user_status.php` appears only for admin users with "Change Agent Campaign".
