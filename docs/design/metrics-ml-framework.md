# Design: dialer metrics, operation presets and an optional ML add-on

Status: design only, no code yet. Recommendations are approved and listed in section 10. Builds on `vicikit/analytics/`; synthetic data only.

**The product is deterministic presets:** basic tracked metrics plus readable rules, one preset per operation type.
It is the default and needs no ML. ML is a small optional add-on, built last, mainly to show depth.

## 1. Engine-wide principles

For the whole engine, not only metrics or ML:

1. **Granular but cheap.** Keep fine detail briefly, summaries for a long time.
2. **One small machine.** SQLite and compressed files. No new paid service.
3. **Self-managing.** Detect, schedule, adapt, prune and recover without being asked. Speak up only when a person is needed.
4. **Missing is never zero.** Unknown stays unknown, in storage, maths and screens.
5. **Deterministic by default.** Same inputs, same answer, with the reason. A failed add-on hands back to the rules.
   A failed collection changes nothing on the dialer.
6. **Guardrails outrank everything.** Automated dialer actions go through the existing plan, guardrail and audit path. The drop ceiling always wins.
7. **Optional dependencies.** Core is requests, PyYAML, click and the standard library. Extras are never needed for presets.

## 2. What already exists

| Piece | Where | What it does |
|---|---|---|
| Store | `store.py` | Raw call and agent rows, hourly and daily rollups, list inventory, carrier hourly; retention and monthly Parquet archives |
| Collectors | `collectors.py` | Read-only database (refuses a user that can write), Non-Agent API fallback, synthetic; watermark, overlap, backfill |
| Status map | `statuses.py` | Turns dispositions into contact, drop, sale, appointment, transfer |
| Model | `model.py` | Smoothed list x hour x weekday rates, uncertainty, explanation; rolling backtest against a naive baseline; versioned registry |
| Balancer, pacing | `balancer.py`, `pacing.py` | Objectives per campaign; dial level rules under the drop ceiling; changes go through `core` guardrails |
| Queries, reports | `queries.py`, `reports.py` | Slices, heatmaps, trends, saved report views |
| Simulator | `synthetic.py` | Fictional multi-month history with a known hidden truth |
| Jobs | `jobs.py` | Collect, weekly retrain, hourly recommend (dry run unless told to apply) |

Gaps this design closes:
- **Missing is stored as zero.** Metric columns default to 0 and ingest writes `or 0`. The API source cannot see several metrics (agent contacts and sales, appointments, transfers, list talk time), so they read as real zeros.
- API data is campaign-level and the model skips it, so an API-only install cannot train.
- Presets with objective `value` weight appointments by default but do not map commitment statuses (for example promise-to-pay).
- Status meanings are global in the store, not per campaign.
- Recommendations are logged only by the job, without actual outcomes, in a file that never shrinks.
- Carrier rows are never pruned, deleted rows do not shrink the SQLite file, and archiving requires pyarrow.

## 3. Metric catalog

A data file, `vicikit/analytics/metrics.yaml`. Adding a metric means adding an entry, plus a collector mapping if it is raw.

```yaml
- name: drop_rate
  grain: [interval, hour, day]        # call | interval (15 min) | hour | day
  unit: percent
  derive: "drops / (drops + contacts)"   # or `field:` for a raw metric
  sources: [db, api]                  # db | api | web report
  privacy: aggregate
```

| Group | Metrics | Likely sources |
|---|---|---|
| Outcomes | dials, contacts, answering machine, drops, sales, appointments, transfers, closed transfers, commitments, commitments kept | database, API (partial); "kept" from CRM |
| Agent time | talk, wait, pause by code, wrap-up, dead, logged in | database, API |
| Live state | agents ready / on call / paused, calls waiting, dial level | API, web real-time report |
| Lists | dialable, new, penetration, attempts per lead (counts only), age band, hopper level | database, API, web report |
| Line and carrier | dial status mix, ring time, answering-machine detection results | database (carrier and AMD logs, where kept) |
| Inbound | offered, answered, abandoned, queue wait, service level, callbacks | database, inbound module |
| Quality | scorecard results, compliance holds | speechqa and compliance modules |

Privacy classes, enforced by the catalog loader:
- **aggregate:** safe for features and reports.
- **pseudonymous:** lead id, agent id. Used to join and roll up. Never a model feature, never in the decision log. Agent reports keep their current access rules.
- **personal:** phone number, caller number, name, recording, free text. Never enters the analytics store or features.

## 4. Collectors and coverage

