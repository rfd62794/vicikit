# Industry presets

Generated from `vicikit/industries/presets/*.yaml` by `vici industries docs`; do not hand-edit.
All lead data is synthetic (fictional 555-01xx or unassignable numbers, `example.*` e-mail domains). KPI ranges are planning assumptions from public benchmarks, not measurements; verify legal notes with counsel.

## Summary

| Industry | Campaign | Out/In | Dial method | Speed to lead | Max tries (per day) | Objective | Ruleset | Lead tiers |
|---|---|---|---|---|---|---|---|---|
| Final expense life insurance (`final_expense`) | `IFEX` | 70/30 | ADAPT_TAPERED | 60 s | 10 (3) | sale | tcpa_telemarketing | fresh, transfer, mailer, aged |
| Medicare Advantage / Supplement and ACA health (`medicare_aca`) | `IMEDI` | 35/65 | RATIO | 120 s | 6 (2) | sale | cms_medicare | inbound_ppc, brc, web_request, aged_request |
| Auto and home (P&C) insurance (`auto_home_insurance`) | `IPNC` | 65/35 | ADAPT_TAPERED | 30 s | 8 (3) | sale | tcpa_telemarketing | realtime, renewal, transfer, aged |
| Residential solar (`solar`) | `ISOLAR` | 85/15 | ADAPT_TAPERED | 60 s | 12 (3) | appointment | tcpa_telemarketing | exclusive, shared, transfer, aged |
| Home services (HVAC, roofing, plumbing, windows) (`home_services`) | `IHOME` | 45/55 | RATIO | 60 s | 6 (3) | appointment | tcpa_telemarketing | marketplace, ppc_call, past_customers, storm |
| Debt settlement / debt relief (`debt_settlement`) | `IDEBT` | 40/60 | ADAPT_TAPERED | 45 s | 14 (4) | sale | tsr_debt_relief | web_fresh, inbound_call, warm, aged |
| Mortgage purchase and refinance (`mortgage_refi`) | `IMORT` | 60/40 | RATIO | 30 s | 15 (5) | sale | tcpa_telemarketing | exclusive, shared, client, aged |
| Accounts receivable and debt collections (`collections`) | `ICOLL` | 80/20 | RATIO | 600 s | 7 (1) | value | fdcpa_regf | early, late, portfolio, aged_portfolio |
| Healthcare appointment scheduling and reminders (`healthcare_scheduling`) | `IHLTH` | 45/55 | RATIO | 300 s | 5 (1) | appointment | hipaa_patient | reminder, noshow, caregap, recall |
| Education enrollment (colleges, trade and online programs) (`education_enrollment`) | `IEDU` | 80/20 | RATIO | 60 s | 16 (3) | appointment | tcpa_telemarketing | exclusive, shared, inbound, aged |
| Travel (booking, cruise, vacation packages and membership) (`travel`) | `ITRAV` | 35/65 | RATIO | 120 s | 10 (2) | sale | tcpa_telemarketing | quote, inbound, member, aged |
| Utilities and telecom (energy retail, broadband, wireless) (`utilities_telecom`) | `IUTIL` | 35/65 | RATIO | 120 s | 8 (2) | sale | existing_customer | movers, renewals, winback, base |
| SaaS inbound support and customer success (`saas_support`) | `ISAAS` | 15/85 | INBOUND_MAN | 300 s | 4 (2) | contact | existing_customer | enterprise, midmarket, smb, free |
| Nonprofit fundraising (donor acquisition, renewal and monthly giving) (`nonprofit_fundraising`) | `INPRO` | 75/25 | RATIO | 900 s | 6 (1) | value | charitable | major, active, lapsed, acq |

## Details

### Final expense life insurance (`final_expense`)

Small whole-life / burial policies ($5k-$35k face) sold by phone to seniors 50-85. Mostly outbound to real-time web, Facebook and direct-mail leads plus bought live transfers and inbound calls; agents quote and submit a carrier application on the call (sale), or book a callback with the decision maker.

