## v166 — Email wording and repair-start visibility

- Production Summary email Performance explanation now uses the label **Actual Output** instead of “Eligible actual output”; the numeric formula remains unchanged.
- Removed the long first 07:00–09:00 setup/proration paragraph from the email explanation. The concise Availability and Performance arithmetic remains.
- Narrowed the First Board / 1st 5 confirmation table's Downtime Derivation column to 14% and allocated 25% width to Operator Remarks.
- Added **Start of Repair Time** to the daily email's Official Downtime and Andon downtime detail tables. Official/manual rows use `repair_start_at` with `time_responded` fallback; Raw Andon rows use the technician `start_at` timestamp.
- Added **Start of Repair Time** and **Total Repair Time** visibility to the Downtime Report submissions/register and Raw Andon Logs. Monthly/FY official detail data and CSV exports now include the repair-start field as well. System-generated setup/First Board downtime is shown without a repair-start time because no technician repair began.
- Existing data sources are reused; no database schema, OEE formula, or production records are changed.
- Validation: all 37 Python files compile; isolated email HTML tests verify repair-start timestamps and total repair durations for both Official and Andon records; monthly/FY detail dataframe test verifies the field and repair-time calculation. Live Streamlit/MySQL tests were not run because this environment lacks the `pymysql` runtime dependency.

## v165 — First-period planned downtime prorated over the remaining 60-minute processing window

- For the first model's 07:00–09:00 period, subtract the model's standard setup allowance and First Board allowance from the Admin planned-downtime entry first. Example: 79.50 − 30 − 30 = 19.50 minutes effective planned downtime.
- Accrue that 19.50 minutes only across the remaining 60-minute processing window, normally 08:00–09:00. At 08:30, accrued planned downtime is 9.75 minutes. The same accrued deduction is used by Availability's Actual Length of Run and Ideal Uptime, and the same planned-operation time feeds Performance Ideal Output.
- If production starts early (e.g. 07:50), the 07:50–08:00 interval contributes 10 minutes of actual / planned operation without any adjusted Admin planned-downtime accrual before 08:00.
- Periods 2–5 continue to prorate their Admin settings over 120 minutes each. Period 6 continues to prorate over 160 minutes. Partial periods accrue proportionally as the clock advances.
- Actual Length of Run is calculated from total RUNNING time minus all adjusted planned-downtime deductions and setup/Andon losses during RUNNING. Signed period results are accumulated across the plan first; zero-floor and ideal-uptime cap are applied only after aggregation, so an unused deduction in an earlier period is not discarded.
- Email, Line Board, Admin guidance, History breakdown, current-plan OEE and shift-to-date OEE explanations have been aligned to this rule. No schema or dependency change.
- Validation used mocked timelines and calculation tests; live MySQL/MariaDB reconciliation remains required after deployment.

## v164 — Email Availability / Performance calculation explanation

- Production Summary email graphs now include per-plan Availability and Performance formulas and the actual values used by `metrics.plan_oee()`.
- Availability displays covered scheduled time, planned-time deductions by period, Ideal Uptime, actual RUNNING time, adjusted Admin planned-time deduction, setup/Andon losses during RUNNING, Actual Length of Run, and the resulting percentage.
- Performance displays eligible actual PCS, planned operation minutes, ideal cycle seconds, PCS/count multiplier, Ideal Output PCS, and the resulting percentage.
- The first-model 07:00–09:00 special setup/Board offset and later-model expected-start/proration rules are identified when applicable. The old capacity-only note remains for lines without OEE results.
- This changes email explanation only; no OEE formula, database schema, dependency, or production record is changed.

See `README_V164_EMAIL_OEE_CALCULATION_EXPLANATION.txt` for worked examples and validation scope.

## v163 — Later-model changeover expected-start / prorated planned time

For a later model with incoming Changeover, expected production start is:

`Changeover Stop + changeover-matrix allowance + First Board allowance`.

