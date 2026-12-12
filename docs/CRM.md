# CRM module (`vicikit/modules/crm`)

Built-in CRM for the vicikit platform: contacts, leads and accounts, dispositions, callbacks, per-industry pipelines,
lead history built from call events, an agent screen-pop API, dashboard pages, MCP tools and a CLI.
Self-contained (SQLite WAL, `crm.sqlite` in the module state dir). Synthetic data only; no real phone network.

Enable:

```yaml
modules:
  crm:
    enabled: true
    use_industries: true         # consume presets from vicikit.industries when importable
    presets_dir: []              # extra preset YAML dirs (same schema as the industries module)
    default_industry: null       # preset used when a lead/call has none
    tenant_industry: {}          # tenant -> industry
    auto_create_inbound: true    # unknown inbound callers become leads
    abandoned_callback: true     # abandoned/virtual-hold calls schedule a callback
    abandoned_callback_min: 10
    callback_default_min: 15
    callback_grace_min: 120      # how long after due a callback may still be placed
    purpose: telemarketing       # telemarketing | informational (sent to the predial gate)
    purpose_by_ruleset: {}
    catch_up: true               # replay missed bus events at startup
    speed_to_lead_max_days: 3    # only leads worked within this window count in the median
```

Routes `/m/crm/*`, MCP tools `crm_*`, CLI `vici crm ...`.

## Data model
`accounts`, `contacts`, `contact_phones`, `leads` (industry, pipeline stage, status/category, score, value, owner,
attempts, next action, `fields` JSON for industry data), `activities` (timeline; `UNIQUE(event_id)` so replays are idempotent),
`callbacks`, `stage_history`, `screenpops`, `custom_dispositions`.

## Industries
Presets come from `vicikit.industries.registry.presets()` (or `vicikit.modules.industries`), plus YAML in `presets_dir`; a
`GENERIC` preset is the fallback. Each preset supplies statuses (-> disposition categories), `crm_pipeline` stages
(won stage by heuristic, override with `crm_won_stage`), `cadence` (retry minutes, max attempts, callbacks,
speed-to-lead), lead lists/tiers, `compliance.ruleset`, and the dummy-lead generator (`crm seed`). If the code package is
absent the CRM still loads the preset YAML directly.

## Events (vicikit.event/1)
Consumed: `call.*` (offered, queued, answered, abandoned, transferred, ended, dispositioned, recording.ready, callback.offered/requested/placed, ivr.exit; hold/ivr.step are skipped) and `qa.*` (scored, transcript.ready). Each becomes a timeline activity on the matched lead (resolved by phone/lead id; unknown inbound callers
auto-create a lead). Dispositions update status/stage/attempts and schedule callbacks; DNC dispositions are also handed to the
compliance ledger (`ComplianceService.consent(... event="dnc_request")`) so the internal DNC list stays in sync.
Published: `crm.activity`, `crm.screenpop`, `crm.click_to_dial`.

## Compliance pre-dial
`dial` (web, CLI, MCP `crm_dial_confirm`) and callback placing run `bus.gate("predial", payload)` first. Payload keys:
`phone, campaign, lead_id, seller, flow (outbound|callback|preview), purpose, dial_mode, state, tz, consent` and
`direction`/`dry_run` are not sent. The gate fails closed: a blocked or errored gate means no `crm.click_to_dial` is published,
and the reason is logged on the lead timeline. `precheck` runs the same gate dry. Without the compliance module the CRM
reports "no gate" and still publishes (dev only).

## Screen-pop API (pull)
- `GET /m/crm/api/screenpop?phone=...` -> lead, contact, stage, last calls, open callbacks, other leads, script hints.
- `GET /m/crm/api/screenpop/pending?agent=...` -> pops queued by `call.answered` events for that agent.
- `GET /m/crm/api/lead/<id>`, `GET /m/crm/api/stats`.