- **Components:** dialer modes: ADAPT_TAPERED, RATIO, MANUAL callbacks; inbound: inbound sales queue for pay-per-call and transfers, callback overflow; compliance: PEWC check, state calling windows, FL/OK 3-per-24h, DNC scrub every 31 days; speech qa: scorecard on every sale + 10% sample, flag misrepresentation phrases; crm: policy pipeline with carrier status and chargeback watch; balancer objective: sale
- **Lead handling:** day 0: 0 min, +10 min, +4 h; days 1-3: 2/day (late morning, 4-7 pm local); days 4-14: 1 every other day. Callbacks: agent-owned (USERONLY) callbacks within 48 h; spouse/decision-maker follow-ups ranked first
- **Dispositions:** `SALE` App submitted, `QUOTED` Quoted - thinking it over, `FUP` Follow up - spouse decides, `NQAGE` Not qualified - age, `NQHLTH` Not qualified - health, `HASCOV` Already has coverage, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** Autodialed / prerecorded calls to cell phones need prior express written consent (TCPA 47 CFR 64.1200(a)(2)); one-to-one consent rule was vacated (11th Cir. 2025), bundled consent still must be clear and unmistakable. Senior consumers; many states have senior-specific suitability and replacement rules for life insurance.
- **Fake lead fields:** age, gender, face_amount, smoker, health_tier, has_existing_policy, monthly_budget_usd, beneficiary
- **Planning KPIs:** contact_rate 0.15-0.35, close_rate_per_contact 0.08-0.2, placement_rate 0.6-0.8, aht_sec 900-1800, cost_per_sale_usd 150-450

### Medicare Advantage / Supplement and ACA health (`medicare_aca`)

Licensed agents (TPMOs) enrolling Medicare beneficiaries in MA/PDP/Medigap and under-65s in ACA marketplace plans. Heavily inbound (TV/digital pay-per-call) because CMS bans unsolicited calls; outbound only to consumers who asked to be contacted (business reply cards, web requests) and to existing clients for plan business. Seasonal peaks: AEP Oct 15-Dec 7, ACA OEP Nov 1-Jan 15.

- **Components:** dialer modes: inbound queues (primary), RATIO for requested-contact callbacks, MANUAL; inbound: seasonal IVR (Medicare / ACA / service), skills routing by certification and language, virtual hold callbacks; compliance: CMS unsolicited-contact block (consent or inbound required), SOA-before-appointment gate, 6-year recording retention, plan-business opt-out list; speech qa: 100% scoring for TPMO disclaimer and SOA (critical), prohibited-term detection; crm: enrollment pipeline with effective date and 12-month retention; balancer objective: sale
- **Lead handling:** only consumers who requested contact (BRC/web/inbound); day 0 x2, days 1-5 x1; stop at 6 attempts or opt-out. Callbacks: SOA must be agreed and recorded before the personal marketing appointment (no 48 h wait from CY2027)
- **Dispositions:** `ENRL` Enrolled, `SOA` SOA recorded - appointment, `SOAREQ` SOA requested - call back, `APPT` Personal appointment set, `NOTELG` Not eligible / no SEP, `KEEPPL` Keeping current plan, `DNCMED` Do not contact (CMS opt-out)
- **Compliance:** 42 CFR 422.2264 / 423.2264 bans unsolicited telephone contact (cold calls, robocalls, texts, voicemails), including calls based on referrals; a call is not unsolicited if the beneficiary gave consent or initiated contact. From CY2027 (marketing from Oct 1 2026) the SOA must be agreed and recorded before the personal marketing appointment; the 48-hour wait is removed; the TPMO disclaimer must be said before benefits are discussed.
- **Fake lead fields:** age, product_line, current_coverage, t65_days, sep_trigger, rx_count, household_size, income_fpl_pct, preferred_language
- **Planning KPIs:** contact_rate 0.25-0.5, enroll_rate_per_contact 0.1-0.3, inbound_conversion 0.2-0.4, aht_sec 1800-3600, service_level 80/30 in AEP

### Auto and home (P&C) insurance (`auto_home_insurance`)

Personal lines agencies and captives quoting auto, home and bundles. Speed-to-lead on real-time comparison-site leads decides most sales (leads are shared with several agencies); renewals and cross-sell to existing policyholders are the warm side.