The model's Admin period profile restarts in the fixed shift bucket containing
that expected production start. The matrix allowance establishes the timestamp;
the Admin planned-downtime offset is standard setup + First Board allowance.

Worked example:

- Changeover starts 12:30.
- Changeover matrix allowance = 60 min; First Board allowance = 30 min.
- Expected production start = 14:00, which is inside the 13:00–15:00 bucket.
- Admin planned downtime = 79.5 min.
- Admin offset = standard setup 30 + First Board 30 = 60 min.
- Effective full-period Admin downtime = 79.5 − 60 = 19.5 min.
- Remaining target window = 60 min (14:00–15:00) out of a 120-min bucket.
- Prorated Admin downtime = 19.5 × 60/120 = 9.75 min.
- Planned operation / ideal uptime = 60 − 9.75 = 50.25 min.
- If actual production begins 14:10, actual RUNNING through 15:00 = 50 min.
- Actual length of run = 50 − 9.75 = 40.25 min.
- Availability = 40.25 ÷ 50.25 × 100 = 80.10%.
- Performance ideal output uses the same 50.25 planned-operation minutes.

Planned downtime accrues progressively from expected production start against
the full 120/160-minute profile-period basis. Subsequent profile periods use
their own Admin entries normally. The live current-hour ideal-output window
starts at expected production start, even when actual production starts later;
actual count attribution still begins at formal production start.

## Current Performance calculation (v161)

Plan-backed Performance is **eligible actual PCS ÷ ideal output PCS × 100**.
Ideal output is the sum, period by period, of planned operation seconds divided
by the saved ideal cycle seconds per count and multiplied by PCS per count.

For the first model, Admin planned downtime is used as entered. Example: 79.5
minutes in 07:00–09:00 leaves 40.5 planned operation minutes; 15.5 minutes in
09:00–11:00 leaves 104.5 minutes. Together these are 145 minutes. At 20
seconds/count and 3 PCS/count, ideal output is 1,305 PCS; 1,185 eligible
actual PCS gives 90.8% Performance. The PCS/count factor is multiplied.

For a later model, the first period starts at incoming Changeover Stop. The full
actual Changeover + First Board setup envelope (including excess and gaps) is
removed from elapsed time to find the remaining processing window. Admin
planned downtime accrues progressively over that processing window using the
120/160-minute profile period as the basis. The first model's existing 80-minute
solder-paste thawing addition remains additive to first-period Admin planned
downtime and is capped at the period duration.

Other Andon downtime does not reduce planned-time ideal output; counts recorded
during Andon downtime, setup, or non-RUNNING intervals are excluded from the
eligible actual numerator. Availability continues to account for setup and
downtime separately. The Line Board current-hour result, current-plan OEE,
shift-to-date OEE, and plan-backed History all use the same formula. Legacy
historical intervals without production-plan snapshots retain their explicitly
labeled RUNNING-time fallback because the original period/profile anchors are
not reliably reconstructable.

# OEE Feature Update

This revision adds optional OEE per production line.

## Admin > Lines
- New `Enable OEE for this line?` Yes/No setting when adding or editing a line.
- Existing lines default to OEE = No through the database migration.
- OEE-disabled lines keep the existing Line Board layout.

## Line Board
For OEE-enabled lines only:
- Current-hour manual `Defect qty` input.
- Defect quantity is stored once per line/hour and can be corrected without duplicate entries.
- Current-hour OEE displays Availability, Performance, Quality and OEE.
- Performance uses the same ideal-cycle-time Efficiency calculation already used by the system.
- Availability uses Andon downtime occurrences; overlapping downtime events are not double-counted.
- Planned operator Pause time is excluded from planned production time, so it does not reduce Availability.
- Quality = Good PCS / Total PCS, where Good = Actual - Defects.
- OEE = Availability x Performance x Quality.

## Main Dashboard
- New `OEE` tab.
- Only OEE-enabled active lines are shown in the OEE tab.
- Current-hour Availability / Performance / Quality / OEE are shown.
- Plan OEE is also shown for the active plan.