Each collector declares what it can supply: metric, grain, and quality (`measured` or `estimated`).
On install, and daily after, it **probes**: does the table or API function exist, is this login allowed, are there non-empty values?
Results go in a `coverage` table: metric, source, first seen, last seen, history depth, share of hours present.
`vici analytics coverage` prints what is available, from when, and why not.
- A metric with no source, or an outcome with no configured status, is **not supplied**. It is stored as NULL.
- Sums over partial coverage carry the covered hours, so half a day is not read as a quiet day.
- Old API rows: set the columns the API never supplied to NULL. Older database appointment and transfer columns count only from the date coverage is confirmed.
- API drop rates are apportioned across hours, so they are `estimated`. Estimated values may lower the dial level, never raise it.
- Web report collection is new work. It is used only for metrics the database and API cannot give.

## 5. Storage, retention and budget

| Data | Kept (default) | Form |
|---|---|---|
| Raw call and agent events | 30 days (floor 7; today 45) | SQLite |
| 15-minute metrics (new, one narrow table) | 90 days | SQLite, then folded into hourly |
| Hourly rollups | 400 days (floor 230, to cover training and backtest) | SQLite, then monthly archive |
| Daily rollups, model and decision summaries | forever | SQLite, archive |
| Decision log detail | 400 days | SQLite, then daily summary |

Archives are Parquet when pyarrow is installed, otherwise gzip CSV. Live polls are folded into 15-minute rows, not stored one by one.
```yaml
analytics:
  storage: {budget_mb: 2048, warn_pct: 80}
```

A daily job measures the folder. At the warning level it acts in this order and stops once under:
reclaim free space; delete expired data; shorten 15-minute data to 30 days; shorten raw toward 7 days;
archive hourly earlier (not below the floor); reduce old decision detail to summaries.
It never deletes daily rollups or the audit log. If still over, it pauses optional metrics and raises one alert.

### Estimated growth
Assumptions: 8-hour shift, 22 working days a month, 150 dials per seat-hour, 200 agent rows per seat-day,
10 seats per campaign, 10 active lists per campaign, 30 extra metrics every 15 minutes.
Row size of about 135 bytes with indexes was measured on one week of synthetic data with the current schema.
The 15-minute (about 100 bytes a row) and decision (about 2 KB a row) sizes are guesses.

Per seat-day: raw 189 KB, 15-minute 12 KB, hourly 3 KB, decisions 2 KB, daily under 1 KB. About 0.21 MB.

| Seats | New data per working day | Size at default retention |
|---|---|---|
| 10 | 2.1 MB | about 65 MB |
| 25 | 5.2 MB | about 165 MB |
| 100 | 21 MB | about 650 MB |

Daily rollups and archives add about 0.3 MB per seat per year. Doubling the dial rate nearly doubles the size. Slice 4 replaces these estimates with measured figures.

## 6. Presets and rules (the default product)

A preset is a versioned YAML file for one operation type, chosen per campaign, extending today's `objective`.
The industry presets in `vicikit/industries/` point at one of these.

| Preset | Optimises | Also watches |
|---|---|---|
| appointments | appointments per dial | kept rate, if supplied |
| sales | sales per dial | talk time |
| transfers | transfers, or closed transfers when the closer leg is visible | closer availability |
| collections-style contact | right-party contacts and commitments (new `commitment_statuses`) | kept rate; attempt limits stay with compliance |
| inbound-blend | the outbound outcome | inbound wait and abandonment as hard limits |

```yaml
preset: sales
version: 1
requires: [dials, contacts, drops, sales, dialable]
rules:                                   # in order, safety first; first level change wins
  - {id: DROP-CEILING,  when: "drop_rate >= ceiling",     then: lower_level}
  - {id: LIST-LOW,      when: "dialable < 200",           then: rest_list}
  - {id: AGENTS-IDLE,   when: "wait_per_call > 13",       then: raise_level}
```

- Rules are data with a small fixed set of comparisons and actions. No arbitrary code.
- Today's `pacing.py` and `balancer.py` logic (drop ceiling and buffer, agent wait, minimum dialable,
  keep one list active, protected lists) becomes named rules, with the same behaviour and tests.
- List ranking uses the existing smoothed rates (plain arithmetic, no ML library) once enough history exists,
  and trailing 28-day rates before that.
- Same metrics, preset version, rates version and clock hour give the same output.
- Every recommendation names the rule that fired, the values it saw and the rules skipped for missing data.
- A missing required metric turns off the rules that need it, with the reason. A missing optional one is noted.
- Status meanings become per campaign. A preset never switches to another goal silently (training today does).
- Recommendations still pass through the plan, guardrail and audit path.

## 7. Decision log and dashboard