- **Components:** dialer modes: ADAPT_TAPERED, RATIO; inbound: sales / claims / service IVR with claims priority; compliance: PEWC for cell autodial, EBR window tracking for policyholders, state hours; speech qa: scorecard on bound policies, rate-guarantee phrase detection; crm: quote-to-bind pipeline with renewal dates; balancer objective: sale
- **Lead handling:** day 0: instant, +5 min, +1 h, evening; days 1-2 x2; day 7 and day 25 (pre-renewal) x1. Callbacks: quoted prospects re-called 30 days before their current policy renewal date
- **Dispositions:** `SALE` Bound policy, `QUOTED` Quoted - follow up, `BUNDLE` Bound bundle (auto+home), `PRICE` Price too high, `BOUGHT` Already bought elsewhere, `NQDRV` Not qualified - driving record, `WN` Wrong number
- **Compliance:** Established business relationship (policyholders) covers DNC-registered landlines for telemarketing for 18 months after the last transaction, but not autodialed calls to cell phones without consent. Comparison-site leads are typically sold to several agencies; speed to lead is the main lever.
- **Fake lead fields:** product, vehicles, drivers, current_carrier, months_insured, incidents_3y, homeowner, home_value_est, home_value_usd, renewal_in_days, credit_tier
- **Planning KPIs:** contact_rate 0.2-0.4, quote_rate 0.5-0.7, close_rate_per_quote 0.1-0.25, aht_sec 600-1200

### Residential solar (`solar`)

Homeowner solar (and battery) appointment setting. Setters qualify homeowner status, roof, shade, utility bill and credit, then book an in-home or virtual consultation for a closer. Leads are often shared with 2-4 installers, so speed to lead and a high callback cadence drive results.

- **Components:** dialer modes: ADAPT_TAPERED, RATIO, MANUAL (closers / confirmations); inbound: callback-return IVR, appointment change queue; compliance: PEWC certificate check per lead, litigator scrub, state hours and FL/OK/MD 3-per-24h; speech qa: score all sets, flag "free solar" / "government program" phrases; crm: appointment-to-install pipeline, no-show reset tasks; balancer objective: appointment
- **Lead handling:** day 0: instant, +5 min, +30 min, evening; days 1-5 x2; days 6-21 every 2-3 days; aged lists 8-12 touches. Callbacks: no-shows re-set within 24 h; confirm appointments the evening before and 2 h prior
- **Dispositions:** `APPT` Consultation booked, `SALE` Contract signed, `QUAL` Qualified - needs spouse, `RENTER` Renter / not owner, `SHADE` Roof / shade disqualified, `LOWBIL` Bill too low, `HASSOL` Already has solar, `NOSHOW` Appointment no-show - reset
- **Compliance:** Solar is a frequent TCPA litigation target; keep consent certificate (form URL, timestamp, text) per lead and scrub litigators. Shared leads: consent must name or clearly cover the calling installer (bundled consent allowed post IMC v. FCC, but must be clear and unmistakable).
- **Fake lead fields:** homeowner, home_value_usd, roof_age_years, roof_type, roof_facing, shade, avg_electric_bill_usd, utility, credit_band, interest, est_system_kw
- **Planning KPIs:** contact_rate 0.15-0.35, set_rate_per_contact 0.08-0.2, show_rate 0.55-0.75, close_rate_per_sit 0.15-0.3, cost_per_appointment_usd 150-600

### Home services (HVAC, roofing, plumbing, windows) (`home_services`)

Local contractors booking service calls, replacement estimates and maintenance-plan renewals. Mostly inbound (search, pay-per-call, marketplace leads) with outbound speed-to-lead on marketplace leads, storm-response and membership renewal campaigns. Conversion is a booked estimate or service visit.

- **Components:** dialer modes: inbound queues (primary), RATIO for marketplace speed-to-lead, MANUAL for estimate follow-up; inbound: emergency-first IVR, booking and account queues, after-hours on-call overflow; compliance: consent check per list tier, manual-only for no-consent data, DNC; speech qa: booking-rate and fee-disclosure scorecard on all inbound calls; crm: field-service pipeline (booked to completed), memberships; balancer objective: appointment
- **Lead handling:** marketplace leads: instant, +5 min, +1 h, evening; then daily x3. Unsold estimates: day 2, 7, 21. Memberships: 30/14/3 days before expiry. Callbacks: emergency (no heat / leak) routed to dispatcher queue immediately
- **Dispositions:** `APPT` Estimate / service booked, `SALE` Job sold on call, `MEMBER` Maintenance plan renewed, `ESTFU` Estimate given - follow up, `OOA` Out of service area, `HIRED` Hired another contractor, `PRICE` Price shopping only
- **Compliance:** Data-list (cold) records without consent may only be called manually and only if not on DNC; never autodial cell phones without consent. Storm-chasing rules - several states restrict post-disaster solicitation of roofing work.
- **Fake lead fields:** trade, job_type, system_age_years, homeowner, home_sqft, est_ticket_usd, member, urgency
- **Planning KPIs:** booking_rate_inbound 0.6-0.85, contact_rate_outbound 0.3-0.5, estimate_close_rate 0.3-0.5, aht_sec 240-480, service_level 80/20

