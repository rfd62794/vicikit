# Design: dialer metrics and a reusable ML framework

Status: design only, no code yet. Recommendations are approved and listed in section 12.
Builds on `vicikit/analytics/` and public VICIdial behaviour. All examples use synthetic data.

## 1. Engine-wide principles

These apply to the whole engine, not only to metrics or ML.

1. **Granular but cheap.** Keep fine detail briefly, summaries for a long time.
2. **One small machine.** SQLite and compressed files. No new paid service.
3. **Self-managing.** Detect, schedule, adapt, prune and recover without being asked. Speak up only when a person is needed.
4. **Missing is never zero.** Unknown stays unknown, in storage, maths and screens.
5. **Fail back to the baseline.** A failed component hands over to the simpler one. A failed collection changes nothing on the dialer.
6. **Guardrails outrank everything.** Automated dialer actions go through the existing plan, guardrail and audit path. The drop ceiling always wins.
7. **Optional dependencies.** The core runs without the extras.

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

Daily rollups and archives add about 0.3 MB per seat per year. Doubling the dial rate nearly doubles the size.
Slice 2 replaces these estimates with measured figures.

## 6. Feature sets

A feature set is data: model name, **required** inputs, **optional** inputs, minimum history and volume.

```yaml
list_rank:
  required: [dials, contacts, outcome]     # outcome comes from the objective profile
  optional: [am, attempts_per_lead, lead_age_band]
  min: {days: 28, dials: 5000}
```

- A required input missing or thin: **that model is off** for that campaign, with the reason. Others keep running.
- An optional input missing: use the variant fitted without it, widen the uncertainty, lower the confidence label.
- Never fill a gap with zero. Never use pseudonymous or personal fields.
- Features use only what was known before the hour being predicted.

## 7. Objective profiles

Chosen per campaign in YAML, extending today's `objective`. A profile names the main outcome, weights, required metrics and limits.

| Profile | Optimises | Also watches |
|---|---|---|
| appointments | appointments per dial | kept rate, if supplied |
| sales | sales per dial | talk time |
| transfers | transfers, or closed transfers when the closer leg is visible | closer availability |
| collections-style contact | right-party contacts and commitments (new `commitment_statuses`) | kept rate; attempt limits stay with compliance |
| inbound-blend | the outbound outcome | inbound wait and abandonment as hard limits |

Status meanings become per campaign. If the chosen outcome has no data, the profile says so and recommends nothing.
It never switches to a different goal silently (training today falls back to sales or contact).

## 8. Models and the gate for ML

Interface: `fit(rows, as_of)`, `predict(context)` returning value, uncertainty and confidence, and `explain(context)`.
The current smoothed model, the naive model and the pacing rules are wrapped as baselines.
Models only predict. Actions still come from the balancer and pacer through the guardrails.

An ML model is used only after all of these, per profile:

1. **Time-split backtest:** at least 6 weekly folds; log-loss at least 1% better than the current statistical model, not only the naive one; no campaign more than 1% worse; calibration no worse.
2. **Simulator:** a new test mode scores its list choices against the hidden truth over 20 or more seeds, including drift and missing-metric scenarios. At least equal outcomes, drop rate under the soft target.
3. **Shadow:** at least 4 weeks and 200 decisions, logged beside the baseline, acting on nothing.
4. **Promotion** through the existing registry. Two bad weeks or any error: back to the baseline automatically.

It can never raise the drop ceiling, loosen a guardrail, touch protected campaigns or lists, or raise the dial level without measured drop data.

## 9. Self-management

- **Detect:** probe sources and pick the best one per metric.
- **Schedule:** collect hourly and poll live state every 60 seconds during dialing hours; no configuration needed.
- **Adapt to load:** if the dialer or database answers slowly or errors, double the interval (live up to 5 minutes), then step back when healthy. Time-limit queries; prefer a replica.
- **Retrain:** only on detected drift, or when new dials reach 25% of the training set. Promote only if better than the active model.
- **Data quality, each run:** coverage drops, unusual hourly volume, unknown statuses, impossible totals, clock gaps. Bad hours are excluded from training.
- **Drift, daily:** prediction error against its trailing level, and shifts in list or outcome mix.
- **Health report:** sent only when a person must act: collection stale, coverage lost, budget still exceeded, model demoted, guardrail hit repeatedly. Otherwise silent; `status` shows it on demand.

## 10. Decision log

A `decisions` table replaces the growing history file and records job, web, CLI and MCP recommendations alike:
time, campaign, hour, profile, model version, input coverage, confidence, prediction and uncertainty,
shadow prediction, recommended action, applied or not. After the hour closes, actual outcome and drop rate are filled in.
No lead ids, agent ids or phone numbers. Predicted versus actual for an unapplied action is labelled as not comparable.

## 11. Dependencies

Core stays requests, PyYAML, click and the standard library. `analytics` keeps pyarrow, pymysql and duckdb.
A new `ml` extra (scikit-learn) is imported only when an ML model is configured. If absent, the baseline runs.

## 12. Approved recommendations

All are reversible in config or before the slice that builds them.

1. Raw retention default 30 days; storage budget 2 GB.
2. Unsupplied old API values are set to NULL, after backing up the store.
3. Estimated drop data never raises the dial level.
4. Automated applying stays off by default, as today.
5. ML library: scikit-learn, one small gradient-boosted model first.
6. Collections-style commitments are configured statuses; "kept" is used only if a CRM supplies it.

## 13. Slices, smallest useful first

Each runs on synthetic data, with no live dialer.

| # | Slice | Done when |
|---|---|---|
| 1 | Missing is not zero; catalog; coverage command | An API-like synthetic source shows NULL and "not supplied", never 0; old stores migrate with a backup; database-source results are unchanged |
| 2 | Tiered retention, budget, pruning, size report | Simulated 100 seats for 400 days stays under budget; daily totals are unchanged by pruning; works without pyarrow; reports measured bytes per seat-day |
| 3 | Objective profiles, per-campaign statuses, commitments | Each of the five profiles gives an explained recommendation or a stated reason for none |
| 4 | Decision log and predicted versus actual | Every recommendation path writes one row; actuals fill in; a test proves no personal or id fields |
| 5 | Feature sets, model interface, quality and drift checks | Removing an optional metric lowers confidence; removing a required one disables only that model; current predictions are unchanged; injected faults are caught |
| 6 | Self-management | Slow source lengthens polling; retraining happens only on the two triggers; a forced failure falls back; a healthy week sends no report |
| 7 | More granular metrics: database first, then API, then web reports | Each new metric has a catalog entry, probe, synthetic data and coverage test; read-only access stays enforced |
| 8 | Simulator test mode, then ML in shadow, then promotion | A deliberately bad model is rejected at each gate; guardrail tests pass with a hostile model; promotion needs all gates |

**Biggest risk:** proof that ML helps may be weak. History only shows what operators chose to run, and the simulator
has a similar shape to the current model. Drift scenarios and shadow mode reduce this but do not remove it.
It is acceptable for the answer to be "keep the statistical model".