## Email
- Production summary table now has an `OEE (A/P/Q)` column.
- For OEE-enabled lines, the column contains plan OEE plus Availability, Performance and Quality.
- Non-OEE lines show `—`.

## Database
- Added `lines.oee_enabled` with default 0.
- Added `oee_defects` table keyed by line + hour.
- Startup migration adds `oee_enabled` to existing installations.

v125 — MODEL-SPECIFIC TWO-HOUR PLAN CAPACITY GRAPHS
- Added a per-model six-period capacity profile (PCS) for plan/output graphs.
- The first five periods are 2 hours; the sixth is 2 hours 40 minutes to
  represent the 17:00–19:40 interval in the requested schedule example.
- Period 1 begins at each plan's actual Start Production time. Changeover to
  another model starts a new period-1 sequence at that model's own start time.
- Line Board and production email now share the same plan-capacity vs actual
  output graph calculation.
- Plan quantity is allocated sequentially through capacity periods. For
  [100, 200, 200, 200, 200, 150] and a 600 PCS plan, targets are
  [100, 200, 200, 100], with the graph ending after the fourth period.
- Existing models without saved profiles display cycle-time-derived initial
  values, which Admin can customize under Admin > Models.
- Cycle-time-based OEE, Availability, Performance, hourly efficiency, and
  plan efficiency calculations remain unchanged.
- Additive table: model_plan_capacity_settings. No production history,
  planned quantity, or count data is rewritten.


## v126 database compatibility fix
- Changed model_plan_capacity_settings.updated_at from DATETIME with CURRENT_TIMESTAMP default to TIMESTAMP with CURRENT_TIMESTAMP default, matching existing tables.
- Added a safe metadata compatibility conversion if an earlier capacity table exists with a non-TIMESTAMP updated_at column.
- No plan, count, capacity, downtime, or OEE data is changed.

## v127 – First-model graph anchor at 07:00

- The first started model in each 07:00 production shift now always renders its
  plan/output capacity graph from 07:00, with the first bucket fixed at 07:00–09:00.
- If Start Production is not confirmed until 09:00 or later, the elapsed first
  bucket remains visible with its configured target and zero actual output when
  no counts were recorded during that period.
- All subsequent two-hour buckets for that first model follow from 07:00.
- Subsequent models after changeover remain anchored to their own actual Start
  Production timestamp; the 07:00 rule is applied to only the first started
  model in the shift.
- Line Board and email reporting share the same first-model selection rule.
- No change to cycle-time-based OEE, performance, plan efficiency, production
  counts, or plan timestamps. No database migration.


## v134 — shared capacity graph and changeover-slot prorating

- Added `capacity_graph.py` as the shared Plotly graph builder used by Line Board and Production Summary email.
- v135 supersedes the Kaleido image-export approach: the existing email-safe PNG renderer is retained and the cumulative series are added without browser dependencies.
- First running plan remains fixed to 07:00 shift buckets. Subsequent plans use First Board / First 5 start (or Start Production fallback), align to the fixed shift slot, and prorate the current slot capacity to remaining time.
- Unallocated plan quantity after prorating is carried into the final graph period, or the next two-hour period if the final period's actual has already exceeded its base target.
- No changes to ideal-cycle-time-based OEE/performance calculations or existing database records.

## v136 — Setup confirmation and changeover allowance downtime

Per-model First Board / First 5 allowance defaults to 30 minutes. An overrun after final OK confirmation is automatically recorded as Raw Andon downtime from the allowance boundary through confirmation. Changeover allowances are stored as a From Base Model → To Base Model matrix (using the Defect Summary base-model grouping); overrun after Changeover Done is recorded similarly. These records are system-generated, excluded from Engineer approval and the Official Downtime Register, and included in OEE Availability. Performance remains ideal-cycle-time based. Operator remarks are retained and the changeover mail table now displays them.