### Debt settlement / debt relief (`debt_settlement`)

Enrolling consumers with unsecured debt into a settlement program. Mostly inbound (response to ads, mail and lead-form call-ins) with outbound speed-to-lead on form fills. The Telemarketing Sales Rule's debt-relief provisions apply to inbound calls too, so the disclosures, the no-advance-fee rule and the dedicated-account rule are the core of the compliance design. Conversion is a signed enrollment (with a sale status after the welcome call and a first deposit scheduled).

- **Components:** dialer modes: ADAPT_TAPERED, RATIO, MANUAL (verification and welcome calls); inbound: DID-per-campaign sales queue with callback overflow, client-services queue; compliance: TSR debt-relief disclosure gate, no advance fee check on billing, state license table, 3-per-24h in FL/OK/MD; speech qa: 100% scoring of enrollment calls for the fee and credit-risk disclosures (critical); crm: enrollment pipeline with document tracking, deposit schedule, attrition watch; balancer objective: sale
- **Lead handling:** day 0: instant, +5 min, +1 h, evening; days 1-3 x3 across morning/lunch/evening; days 4-14 daily then every other day; aged 8-10 touches in 4 weeks. Callbacks: document-collection callbacks booked with a specific day and hour; 2-hour reminder SMS only to numbers with texting consent
- **Dispositions:** `ENROLL` Enrolled - docs sent, `QUAL` Qualified - needs docs, `FUP` Follow-up pending, `LOWDBT` Debt below minimum, `SECURD` Secured debt only, `BKRPT` In bankruptcy, `AFFORD` Cannot afford program, `DIYING` Handling it on their own, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** TSR debt relief (16 CFR 310.4(a)(5)): no fee before at least one debt is settled, the consumer agrees to the settlement, and a payment is made. This applies to inbound calls as well. Required disclosures before enrollment (310.3(a)(1)(viii)): time to results, fee, the savings threshold used for success, and that stopping creditor payments can hurt credit and lead to collections or lawsuits.
- **Fake lead fields:** unsecured_debt_usd, creditors, avg_apr_pct, debt_mix, delinquent_accounts, monthly_income_usd, hardship, credit_band, in_bankruptcy, est_monthly_deposit_usd
- **Planning KPIs:** contact_rate 0.2-0.4, enroll_rate_per_contact 0.04-0.12, first_deposit_rate 0.55-0.8, attrition_6mo 0.2-0.4, cost_per_enrollment_usd 350-1200

### Mortgage purchase and refinance (`mortgage_refi`)

Loan officers working purchase and refinance leads. Speed to lead is everything: rate-shopping borrowers submit to several lenders and the first lender to reach them wins the application. Outbound speed-to-lead with a short, dense contact cadence, plus an inbound rate-quote line and a past-client / portfolio retention campaign. Conversion is a completed application (1003) with a locked rate as the stretch goal.

- **Components:** dialer modes: RATIO (low level for fast human answer), MANUAL (click-to-call for fresh leads); inbound: rate-quote queue with skills by state license, processor status line, servicing queue; compliance: PEWC certificate check, NMLS state-license gate, 24-month recording retention, trigger-lead suppression list; speech qa: score application calls for rate-claim and affiliation phrases (critical), disclosure timing; crm: loan pipeline with milestone dates and rate-drop alerts; balancer objective: sale
- **Lead handling:** minute 0, +2 min, +15 min, +1 h, evening; days 1-2 x3; days 3-10 daily; days 11-30 every 3 days; then monthly rate-drop reminders. Callbacks: rate-follow-up callbacks fire when the market moves 25 bp below the quoted rate; document callbacks have a named date
- **Dispositions:** `APPL` Application taken, `LOCK` Rate locked, `RATEFU` Quoted - rate follow-up, `DOCS` Pre-qual - needs documents, `CREDIT` Credit not qualifying, `NOEQTY` Insufficient equity, `OOSTAT` State not licensed, `OTHERL` Went with another lender, `RATEHI` Rate not low enough, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** CFPB Mortgage Advertising rule (Reg N, 12 CFR 1014): no misrepresenting rates, fees, government affiliation or the lender's identity; keep call recordings and advertising records 24 months. Trigger leads: the Homebuyers Privacy Protection Act (2025) restricts credit-bureau 'trigger' lead sales; do not buy or call trigger lists unless the consumer opted in (confirm current effective rules with counsel).
- **Fake lead fields:** loan_purpose, home_value_usd, ltv_pct, loan_balance_usd, credit_score, current_rate_pct, occupancy, property_type, employment, veteran, timeline_days
- **Planning KPIs:** contact_rate 0.2-0.45, application_rate_per_contact 0.08-0.2, funded_rate_per_application 0.5-0.75, aht_sec 420-1200, cost_per_funded_loan_usd 800-3500

