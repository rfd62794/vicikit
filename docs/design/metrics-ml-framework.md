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
- **Missing is stored as zero.** Ingest writes `or 0` for every metric, and the columns added after the first version also default to 0. The API source cannot see several metrics (agent contacts and sales, appointments, transfers, list talk time), so they read as real zeros.
- **A missing drop rate does not block a raise everywhere.** The pacer refuses it, but the guardrail lets a dial-level increase through when the campaign has no drop figure, and the pacer treats API figures as measured.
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
`vici analytics coverage` prints what is available, from when, at what quality, and why not.

- A metric with no source, or an outcome with no configured status, is **not supplied**. New rows store it as NULL.
- A status is **configured** when the operator lists it in `analytics.*_statuses`, or a default code for it is in the dialer's own status tables. Falling back to the built-in list (as `StatusMap` does today) does not count.
- API figures split from a day total over its hours are `estimated`, and so are rollups that include them. The split must keep the day total and never understate drops in the latest hours (fixed in PR #6; rounding each hour on its own loses them).
- Web report collection is new work. It is used only for metrics the database and API cannot give.

### Tables

| Table | Key | Columns |
|---|---|---|
| `coverage` (what a source can give) | metric, source | quality, reason (`ok`, `no source`, `no permission`, `no configured status`, `empty`), first_seen, last_seen, history_hours, hours_present_pct, checked_at |
| `collection_log` (what was pulled) | source, hour | ok, collected_at |
| `rollup_coverage` (what a sum holds) | day, campaign_id, list_id or user, metric | dialed_hours, covered_hours, estimated_hours |

A sum over partial coverage is shown with its covered hours ("12 of 24 h"), so half a day is not read as a quiet day.
An hour that `collection_log` does not mark as collected is unknown, not quiet, even though it has no rows.
`metrics.yaml` is added to the package data (`analytics/*.yaml` in `pyproject.toml`).

### NULL through the code

Storing NULL is only safe once every reader handles it. Slice 1 changes and tests all of these:

| Consumer | Today | Needed |
|---|---|---|
| `store.ingest`, `ingest_hourly` | `or 0` | keep NULL for not supplied |
| `store.rollup_days` | `SUM` skips NULL, so a partial sum looks complete | write `rollup_coverage` |
| `store.campaign_drop_pct`, `campaign_pacing_stats` | `or 0`: NULL drops read as 0% (the pacer may raise), NULL contacts with real drops read as 100% | NULL rate unless the whole window is measured |
| `model.load_rows`, `_succ`, `score`, `NaiveModel` | `COALESCE(..., 0)`, `or 0`, `contacts + drops` | leave a row out of the targets it cannot supply |
| `queries.derive_list`, `derive_agent`, `leaderboard`, `trend`, `heatmap` | `or 0` in rates, sums, filters and sorting | NULL results; NULL sorts last |
| `reports.py`, dashboard, CLI, MCP, CSV export | show what they are given | show "not supplied" or blank, never 0 |
| `core.service` snapshot, `core.guardrails`, `balancer`, `compliance/abandon.py` | the guardrail passes a raise when there is no drop figure; the others do `answered_recent or 0` and take any figure as measured | the raise veto in section 6 |

Rules for derived metrics:
- A rate or ratio is NULL if any input is NULL. Both sides of it come from the same hours.
- `drop_rate` needs both drops and contacts. With no answered calls it is undefined (NULL), not 0.
- A count over partial coverage is the sum of what is known, always with its covered hours. It is never used as if complete by a rule.

### Migrating old stores

Back up the store first. `list_daily` and `agent_daily` have no `source` column, so API rows are identified by their key, the same way in all four rollup tables:
`list_id = '*'` in the list tables and `campaign_id = '*'` in the agent tables. Only the API collector writes `*`.

- API list rows: talk time, appointments, transfers and transfer sales become NULL. Contacts, drops, sales and answering machines are kept as `estimated`, except that stored zeros become NULL: the old hour-by-hour rounding could turn real drops into 0. Days the API can still give are collected again first.
- API agent rows: contacts, sales, appointments and transfers become NULL.
- Parquet archives hold the same zeros. The migration rewrites the affected partitions by the same rule when pyarrow is installed; otherwise `coverage` lists them as not migrated.
- **Database rows are not changed.** Where a status is not configured, or for days before the first non-zero value of an appointment or transfer column (these may be column defaults from an older version), views and rules report the metric as not supplied. The stored values stay as they are, and every non-zero figure reads as it does today.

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

### Global raise veto

The engine checks this itself, before and after the preset. It is not a rule: no preset, setting or add-on can turn it off.
The dial level, the adaptive maximum level and the adaptive drop percentage are **never raised** unless both are true:

1. There is a **measured** drop rate. Missing, estimated, partly covered, stale (the last collection is overdue) or undefined (no answered calls) all count as none.
2. It is under the soft target (ceiling minus buffer). At or inside the buffer means no raise, including when only the long window is there.

The long window must be measured in every dialed hour. The rolling window counts once it is measured and has `min_answered` answered calls; with fewer calls it is ignored, as today.
An unknown current value counts as a raise. Lowering is always allowed.
`core.guardrails` enforces the same veto on every plan, including manual ones, so no path can raise without drop data.
Consequence: an API-only install, whose drop figures are estimated, can have levels lowered but never raised by vicikit.

### Rules and built-in functions

A comparison with "first change wins" cannot express what `pacing.py` does today, so a preset does not restate that logic.
It composes **named built-in functions**, which are Python moved out of `pacing.py` and `balancer.py` with their tests. YAML picks them, orders the optional ones and sets parameters.
No arbitrary code.

```yaml
preset: sales
version: 1
requires: [dials, contacts, drops, sales, dialable]
dial_level:
  guard:  [ceiling_step_down, soft_step_down, long_window_hold]   # in order, first match ends the decision
  move:   wait_steer                                              # log-proportional to wait / target, up to max_change
  adjust: [list_mix]                                              # factor; never lifts a lowered or held level
  limit:  [projection_cap, max_change, level_range]               # always all, re-checked after rounding to step
lists:
  - {use: rank_by_rate, max_active: 3, min_active: 2, min_share_of_best: 0.6}
  - {use: rest_low_list, when: "dialable < 200"}                  # data rules: comparisons on catalog metrics
```

The drop figures are named, so a rule cannot mean the wrong window (as in PR #5):

| Name | Meaning | Used by |
|---|---|---|
| `drop_rate_long` | `drop_window_days` (30), the regulatory figure | all guards, projection |
| `drop_rate_rolling` | last `recent_hours` (3), only with `min_answered` answered calls | all guards, projection |
| `drop_rate_worst` | the higher of those available | ceiling and soft target tests, projection |

- `ceiling_step_down`: worst at or over the ceiling, step down 0.5.
- `soft_step_down`: rolling at or over the soft target, or long at or over it with no trusted rolling figure, step down by `step`.
- `long_window_hold`: long at or over the soft target while the trusted rolling figure is under it, hold.
- The `guard` list and the `limit` list are required in every preset with a dial level; the loader refuses a preset without them. Only `move` and `adjust` are optional.
- Data rules remain for simple list and notice conditions, with a small fixed set of comparisons.
- "Same behaviour" means: the current pacing and balancer tests pass, and a grid of inputs gives the same level from the preset as from `pacing.decide`, except where the raise veto is stricter.
- List ranking uses the existing smoothed rates (plain arithmetic, no ML library) once enough history exists,
  and trailing 28-day rates before that.
- Same metrics, preset version, rates version and clock hour give the same output.
- Every recommendation names the functions and rules that fired, the values they saw and those skipped for missing data.
- A missing required metric turns off what needs it, with the reason. A missing optional one is noted.
  Turning something off never loosens a limit: the raise veto does not depend on any rule running.
- Status meanings become per campaign. A preset never switches to another goal silently (training today does).
- Recommendations still pass through the plan, guardrail and audit path.

## 7. Decision log and dashboard

A `decisions` table replaces the growing history file and records job, web, CLI and MCP recommendations alike:
time, campaign, hour, preset and version, rules fired and skipped, raise veto and its reason, input values and coverage,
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
2. Unsupplied old API values are set to NULL, after backing up the store (rules in section 4).
3. Missing or estimated drop data never raises the dial level.
4. Automated applying stays off by default, as today.
5. ML stays optional and small: scikit-learn, one gradient-boosted model.
6. Collections-style commitments are configured statuses; "kept" is used only if a CRM supplies it.

## 11. Slices, smallest useful first

Each runs on synthetic data, with no live dialer.

| # | Slice | Done when |
|---|---|---|
| 1 | Metric catalog, detection, missing is not zero, quality flag, raise veto | An API-like synthetic source shows NULL and "not supplied", never 0; every consumer in section 4 has a NULL test; API day totals of drops survive the hourly split; missing or estimated drop data cannot raise the level through the pacer, balancer or guardrails; old stores, including archives, migrate with a backup; non-zero database figures and stored database rows are unchanged |
| 2 | Presets and rules, sales and appointments first, then the other three | Repeated runs give identical output; each result names its rules; current pacing and guardrail tests pass; the grid comparison with `pacing.decide` matches; works with no ML installed |
| 3 | Decision log and dashboard | Every recommendation path writes one row; actuals fill in; a test proves no personal or id fields; the page shows the fired rule |
| 4 | Tiered retention, budget, pruning | Simulated 100 seats for 400 days stays under budget; daily totals survive pruning; works without pyarrow; reports measured bytes per seat-day |
| 5 | Self-management and data checks | Slow source lengthens polling; injected faults are caught; a forced failure falls back; a healthy week sends no report |
| 6 | More granular metrics: database, then API, then web reports | Each has a catalog entry, probe, synthetic data and coverage test; read-only access stays enforced |
| 7 | Optional ML add-on | A deliberately bad model is rejected at each gate; guardrail tests pass with a hostile model; removing the extra changes nothing in the default product |

**Biggest risk:** presets that look authoritative on thin or wrong data, for example unmapped dispositions. Coverage checks, stated skipped rules
and recommend-only defaults reduce this. ML may prove nothing (history only shows what operators ran); "keep the rules" is fine.