## v141 - First Board downtime derivation in email
- Adds the model-specific allowed confirmation duration to the First Board report query.
- Adds an email column showing actual duration minus allowance equals exact excess downtime.
- Shows the derived event interval and seconds so integer-minute summaries can be reconciled.
- Pending checks display an elapsed/remaining or current excess estimate without implying the event is finalized.


## v144 — First-model no-thaw target correction
- Corrected `metrics.first_model_startup_capacity`: when thawing is unchecked, use the full first-period capacity from Model Settings (fraction 1.0; no deferred quantity).
- When thawing is checked, retain the 10/120 proration and carry-forward behavior.
- Updated Leader Setup help text and v143 revision documentation.
- OEE, Performance, and ideal-cycle-time formulas are unchanged.


## v145 model-relative changeover capacity and live thaw confirmation
- Fixed second/later model capacity indexing: the first occupied clock bucket now uses that model's 1st capacity profile value (prorated to the time remaining before the next fixed clock boundary), followed by profile values 2, 3, etc. It no longer uses the model setting indexed by the absolute clock slot.
- Added a changeover-period insight note explaining that the model capacity profile restarts from period 1.
- Added Leader Setup control to update solder_paste_thawing_applied for the first pending/active model while the line is running. No thawing remains the default false state.
- The database update is guarded to the first non-cancelled plan of the production day and only applies where the model's Admin thawing eligibility is enabled.
- No OEE/Performance formulas changed; no migration or new dependency.


v147: Plan capacity carry-forward now always uses the final 2h40m processing period; no additional two-hour graph periods are generated.

## v148 — OEE Calculation Breakdown in History
- Added a History tab with Area, Line, production date, and a selector populated only by models with started production plans overlapping the selected date.
- When a model ran in more than one plan, the tab shows the exact daily OEE aggregate and a separate audit section for each plan run.
- Exposes Availability time intervals, system-generated setup excess and its downtime classification, Andon downtime event intervals and union, Performance net-running intervals, cycle time, PCS/count, count records, model-attributed defect logs, and all intermediate values/formulas.
- Uses the same `_oee_for_model_plan_intervals()` result as `oee_history_row()`; the detailed view does not use a parallel OEE formula.
- Added a read-only defect-log query using the existing OEE defect attribution conditions. No schema migration or data mutation.


v150 — OEE CALCULATION BREAKDOWN HISTORY DATA FIX
- Added a started-plan overlap query based on `started_at` and `completed_at`.
- OEE model discovery and plan interval retrieval no longer depend on plan `created_at` being inside the selected shift.
- Plans created in advance on an earlier date are included on the production day they actually ran.
- Added Area, Line, Production date and Model selectors in one filter row on the OEE Calculation Breakdown tab.
- No database migration or formula changes.
- If no plan snapshot exists for a historical day, models with overlapping `line_model_log` intervals remain selectable and are explicitly identified as legacy-history calculations.

## v152 — System-generated setup excess classified as downtime
- Planned time for Availability is RUNNING time only. First Board Confirmation and Changeover excess outside RUNNING time is not added to the planned-time denominator.
- System-generated setup excess remains in the existing Raw Andon downtime events and is deducted through the merged downtime interval union, together with other Andon downtime. Overlapping intervals are counted once.
- Applied consistently to the live/current OEE component calculation, legacy model-period History calculation, and plan-aware historical OEE calculation.
- History > OEE Calculation Breakdown now labels setup excess as part of downtime and displays `Planned time = RUNNING intervals only`.
- Performance, Quality, ideal cycle time, PCS-per-count multiplier, production counts, defect attribution, and stored downtime records are unchanged. No database migration or dependency change.

v151 – Performance formula display
----------------------------------
History > OEE Calculation Breakdown now displays Performance as
(Ideal Cycle Time x Total Count) / Net Run Time x 100. Total Count is defined
as actual PCS divided by the plan's PCS-per-count multiplier. The calculation
is shown with larger rendered equations and per-plan numeric substitutions.
The existing metrics.py calculation logic is unchanged. For multiple plans
with different cycle snapshots, the exact existing weighted aggregation is
shown alongside the per-plan formula results.