### Accounts receivable and debt collections (`collections`)

First-party and third-party consumer collections: early-stage reminders, pre-charge-off recovery, and purchased-portfolio recovery. Outbound dominates, paced by Regulation F's call-frequency limits instead of by connect rate, with an inbound payment / arrangement line. The conversion is a promise-to-pay (PTP) or payment taken on the call; the design objective is dollars collected per compliant attempt.

- **Components:** dialer modes: RATIO (low), MANUAL (negotiation), preview for sensitive accounts; inbound: payment and arrangement IVR with PCI-scoped payment capture, dispute queue; compliance: Reg F frequency governor (7-in-7), hours by consumer local time, cease and attorney suppression, reassigned-number check, validation-notice tracker; speech qa: 100% of calls for Mini-Miranda, threats, third-party disclosure; auto-code disputes and cease; crm: account ledger, promise-to-pay tracker, dispute and validation timers; balancer objective: value
- **Lead handling:** Reg F 7-in-7: no more than 7 call attempts per account in any 7 consecutive days, and none within 7 days after a telephone conversation about that debt; vary time of day; PTP reminders on the due date. Callbacks: consumer-requested callbacks honored at their stated time (not counted against the frequency cap only if consumer-initiated); PTP follow-up the day after the promised date
- **Dispositions:** `PAID` Paid in full on call, `PTP` Promise to pay, `PLAN` Payment plan set up, `BROKEN` Broken promise, `RPC` Right party - no commitment, `DISPUT` Disputed - validation needed, `CEASE` Cease communication, `ATTY` Represented by attorney, `DECEAS` Deceased, `BKRPT` Bankruptcy filed, `WPC` Wrong party contact, `LMSG` Limited-content message left
- **Compliance:** Reg F 12 CFR 1006.14(b)(2): presumption of harassment above 7 attempts in 7 consecutive days per debt, or a call within 7 days after a telephone conversation about that debt; hours 8:00-21:00 consumer's local time unless the consumer agrees. Validation notice within 5 days of first communication (1006.34), with a model-form itemization date and dispute period; stop collection on disputes until verified.
- **Fake lead fields:** original_creditor_type, balance_usd, days_past_due, prior_ptp_count, prior_broken_ptp, attempts_last_7d, has_attorney, bankruptcy_flag, dispute_on_file, preferred_contact, sol_expired
- **Planning KPIs:** right_party_contact_rate 0.08-0.25, ptp_rate_per_rpc 0.2-0.4, ptp_kept_rate 0.55-0.75, liquidation_rate_12mo 0.03-0.15, complaints_per_10k_accounts 1-8

### Healthcare appointment scheduling and reminders (`healthcare_scheduling`)

Patient access center for a clinic network: inbound scheduling, rescheduling and triage routing, plus outbound appointment reminders, no-show recovery, care-gap outreach (screenings, annual wellness) and recall lists. Compliance centers on HIPAA minimum-necessary and the TCPA healthcare-message conditions. Conversion is a booked or confirmed visit; the KPI that matters is a lower no-show rate and a fuller schedule.

