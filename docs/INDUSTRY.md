# Industry benchmarks and compliance notes (US outbound)

Compiled Nov 29, 2026 (ET) for vicikit v0.4. This is engineering background for
how the framework's defaults were chosen. It is **not legal advice**; have
counsel confirm what applies to each client, state and campaign.

## What the framework enforces

| Rule | Source | vicikit behaviour |
|---|---|---|
| Abandon (drop) rate at most **3% of live-answered calls**, per campaign, over a rolling 30 days | FTC Telemarketing Sales Rule 16 CFR 310.4(b)(4)(i) and FCC 47 CFR 64.1200(a)(7) | `guardrails.max_drop_pct: 3.0` is a hard ceiling. Pacing steps the dial level down before it is reached (0.5 pt buffer, recent-hours spike check), never raises it while at or over the buffer, and refuses any `adaptive_dropped_percentage` above the ceiling. Per-campaign profiles can **tighten** it but never loosen it. |
| A call counts as abandoned if no live rep is connected **within 2 seconds** of the called party's completed greeting | same | The drop rate is computed as drops / (human-answered contacts + drops), which is the regulators' denominator, not drops / dials. |
| Abandoned calls must play a recorded message with the seller's name and phone number within 2 s, and ring **at least 15 s or 4 rings** before disconnecting an unanswered call | same | Not changed by vicikit. Check `drop_action`, the safe-harbor message and `dial_timeout` (>= 15 s) per campaign in VICIdial itself. |
| Keep records showing compliance | TSR safe harbor | Hourly drop rate, contacts and drops are stored per campaign/list in the analytics store; every change is audited with actor and login. |
| National DNC Registry: scrub at least **every 31 days**; honor company-specific DNC requests | TSR 310.4(b)(1)(iii), 310.4(b)(3)(iv) | `vici dnc scrub` bulk-scrubs lead files against federal/state/internal lists plus `vicidial_dnc`/`vicidial_campaign_dnc` (5M leads vs 2M DNC numbers in about 3 s with DuckDB). Schedule it as a job before loading lists. |
| Calling hours **8 am to 9 pm** called party's local time (some states are narrower) | TSR 310.4(c), TCPA 64.1200(c)(1) | Use VICIdial call times and state call-time rules; the balancer only recommends lists, never call times. |
| Consent revocation (TCPA) | FCC 26-67, effective **Nov 25, 2026** | The earlier "revoke all" rule never took effect; it was replaced. Revoking one category of *informational* robocalls now applies only to that category. Revoking *telemarketing* consent still stops all telemarketing robocalls/texts from that caller. Callers may designate an exclusive revocation channel. Opt-outs must still be processed promptly. Feed them into the internal DNC list so the scrubber picks them up. |
| State mini-TCPAs (e.g. Florida FTSA, Oklahoma TSA, Maryland) and state DNC lists | state law | Out of scope for the core. Add state DNC exports as extra `--blacklist` files, and protect affected campaigns with tighter per-campaign profiles. |

## Benchmarks used for defaults and sanity checks

| Metric | Typical range | Notes / source |
|---|---|---|
| Live connect rate (contacts / dials), US consumer outbound | median just under **7%**, middle half 3.5% to 9%+ | AL Performance, 35M Five9 dials, May to Jul 2026 |
| Contact rate, cold vs warm | 5 to 15% cold, 15 to 40% warm | Balto benchmark guide |
| Abandon rate | median about **2.5%**, best floors near 1%; operators often target under 2% | AL Performance 2026; Plura (predictive dialers) |
| Best hours | late morning and **5 to 6 pm local**; the first hour of the day is weakest | AL Performance hour-of-day curve. The list x hour x weekday model learns this per list instead of hard-coding it. |
| Agent utilization (talk / logged-in) | 50 to 70% predictive, 35 to 50% power dialing; some WFM sources quote 75 to 90% on a different denominator | Plura, Balto. vicikit reports utilization as (talk + dispo) / logged-in and shows the denominator. |
| Agent wait between calls | about 5 to 15 s is a common predictive target | Default `target_wait_sec: 10`, tolerance 3 s, configurable per campaign profile |
| Conversion per contact | widely variable; UK survey mean 16% (sales + collections) | MaxContact 2025 KPI report. Success definitions (sale / appointment / transfer) are not comparable across floors, which is why the objective and statuses are configurable. |
| Average handle time | sales often 4 to 5 min; collections 8 to 9 min | MaxContact 2025 |

## Sources

- 16 CFR Part 310 (Telemarketing Sales Rule), https://www.ecfr.gov/current/title-16/chapter-I/subchapter-C/part-310
- 47 CFR 64.1200, https://www.ecfr.gov/current/title-47/chapter-I/subchapter-B/part-64/subpart-L/section-64.1200
- FCC 26-67, "Enhancing the Ability of Consumers To Control the Robocalls", Federal Register Oct 26 2026, https://www.federalregister.gov/documents/2026/10/26/2026-21821/enhancing-the-ability-of-consumers-to-control-the-robocalls
- TCPA.com: revoke-all delay and replacement, https://tcpa.com/articles/fcc-delayed-the-revoke-all-opt-out-rule-to-january-2027-then-replaced-it/
- AL Performance, Outbound Contact Centre Benchmarks (2026), https://alperformance.co.uk/insights/outbound-benchmarks
- Balto, outbound call center metrics, https://www.balto.ai/blog/outbound-call-center-performance-metrics/
- Plura, predictive dialer utilization, https://www.plura.ai/articles/predictive-dialer-agent-utilization
- MaxContact UK KPI Benchmark Report 2025, https://go.maxcontact.com/hubfs/eBooks%20and%20Reports/MaxContact%20KPI%20Benchmark%20Report%202025-6.pdf