v155 — Planned-downtime-derived target output
---------------------------------------------
- Removed the editable per-model PCS capacity table from Admin > Models.
- The per-model six-period planned-downtime profile now drives both plan target output and Availability.
- Per-period ideal target PCS = (period minutes − configured planned downtime − thawing addition) × 60 ÷ ideal cycle seconds × PCS per count. Partial first periods prorate the configured and thawing allowance by the elapsed target window.
- Periods 1–5 are 120 minutes; period 6 is 160 minutes. The plan quantity caps displayed target allocation; excess plan quantity remains reported as an uncovered time-based target rather than being carried into the last period.
- Planned downtime now accepts hundredths of a minute using DECIMAL(8,2). A safe startup metadata migration converts the six existing integer setting columns without modifying production history.
- First-model thawing confirmation adds 80 minutes of planned downtime to period 1 in both the target graph and Availability.
- The old `model_plan_capacity_settings` table remains untouched for downgrade compatibility and is no longer read by the target calculations.


## v158 — Changeover-anchored Performance and setup-aware planned-time accrual

- For a later model with an incoming Changeover, Performance period 1 now uses the
  incoming Changeover Stop as its anchor, matching the plan-aware Availability
  period boundaries.
- The first partial period includes the full elapsed setup lead-in. Allowed
  Changeover and First Board intervals are accounted first; the Admin planned
  downtime profile accrues only against the processing window left after those
  allowed setup intervals.
- Example: 13:30–15:00 is 90 elapsed minutes. With 30 minutes allowed Changeover
  and 30 minutes allowed First Board, 30 processing minutes remain. An Admin
  planned-downtime setting of 75.5 minutes accrues 75.5 × 30/120 = 18.875 minutes,
  leaving 11.125 minutes planned production time before unplanned downtime.
- Changeover / First Board excess remains system-generated Andon downtime.
  It is excluded from actual operating time and Performance Run Time; overlapping
  events and setup intervals are unioned/subtracted so no minute is counted twice.
- Performance Run Time for later models now uses the actual net Operating Time
  from the same plan-aware period calculation used by Availability. Performance
  remains Ideal Cycle Time × equivalent Total Count ÷ Run Time.
- History Performance periods expose elapsed time including setup, processing
  time after setup, allowed setup downtime, Admin downtime accrued, Andon
  downtime, planned production time, and net Performance Run Time.
- The first model's 07:00–09:00 First Board / per-model standard-setup offsets
  and 80-minute thawing rule remain unchanged.
- Hourly dashboard slices are calculated as deltas from the cumulative
  Changeover-anchored period snapshot, so setup that began in the previous hour
  is not lost or deducted twice.

Validation scenarios executed:
- 90-minute partial period with 30 + 30 minutes allowed setup and 75.5 Admin PD
  => 30 processing minutes, 18.875 Admin PD, 11.125 planned production minutes.
- Real-time point at 75 elapsed minutes after Changeover Stop with 60 allowed
  setup minutes elapsed => 15 processing minutes and 9.4375 Admin PD accrued.
- 40-minute Changeover + 35-minute Board with 30-minute allowances each =>
  60 allowed setup minutes and 15 minutes system-generated excess downtime.
- Performance Run Time uses net Operating Time after setup excess / Andon losses;
  setup counts remain excluded from Performance actual.
- First-model 07:00–09:00 special case retained.


## v161 — Performance output vs ideal output