- **Components:** dialer modes: RATIO (low) for reminders, MANUAL / preview for no-show recovery, inbound scheduling queue; inbound: skills IVR (scheduler, nurse, billing, refill), language routing, virtual hold callback, waitlist fill; compliance: HIPAA minimum-necessary prompts, TCPA healthcare frequency governor (1/day, 3/week), PHI-free voicemail scripting, BAA-scoped recording; speech qa: identity verification and PHI-in-voicemail detection (critical), red-flag symptom escalation; crm: patient outreach ledger with confirm / reschedule outcomes, no-show recovery pipeline; balancer objective: appointment
- **Lead handling:** reminders 7 days, 2 days and 1 day prior (voice or text per preference); no-show outreach same day and +3 days; care-gap outreach 3 touches over 2 weeks, quarterly recall. Callbacks: patient-requested callback at the stated time; waitlist backfill calls within 10 minutes of a cancellation
- **Dispositions:** `BOOKED` Appointment booked, `CONFRM` Appointment confirmed, `RESCH` Rescheduled, `CANCEL` Cancelled by patient, `NOSHOW` No-show outreach pending, `TRIAGE` Transferred to nurse triage, `NOTPAT` Not the patient, `MOVED` Moved or transferred care, `PHONLY` Prefers portal or text, `VMNPHI` Voicemail - no PHI left, `WN` Wrong number
- **Compliance:** HIPAA Privacy Rule: appointment reminders are treatment communications, but disclose the minimum necessary; verify identity (two identifiers) before discussing PHI; leave voicemails with no diagnosis, treatment or lab details. TCPA healthcare exemption for wireless: calls and texts must be free to the recipient, to the number given by the patient, limited to 1 per day and 3 per week, brief, and must offer a simple opt-out (47 CFR 64.1200(a)(9)); marketing or billing content falls outside it.
- **Fake lead fields:** appt_type, insurance, patient_age, last_visit_days, no_show_history, days_to_appt, preferred_channel, language, care_gap, transport_barrier
- **Planning KPIs:** contact_rate 0.3-0.6, confirmation_rate 0.6-0.85, no_show_rate 0.05-0.2, abandon_rate 0.03-0.1, schedule_fill_rate 0.8-0.95

### Education enrollment (colleges, trade and online programs) (`education_enrollment`)

Admissions advisors converting prospective students from web inquiries, financial-aid and program-info requests into scheduled interviews, applications and starts. Speed to lead and persistent multi-channel follow-up over several weeks drive results; the funnel runs inquiry, advisor conversation, application, admit, enroll and start. Compliance centers on consent, truthful program claims and the Title IV incentive-compensation ban.

- **Components:** dialer modes: RATIO, MANUAL (advisor-led interviews); inbound: program-info and financial-aid queues, callback overflow, SMS handoff for application links; compliance: PEWC check naming the school, state-authorization suppression, call-hours by lead state, scorecard excludes enrollment-count pay; speech qa: score 100% of application-driving calls for guarantee and affiliation phrases (critical); crm: admissions funnel with start-date cohorts and retention check; balancer objective: appointment
- **Lead handling:** day 0: instant, +10 min, +2 h; days 1-4 x2 (morning and early evening); days 5-14 daily; days 15-45 every 3 days; align to next start-date deadline. Callbacks: application and FAFSA callbacks scheduled with the student at an agreed time; start-date deadline reminders at 14, 7 and 2 days
- **Dispositions:** `ENROLL` Enrolled - start date set, `APPSUB` Application submitted, `INTVW` Admissions interview set, `APPSTR` Application started, `FAFSA` Financial aid pending, `NOTELG` Not eligible for program, `OOSTAT` State not authorized, `COST` Cost or schedule concern, `OTHSCH` Chose another school, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** Title IV schools: no commissions, bonuses or other incentive payments based on securing enrollments (34 CFR 668.14(b)(22)); advisor scorecards must not tie pay to enrollment counts. Truthful program claims: do not guarantee jobs, salary, transferability of credits, accreditation outcomes or loan forgiveness; use published outcome disclosures (gainful-employment-style and state-required).
- **Fake lead fields:** program, modality, education_level, age, start_window_days, funding_plan, military_affiliated, employed, wants_info_only
- **Planning KPIs:** contact_rate 0.25-0.5, application_rate_per_contact 0.1-0.25, enroll_rate_per_application 0.3-0.6, start_rate_per_enroll 0.7-0.9, cost_per_start_usd 250-2500

### Travel (booking, cruise, vacation packages and membership) (`travel`)

Travel sales and service: inbound reservations and itinerary changes (high ticket, long consideration, sharp seasonality), outbound follow-up on quote requests and abandoned searches, and loyalty / membership renewal. Vacation-club and "free trip" outbound telemarketing is the most regulated corner of the vertical and is excluded here; the preset covers legitimate agency and cruise-line style selling.