A `decisions` table replaces the growing history file and records job, web, CLI and MCP recommendations alike:
time, campaign, hour, preset and version, rules fired and skipped, input values and coverage,
recommended action, expected outcome with uncertainty, applied or not.
After the hour closes, the actual outcome and drop rate are filled in. No lead ids, agent ids or phone numbers.
Predicted versus actual for an unapplied action is labelled as not comparable.

The existing dashboard gains, on the balancer pages: preset in use, rule that fired and why, metric coverage,
and a log view with predicted beside actual.

## 8. Self-management

- **Detect and schedule:** probe sources (section 4), pick the best one per metric, collect hourly and poll live state every 60 seconds during dialing hours; no configuration needed.
- **Adapt to load:** if the dialer or database answers slowly or errors, double the interval (live up to 5 minutes), then step back when healthy. Time-limit queries; prefer a replica.
- **Refit rates:** only on detected drift, or when new dials reach 25% of the fitted set. Keep the old version if the new one is worse.
- **Data quality, each run:** coverage drops, unusual hourly volume, unknown statuses, impossible totals, clock gaps. Bad hours are left out of rates, shown in the decision log, and rules that need them are skipped.
- **Drift, daily:** expected-outcome error against its trailing level, and shifts in list or outcome mix.
- **Health report:** sent only when a person must act: collection stale, coverage lost, budget still exceeded, add-on demoted, guardrail hit repeatedly. Otherwise silent; `status` shows it on demand.

## 9. Optional ML add-on

Off unless installed (`ml` extra, scikit-learn) and configured. It only re-ranks lists or estimates outcomes;
the preset rules and guardrails still decide what happens.

- **Interface:** `fit(rows, as_of)`, `predict(context)` returning value, uncertainty and confidence, and
  `explain(context)`. The existing smoothed and naive models are wrapped as baselines.
- **Feature sets** are data: required inputs, optional inputs, minimum history and volume. Required missing:
  the ML model is off for that campaign. Optional missing: a variant without it, with wider uncertainty.
  Never fill with zero, never use pseudonymous or personal fields, never use data from after the predicted hour.

It is used only after all of these, per preset:

1. **Time-split backtest:** at least 6 weekly folds; log-loss at least 1% better than the smoothed rates;
   no campaign more than 1% worse; calibration no worse.
2. **Simulator:** a new test mode scores list choices against the hidden truth over 20 or more seeds, including
   drift and missing metrics. At least equal outcomes, drop rate under the soft target.
3. **Shadow:** at least 4 weeks and 200 decisions, logged beside the rules, acting on nothing.
4. **Promotion** through the existing registry. Two bad weeks or any error: back to the default automatically.

It can never raise the drop ceiling, loosen a guardrail, touch protected campaigns or lists, or raise the dial level without measured drop data.

## 10. Approved recommendations

All are reversible in config or before the slice that builds them.
1. Raw retention default 30 days; storage budget 2 GB.
2. Unsupplied old API values are set to NULL, after backing up the store.
3. Estimated drop data never raises the dial level.
4. Automated applying stays off by default, as today.
5. ML stays optional and small: scikit-learn, one gradient-boosted model.
6. Collections-style commitments are configured statuses; "kept" is used only if a CRM supplies it.

## 11. Slices, smallest useful first

Each runs on synthetic data, with no live dialer.

| # | Slice | Done when |
|---|---|---|
| 1 | Metric catalog, detection, missing is not zero | An API-like synthetic source shows NULL and "not supplied", never 0; old stores migrate with a backup; database-source results are unchanged |
| 2 | Presets and rules, sales and appointments first, then the other three | Repeated runs give identical output; each result names its rules; current pacing and guardrail tests pass; works with no ML installed |
| 3 | Decision log and dashboard | Every recommendation path writes one row; actuals fill in; a test proves no personal or id fields; the page shows the fired rule |
| 4 | Tiered retention, budget, pruning | Simulated 100 seats for 400 days stays under budget; daily totals survive pruning; works without pyarrow; reports measured bytes per seat-day |
| 5 | Self-management and data checks | Slow source lengthens polling; injected faults are caught; a forced failure falls back; a healthy week sends no report |
| 6 | More granular metrics: database, then API, then web reports | Each has a catalog entry, probe, synthetic data and coverage test; read-only access stays enforced |
| 7 | Optional ML add-on | A deliberately bad model is rejected at each gate; guardrail tests pass with a hostile model; removing the extra changes nothing in the default product |

**Biggest risk:** presets that look authoritative on thin or wrong data, for example unmapped dispositions. Coverage checks, stated skipped rules
and recommend-only defaults reduce this. ML may prove nothing (history only shows what operators ran); "keep the rules" is fine.
