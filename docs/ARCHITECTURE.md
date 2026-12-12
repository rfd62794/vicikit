# vicikit platform architecture: one admin system, many modules

**Status:** v1 of the module interface and call-event schema (2026-11-29), **integrated in v0.5 (2026-12-02)**: all five
modules (compliance, crm, industries, inbound, speechqa) run on this contract in one build (see [§9](#9-v05-integrated-build)).
Changes to this contract are **additive only**; anything breaking needs a new schema version and a note here.

## 1. Shape

```
                 ┌──────────────────────── vicikit core (this repo) ─────────────────────────┐
  web (Flask) ───┤ dashboard app: login, roles (viewer/admin), CSRF, audit, top nav          │
  MCP (one) ─────┤ mcp_server: core tools + platform_* + every module's <module>_<tool>      │
  CLI `vici` ────┤ core commands + `vici modules|events` + `vici <module> ...`               │
                 │ platform/: PlatformContext · EventBus (events.sqlite) · gates ·           │
                 │            Warehouse (Parquet + DuckDB) · ModuleRegistry                   │
                 └───────┬──────────────┬──────────────┬──────────────┬──────────────┬──────┘
                    dialer (core)    inbound        compliance      qa (speech)      crm
                    VICIdial         FreePBX /      predial +       transcribe +     SuiteCRM/EspoCRM,
                    API+Selenium     Asterisk 22    preroute gates  score calls      screen-pop, c2d
                         │                │              ▲               ▲              ▲
                         └──── publish call.* events ────┴─── consume ───┴──────────────┘
```

* **Dialer** = the existing vicikit core (VICIdial backends, AdminService, analytics, balancer). It is not
  repackaged as a plugin; it publishes events through the same bus when a module needs them.
* **Modules** live in `vicikit/modules/<name>/` (or any installed package with a `vicikit.modules` entry point)
  and are enabled per client YAML. They never edit core files; the core only knows the manifest.
* **Shared sim / fake PSTN:** the VICIdial lab's loopback carrier pattern (`/workspace/vicidial-lab`), reused by
  the inbound lab (`/workspace/inbound-ivr-lab`) on its own ports. Nothing reaches a real phone network.

## 2. Enabling modules (client YAML)

```yaml
platform:
  state_dir: state/lab/platform     # default: <defaults.state_dir>/platform
  timezone: America/New_York
modules:                            # listing a module enables it; its block is its config
  inbound:  {ami_port: 5039, ari_port: 18089, tenants: [clinic, utility]}
  compliance: {}
  qa: {enabled: false}              # listed but off
  crm: {path: my_pkg.crm:MODULE}    # explicit import ref (else vicikit.modules.<name> / entry point)
```
No `modules:` section → nothing changes for existing configs (back-compatible).

## 3. Module manifest (`vicikit.platform.manifest`)

```python
from vicikit.platform import ModuleManifest, NavItem, ToolSpec

MODULE = ModuleManifest(
    name="inbound", title="Inbound", version="0.1.0", kind="inbound",   # kinds: dialer inbound compliance qa crm integration other
    publishes=["call.*", "agent.state"], consumes=["compliance.decision"], gates=[], requires=[],
    nav=[NavItem("Wallboard", "wallboard"), NavItem("Settings", "settings", admin_only=True)],
    setup=setup,                 # setup(ctx): subscribe, register gates, open stores; put runtime in ctx.extensions[name]
    blueprint=blueprint,         # blueprint(ctx) -> flask.Blueprint named exactly "inbound"
    mcp_tools=tools,             # tools(ctx) -> [ToolSpec(name, fn(actor, **typed_kwargs), description, write=False)]
    cli=cli_group,               # cli() -> click.Group; inside commands use vicikit.platform.cli.platform_ctx()
    health=health,               # health(ctx) -> {"ok": bool, ...}
    default_config={...})        # merged under modules.<name> from YAML
```

Namespacing (enforced): blueprint `<name>` at `/m/<name>/…` · MCP tools `<name>_<tool>` · CLI `vici <name> …` ·
config `modules.<name>` · state `ctx.module_state(name)` · warehouse tables `<name>_*` · `ctx.extensions[name]`.

### Dashboard
* Blueprints are mounted by `ModuleRegistry.init_app`; **every module route requires the core login** (a
  `before_request` guard sets `g.user`/`g.role`). Use `vicikit.dashboard.auth.admin_required` for writes and
  include `{{ csrf_token() }}` in POST forms (core CSRF check applies to all POSTs). A page that must be public
  (e.g. a TV wallboard with its own token) lists the endpoint in `bp.public_endpoints`.
* Templates should `{% extends "base.html" %}` and fill `{% block body %}`; the module becomes a top-nav tab and
  its `nav` items the sub-nav. Template context adds `module_nav`, `module_active`, `platform`.
* Module templates: put them in `vicikit/modules/<name>/templates/<name>/…` and create the blueprint with
  `template_folder="templates"` so names never collide.

### MCP
* One server. Core tools + `platform_modules` + `platform_events` + module tools.
* `ToolSpec.fn(actor, **kwargs)`: the first parameter is the caller's `core.Actor` (role, campaign/team scope).
  Annotate kwargs; the input schema is derived from them. Respect `actor.can_campaign()` for scoping.
* `write=True` tools get `gw._writer(client)` → refused unless `mcp.allow_writes` **and** the client is an admin with
  writes. Anything that changes a live system should be two-step (propose → preview + token → confirm) and write
  `ctx.audit`.

### CLI
`vici modules list|health|event-types`, `vici events tail [--type call.*] [--call <call_id>]`, and each module's group.

## 4. Shared call-event schema `vicikit.event/1` (`vicikit.platform.events`)

| field | meaning |
|---|---|
| `event_id` | uuid hex; publishing the same id twice is a no-op (idempotent backfills) |
| `schema` | `vicikit.event/1` |
| `type` | dotted, see table below |
| `source` | publishing module: `dialer`, `inbound`, `compliance`, `qa`, `crm`, `sim` |
| `call_id` | **globally unique** `"<system>:<native id>"`, e.g. `vicidial:M1291339280000000145`, `freepbx:1764450000.42`; required for `call.*` |
| `system` | `vicidial`, `freepbx`, `asterisk`, `sim`, … |
| `direction` | `inbound`, `outbound`, `internal`, `none` |
| `ts` | UTC epoch seconds (float). Display in `platform.timezone` |
| `tenant` | business line / client (e.g. `clinic`, `utility`, `acme`) |
| `campaign` | VICIdial campaign or inbound service |
| `queue` | inbound queue / VICIdial in-group |
| `agent` | agent id (VICIdial user or inbound agent extension) |
| `ani`, `dnis` | caller number / dialed number (DID). Synthetic 555-01xx only in labs |
| `contact_id` | `"<system>:<id>"`, e.g. `vicidial:lead:8`, `crm:contact:42` |
| `corr` | correlation id, e.g. the `compliance.decision` event that allowed this call |
| `data` | type-specific JSON (keys below) |
| `seq` | assigned by the durable log (ordering) |

| type | data keys (typical) | published by |
|---|---|---|
| `call.offered` | did, trunk | dialer, inbound |
| `call.ivr.enter` / `call.ivr.step` / `call.ivr.exit` | ivr, node, digit, next / outcome, path | inbound |
| `call.queued` | queue, position, skills | inbound, dialer (in-groups) |
| `call.callback.offered` / `.requested` / `.placed` | queue, est_wait, callback_number, attempt | inbound |
| `call.abandoned` | queue, wait | inbound, dialer (DROP) |
| `call.answered` | queue, agent, wait | inbound, dialer |
| `call.transferred` | from_agent, to, kind | both |
| `call.hold` | state | both |
| `call.ended` | wait, talk, hold, wrap, cause | both |
| `call.dispositioned` | disposition | both |
| `call.recording.ready` | uri (`file:///…`), format, seconds | both → **qa consumes** |
| `agent.state` | state, reason | both |
| `compliance.check` / `compliance.decision` | checks / allowed, reasons, ruleset, gate | compliance / bus |
| `compliance.consent`, `compliance.scrub` | event, seller, purpose, ledger_id / rows, clean, removed, by_reason | compliance |
| `qa.transcript.ready`, `qa.scored` | uri, words / form, score, flags | qa (module `speechqa`) |
| `qa.flag` | criterion, kind, severity, phrase, t, text | qa (module `speechqa`) — critical findings only |
| `crm.activity`, `crm.screenpop`, `crm.click_to_dial` | crm, activity_id / record, agent / phone, agent | crm |
| `platform.module.started`, `platform.audit` | version / action | platform |

New types are allowed (add a row here and in `TYPES`). Unknown `data` keys must be ignored by consumers.

## 5. Event bus and gates (`vicikit.platform.bus`)

* `ctx.bus.publish(Event(...))` → validated, appended to `events.sqlite` (WAL; many processes OK), then in-process
  subscribers (`fnmatch` patterns) run; a failing subscriber is logged and never breaks the publisher.
* Out-of-process consumers poll: `for e in ctx.bus.consume("qa-transcriber", types=["call.recording.ready"]): …`
  (durable per-consumer cursor). `ctx.bus.read(after_seq, types, call_id=…)` for ad-hoc reads.
* `publish_many(events)` for simulators/backfills (bulk insert, subscribers off by default).
* **Gates** = synchronous decisions before an action:
  `d = ctx.bus.gate("predial", {"phone":…, "campaign":…, "direction":"outbound", "tz":…})` → `Decision(allowed,
  reasons, by, data, corr)`. All registered handlers must allow; no handler → allowed (`no-gate`); a handler that
  raises → **denied** (fail closed). Every decision is published as `compliance.decision` for audit.
  Standard gate names: `predial` (outbound, before a lead is dialed / list loaded), `preroute` (inbound, before a
  call is queued/routed, e.g. consent or blocked-ANI checks), `prerecord` (before recording starts; two-party
  consent states), `export` (before data leaves the box). Compliance registers handlers in its `setup(ctx)`.

## 6. Shared analytics warehouse (`vicikit.platform.warehouse`)

* Parquet (zstd) under `<state>/warehouse/<table>/<partition k=v>/part-*.parquet`; DuckDB in-memory views per
  table for queries, so modules can join each other's facts without a shared writer lock.
* `ctx.warehouse.write("inbound_interval", rows, {"date": "2026-11-29"}, replace=True)` (idempotent rebuild) and
  `ctx.warehouse.query("SELECT … FROM inbound_interval JOIN qa_scores USING (call_id)")`.
* The dialer's existing hourly store (`analytics/store.py`, SQLite + Parquet archive) stays as is.
* Efficient storage convention: raw events in the bus log (short retention); per-call facts and 15/60-minute
  interval aggregates in the warehouse (long retention).

## 7. Rules for module authors

1. Don't edit core files unless the contract needs it; if you must, keep the change additive, run the full mock
   suite.
2. Synthetic data only; localhost only; credentials only from env / mode-600 `credentials.env`, never in YAML/git.
3. Use `ctx.audit.write(action=…, user=actor.label(), …)` for every change a module makes to a live system.
4. Tests: `tests/test_<module>_*.py`, marker = module name; must pass without the live lab (mock/sim backends).
5. Live labs pick unique ports. Taken: VICIdial lab web 8088, 18088, dashboard 8090, MCP 8765, SIP 5060, IAX 4569,
   AMI 5038, FastAGI 4577, MariaDB 3306. Inbound lab: see `/workspace/inbound-ivr-lab/README.md`.

## 8. Reference module: `inbound` (Asterisk 22 / FreePBX call center)
`vicikit/modules/inbound/` is the first full module and the pattern to copy (see `lab/inbound/README.md`).
* **Publishes** `call.offered`, `call.ivr.enter|step|exit`, `call.queued`, `call.callback.offered|requested|placed`, `call.answered`,
  `call.abandoned`, `call.dispositioned`, `call.ended`, `call.recording.ready`, `agent.state`, and `compliance.decision` via the gates below.
  `call_id` = `asterisk:<linkedid>` (`freepbx:` when FreePBX manages the box, `sim:` for simulated history).
* **Gates it calls** synchronously from the dialplan over FastAGI: `preroute` (before an inbound call is routed; the compliance module
  registers its handler on the same gate, the module ships a tiny `blocked_ani` handler for demos) and `prerecord` (before MixMonitor
  starts). A raising handler denies (fail closed) for `preroute`; for `prerecord` a denial simply means no recording.
* **Consumes by reading the log**: the dashboard/MCP/CLI never talk to Asterisk. `store.InboundStore` replays `call.*` + `agent.state`
  into `facts.sqlite` with its own cursor (`rebuild()` replays from seq 0), so any process can serve the wallboard.
* **QA hand-off**: `call.recording.ready` carries `file://` WAV URIs (`/opt/ivrlab/recordings/<tenant>/<linkedid>.wav`);
  playback in the dashboard is admin-only, sandboxed to `recordings_dir` and audited.
* Ports used by the inbound lab (all loopback): SIP 5060, AMI 5038, FastAGI 4574 *inside the lab pod* (own network namespace, so they never
  clash with the VICIdial lab); host: dashboard 8190, AMI forward 15038, pod web forward 8180, ARI forward 18188, mock dialer 8099.
* Core change made for it (additive/bug fix): `EventLog.read(types=...)` pages through the log until `limit` matches instead of giving up
  after one page, and `EventBus.consume` samples the log horizon before reading, so a sparse type (e.g. `call.recording.ready`) is never skipped.

## 9. v0.5 integrated build

![five modules, one dashboard](screenshots/integrated-01-modules.png)

One process, one bus, one login, one MCP server, one `vici` CLI. `config/integrated-demo.yaml` enables everything against the
bundled mock dialer; `tests/test_integration_inbound_qa.py` boots it and checks every module's health.

| Module | Kind | Publishes | Consumes | Gates | Dashboard | Docs |
|---|---|---|---|---|---|---|
| `compliance` | compliance | `compliance.decision`, `.consent`, `.scrub` | `call.answered`, `.abandoned`, `.callback.requested`, `.dispositioned` | `predial`, `preroute`, `prerecord`, `export` | `/m/compliance/` | [COMPLIANCE.md](COMPLIANCE.md) |
| `crm` | crm | `crm.activity`, `.screenpop`, `.click_to_dial`, `.click_to_dial.result` | `call.*`, `qa.*`, `compliance.decision`, `crm.click_to_dial` | calls `predial` | `/m/crm/` | [CRM.md](CRM.md) |
| `industries` | other | none (read-only; loader writes to the dialer via the CLI) | none | none | `/m/industries/` | [industries/PRESETS.md](industries/PRESETS.md) |
| `inbound` | inbound | `call.*`, `agent.state` | `compliance.decision` | calls `preroute`, `prerecord` | `/m/inbound/` | [../lab/inbound/README.md](../lab/inbound/README.md) |
| `speechqa` | qa | `qa.transcript.ready`, `qa.scored`, `qa.flag` | `call.recording.ready` | none | `/m/speechqa/` | [SPEECHQA.md](SPEECHQA.md) |

### Hand-offs wired in this build

```
 industries --slot loader--> dialer (mock or lab): campaign settings, lists 3020+4*slot, synthetic leads
 crm --crm.click_to_dial--> dialer adapter --predial gate (again)--> Agent API external_dial --> crm.click_to_dial.result
 inbound --call.recording.ready (file:// 8 kHz wav)--> speechqa --qa.transcript.ready / qa.scored / qa.flag--> crm timeline
 inbound --call.* + agent.state--> inbound store (wallboard)        compliance --compliance.decision--> everyone's audit trail
```

* **Industries by slot.** `lab.slot` fixes campaign and list ids, so `vici industries load <slot|name> --apply` is idempotent and
  collision-free (`vicikit/industries/loader.py`; dry run by default; loopback and synthetic numbers only; lists created inactive).
  `/m/industries/` shows the presets and slots. MCP: `industries_load_plan`, `industries_slots` (read-only).
* **CRM click-to-dial.** The CRM asks `predial` before publishing the request; the adapter (`modules/crm/dialer_adapter.py`) asks
  again at dispatch time and fails closed (no gate, agent not logged in or busy, API error => nothing placed). Modes `off|backend|record`;
  `backend` = Agent API `external_dial` on the mock simulator or the localhost lab. Idempotent per request event.
* **Inbound => speech QA.** `call.recording.ready` carries `file://<recordings_dir>/<tenant>/<linkedid>.wav` (only announced when the
  file exists and has audio). `speechqa` consumes it from the durable log (cursor `speechqa`), transcribes (local faster-whisper), diarizes,
  scores and publishes `qa.*` with the same `call_id` (`asterisk:<linkedid>`). Verified end to end by `test_integration_inbound_qa.py`
  on a synthetic call (script engine) and on real lab recordings (faster-whisper, skipped when no recordings/model).
* **Shared dashboard hygiene.** Module blueprints must not override core Jinja filters; a test compares every core filter before and after
  all modules load (this caught a `ts` filter clash between speechqa and the core dashboard, now `qa_ts`).

### Install and test

```bash
pip install -e '.[test]'                    # flask, selenium, pyarrow, duckdb, mcp, numpy (speech QA tone TTS / audio math)
pip install -e '.[speechqa-models]'         # optional: faster-whisper + piper for the real-audio tests and demos
python -m pytest -q                         # mock suite, no live system
VICI_LIVE=1 VICI_LIVE_CREDENTIALS=/workspace/vicidial-lab/credentials.env python -m pytest -q -m live   # localhost lab only
```