- **Components:** dialer modes: RATIO (low), MANUAL (consultant outbound), inbound reservations queue; inbound: skills IVR (sales, change/cancel, membership) with seasonal call-surge overflow and virtual hold; compliance: TSR price/refund disclosure gate, seller-of-travel state table, excluded timeshare scripts, PEWC check; speech qa: price-and-policy disclosure scoring (critical), upsell pressure detection; crm: trip pipeline with deposit and final-payment dates, post-trip rebooking; balancer objective: sale
- **Lead handling:** day 0: instant and +1 h; day 1; day 3; day 7; then weekly until hold or fare-expiry deadline; seasonal waves (Jan wave season, summer, holiday). Callbacks: quote follow-ups at 2 days and at fare-hold expiry; final-payment reminders 75 and 45 days before departure; post-trip callback for review and rebook
- **Dispositions:** `BOOKED` Trip booked - deposit taken, `QUOTED` Quote sent - follow up, `HOLD` Option hold placed, `MEMBER` Membership renewed, `DATES` Dates not set, `PRICE` Price too high, `BOOKON` Booked online elsewhere, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** TSR 16 CFR 310.3(a)(1): disclose total cost, material restrictions and refund policy before payment; for prize or free-trip offers disclose odds, no-purchase-necessary and the conditions. Vacation-club / timeshare outbound and free-trip promotions are excluded from this preset because of high deception risk; run them only with counsel and a dedicated rule pack.
- **Fake lead fields:** trip_type, party_size, departure_window_days, budget_usd, destination, loyalty_tier, prior_trips, needs_insurance, flexible_dates
- **Planning KPIs:** contact_rate 0.2-0.45, close_rate_per_quote 0.1-0.3, average_booking_value_usd 2500-9000, inbound_conversion 0.2-0.4, cost_per_booking_usd 40-300

### Utilities and telecom (energy retail, broadband, wireless) (`utilities_telecom`)

Customer acquisition, retention and service for energy retailers, internet and wireless providers. Inbound service and sales is the largest piece (moves, billing, outages, new service), with outbound win-back, renewal and upgrade campaigns to the existing base. Switching a customer's provider needs verified authorization, so third-party verification and the CPNI rules shape the call flow.

- **Components:** dialer modes: RATIO for renewals and win-back, MANUAL / click-to-call for movers, inbound sales and service queues; inbound: skills IVR (sales, billing, outage, retention), outage message and call deflection, retention-save queue; compliance: TPV transfer gate before enrollment, CPNI authentication prompt, EBR window tracker, state PUC licensed-territory check; speech qa: authentication and price-disclosure scoring (critical), save-offer coverage; crm: account view with contract end date and churn risk, retention offer ledger; balancer objective: sale
- **Lead handling:** win-back and renewal: 60 / 30 / 7 days before contract end; move leads: day 0 and +1 day; upgrade offers 3 touches over 10 days; outage apology callbacks within 24 h. Callbacks: decision-maker callbacks booked for evenings; TPV pending retried hourly until completed or customer declines
- **Dispositions:** `SALE` Sale - TPV complete, `TPVPEN` Sale - TPV pending, `RETAIN` Retained at current plan, `UPGR` Upgrade accepted, `DECIDR` Not the account holder, `NOSVC` No service at address, `COMPET` Contract with competitor, `HAPPY` Satisfied - no change, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** Switching a customer's carrier requires verified authorization (FCC slamming rules, 47 CFR 64.1120); retail energy enrollments need third-party verification in most states. Do not enroll without it. CPNI (47 CFR 64.2001 ff.): authenticate callers before sharing account data and use CPNI for marketing only under the carrier's approval and opt-out process.
- **Fake lead fields:** service_type, customer_tenure_months, monthly_bill_usd, contract_end_in_days, churn_risk, autopay, paperless, support_tickets_90d, competitor_offer_known, moving_soon
- **Planning KPIs:** contact_rate 0.2-0.45, sale_rate_per_contact 0.06-0.18, tpv_pass_rate 0.85-0.97, save_rate_retention 0.25-0.5, first_call_resolution 0.65-0.85

### SaaS inbound support and customer success (`saas_support`)

B2B software support desk: inbound phone, with priority routing by plan and severity, plus proactive outbound for onboarding, renewals, churn-risk and incident follow-up. The service goal is first-contact resolution inside an SLA; "conversion" means a resolved issue, a completed onboarding, or a renewal saved. Calls are business-to-business with account-level context, so the design leans on routing, SLAs and CSAT rather than dialing aggressiveness.