## MCP tools
Read: `crm_industries, crm_stats, crm_search_leads, crm_get_lead, crm_timeline, crm_screenpop, crm_pipeline_board,
crm_list_callbacks, crm_next_leads, crm_dispositions, crm_precheck_dial`.
Write (refused unless `mcp.allow_writes`): `crm_create_lead, crm_disposition, crm_add_note, crm_schedule_callback,
crm_move_stage, crm_assign, crm_seed_synthetic, crm_dial_preview, crm_dial_confirm`.

## CLI
`vici crm status | industries | seed | import | leads | lead | timeline | screenpop | disposition | dispositions |
callback add/list/place | board | stage | precheck | dial [--yes] | sync | stats`.

## Web
Overview, Leads, Lead record (stage bar, history, calls, disposition/callback/note forms, compliance-checked Click to dial),
Pipeline board, Callbacks, Contacts, Screen-pop, Industries, Import. All writes are admin-only POSTs with CSRF and audit.
Pages obey the dashboard CSP (`style-src 'self'`): styles live in `static/crm.css`, no inline style. `MANIFEST.in` ships
templates and CSS.

## Demo and screenshots
`python scripts/crm_demo.py --shots` seeds six industries (+ replayed call events, consent, a synthetic DNC list when
compliance is present), writes `docs/screenshots/crm-*.png`; `--serve --port N` runs it on localhost.

## Integration notes
- `pyproject.toml` marker line `crm:` may conflict textually with other modules' markers: keep both.
- industries package is `vicikit.industries` (not `vicikit.modules.industries`); the CRM tries both.
- Compliance ignores unknown predial keys; `seller` is the CRM tenant or empty (compliance falls back to `seller_for(campaign)`).
- Integration tests with the compliance module (`tests/test_crm_integration.py`) skip when it is not importable.

## Not done / next
Push (websocket) screen-pop; a separate agent role (dashboard has
viewer/admin only); warehouse `crm_*` Parquet tables; richer QA display; bulk import UI beyond CSV; EspoCRM/SuiteCRM bridge
(old code parked outside the repo, not shipped).


## Click-to-dial adapter (`crm.click_to_dial` -> dialer)

`vicikit/modules/crm/dialer_adapter.py` consumes `crm.click_to_dial` and places the call in the dialer. It is **off by default**.

```yaml
modules:
  compliance: {}
  crm:
    dialer:
      mode: backend        # off | backend (VICIdial Agent API external_dial: mock simulator or the localhost lab) | record (tests/demos)
      require_gate: true   # refuse when no predial gate is registered (fail closed)
      live: true           # also dispatch inside click_to_dial (default); `vici crm c2d-run` is the durable/other-process path
```

* **Gated twice.** The CRM asks the `predial` gate before it publishes the request; the adapter asks again at dispatch time
  (`CrmService.precheck`), so a revoked consent, a closed calling window, or a DNC added after the request still stops the call.
  A platform with no predial handler refuses with `NO_PREDIAL_GATE` unless `require_gate: false`.
* **Idempotent.** Each request event is handled once (`<state>/crm/click_to_dial.sqlite`), live or via the cursor.
* **Dialer checks.** The agent must be logged in and not on a call (`AGENT_NOT_LOGGED_IN`, `AGENT_BUSY`); API or dialer errors
  fail closed (`error`/`dialer_error`, nothing placed).
* **Trail.** Each outcome is on the lead timeline (`dial.dispatched` / `dial.not_dispatched`), audited
  (`crm.c2d.dispatch` / `crm.c2d.refused`) and published as `crm.click_to_dial.result` (`ok`, `outcome`, `reasons`, `ref`, `dialer`).
* **Lab note.** `external_dial` through the Agent API needs the agent user to have *manual dial* rights
  (`agentcall_manual=1`; `lab/fake_live_agents.sh` grants it to the synthetic lab agents). The lab queues the command on the agent
  session exactly as the real agent screen would pick it up; there is no PSTN, and numbers are 555-01xx.
* CLI: `vici -c CONFIG crm c2d-status`, `vici -c CONFIG crm c2d-run`.
