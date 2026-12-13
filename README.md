# vicikit: VICIdial automation framework (API + Selenium)

A small, adaptable Python framework for automating VICIdial dialer work. You write an automation once against a core interface. Each client's YAML file then chooses how it reaches the server:

* **`api`** uses VICIdial's Non-Agent API (`/vicidial/non_agent_api.php`) and Agent API (`/agc/api.php`).
* **`selenium`** drives the VICIdial admin web UI. This is for installs where the API is turned off or the client won't create an API user. Many installs are like this, which is why so much real-world VICIdial automation is built on Selenium.
* **`auto`** tries the API first and falls back to Selenium.

> **Status: experimental (v0.5).** Validated against a local lab and a bundled mock server only. It has **never been run against a client's or any production server**. The lab has no telephony, so real calls, recordings and predictive dialing are unverified. Treat it as a starting point, test with dry runs on your own lab first, and read [What's verified vs. best-guess](#whats-verified-vs-best-guess).

Both backends were validated against a real VICIdial install: a localhost lab built from the official 2026-11-29 svn trunk snapshot (admin 2.14-969a, build 261102-0125, Non-Agent API 2.14-212). All data in this repository is synthetic.

## Install

Needs Python 3.9 or later (developed with 3.12). Chrome or Chromium is needed only for the Selenium backend.

```bash
git clone <this repository> vicikit && cd vicikit
python -m venv .venv
. .venv/bin/activate          # Windows PowerShell: .venv\Scripts\Activate.ps1
pip install -e ".[selenium,dashboard]"   # add ,mcp ,analytics or ,speechqa as needed; ,test for the test suite
vici dashboard --demo         # mock dialer and synthetic data, no VICIdial needed
```

With [uv](https://docs.astral.sh/uv/): `uv run --python 3.12 --extra test python -m pytest`.

## Relationship to VICIdial and licensing

vicikit is MIT-licensed (see [LICENSE](LICENSE)). VICIdial is a separate program under the AGPLv2. vicikit is not a fork or a plug-in of it: it talks to an **unmodified** VICIdial over its HTTP APIs and admin web UI (analytics can also read its database through a read-only user). No VICIdial source code or documentation is included here; the lab scripts in `lab/` download VICIdial from its official site. If you modify VICIdial itself, its AGPL terms apply to those changes. VICIdial is a trademark of its owners; this project is independent and not affiliated with or endorsed by the VICIdial Group. Optional third-party packages keep their own licences (for example, current `piper-tts` releases, used only for synthetic lab speech, are GPL-licensed).

## Compliance caveat

This software can change dial levels, dial methods, lists and do-not-call entries. **You are responsible for complying with the law** in every place you call: TCPA, the Telemarketing Sales Rule (including the 3% abandoned-call ceiling), do-not-call rules, calling hours, consent and recording laws, and state-level rules. The guardrails and compliance module are engineering aids, not legal advice and not a guarantee of compliance. Some write paths bypass the guardrails (direct CLI write commands and scheduled jobs call the backend directly), and the drop-rate ceiling only acts when drop data exists. Have counsel review your setup.

---

## Architecture

```
            your scripts / CLI (vici ...) / job runner
                              |
                    VicidialBackend  (vicikit/backend.py)
            abstract ops + convenience ops built on them
                 /                                   \
        ApiBackend                              SeleniumBackend
   vicikit/api/backend.py                    vicikit/web/backend.py
   - HTTP GET/POST, retries                  - page objects (web/pages.py)
   - parser.py: SUCCESS/NOTICE/              - WebSession (web/session.py):
     ERROR lines, pipe/csv tables              auth, explicit waits, retries,
     (header=YES -> by column name)            screenshot+HTML on failure
                                             - selector PROFILE (YAML):
                                               web/profiles/default.yaml
```

| Module | Purpose |
|---|---|
| `vicikit/backend.py` | `VicidialBackend` ABC: the contract every backend implements. Also convenience operations (`set_dial_level`, `reset_hopper`, `set_list_active`, `upload_leads`, `download_recording` ...) that work on every backend. |
| `vicikit/models.py` | Plain dataclasses returned by every backend (`Lead`, `Campaign`, `ListInfo`, `AgentStatus`, `HopperEntry`, `Recording`, `CallLogEntry`, `OpResult`, `BulkResult`). Fields a model doesn't name are kept in `extra`. |
| `vicikit/api/` | `ApiBackend` and the text-response parser. `backend.non_agent(fn, **params)` / `backend.agent(fn, user, **params)` is an escape hatch for any API function that has no typed wrapper. |
| `vicikit/web/` | `SeleniumBackend`, page objects, the session helper and the selector profiles. |
| `vicikit/config.py` | Per-client YAML, plus credentials taken from environment variables only (a literal password in the YAML is rejected). Builds the backend. |
| `vicikit/jobs/` | A small scheduler (intervals, active hours/days, dry-run, JSON-lines history, per-job state) and the built-in automations. |
| `vicikit/cli.py` | The `vici` command. |
| `vicikit/csv_import.py` | CSV to `Lead` conversion, with header aliases, phone normalisation and column mapping. |
| `vicikit/mock/server.py` | Flask mock of the API and minimal admin pages, used by tests and the demo. |
| `vicikit/dashboard/` | The web dashboard (Flask + server-rendered HTML). It only calls `VicidialBackend` methods and `JobRunner`, so it works on either backend. |

### Operations

| Area | Operation | API (function used) | Selenium (admin UI) |
|---|---|---|---|
| System | `version()` | `version` | footer of `admin.php` |
| Leads | `add_lead(lead, duplicate_check=, dnc_check=, add_to_hopper=, custom_fields=)` | `add_lead` | lead add page (dup check is emulated by searching first) |
| | `update_lead(id, fields)` / `delete_lead(id)` | `update_lead` (`delete_lead=Y`) | `admin_modify_lead.php` update; delete is **NotSupported** (stock UI has none) |
| | `get_lead(id)` | `lead_all_info` | `admin_modify_lead.php` |
| | `search_leads([phones])` / `find_lead_ids(phone)` | `lead_search` | `admin_search_lead.php` |
| | `upload_leads(leads, list_id=, duplicate_check=)` | per-row `add_lead` | per-row add (a list-loader fast path is stubbed in the profile) |
| Lists | `add_list`, `update_list`, `set_list_active`, `reset_list` | `add_list`, `update_list` (`reset_list=Y`) | `ADD=111` / `ADD=311` |
| | `delete_list(id, delete_leads=True)` | `update_list` (`delete_list=Y`, `delete_leads=Y`) | NotSupported |
| | `list_info(id)` with counts | `list_info` (`leads_counts`, `dialable_count`) | `ADD=311` status summary (total / NEW) |
| Campaigns | `campaigns()`, `get_campaign(id)` | `campaigns_list` | `ADD=10` then `ADD=31` |
| | `update_campaign(id, **fields)`, `set_dial_level`, `set_campaign_active`, `reset_hopper` | `update_campaign` | `ADD=31` form |
| | `hopper(id)`, `hopper_count(id)` | `hopper_list` | `AST_VICIDIAL_hopperlist.php` |
| Agents | `logged_in_agents([campaigns])`, `agent_status(user)` | `logged_in_agents`, `agent_status` | `realtime_report.php` ASCII grid (also gives time in status) |
| | `pause_agent`, `resume_agent`, `set_pause_code`, `dispo_agent`, `hangup_agent`, `external_dial` | Agent API `external_pause`, `pause_code`, `external_status`, `external_hangup`, `external_dial` | **NotSupported** (these are actions in the agent's own session) |
| | `logout_agent(user)` | Agent API `logout` | `user_status.php` "EMERGENCY LOG AGENT OUT" (needs Change Agent Campaign) |
| Calls | `recordings(lead_id= / agent_user=+date=)` | `recording_lookup` | recordings table on the lead page (`lead_id` only) |
| | `download_recording(rec, dir)` | file URL from lookup | file URL from lead page |
| | `call_log(phone)` | `phone_number_log` | call table on each matching lead page |
| DNC | `add_dnc(phone, campaign_or_SYSTEM_INTERNAL)`, `delete_dnc` | `add_dnc_phone`, `delete_dnc_phone` | `ADD=121` form (`add_dnc_bulk` sends many numbers in one submit) |

When a backend can't do something it raises `NotSupported` instead of guessing. API errors raise `ApiError` with `.function`, `.message` and `.details`, parsed from VICIdial's `ERROR: fn MESSAGE - a|b|c` lines (live servers also use `ERROR: fn MESSAGE: a|b|c`; both are handled). Writes count as OK unless an `ERROR` line is present, because some live replies are NOTICE-only. Selenium failures raise `UiError` with `.artifacts`: the paths of the screenshot and HTML dump.

### Built-in automations (job runner)

| type | What it does |
|---|---|
| `hopper_watchdog` | Alerts when the hopper falls below N and can optionally reset it. Escalates after 3 low readings in a row, because an empty hopper usually means the lists are exhausted or filtered out. |
| `dial_level_balancer` | Example rule: nudges `auto_dial_level` up or down within min/max limits, based on the share of agents sitting idle. It's a starting point, not a replacement for adaptive dial methods or a client's drop-rate policy. Disabled in the example config. |
| `list_rotation` | Keeps one list active from an ordered set and rotates to the next when its dialable (or NEW) count drops below a floor. |
| `pause_monitor` | Flags agents paused too long or with disallowed pause codes. It can report, resume (API only) or log them out. |
| `dnc_sync` | Pushes numbers from a CSV into a DNC list and remembers what it has already sent. |
| `lead_drop_folder` | Imports every CSV in a folder into a list, with a duplicate check, then archives the file. |
| `recording_export` | QA starter: downloads new recordings for agents or leads into `dest/<date>/` and keeps a `manifest.csv`. `examples/custom_job.py` shows how to hook transcription onto it. |

Every side effect goes through `ctx.act(...)`, so `--dry-run` prints what would change without touching the dialer. Jobs can be limited to hours and days (`hours: "08:00-21:00"`, `days: mon-sat`).

---

## Quickstart

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[selenium,dashboard,test]"   # selenium only for the web backend, dashboard for the web app

# 1. See it work with no live system (mock server; API, then headless Chrome, then jobs)
python examples/demo_mock.py           # add --show to watch the browser, --no-web to skip it

# 2. Run the tests (needs the test extra)
pytest -q                              # Selenium tests auto-skip if Chrome/Chromium isn't installed

# 1b. The web dashboard on the mock (see "Web dashboard")
vici dashboard --demo

# 2b. Against a live (lab) VICIdial -- opt-in, localhost only by default
VICI_LIVE=1 VICI_LIVE_CREDENTIALS=/workspace/vicidial-lab/credentials.env pytest -m live -v

# 3. Point it at a client
cp config/example-client.yaml config/acme.yaml      # edit base_url, backend, defaults
export VICI_CONFIG=config/acme.yaml VICI_EXAMPLE_USER=apiuser VICI_EXAMPLE_PASS='...'
vici info
vici campaign list
vici campaign set-dial-level TESTCAMP 2.5
vici leads add 7275551212 --list 101 --first Bob --last Smith --dup DUPCAMP
vici leads upload leads.csv --list 101 --dup DUPCAMP --dry-run
vici agents list --campaign TESTCAMP
vici agents pause 1000 --code BREAK
vici dnc add 7275551212 --campaign SYSTEM_INTERNAL
vici recordings --agent 1000 --date 2026-11-28
vici jobs list
vici jobs run hopper-watch --dry-run     # one job, once (cron-friendly)
vici jobs start                          # foreground scheduler loop
vici -b selenium web check --campaign TESTCAMP --list 101 --lead 1   # read-only selector smoke test
```

Add `--json` to any command for machine-readable output, and `-v` / `-vv` for more logging. Passwords are masked in vicikit's own logs.

As a library:

```python
from vicikit import connect, Lead
with connect("config/acme.yaml") as vici:          # backend chosen by the YAML
    if vici.hopper_count("TESTCAMP") < 50:
        vici.reset_hopper("TESTCAMP")
    vici.add_lead(Lead(phone_number="7275551212", list_id="101", first_name="Bob"), duplicate_check="DUPCAMP")
```

To try the CLI against the mock: run `python -m vicikit.mock.server --port 8099`, then `export VICI_MOCK_USER=6666 VICI_MOCK_PASS=1234` and `vici -c config/mock.yaml campaign list`. Add `--no-api` to the server command to simulate an install with the API disabled, and use `-b selenium` or `backend: auto`.

### Running on a schedule
Use either `vici jobs start` under systemd or supervisor, or one cron line per job: `*/5 17-19 * * 1-5 vici -c config/acme.yaml jobs run hopper-watch` (every 5 min, Mon-Fri 5-8 PM). Each run appends to `state/<client>/history.jsonl`.

---

## Web dashboard (v0.3)

A local web app for demos **and** day-to-day use by an ops team. Flask, server-rendered HTML, one small JS file (auto-refresh only), no CDN or external assets. It sits on top of the same `VicidialBackend` + `JobRunner` as the CLI (no duplicated dialer logic), so it works with `api`, `selenium` or `auto`.

| Page | What it does |
|---|---|
| **Live** (`/`) | Campaign status, dial method and level, hopper count, active lists with lead/new/dialable counts, logged-in agents and their states, recent job runs. Refreshes every `refresh_seconds` (default 10). |
| **Settings** (`/settings`) | Edit per campaign: active, dial method, dial level, hopper level, list order. Activate or deactivate lists. |
| **Strategy** *beta* (`/strategy`) | Pick a dial-speed preset per campaign (conservative 1.0 / normal 2.0 / aggressive 3.0, RATIO, configurable) or a custom method + level, and tick which lists are active. The whole batch is previewed and applied together. |
| **Jobs** (`/jobs`) | Every configured job with its window (for example Mon-Fri 17:00-20:00 America/New_York), whether it is inside it now, enabled and dry-run state. Enable/disable, switch dry-run, run once now (dry-run or live), and the run history. |
| **Audit** (`/audit`) | Every login, change, refused change and job action: who, role, IP, what, before, requested, value read back from the dialer afterwards, result and time. |

Screenshots (regenerate with `python scripts/screenshots.py`): `docs/screenshots/` (login, desktop and mobile dashboard, settings, the confirmation diff, applied result, strategy, a guardrail refusal, jobs, audit, plus `13-dashboard-live-lab.png` from the real lab).

### Run it

```bash
pip install -e ".[dashboard,selenium]"

# Demo: bundled mock dialer + synthetic data, no live system needed
vici dashboard --demo                     # http://127.0.0.1:8090 ; prints demo-admin / demo-viewer passwords
#   (set VICI_DASH_DEMO_ADMIN_PASS / VICI_DASH_DEMO_VIEWER_PASS to choose them)

# Against a client (or the lab): add a `dashboard:` section to the client YAML (see config/example-client.yaml)
export VICI_CONFIG=config/acme.yaml VICI_EXAMPLE_USER=apiuser VICI_EXAMPLE_PASS='...'
export VICI_DASH_SECRET="$(python -c 'import secrets;print(secrets.token_urlsafe(48))')"
export VICI_DASH_OPS_ADMIN_PASS="$(vici hash-password)"   # a werkzeug hash, or a plain value
export VICI_DASH_FLOOR_PASS='...'
vici dashboard                            # or: vici -b selenium dashboard / --port 8091

# The lab:
set -a; . /workspace/vicidial-lab/credentials.env; set +a
VICI_DASH_ADMIN_PASS=... VICI_DASH_VIEWER_PASS=... vici -c config/lab.yaml dashboard
```

The scheduler still runs as its own process (`vici jobs start`). The dashboard and the scheduler share `state_dir`: dashboard toggles go to `state_dir/job_overrides.json`, which a running scheduler re-reads every tick, and both write to the same `history.jsonl`. The YAML is never edited.

### Safety model

- **Login required on every page.** Users, roles and the env var holding each password are listed under `dashboard.users`. Passwords come only from env vars (plain or a `vici hash-password` hash, compared in constant time). Five failed logins per IP+user in 5 minutes lock that pair for 5 minutes. If no configured user has a password set, the dashboard refuses to start.
- **Two roles.** `viewer` sees everything and changes nothing (POSTs return 403). `admin` can make changes.
- **Every change is a plan.** A form submit builds a server-side plan with only the fields that really differ, checks it against the guardrails, and shows a before/after diff. Nothing is sent until the admin ticks the confirmation box and applies it. Plans belong to the user who created them and expire after 15 minutes. Job toggles and run-now go through the same path.
- **Guardrails** in YAML (`dashboard.guardrails`), enforced server-side at preview **and** again at apply, so a forged or replayed POST can't skip them: min/max dial level (default 0-3.0), allowed dial methods and list orders, hopper level range, do-not-touch campaigns and lists (no change of any kind, including lists belonging to a protected campaign), max changes per batch, and "an active campaign keeps at least one active list". Refused attempts are audited.
- **Stale check.** At apply time the current values are re-read. If anything in the plan changed on the dialer since the preview, nothing is applied.
- **Audit log** at `state_dir/audit.jsonl` (append-only JSON lines, UTC timestamps; shown in the configured timezone). Passwords are never written.
- **Web hardening:** CSRF token on every POST, session cookie HttpOnly + SameSite=Strict, `VICI_DASH_SECRET` signs sessions (random per start if unset), CSP `script-src 'self'` with no inline script or style, `X-Frame-Options: DENY`, `no-store` caching, 256 KB request limit, safe `next` redirects.
- **Binds 127.0.0.1 by default.** Any non-loopback `--host` is refused unless `dashboard.allow_remote: true`. For an ops team, put it behind a TLS reverse proxy or VPN. It does not do TLS itself.
- Backend calls are serialized (the Selenium backend drives one browser), and live reads are cached for `cache_seconds` (default 5).

### Limits to know

- VICIdial's API has **no "list all lists" function**. With the API backend the dashboard shows `dashboard.lists` plus lists named in `defaults`/job params. With the Selenium backend and no `lists:` configured, it discovers lists from the admin lists index (`ADD=100`).
- The API's `campaigns_list` doesn't return `hopper_level`, so it shows as "—" with the API backend (leave it blank to keep it unchanged). The Selenium backend reads it.
- Agent "time in status" isn't exposed by `logged_in_agents`, so it isn't shown.

---

## v0.4: analytics, balancer v2, users/teams, logins, MCP

v0.4 adds one admin core (`vicikit/core`, `AdminService`). The web console, the CLI, the job runner and the MCP server all call it, so they share the same RBAC scope, guardrails, preview then confirm flow and audit log (`state/.../audit.jsonl`, which records the actor, its kind (web/cli/job/mcp) and the VICIdial login used).

![report builder](docs/screenshots/18-report-builder.png)

### Analytics dashboard at a glance

One command, from the repo root, with [uv](https://docs.astral.sh/uv/) (mock dialer and synthetic data, nothing real):

```bash
uvx --python 3.12 --from ".[dashboard]" vici dashboard --demo   # http://127.0.0.1:8090 ; prints the logins
```

The first start builds the synthetic history and trains the model, so give it a moment. Use Python 3.12 or newer for the demo (the data generator needs it).

| Report builder | Trends (list) | Trends (agent) |
|---|---|---|
| ![reports](docs/screenshots/analytics/reports-desktop.png) | ![list trend](docs/screenshots/analytics/trends-list-desktop.png) | ![agent trend](docs/screenshots/analytics/trends-agent-desktop.png) |

| Heatmap | Leaderboard | Balancer: why, how sure, predicted vs actual |
|---|---|---|
| ![heatmap](docs/screenshots/analytics/heatmap-desktop.png) | ![leaderboard](docs/screenshots/analytics/leaderboard-desktop.png) | ![balancer](docs/screenshots/analytics/balancer-desktop.png) |

Phone-width captures sit next to these (`docs/screenshots/analytics/*-phone.png`). Regenerate all of them with `uv run --no-project python scripts/screenshots_analytics.py` (needs Chrome and the `test` extra).

- **Over time.** Lists and campaigns: Trends (pick a list, or a campaign in the header switcher) and the report builder by week or month. Agents: Trends with an agent selected (conversion, sales per hour, utilization, volume).
- **The balancer's model is statistical, not machine-learned in the neural-network or gradient-boosting sense.** It is smoothed historical rates (hierarchical empirical Bayes) with recency weighting; the only tuning is a small grid search over the half-life and prior strength.
- **What it shows.** Each recommendation breaks the estimate into list average × hour × weekday × day-of-month, with an approximate 80% range and the number of dials behind it. "Predicted vs actual" comes from the backtest (each week predicted from earlier data only). Its two tuning settings were picked on recent data, so it is slightly optimistic. It is not a log of what was recommended or applied, and the figures here are from synthetic history.

### Analytics (hourly collector + store)
- **Sources.** `analytics.source: db` reads VICIdial's reporting tables (`vicidial_log`, `vicidial_closer_log`, `vicidial_agent_log`, `vicidial_list`, `vicidial_carrier_log`, `vicidial_statuses`/`vicidial_campaign_statuses`, DNC tables) through a **read-only** MySQL user. It refuses accounts that have write grants and sets the session to `READ ONLY`. `api` is the fallback (`call_status_stats` / `agent_stats_export`), and `synthetic` is for demos.
- **Store.** SQLite (WAL) goes raw calls/agent events, then `list_hourly`/`agent_hourly`, then `*_daily`. Months past retention are archived to Parquet (`parquet/<table>/month=YYYY-MM/`). Every pull re-reads a lookback window and upserts, so collection and `backfill` are idempotent.
- **Metrics.** Lists: dials, contacts, contact %, AM %, drop % (drops / (contacts + drops), the regulators' denominator), sales, appointments, transfers, closed transfers, per-100-dials and per-contact rates, dials/hour, dialable leads left, penetration. Agents and teams: calls, talk/wait/pause/dispo, conversions, conversion %, utilization, wait per call.
- **Statuses.** These come from VICIdial's own `sale`/`human_answered`/`answering_machine` flags by default. You can override them with `sale_statuses`, `appointment_statuses`, `transfer_statuses`, `human_statuses` and `am_statuses`.

```bash
vici -c client.yaml analytics collect                     # what the hourly job runs
vici -c client.yaml analytics backfill --since 2026-06-01 # idempotent
vici -c client.yaml analytics slice dow --days 90
vici -c client.yaml analytics heatmap --rows list --cols hour --out heat.csv
vici -c client.yaml report run --by list_type,hour --metrics dials,contact_rate,appt_per_dial,drop_rate --compare previous --out r.parquet
vici -c client.yaml analytics synth --days 180            # synthetic history for evaluation (never into a client DB)
```

Dashboard pages (same login, campaign switcher in the header) are **Report builder** (any dimensions × metrics, compare to the previous period or prior year, click to drill down, private/shared saved views, CSV/Parquet export), **List performance**, **Agent performance**, **Heatmaps** and **Trends** (rolling over the last 7/28 days with data, weekly and monthly averages). The dimensions are campaign, list, list type (explicit map or regex on list name), agent, team, hour, weekday, day of month, day, week and month.

### Balancer v2 + pacing (beta / preview)
> **Beta.** Balancer v2 is a preview feature. Treat every recommendation as advice: use the preview then confirm flow (or a dry-run job), watch the first applied changes, and do not leave it unattended on a live floor until it has been validated against your own history.

- **Model.** A hierarchical empirical-Bayes rate model: campaign, then list, then list × hour, then list × hour × weekday, with a day-of-month lift and recency weighting. It is tuned and versioned in `state/.../models/`. Every factor is human-readable, so each recommendation explains itself, for example: "0.56 appts/100 dials expected (contact 3.9% × 14.3% appts/contact) = list avg 0.75 × 0.74 at 15:00 × 1.00 on Sun".
- **Objective.** Defaults to `appointment`. Can be set to `sale`, `contact`, `transfer`, `transfer_sale` (transfer then closer sale, credited back to the originating list) or a weighted `value`, and can be set per campaign.
- **Weekly retrain.** The job (`model_retrain`) trains, runs a rolling 6-week backtest against a naive baseline (trailing list average), and promotes the new version only if it beats naive.

| Synthetic backtest (180 days, 6 weekly folds) | model MAE (pp) | naive MAE (pp) | MAE better | top-pick hit, model / naive |
|---|---|---|---|---|
| contact | 0.939 | 1.638 | 42.7% | 83.2% / 73.4% |
| sale | 0.304 | 0.347 | 12.4% | 85.2% / 83.4% |
| appointment | 0.393 | 0.486 | 19.2% | 90.6% / 86.1% |
| transfer | 0.274 | 0.297 | 7.9% | 85.4% / 84.2% |
| transfer→sale | 0.159 | 0.164 | 2.6% | 83.4% / 82.5% |

- **Pacing** (`analytics/pacing.py`). The **3% drop ceiling is hard**. The dial level steps down inside a 0.5-point buffer, and it reads two figures, the 30-day (regulatory) rate and a rolling recent-hours estimate. A spike in the rolling window steps the level down even when the 30-day average is fine; while the 30-day figure sits in the buffer but the rolling one is under target, the level holds. It never rises while either figure is in or over the buffer, and a richer list mix never undoes a step down. The rolling estimate needs `min_answered` answered calls (default 100): lower it on small floors, or the estimate is rarely used. The target agent wait is about 10 s (tolerance 3 s), and increases are capped per decision (a drop-driven step down is not). For `ADAPT_*` dial methods, pacing sets `adaptive_dropped_percentage`/`adaptive_maximum_level` instead, and the guardrails refuse values above the ceiling.
- **Applying.** Recommendations are list activation and dial level. They go through the same preview, confirm and audit flow (`/balancer`, `vici balancer recommend|apply`, MCP `propose_balancer`), or a `balancer_v2` job in dry-run.

### Campaign profiles, logins, users and teams
- **`campaigns:`** sets per-campaign objective, balancer settings, guardrails (stricter only for the drop ceiling) and login. `vici profiles` and MCP `campaign_profiles` show the effective rules.
- **`logins:`** gives per-campaign, per-user-group and per-server VICIdial logins, with credentials from env vars or `secrets_file`. Each operation is routed to the login covering its campaign. Each login has its own API client and an isolated Selenium profile. Refusals name the login and campaign (`LoginPermissionError`).
- **Users** (`/users`, `vici users …`, MCP): list/search, add one or bulk CSV, edit, copy from template, reset password (the temporary password is shown once and never logged), deactivate (preferred) or delete (typed `DELETE n` confirmation). The last active admin and the `protected_users` cannot be removed.
- **Teams = user groups** (`/teams`, `vici groups …`): create/edit, allowed campaigns, move users, and rollups. Campaign-scoped admins only see and change their own campaigns and teams.

### Bulk DNC scrub
`vici dnc scrub leads.csv -b federal.txt -b internal.csv [--vicidial-dnc --campaign SALES]` writes `leads.clean.csv` and `leads.removed.csv` (with the reason: invalid / duplicate / dnc:<list>). Numbers are normalized (NANP, leading 1 stripped). In the benchmark (`scripts/bench_dnc.py`, 8 vCPU), 5,000,000 leads against 2,000,000 DNC numbers took **2.7 s with DuckDB** (about 1.8 M rows/s) and 19 s in pure Python, and both engines gave identical results. Compliance background is in [docs/INDUSTRY.md](docs/INDUSTRY.md).

### MCP server
The MCP tools mirror the core: about 13 read tools (live status, analytics, report, recommendations, users, teams, profiles, audit, …) and `propose_*` write tools. Clients are **read-only by default**. A write needs `mcp.allow_writes: true`, plus that client's `allow_writes: true` and `role: admin`. Even then, a `propose_*` call returns a preview and a one-time `confirm_token`, and nothing changes until `confirm_change(token)`. Guardrails (including the 3% ceiling) and scope are checked again at confirm. The audit actor is `mcp:<client>`.

```bash
# stdio (Claude Desktop, Cursor): the process acts as mcp.stdio_client
vici -c client.yaml mcp --transport stdio
# streamable HTTP on localhost with bearer tokens (one per mcp.clients entry, from token_env)
export EX_MCP_ANALYST_TOKEN=$(python -c 'import secrets;print(secrets.token_urlsafe(32))')
vici -c client.yaml mcp --transport http --port 8765        # -> http://127.0.0.1:8765/mcp
```

**Claude Desktop** (`claude_desktop_config.json`) and **Cursor** (`~/.cursor/mcp.json`) use the same stdio entry:
```json
{"mcpServers": {"vicikit": {"command": "/path/to/.venv/bin/python",
  "args": ["-m", "vicikit", "-c", "/path/to/client.yaml", "mcp", "--transport", "stdio"],
  "env": {}}}}
```
(Credentials are read from the config's `secrets_file` or from env vars you add to `env`, never from the YAML.) Cursor can also use HTTP: `{"mcpServers": {"vicikit": {"url": "http://127.0.0.1:8765/mcp", "headers": {"Authorization": "Bearer <token>"}}}}`.

**Other MCP clients over HTTP**: add a custom MCP connector with URL `http://127.0.0.1:8765/mcp` and header `Authorization: Bearer <token>`, run on the same machine (the server binds to localhost only). Use a `viewer` client unless you want it to propose changes.

### Tests
- Mock suite: `python -m pytest` with the `test` extra installed; no live system needed. Live-lab tests are opt-in, Selenium tests skip when Chrome is not found, and the real-speech-model tests skip without the models. It covers the store, collectors, model, backtest, pacing, report builder, DNC, core, profiles, dashboard, CLI and MCP.
- Live lab: `VICI_LIVE=1 VICI_LIVE_CREDENTIALS=… pytest -m live`. This runs the DB and API collectors against the simulator's tables, multi-login routing with campaign-restricted users and groups, user/team management, and MCP over HTTP in a subprocess.

## Adapting it

### A new client or VICIdial version (Selenium)
1. Run `vici -b selenium web check --campaign X --list Y --lead Z` against the server. It opens each configured page, without changing anything, and reports `ok`, `missing fields: ...` or an error.
2. Copy `examples/custom_profile.yaml`, set `extends: default`, and override only the URLs or selectors that differ. Selector syntax is `css:`, `xpath:`, `name:`, `id:` or `link:` (partial link text).
3. Point the client YAML at it with `selenium: {profile: path/to/profile.yaml}`. Small tweaks can go inline under `selenium.overrides`.
4. Failures save a screenshot and HTML under `artifacts_dir`, so you can see exactly which page or selector broke.

Forms are submitted inside the `<form>` that owns the edited field, because VICIdial pages often carry several forms. Every navigating click waits for the old page to go stale, so a result is never read from the previous page. Read operations are retried with backoff; adds and deletes are not, so a half-finished attempt is never repeated.

### Adding an operation
1. Add an abstract method to `VicidialBackend`, or a concrete one built from existing operations if every backend can share it.
2. In `ApiBackend`, call `self.non_agent("function", ...)` or `self.agent("function", user, ...)` and map the result to a model.
3. In `SeleniumBackend`, add a page section to the profile YAML and a small page object in `web/pages.py`, or raise `NotSupported` with a hint.
4. Add a mock route in `vicikit/mock/server.py` and a test for each backend. `tests/test_parity.py` shows how to run one script against both backends.

### Adding a backend
Subclass `VicidialBackend` and implement the abstract methods, for example a direct MySQL backend for read-only reporting, or an agent-screen (`vicidial.php`) Selenium backend for pause and dispo actions. Then add it to `config.make_backend`. The CLI, jobs and scripts work with it unchanged.

### Custom jobs
Decorate a function with `@job("name")` (see `examples/custom_job.py`), import it before building the runner, and refer to `type: name` in YAML.

---

## What's verified vs. best-guess

**Verified against a real VICIdial (local lab, 2026-11-29):** VICIdial svn trunk snapshot 2026-11-29 (admin `VERSION 2.14-969a`, `BUILD 261102-0125`, DB schema 1748; Non-Agent API `2.14-212`, build `261101-1200`), PHP 8.4, MariaDB 11.8, Apache, all bound to 127.0.0.1. `tests/test_live_lab.py` (15 tests) and `tests/test_live_dashboard.py` (3 tests: every page rendered on the API backend, a LABCAMP dial-level change applied through preview/confirm/audit and restored, and the dashboard on the Selenium backend with lists discovered from the UI) pass against it, run repeatedly:
- **ApiBackend:** version, campaigns, campaign updates and validation errors, add/update/delete list, list_info with counts, add_lead (with duplicate check and add-to-hopper), lead search, lead_all_info, update/delete lead, hopper list, reset hopper, DNC add/duplicate/delete, logged_in_agents, agent_status, and Agent API `external_pause`, `pause_code`, `logout` and `external_status`.
- **SeleniumBackend** (default profile, every page marked `VERIFIED` in `default.yaml`): login by basic-auth header, version footer, campaign list and read (including dial statuses), campaign update, list add (including duplicate rejection), list modify, list counts, lead add, read, update and search, not-found detection, DNC add/delete, the hopper report, the real-time agent grid, and emergency agent logout. Results are cross-checked against the API in the same test (parity).
- **Fixes the live server forced** (none were visible against the docs-based mock):
  - Error details are often separated by `: ` rather than ` - ` (for example `ERROR: list_info LIST DOES NOT EXIST: |apiuser|9999`).
  - Some writes answer with NOTICE lines only, such as `update_campaign` reset_hopper and `update_list` reset/delete. These are now treated as success.
  - `add_lead` SUCCESS fields come back as `phone|list_id|lead_id|gmt|user`, not the documented `phone|user|list_id|lead_id|gmt`.
  - `agent_status` returns `callerid` rather than `call_id`.
  - VICIdial strips non-digits from `lead_id`, so `-6` silently hits lead 6. The framework now refuses non-numeric lead IDs.
  - In the UI, the campaign page has an `ADD` dial-status submit before the real `SUBMIT`. An unknown campaign renders an empty form instead of an error.
  - The new-lead form is `admin_modify_lead.php` with no parameters. **Never GET `?lead_id=NEW`**, because on this build that inserts an empty lead.
  - The lead form names `vendor_lead_code` as `vendor_id` and `security_phrase` as `security`, and has a hidden duplicate `list_id`. There is no per-lead delete in the UI, so `delete_lead` raises `NotSupported` in Selenium mode.
  - Lead search has one form with a SUBMIT per row. The hopper and real-time screens are ASCII `| ... |` tables, not HTML tables.
  - Emergency logout is a form button that is shown only when the admin user has *Change Agent Campaign*.
  - The success texts are `CAMPAIGN MODIFIED`, `LIST ADDED`, `LIST MODIFIED`, `information modified`, `Lead has been added: N` and `DNC ADDED`.

**Mock suite:** runs with no live system. The live lab tests (`-m live`) last gave 28 passed, 1 skipped against the localhost lab, with Selenium 4.x and headless Chrome. The mock emits the formats seen on that lab server.
- It checks the mechanics: CDP basic auth, AJAX waits, form scoping with decoy buttons, server-side rejection detection with screenshot and HTML artifacts, broken-selector overrides, bad passwords, the parity script, config secret refusal, `auto` fallback, the CLI, CSV import, jobs and recording download.

**Not verifiable in the lab (no Asterisk telephony server installed):**
- Real calls, so recordings, call logs, `recording_lookup` with data, `phone_number_log` rows, and the lead-page call and recording tables. Those column maps remain `UNVERIFIED` in the profile.
- Real agent sessions. The lab inserts synthetic `vicidial_live_agents` rows, so status, real-time grid, emergency logout and Agent API *acceptance* are verified. But the effect of pause, resume and dispo needs a live agent screen. The Agent API only queues the command (for example `external_pause='PAUSE!<epoch>'`), and the agent's browser applies it.
- The hopper filling on its own, which needs the VDhopper cron (leads were placed with `add_to_hopper`). Also predictive dialing and dial-level effects.
- The list loader (disabled by default).

**Still best-guess on a client install:**
- Other VICIdial versions or skins: run `vici web check` first.
- Per-client API user permissions. The API user needs "Agent API Access" plus the per-function rights.
- `method: POST` for the API (the default; set `api.method: GET` if an install refuses it).
- Recording URLs.

## Live lab tests
`tests/test_live_lab.py` is marked `live` and skipped unless `VICI_LIVE=1`.
- It writes (lists, leads, DNC, campaign settings), so it refuses non-localhost URLs unless `VICI_LIVE_ALLOW_REMOTE=1`.
- It uses only fictional 312-555-01xx numbers and cleans up its lists.
- Credentials come from env vars or `VICI_LIVE_CREDENTIALS=<env file>`.
- Optional settings:
  - `VICI_LIVE_SEED_AGENTS` is a command that creates synthetic live agents.
  - `VICI_LIVE_LOGOUT_AGENT` allows the emergency-logout test.

The lab build (setup script, notes, synthetic-data seeding) is in `lab/` (see `lab/README.md`). The paths shown as `/workspace/...` are the defaults used during development; set `VICI_LAB_HOME` or the matching environment variable to use your own. `config/lab.yaml` is a ready client config for it.

## Known gaps / next steps
- No agent-screen automation (`vicidial.php`), so pause, resume and dispo in Selenium mode raise `NotSupported`. This would be the next backend if a client needs it without the API. A lab with Asterisk would be needed to validate it, along with calls and recordings.
- No multi-step Selenium list-loader flow yet. Bulk uploads in Selenium mode add leads one at a time.
- Not yet wrapped (reachable through `non_agent()` / `agent()`): phones, DIDs, `agent_stats_export`, `call_dispo_report`, `hopper_bulk_insert`, `batch_update_lead`, callbacks info and the in-group functions.
- Alerting goes to logs or history only. Plug a webhook, email or Slack call into `JobRunner(alert_hook=...)`.
- v0.4 pacing enforces the 3% drop ceiling and agent-wait target, but it is not a replacement for VICIdial's own adaptive pacing. Validate it on a real floor in dry-run before you let a job apply it.
- The balancer has only been evaluated on synthetic history and the lab simulator. It needs a backtest on real client history.

## References
- VICIdial Non-Agent API: https://vicidial.org/docs/NON-AGENT_API.txt (parser and mock written against the 2026-11-02 revision)
- VICIdial Agent API: https://vicidial.org/docs/AGENT_API.txt (2025-08-30 revision)


## Modules (v0.5)

One admin core, many modules on a shared call-event bus (`vicikit.event/1`), one dashboard, one MCP server and one `vici` CLI. Enable
modules under `modules:` in the client YAML. Design and contracts: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Module | What it does | Docs | Screenshot |
|---|---|---|---|
| `compliance` | Pre-dial gate (DNC, consent/revocation, calling windows, 3% abandon guard, recording consent), hash-chained audit ledger, list scrub, audit packs, VICIdial preflight | [docs/COMPLIANCE.md](docs/COMPLIANCE.md) | ![compliance](docs/screenshots/c01-overview.png) |
| `crm` | Leads, contacts, accounts, timelines built from call events, pipelines, callbacks, screen-pop, click-to-dial (compliance-gated) | [docs/CRM.md](docs/CRM.md) | ![crm](docs/screenshots/crm-01-overview.png) |
| `industries` | 14 industry presets (dialer settings, lead-handling cadence, dispositions, QA form, CRM stages) with synthetic lead generators; loadable into the simulator and lab by slot | [docs/industries/INDUSTRY_PRESETS.md](docs/industries/INDUSTRY_PRESETS.md) | ![presets](docs/screenshots/industries-01-presets.png) |
| `inbound` | Asterisk/FreePBX-style inbound lab: IVR, queues, callbacks, wallboard; publishes `call.*` and `call.recording.ready` | [lab/inbound/README.md](lab/inbound/README.md) | ![wallboard](docs/screenshots/inbound/01-wallboard.png) |
| `speechqa` | Local transcription, diarization, QA scorecard, compliance phrase flags, coaching queue; consumes `call.recording.ready` | [docs/SPEECHQA.md](docs/SPEECHQA.md) | ![speechqa](docs/screenshots/speechqa-01-overview.png) |

![integrated dashboard](docs/screenshots/integrated-01-modules.png)

`config/integrated-demo.yaml` turns all five on against the mock dialer. Hand-offs: industries load into the simulator/lab by slot; CRM click-to-dial goes through a dialer adapter that re-checks the compliance pre-dial gate; inbound `call.recording.ready` feeds speech QA. Everything runs on synthetic data on localhost; no real phone network is involved. Install extras: `pip install -e '.[test]'`
(includes numpy for speech QA); `.[speechqa-models]` adds the optional local faster-whisper and Piper models.


## Speech analytics & QA coaching module (`speechqa`)

Local faster-whisper transcription, diarization, a configurable QA scorecard, compliance phrase detection, sentiment and
talk-ratio, and a coaching queue with before/after impact, all on synthetic Piper-TTS calls. See
[docs/SPEECHQA.md](docs/SPEECHQA.md), `config/speechqa-demo.yaml`, and the screenshots `docs/screenshots/speechqa-*.png`.