- **Performance = eligible actual output PCS ÷ ideal output PCS × 100.**
- Ideal output is calculated period by period as `(planned operation seconds ÷ ideal cycle seconds/count) × PCS per count`. Each production plan's saved cycle-time snapshot and PCS/count multiplier are used.
- First-model example: 07:00–09:00 with 79.5 Admin planned-downtime minutes gives 40.5 planned operation minutes; 09:00–11:00 with 15.5 Admin planned-downtime minutes gives 104.5 minutes. Total is 145 minutes. At 20 sec/count and 3 PCS/count, ideal output is 1,305 PCS; 1,185 eligible actual PCS gives **90.8% Performance**. The multiplier is ×3 because each count is one sheet yielding three PCS.
- Incomplete periods are prorated progressively. Only elapsed time and the corresponding elapsed share of planned downtime are included in the live target.
- Later-model first periods remain Changeover-Stop anchored. Full actual Changeover and First Board setup duration, including overrun and gaps, is removed before the Admin downtime allowance is prorated over the remaining processing window.
- Other Andon downtime does not reduce the planned-time ideal-output denominator; counts during downtime, setup, and non-RUNNING intervals are excluded from the eligible actual numerator. Availability continues to account for setup allowances and downtime separately using its existing formula.
- The 80-minute first-model thawing addition and Period 6's 160-minute duration are preserved.
- Current-hour Line Board Performance, current-plan OEE, shift-to-date OEE, and plan-based History use the same ideal-output basis. Legacy model-log records without saved plan snapshots remain on the clearly labeled historical fallback.
- Validation for this revision: pure calculation acceptance tests for the two complete periods and progressive current-period accrual; mocked later-model setup tests for 30+30 minute allowances and 40+35 minute actual setup; Python compilation and ZIP integrity checks. Production database integration was not available in this environment.


## v162 Availability — actual length of run / ideal uptime

Availability formula revision (v162)
======================================

Availability is now calculated as:

    Availability = Actual length of run / Ideal uptime * 100

Actual length of run
--------------------
Actual RUNNING seconds less the accrued Admin planned-downtime deduction and
any allowed setup / Andon losses that overlap RUNNING. Time already outside
RUNNING (including setup excess and stopped/paused spans) is not deducted a
second time. Overlapping setup and Andon intervals are unioned.

Ideal uptime
------------
Elapsed scheduled Target Plan bucket time less the full accrued Admin planned
downtime (including thawing) and, for later-model transitions, the allowed
Changeover / First Board setup intervals. The live incomplete bucket is
prorated to the current time.

First model, first 07:00-09:00 period exception
----------------------------------------------
The first period Admin entry includes the configured First Board allowance
plus the model's standard setup allowance. For the actual-length numerator
only, those two allowances are offset against the accrued Admin deduction.
The full Admin value remains deducted from ideal uptime.

Example at 11:00:
- Period 1 Admin planned downtime: 79.5 min
- First Board + standard setup offset: 30 + 30 = 60 min
- Period 1 actual-time Admin deduction: 79.5 - 60 = 19.5 min
- Period 2 Admin planned downtime: 18.5 min
- Actual RUNNING time from plan availability start: 168 min
- Actual length of run: 168 - 19.5 - 18.5 = 130 min
- Ideal uptime: (120 + 120) - (79.5 + 18.5) = 142 min
- Availability: 130 / 142 * 100 = 91.55%

Later-model first period
------------------------
The Availability period begins at incoming Changeover Stop. Allowed
Changeover and First Board durations remain planned setup downtime, and Admin
planned downtime accrues only over the processing window left after the full
actual setup duration. Setup overrun and other Andon downtime continue to
reduce actual length of run and are not double-counted.

The v161 Performance formula (actual eligible PCS / ideal output) is
unchanged. Availability changes are shared by current-plan OEE, shift-to-date
OEE, and History OEE calculation paths. No schema migration is required.


## v167 — Email Andon table excludes automatic setup-overrun rows

The email detail renderer skips `system_generated` events (also recognizing
the internal `SYSTEM - LINE PROCESS` machine marker) only when rendering the
Andon section. These First Board / Changeover allowance-excess events remain
in Raw Andon storage and remain available to the OEE Availability and
Performance computations. Technician-reported Andon downtime is unaffected.
No database schema, event lifecycle, summary metrics, or OEE calculation
changes were made.