- **Components:** dialer modes: INBOUND_MAN (agent-initiated callbacks), RATIO off, MANUAL for CSM outreach; inbound: priority skills routing (plan x severity), screen-pop from account, virtual hold callback, after-hours follow-the-sun overflow; compliance: recording-notice gate, identity verification prompt, PCI pause-and-resume for payments; speech qa: score 100% of P1 calls, 10% sample otherwise; credential-phrase detection (critical); crm: account health, ticket timeline, renewal pipeline with churn-risk alerts; balancer objective: contact
- **Lead handling:** P1: callback within 15 min; P2 within 1 h; P3 within 1 business day; onboarding day 1, 7 and 30; renewal 90 / 60 / 30 days; CSAT callback after P1 or detractor survey. Callbacks: virtual-hold callbacks within SLA; incident follow-up when the fix ships
- **Dispositions:** `RESOLV` Resolved on call, `ESCAL` Escalated to tier 2, `FUP` Follow-up scheduled, `ONBRD` Onboarding session done, `RENEW` Renewal confirmed, `CHURN` Cancelling - save declined, `BUG` Known bug - workaround, `FEAT` Feature request logged, `NOANS` No answer - left voicemail, `WN` Wrong contact
- **Compliance:** B2B calls to business lines are generally outside the TSR DNC provisions, but calls to mobile numbers of individuals still follow TCPA consent; proactive outreach uses contact details the customer provided for account purposes. Disclose recording at the start of every call (all-party-consent states such as CA, FL, IL, WA) and again if the call transfers to another recorded line.
- **Fake lead fields:** company_size, plan, arr_usd, seats, severity, issue_category, health_score, renewal_in_days, open_tickets, csat_last
- **Planning KPIs:** first_contact_resolution 0.6-0.8, csat 0.8-0.95, avg_speed_of_answer_sec 20-60, abandon_rate 0.03-0.08, p1_response_sla_met 0.95-1

### Nonprofit fundraising (donor acquisition, renewal and monthly giving) (`nonprofit_fundraising`)

Call-center fundraising for a charity or its professional fundraiser: lapsed-donor reactivation, annual renewal, upgrade to monthly (sustainer) giving, event and disaster-appeal calls, and inbound donor service. Conversion is a pledge or a card or ACH gift taken on the call. Telemarketing rules for charities differ from commercial sales; donor stewardship and complaint handling matter as much as yield.

- **Components:** dialer modes: RATIO, preview for mid-level donors, MANUAL (stewardship and pledge fulfilment); inbound: donor-services and gift-processing IVR, sustainer management, receipt requests; compliance: state solicitation-registration gate, internal DNC with donor-request reason codes, PCI pause-and-resume, no-ask rules for hardship and deceased; speech qa: score 100% for disclosure, impact claims and pressure; sample for tone; crm: donor pipeline (RFM score, gift history, pledge tracking, sustainer billing status); balancer objective: value
- **Lead handling:** renewal: 3 attempts over 10 days, evenings 5-8:30 pm and Saturday mornings; lapsed donors: 4 attempts over 3 weeks; pledge-fulfilment reminder at +7 days; disaster appeals within 72 h. Callbacks: donor-chosen callback times honored; follow-up to 'will give by mail' at +14 days with the response device ID
- **Dispositions:** `GIFT` Gift taken on call, `PLEDGE` Pledge - to be fulfilled, `MONTHL` Monthly sustainer signup, `MAYBE` Considering - follow up, `MAILIT` Will give by mail or web, `NOGIFT` Declined this time, `HARDSH` Hardship - no ask, `DECEAS` Donor deceased, `NOCALL` Do not call - donor request, `NOANS` No answer - left voicemail, `WN` Wrong number
- **Compliance:** TSR 16 CFR 310.4(e) applies to for-profit fundraisers calling on behalf of a charity: promptly disclose the charity's identity and that the purpose is a charitable contribution; do not misrepresent how funds are used; honor the charity's internal do-not-call list. Tax-exempt nonprofits calling on their own behalf are outside the national DNC Registry, but state laws, state registration and the internal do-not-call list still apply; autodialed calls to cell phones still need prior express consent.
- **Fake lead fields:** last_gift_usd, gifts_count, lifetime_giving_usd, lapsed_months, sustainer, cause, channel_origin, donor_age, event_attendee, suggested_ask_usd
- **Planning KPIs:** contact_rate 0.15-0.3, contribution_rate_per_contact 0.08-0.2, average_gift_usd 35-120, pledge_fulfilment_rate 0.7-0.9, sustainer_retention_12mo 0.8-0.9

