# Compliance control plane (vicikit module `compliance`)

An outbound compliance layer that sits **in front of every dialer and flow**. One gate, one rule pack, one evidence log.
It runs as a vicikit platform module (see `ARCHITECTURE.md`): it registers bus gates, consumes call events, and adds
dashboard pages, MCP tools and CLI commands. Library code lives in `vicikit/compliance/`; the module wiring is in
`vicikit/modules/compliance/`.

> **Lab only.** Synthetic 555-01XX numbers, localhost, a *mock* Reassigned Numbers Database, no real DNC Registry or carrier.
> State hours and holidays come from [tcpa-hours](https://github.com/rfd62794/tcpa-hours), which cites a source for each
> one. Attempt caps and the list of states with their own do-not-call list are kept here. **Not legal advice**: have
> counsel confirm what applies.

## Enable

```yaml
modules:
  compliance:
    mode: enforce                 # or shadow: log what would be blocked, let calls through (sandbox demos)
    sellers: {INSURE: brightpath_insurance, "*": default}   # campaign -> the entity whose consent applies
    campaign_modes: {SANDBOX: shadow}
    rules: {internal: {window: "09:00-20:00", max_attempts_24h: 3}}   # clients may only tighten; a state's own hours always apply too
    abandon_min_calls: 100        # rates on fewer calls than this are reported as UNKNOWN, not HOLD
    dnc_dispositions: [DNC, REVOKE, STOP]
```

`vici -c client.yaml compliance seed` loads the synthetic universe; the dashboard shows it at `/m/compliance/`.

## What it decides: the pre-dial gate

`bus.gate("predial", {...})` (or `service.check()`) evaluates **every** check, no short-circuit, and writes one
hash-chained row to the evidence log naming the rule-pack version and the list versions consulted.

| Code | Meaning |
|---|---|
| `INVALID_NUMBER` | not a 10-digit NANP number |
| `INTERNAL_DNC` / `CONSENT_REVOKED` | company DNC; consent revoked (FCC 26-67 scopes: telemarketing vs informational category) |
| `NATIONAL_DNC` / `STATE_DNC:xx` | on a list, with no exemption (consent / EBR) |
| `NATIONAL_DNC_MISSING` / `_STALE` | no national list loaded, or older than 31 days |
| `NO_CONSENT` | auto-dialed / prerecorded wireless call with no prior express (written) consent |
| `REASSIGNED_NUMBER` | mock RND says the number was disconnected after consent |
| `RISK_LIST` | internal litigator/risk list |
| `OUTSIDE_CALLING_WINDOW` | federal 8-21, plus state windows, no-call days and holidays, in the called party's zone. Some states set shorter hours for autodialed calls, so `dial_mode: manual` can be allowed when `auto` isn't |
| `ATTEMPT_CAP` | state attempt caps: 3 in 24 h in FL, MD, OK and OR, and 1 autodialed call in 8 h in ME |
| `ABANDON_HOLD` | campaign at the 3% abandon ceiling (auto-dial only; manual/preview unaffected) |

Warnings: `ABANDON_WATCH` (>= 2.5%), `RND_NO_DATA`, `EBR_EXPIRED`, `CROSS_STATE`.

## Platform integration

**Gates it implements** (all publish a `compliance.decision` event through the bus):

| Gate | When | Behaviour |
|---|---|---|
| `predial` | before a lead is dialed / loaded | full check above; `dry_run: true` evaluates without recording or publishing |
| `preroute` | before an inbound call is routed | denies only blocked ANIs (custom list scope `blocked_ani`); always returns flags (`on_internal_dnc`, `callback_ok`) so IVR/CRM can avoid offering callbacks or upsell to a DNC number |
| `prerecord` | before recording starts | denies in all-party-consent states unless `announced` / `consent` is set |
| `export` | before data leaves the box | denies if any exported number is on the internal DNC, for every seller or for the campaign named |

**Events it consumes** (polled from the durable bus with its own cursor, so it works across processes):
`call.answered` / `call.abandoned` (outbound only) -> hourly counts that feed the abandon guard;
`call.callback.requested` -> EBR-inquiry consent in the ledger; `call.dispositioned` with a status that means the person asked
(`DNC`, `REVOKE` or `STOP`) -> internal DNC + ledger entry. `DNCL` and `DNCC` mean VICIdial matched the number to its
own list or one campaign's: the number is blocked, and no request is logged.
**Events it publishes:** `compliance.decision`, `compliance.consent`, `compliance.scrub`.

Abandon rates need >= `abandon_min_calls` live calls before the guard acts; below that status is `UNKNOWN`.

## Surfaces

* **Dashboard** `/m/compliance/`: Overview, Check a number, Evidence log (+ CSV, decision detail), Lists, Consent,
  Scrub, Abandon guard (with the stub dialer), Rule pack, Audit packs. Login + CSRF from the core; writes need admin.
* **MCP** `compliance_*`: `status`, `check_number`, `decisions`, `report`, `consent_state`, `lists`, `abandon`,
  `verify`, `rules` (read); `scrub_list`, `audit_pack` (write); `record_revocation`, `add_internal_dnc`
  (write, two-step preview -> confirm token). Campaign scope is enforced; numbers are masked in output.
* **CLI** `vici -c cfg compliance status|seed|check|scrub|revoke|verify|abandon|simulate|report|audit-pack|rules`.

## Evidence and audit packs

* `consent_events` and `decisions` are append-only (SQLite triggers refuse UPDATE/DELETE) **and** hash-chained
  (`prev_hash`, `hash`); `vici compliance verify` / `compliance_verify` re-walk the chain. Dropping the triggers and
  editing a row is detected by the chain.
* `audit-pack` writes a zip: `decisions.csv`, `consent_ledger.csv`, `revocation_sla.csv`, `list_versions.csv`
  (with SHA-256 per version), `scrub_runs.csv`, `rulepack.json`, `abandon_status.json`, `summary.json`,
  `manifest.json` (SHA-256 of every file + chain proof) and `README.txt`. Numbers are masked by default.

## Stub dialer / dialer-agnostic hooks

`modules/compliance/sim.py` is the reference integration: it asks the `predial` gate for each lead, then publishes
`call.offered` + `call.answered` / `call.abandoned` as a real dialer would. Any dialer (VICIdial hopper sweep, a
FreePBX callback runner, a vendor API) integrates the same way: call the gate, honour the decision, publish call
events. For list loads, `scrub` accepts a CSV and the VICIdial `csv_import` rows.

## VICIdial hooks

`modules/compliance/vicidial.py` (needs the dialer backend: automatic inside the dashboard/MCP, from `-c CONFIG` on the CLI):

* **Preflight** (`/m/compliance/preflight`, `compliance_preflight`, `vici compliance preflight CAMPAIGN`): national DNC fresh?
  consent seller mapped? abandon headroom? shadow mode? plus a hopper sample through the gate. Read-only.
* **Hopper sweep** (`compliance_hopper_sweep`, `vici compliance sweep CAMPAIGN`): every hopper lead through the gate;
  reports permanent blocks (DNC, revoked, invalid, risk list), consent gaps and timing-only blocks separately.
* **Apply** (`compliance_hopper_apply`, `sweep --apply`): sets status `DNCL` on the permanent blocks. This writes to
  VICIdial, so it is preview -> confirm, capped, and audited. Consent gaps are never auto-marked.

## Tests

`tests/test_compliance_core.py` (rules, ledger, gate, RND, windows, scrub) and `tests/test_compliance_module.py`
(bus gates, event consumption, abandon trip, audit pack + tamper detection, MCP, CLI, dashboard pages and viewer
refusal). Run: `pytest -m compliance`.
