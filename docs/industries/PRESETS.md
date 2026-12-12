# Writing and using industry presets

A preset is one YAML file in `vicikit/industries/presets/` (or any directory on `VICI_INDUSTRY_PRESETS`, which overrides
packaged presets of the same `name`). `vicikit/industries/schema.py` validates it strictly wherever a value would reach
VICIdial or encodes a legal limit: drop ceiling <= 3%, ring time >= 15 s, calling hours inside 08:00-21:00, no redial of
SALE/DNC/NI, tier shares sum to 1, QA weights sum to 100, one lab slot and campaign id per preset.

| Block | Purpose |
|---|---|
| `campaign` | dial method, pacing, hopper, lead order, ring time, AMD, recording, redial statuses |
| `statuses`, `funnel` | custom dispositions with flags (sale, dnc, callback ...) and the contact / qualify / conversion funnel the balancer optimises |
| `cadence` | speed to lead, max tries (per day), retry minutes by status, day-by-day schedule, recycle rule, callbacks, lead scoring |
| `lists` | up to 4 quality tiers (rank, age, consent rate and type, line mix, cost, simulator answer / conversion rates) |
| `compliance` | ruleset id for the compliance module, consent types, calling hours, state overrides, DNC sources, licensing, notes |
| `ivr`, `qa_scorecard`, `crm_pipeline`, `kpis`, `lead_sources` | inbound menu and queues, scored QA form (with critical items), CRM stages, planning KPI ranges, where leads come from |
| `generator` | industry fields of the fake lead (types: int float lognormal normal choice bool const expr date_ago pattern) |
| `components` | which platform components the industry wants and how (dialer, inbound, compliance, speech QA, CRM, balancer objective) |

Use it:

```bash
vici industries list
vici industries show collections
vici industries generate solar -n 100000 -o /tmp/solar.parquet --workers 4
vici industries docs                   # regenerates INDUSTRY_PRESETS.md (a test fails if it is stale)
```

Enable as a platform module with `modules: {industries: {}}` to get MCP tools `industries_list`, `industries_get`,
`industries_sample_leads`, `industries_profile` (a `campaigns:` entry for `core/profiles.py`).

All generated data is synthetic by construction: names from fake word lists, fictional 555-01xx or unassignable phone
numbers, `example.*` e-mail domains, `SYNTH-` consent certificates, `synthetic=1` on every row. Never import real leads
into this module's tests or fixtures.


## Loading a preset into the simulator or lab (by slot)

`lab.slot` (0..19) fixes the campaign id and the list ids (`3020 + 4*slot + tier index`), so a slot is a stable address.

```bash
set -a; . /workspace/vicidial-lab/credentials.env; set +a          # lab only; never paste credentials into chat or commits
vici -c config/lab.yaml industries slots                           # slot -> industry, campaign, lists
vici -c config/lab.yaml industries load 3 --leads 30               # dry run (default): prints the plan
vici -c config/lab.yaml industries load 3 --leads 30 --apply       # lists (inactive) + synthetic leads, campaign settings
vici -c config/lab.yaml industries load solar --create-campaign --apply   # also create the campaign via the lab admin form
vici -c config/lab.yaml industries load 1 --campaign LABCAMP2 --apply     # use an existing campaign (settings untouched)
vici -c config/lab.yaml industries unload 3 --apply                # remove the slot's lists and leads (campaign stays)
```

Guards: synthetic numbers only (555-01xx or unassignable exchanges, checked per row), loopback targets only, lists are created
inactive, dry run unless `--apply`, idempotent (a re-run reuses lists and skips duplicate leads). Programmatic use:
`vicikit.industries.loader.load(backend, slot_or_name, ...)`; for the mock simulator pass
`create_campaign=loader.mock_campaign_factory(mock.state.db)`. The dashboard page `/m/industries/` lists every preset with its
slot and lists, and `/m/industries/<name>` shows the full preset plus a deterministic synthetic lead sample. MCP: `industries_load_plan`
and `industries_slots` (read-only).
