## Latest revision — v166

- Email Performance explanation uses “Actual Output” and removes the verbose first-period note.
- First Board email table gives Operator Remarks more width by narrowing Downtime Derivation.
- Start of Repair Time is shown in Official Downtime, Raw Andon, and downtime email/detail reports.

## v165 — First-period planned downtime prorated over the remaining 60-minute processing window

- For the first model's 07:00–09:00 period, subtract the model's standard setup allowance and First Board allowance from the Admin planned-downtime entry first. Example: 79.50 − 30 − 30 = 19.50 minutes effective planned downtime.
- Accrue that 19.50 minutes only across the remaining 60-minute processing window, normally 08:00–09:00. At 08:30, accrued planned downtime is 9.75 minutes. The same accrued deduction is used by Availability's Actual Length of Run and Ideal Uptime, and the same planned-operation time feeds Performance Ideal Output.
- If production starts early (e.g. 07:50), the 07:50–08:00 interval contributes 10 minutes of actual / planned operation without any adjusted Admin planned-downtime accrual before 08:00.
- Periods 2–5 continue to prorate their Admin settings over 120 minutes each. Period 6 continues to prorate over 160 minutes. Partial periods accrue proportionally as the clock advances.
- Actual Length of Run is calculated from total RUNNING time minus all adjusted planned-downtime deductions and setup/Andon losses during RUNNING. Signed period results are accumulated across the plan first; zero-floor and ideal-uptime cap are applied only after aggregation, so an unused deduction in an earlier period is not discarded.
- Email, Line Board, Admin guidance, History breakdown, current-plan OEE and shift-to-date OEE explanations have been aligned to this rule. No schema or dependency change.
- Validation used mocked timelines and calculation tests; live MySQL/MariaDB reconciliation remains required after deployment.

# Production + Andon Monitoring System

## v164 — Email report explains Availability and Performance

The per-plan Production Summary email now shows the actual Availability and
Performance formulas with the same values used by `metrics.plan_oee()`. It
explains covered scheduled time minus period planned-time deductions = Ideal
Uptime; actual RUNNING time less adjusted planned downtime and overlapping
setup/Andon losses = Actual Length of Run; and Availability = Actual Length of
Run ÷ Ideal Uptime. It lists the arithmetic for each covered period so a
four-hour report can be reconciled period by period.

Performance now shows eligible actual PCS, planned operation minutes, ideal
cycle time, PCS/count multiplier, calculated ideal PCS, and actual PCS ÷ ideal
PCS. The explanation is timestamped to the same report snapshot as the plan's
OEE value. First-model 07:00–09:00 setup/Board handling and later-model
Changeover expected-start / first-period proration are briefly identified when
applicable. The old capacity-only note remains for planning-only lines.

This is an email presentation change only: OEE calculation logic, database
schema, dependencies, and production records are unchanged. See
`README_V164_EMAIL_OEE_CALCULATION_EXPLANATION.txt` for the worked examples and
validation scope.

## v163 — Later-model changeover expected-start and prorated planned operation

- The incoming model's expected production start is `Changeover Stop + changeover-matrix allowance + First Board allowance`. The first Admin profile period is assigned to the fixed shift bucket containing this expected timestamp. Example: Changeover Stop at 12:30, matrix allowance 60 minutes and First Board allowance 30 minutes gives an expected start at 14:00 in the 13:00–15:00 bucket.
- The matrix allowance is used to place the expected production start. The Admin planned-downtime offset is separately `model standard setup + First Board allowance`. With 79.5 minutes entered, 79.5 − 30 − 30 = 19.5 minutes effective full-period Admin downtime. Because only 60 minutes remain from 14:00 to 15:00 within the 120-minute bucket, accrued downtime is 19.5 × 60/120 = 9.75 minutes.
- Ideal uptime / planned operation in that first partial bucket is 60 − 9.75 = 50.25 minutes. If actual production starts at 14:10, actual RUNNING time through 15:00 is 50 minutes; actual length of run is 50 − 9.75 = 40.25 minutes; Availability is 40.25 ÷ 50.25 = 80.10%.
- Performance uses the same 50.25-minute planned-operation basis to calculate ideal output. Actual production counts still begin at formal production start and exclude setup, stopped/paused and Andon downtime intervals.
- Real-time planned downtime accrues progressively from the expected production-start timestamp against the full 120/160-minute profile-period denominator. Subsequent profile periods use their saved Admin entries without the first-period setup/board offset.
- The live current-hour Performance target begins at the expected production-start timestamp even when actual Start Production is later, so the late-start gap remains part of the ideal target. The actual Performance count window still begins at actual production start.
- History > OEE Calculation Breakdown now exposes Changeover Stop, expected production start, matrix allowance, First Board allowance, standard setup allowance, original/effective Admin settings, prorated downtime, planned operation, ideal uptime, and actual length of run.
- First-model 07:00–09:00 setup/board offset, 80-minute thawing allowance, Performance actual/ideal output formula, shift-to-date OEE weighting, historical counter-reset handling, and Technician-to-Engineer Official Andon approval are preserved.
- No schema migration, dependencies, destructive database changes, or production-history rewrites. Live MySQL/MariaDB integration should be verified after deployment.

## v161 — Performance is actual output divided by planned-time ideal output

- Plan-backed History Production Output hourly/monthly targets use the same formula; actual PCS still begins at formal production/count eligibility.
- For the first model, History target accrual begins at the 07:00 shift boundary even if formal production starts later; subsequent models begin target accrual at incoming Changeover Stop. Actual counts remain limited to their eligible production interval.
- Replaced the plan-backed Performance denominator with **ideal output** derived from planned operation time. Performance is now `Eligible actual output PCS ÷ Ideal output PCS × 100`.
- Ideal output per period is `(planned operation seconds ÷ ideal cycle seconds per count) × PCS per count`. The plan's saved ideal cycle time and PCS/count multiplier are used; for a 20-second count producing 3 PCS, the multiplier is **×3**, not ÷3.
- First-model periods use the Admin planned-downtime setting as entered. Example: Period 1 uses `120 − 79.5 = 40.5` planned operation minutes; Period 2 uses `120 − 15.5 = 104.5` minutes. Combined planned operation is 145 minutes. At 20 seconds/count and 3 PCS/count, ideal output is `145 × 60 ÷ 20 × 3 = 1,305 PCS`. With 1,185 eligible actual PCS, Performance is `1,185 ÷ 1,305 × 100 = 90.8%`.
- Planned downtime continues to accrue progressively within the live period. Earlier completed periods contribute their full available planned operation time; the open period contributes only its elapsed share. The 160-minute sixth period remains supported.
- For a later model, Changeover Stop + changeover-matrix allowance + First Board allowance sets the expected production-start time. The model's six-period Admin profile restarts in the fixed shift bucket containing that expected start (not the bucket containing Changeover Stop). For the first profile period only, Admin planned downtime is reduced by the model's standard-setup + First Board allowances, then prorated against the full 120/160-minute basis using only the time from expected production start to that bucket's end. Example: Changeover 12:30 + 60-minute matrix + 30-minute First Board = expected 14:00 in the 13:00–15:00 bucket; Admin 79.5 − standard setup 30 − First Board 30 = 19.5; the remaining 60 minutes of the 120-minute bucket accrue 9.75 planned downtime and provide 50.25 planned production minutes. If actual production starts 14:10, actual RUNNING time to 15:00 is 50 minutes; after 9.75 accrued planned downtime the actual length is 40.25 minutes and Availability is 80.10% (40.25 ÷ 50.25). Subsequent profile periods carry forward normally. The same 50.25-minute planned-operation allowance drives Performance ideal output.
- The first model's existing 80-minute solder-paste thawing addition is retained and is capped together with Admin planned downtime at the period duration.
- Live current-hour Performance, current-plan OEE, shift-to-date OEE, and plan-backed History / OEE Calculation Breakdown all use the same actual-output ÷ ideal-output basis. Period and per-plan breakdowns expose planned operation minutes and ideal PCS target.
- Legacy historical model intervals that have no saved production-plan snapshot retain the clearly labeled RUNNING-time fallback because their original Admin profile and setup anchors cannot be reconstructed reliably. New plan-backed history uses the v161 formula.
- No database schema, dependency, or production-history changes are required.

Unified Streamlit application combining the Production Monitoring Board and Andon downtime workflow.

## v160 — Shift-to-date prorated OEE

- The Line Board's current-hour Performance is clearly labeled as a current-hour result prorated through the live refresh time; it is not the whole-shift metric.
- Added a separate Shift OEE summary from 07:00 through the current time, combining all started model plans in the shift, including completed earlier plans and the active plan.
- The incomplete current period is prorated to now. No future portion of the shift is forecast or counted.
- Shift Availability is weighted by total planned production seconds, Performance by total ideal target PCS, and Quality by total actual PCS. OEE is recalculated from the combined weighted components rather than averaging plan percentages.
- Each plan retains its own ideal cycle time, PCS-per-count multiplier, period planned-downtime profile, First Board / Changeover treatment, thawing allowance and model-specific defects.
- The current-plan OEE is retained as an expandable plan-to-date detail. The Main Dashboard OEE tab now displays shift-to-date OEE by line as well.
- No database schema, dependency, production record or settings changes. See `README_V160_SHIFT_TO_DATE_PRORATED_OEE.txt` for scope and validation details.

## v159 — Technician Andon Engineer approval creates Official Downtime

- When a Technician checks **Require Engineer approval for this Andon downtime**, the event enters Engineer Review. The Engineer action is explicitly **Approve & Add to Official**.
- Approval atomically creates one linked `source_type='andon'`, `approval_status='approved'` Official Downtime Register row while retaining the original `downtime_events` record in Raw Andon Logs. Rejected or unchecked events are not made official.
- The official row retains the alarm/report time, Technician response/repair interval, downtime details, action taken, Technician, Leader sign-off, and Engineer approval audit.
- Downtime History, Downtime Report register, monthly/FY analysis, scheduled official reports, and the official section of daily production emails include Engineer-approved Andon rows. Raw Andon logs continue to show all Andon events and flag which ones are also official.
- Approved raw events are protected from Technician edits/deletion to keep both copies consistent. Duplicate approval is prevented by a transaction, row lock, and the existing unique `source_event_id` key. If an Admin deletes a linked Official row, the Raw event is retained and marked as no longer included in the Official Register, preventing startup backfill from recreating it.
- Startup idempotently backfills completed historical events already marked Engineer-confirmed with the Technician's include-in-official flag. Unchecked, rejected, incomplete, and system-generated events are excluded. No raw or production record is deleted.
- The former Admin bulk removal of all Andon-sourced official rows is removed; those are now valid approved records. Manual downtime report approval remains unchanged.
- No new schema or dependency is required. See `README_V159_TECHNICIAN_ANDON_OFFICIAL_APPROVAL.txt` for workflow, safeguards, and validation scope.

## v157 — Next-model Availability includes Changeover and First Board setup

- For a later model with an incoming Changeover, its first Availability period now starts at the actual Changeover Stop timestamp. This includes the complete Changeover-to-Start-Production lead-in in that model's Availability elapsed time. The first period retains the containing fixed shift bucket's end boundary; later periods retain the existing fixed shift boundaries.
- The next model's actual Changeover time up to the configured Base Model transition allowance and actual First Board confirmation time up to the model's First Board allowance are classified as planned setup downtime. A shorter setup uses only the time actually consumed; unused allowance is not added.
- Changeover / First Board excess beyond the standard allowance stays in the existing system-generated Andon downtime events. Those events remain visible in the downtime audit and are not double-deducted when they are outside RUNNING time.
- Any manual or other Andon downtime overlapping an allowed setup interval is removed from planned setup time, so a minute cannot be counted as both planned setup and unplanned downtime. Overlapping setup intervals are unioned.
- History > OEE Calculation Breakdown now shows Admin / thawing planned downtime, allowed Changeover planned time, allowed First Board planned time, total planned downtime, and the setup allowance intervals alongside system-generated excess events.
- The v156 Performance formula and its period anchor remain unchanged. First-model Availability behavior, six-period profile, 160-minute sixth period, historical count-reset correction, and planned-downtime-derived target calculation are retained.
- No database migration, manual SQL, dependency change, or production-history rewrite is required. See `README_V157_NEXT_MODEL_AVAILABILITY_CHANGEOVER_BOARD_ACCOUNTING.txt` for calculation details and validation scope.

## v156 — Real-time planned-downtime Performance formula

> Historical v156 behavior only. Its cycle-count ÷ actual Run Time formula and First Board / Standard Setup offsets were superseded by v161, which uses eligible actual PCS ÷ planned-time ideal PCS output.

- Plan-based Performance now uses `Ideal Cycle Time × equivalent Total Count ÷ Performance Run Time × 100`; equivalently, its ideal PCS target is `Performance Run Time ÷ Ideal Cycle Time × PCS per count`.
- Performance Run Time is elapsed time across the model's existing fixed 120/160-minute target periods less planned downtime accrued proportionally as each period elapses. A full-period planned-downtime allowance is spread linearly: 10 minutes in a 120-minute period accrues 5 minutes after 60 elapsed minutes and the full 10 minutes by period end.
- Calculation clarification: 75.5 minutes planned downtime minus 30 minutes First Board and 30 minutes setup leaves 15.5 minutes for the full 120-minute period. At 85 elapsed minutes, progressive accrual deducts 15.5 × 85 / 120 = 10.98 minutes, leaving 74.02 minutes Performance Run Time. The alternative 69.5-minute result would apply the full 15.5-minute allowance immediately, which conflicts with progressive accrual; this build follows progressive accrual.
- On the first model's 07:00–09:00 period, the model's First Board allowance (when First Board was started) and its model-specific standard setup allowance are deducted from the planned-downtime amount before real-time proration.
- For later models, only the First Board allowance is deducted from their first profile period; no standard setup allowance is deducted.
- A new Admin > Models per-model `Standard setup (min)` setting is added. Existing and new models default to 30 minutes. Admin can edit it without changing Availability settings.
- The existing 80-minute first-model thawing allowance remains additive to the planned-downtime profile before the First Board/setup offsets are applied.
- Live Line Board current-hour Performance, plan OEE, and plan-based History/OEE breakdown use the same Performance time budget. The History breakdown exposes per-period elapsed time, configured downtime, thawing, First Board/setup offsets, accrued downtime, and resulting Performance Run Time.
- Performance count attribution continues to exclude First Board sample counts and counts recorded during paused/stopped or Andon-downtime intervals. Quality/plan totals and Availability calculations are unchanged. Legacy historical intervals without plan records retain their existing legacy calculation.
- The new `model_standard_setup_settings` table is created automatically and inserts a 30-minute default for existing models; new models receive the same default. No production counts, plans, downtime records, or history data are deleted.

## v155 — Planned-downtime-derived output targets and 80-minute thawing allowance

- Removed the editable per-model PCS capacity / target-output table from Admin > Models.
- The existing six-period planned-downtime table is now the only editable period profile and drives both the period Plan Target vs Actual graph and Availability.
- Expected PCS per period is calculated as: (period minutes − planned downtime) × 60 ÷ ideal cycle time in seconds × PCS per count. The plan's ordered quantity caps the displayed period targets; remaining quantity is not forced into the final period when calculated production time cannot cover it.
- Periods 1–5 remain 120 minutes each; Period 6 remains 160 minutes. Later models restart the six-period profile in their first occupied fixed shift bucket, with proportional planned-downtime allowance for a partial first bucket.
- Planned-downtime inputs now support 2 decimal places (e.g. 75.50 minutes). Existing integer settings are migrated safely to DECIMAL(8,2); no production records are changed.
- When the first model's solder-paste thawing confirmation is checked, 80 additional planned-downtime minutes are added to Period 1 only. This reduces both the plan target and Availability's planned production time.
- Availability continues to use Actual RUNNING time − total planned downtime − Andon downtime overlapping RUNNING, divided by actual period duration − total planned downtime.
- The legacy `model_plan_capacity_settings` table and its existing values are retained but no longer used by the target calculation; no destructive database deletion is performed.

## Port / database

- Streamlit: **8506**
- Default database: **production_andon**
- DB host/port/user/password remain configurable in `.env`

## Run

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
copy .env.example .env
streamlit run app.py
```

The first startup creates the database and all tables automatically.
The legacy `.xlsx` downtime importer reads Excel files using Python's built-in ZIP/XML libraries; it does not require `openpyxl`.

Default login: `admin / admin123` — change it immediately.

## Main merged features

### Production
- Areas → Lines → Models
- Daily active lines and per-line shift start overrides
- Manual +1 production counting
- PLC counting with per-line register configuration
- Production dashboards and history

### Andon
- Areas → Lines → Machines
- Machine alarm / technician troubleshooting / leader sign-off
- Engineer confirmation or rejection (Engineer is the final approval authority)
- Raw Andon logs remain available separately; technician-selected events are copied to the Official Downtime Register only after Engineer approval
- Manual downtime reporting and official history
- PDF downtime history export

### Unified dashboard
The Main Dashboard now includes **live machine status grouped under each active line**, alongside production target/actual and efficiency.

Machine statuses shown:
- 🟢 Running normally
- 🔴 Down — waiting for Technician
- 🟠 Down — Technician troubleshooting
- 🟡 Report ready — waiting for Leader sign-off

Engineer review is final after Leader sign-off and does not keep the machine flagged as down.

## New database

This build uses a new database name:

`production_andon`

This intentionally does not overwrite either of the original database names. If existing production data or Andon data needs to be migrated into the new database, that should be done as a separate controlled data migration.


## PLC DM/MR revision

- PLC counting uses a **dedicated DM Count** register per line.
- PLC reset uses a **dedicated MR Reset** relay per line.
- There is no global PLC register fallback in the UI.
- Admin → **🧪 PLC Test** can read the DM, read the MR, show raw PLC replies, and pulse the MR reset.
- PLC DM polling runs automatically in the background and records the DM increase as production.
- The active model supplies the PCS-per-count conversion.
- Production Start no longer waits for a PLC/network operation.
- Database initialization/migrations are cached once per Streamlit server process to make Start/Stop clicks responsive.


## v20 — production-start hourly graph
- Line Board hourly graph is anchored to the active plan's exact Start Production timestamp.
- Each bucket is one hour from that production start.
- Target and Actual numerical values are displayed directly on the bars.
- KPI calculations remain based on ideal cycle time.


## v23 — email graph matches Line Board
- Email hourly graph now uses the exact `metrics.seven_am_hourly_rows()` source used by Line Board.
- Current-plan scope is retained so completed prior models do not leak into the active model graph.
- Target bars are orange (#f39c12); Actual bars remain light blue (#78bdf0) for easy identification.


## v24 — exact ideal-cycle hourly target
- Current plan hourly graph target uses the active plan's exact ideal cycle time.
- A 24.49 s cycle yields 3600/24.49 = 146.998, displayed as 147 PCS for a full hour.
- Partial first/current hours are prorated by elapsed production time.
- Actual counts remain scoped to the current plan.
### v78 — Changeover first-board / first-five confirmation gate
- Admin → Lines now has `Require 1st Board and 1st 5 confirmation after changeover?` per line.
- When enabled, only multi-plan changeovers use the new gate: Stop production → confirm finish → changeover → Changeover done → 1st Board + 1st 5 confirmation → Result OK → Start production.
- When disabled, the existing Changeover done → Start production workflow is unchanged.
- The production start action enforces the OK gate server-side for an awaiting changeover, so Start production cannot bypass it.
- First-board/first-five result is stored on the changeover (`pending`, `ok`, or `ng`) for persistence across refreshes.


## v94 additions — Defect Summary
- Added `pages/12_Defect_Summary.py` for Operator, Engineer, Technician, and Admin access.
- Added model-specific `defect_codes` catalog and `defect_logs` audit history.
- Admin can add defect codes one by one and copy all defect codes + descriptions between models.
- Defect Summary logs the selected defect code and quantity against the current/pending production plan and model, with delete confirmation for mistakes.
- History now has a separate `🔍 Defect Summary` tab with monthly day-by-model totals and model-specific defect-code breakdowns/charts.
- Area-limited Admin accounts now use their assigned `area_id` for `auth.scoped_area_id()` and Admin area-dependent screens are filtered to that Area.


## v106 — Defect entry after production completion
- Defect Summary includes an Inspection plan / model selector for plans that
  actually ran in the current 07:00-to-07:00 production shift.
- Plans marked Completed remain selectable so SMT inspection can finish logging
  defects after production has moved to another model or the line has stopped.
- Lines that had plans during the shift remain selectable even if they were
  deactivated from the live production-line list later in the day.
- Defects remain linked to their original Area, Line, actual Model, and Plan.
  Late inspection entries do not reopen a plan or change production counts.
- Plan-based OEE Quality and the existing per-plan Andon defect tables use the
  plan-linked defect records; daily OEE history now includes late-entered defects
  for plans fully contained in the reported production period.
- Pending plans are offered only before any plan has started, or after their
  First Board / First 5 check has begun. Cancelled plans are excluded.


## v107 — Official Downtime Reporting

- Added **Downtime Report** between Engineer Review and Downtime History.
- Manual downtime reports are entered by Area, Line, and Machine. They require Reported At, Time Responded, Repair Completed, downtime details, action taken, and technician.
- Manual entries remain Pending until an Engineer approves them. Approved manual entries are part of the official downtime register.
- Andon alarms remain in Raw Andon Logs. Before submitting a signed Andon event, the Technician can tick **Include in OFFICIAL downtime reports**. Checked events enter Engineer Review; upon approval, one linked Official Downtime Register row is created while the original Raw Andon event is retained. Unchecked events remain raw-only.
- Technician editing/deletion is locked after official approval so the Raw Andon source and Official Register copy remain consistent.
- Manager approval is retired. Engineer approval is the final approval step. Legacy database Manager columns/stage values remain only for upgrade compatibility; old Engineer-confirmed records waiting for Manager approval are promoted to approved during migration. Previously Engineer-approved historical downtime is retained in the initial official register, except legacy records explicitly rejected by the former Manager stage; those remain in raw Andon history.
- The Downtime Report page provides an official register, weekly/monthly/FY analysis, machine rankings by repair time and number of occurrences, area-based weekly/monthly email profiles, preview, and manual sending.
- FY runs April through March; April 2026–March 2027 is **FY105**.
- Automated official downtime emails are area-scoped and use the shared email transport configured in Admin → Mail Alerts. Weekly reports are sent Friday; monthly reports are sent on the last Monday–Friday working day.
- Downtime History separates **Official Downtime (Engineer Approved)** from **Raw Andon Logs**.
- The Downtime Report email profile is Area-specific; sender credentials/provider are shared. Admin, Engineer, and Manager roles can edit the recipients and schedules. Technicians can enter/correct reports and view reporting summaries but cannot change email routing.


## v120 — Legacy Excel import without openpyxl
- Replaced pandas' `openpyxl` Excel engine in the legacy downtime importer with a standard-library XLSX ZIP/XML reader.
- Legacy workbook import no longer fails when `openpyxl` is missing from the Streamlit Python environment.
- Removed the now-unneeded `openpyxl` requirement; the rest of the application dependency list is unchanged.
- Fixed the upload page so a workbook parsing exception is shown once and cannot also display the misleading “No valid legacy downtime rows” message.
- If a workbook is read successfully but contains no usable records, the page now distinguishes that case from a parsing failure and shows skipped-row diagnostics where available.


## v126 database compatibility fix

Fixed startup error 1067 for `model_plan_capacity_settings.updated_at` by using a `TIMESTAMP` audit column with `CURRENT_TIMESTAMP` defaults, matching existing MySQL/MariaDB table definitions. A compatibility check normalizes an existing non-TIMESTAMP column. No production or capacity values are changed. See `README_V126_MARIADB_TIMESTAMP_COMPATIBILITY.txt`.

## v136 — First Board and Base Model changeover allowance downtime

- Added per-model First Board / First 5 confirmation allowance settings, seeded at 30 minutes for existing models and defaulted to 30 minutes for new models.
- When final First Board / First 5 confirmation is saved as OK after the allowed duration, only the excess interval is recorded as a closed Raw Andon event with `First Board Confirmation`, `Please see above operator remarks`, and `System Generated` PIC.
- Added an Admin Base Model → Base Model changeover matrix. It uses the same `mother_model_name` grouping as Defect Summary, with actual model name as fallback; unconfigured transitions default to 30 minutes.
- When a changeover is completed after its configured allowance, only the excess interval is recorded as a closed Raw Andon event with `Model Changeover`, the same action text, and `System Generated` PIC.
- Automatic setup events use a hidden per-line `SYSTEM - LINE PROCESS` machine, remain Raw Andon only, do not require Engineer approval, and cannot be promoted to the Official Downtime Register.
- Setup-overrun intervals are included in OEE Availability. Ideal-cycle-time-based Performance and efficiency calculations are unchanged.
- Changeover operator remarks are shown in the Production Summary email. Raw Andon History displays operator remarks and System Generated PIC.
- The Base Model matrix uses a SHA-256 pair key to avoid oversized composite UTF-8 indexes on older MySQL/MariaDB installations. Area-limited Admin users cannot alter the global matrix.

Latest revision: v138
- Email capacity graph no longer has a duplicate data table below it. Target and
  actual bar values, period labels, and time labels are rendered on the graph;
  cumulative plan/actual lines and point labels remain.
- First Board confirmation overruns are persisted with a non-silent idempotent
  insert, and the mail builder includes system-generated setup downtime that
  overlaps the report period. A one-time handled marker supports safe repair of
  missing historic automatic events without recreating records later deleted by Admin.
See README_V138_EMAIL_GRAPH_LABELS_AND_FIRST_BOARD_ANDON_FIX.txt.

## v143 — Solder Paste Thawing and Planned Downtime Derivations

See `README_V143_SOLDER_PASTE_THAWING_AND_MINUTE_DERIVATIONS.txt` for the model-level
thawing setting, Leader Setup daily confirmation, first-period target calculation,
minute-based First Board/changeover derivations, migration details, and validation notes.


## v144 — Corrected solder paste thawing target behavior

The first model's 07:00–09:00 plan target now uses the full capacity saved in Model Settings when the Leader does not check the daily solder paste thawing checkbox. Only when thawing is checked is the first period prorated to 10 of 120 minutes, with the deferred balance carried forward. No OEE or Performance calculation is changed. See `README_V144_NO_THAW_FULL_MODEL_TARGET.txt`.


## v145 — Model-relative changeover capacity and live thawing update
- Subsequent models now restart the capacity profile at Model Settings period 1. The graph remains aligned to the fixed shift-clock labels, but a model starting at 13:20 uses its own first-period capacity prorated to the 100 minutes remaining before 15:00; the next bucket uses its second-period capacity.
- The first model remains fixed to the 07:00 graph anchor. No thawing stays the default and uses the full configured first-period target; when thawing is checked, the existing 10/120 prorating remains.
- Leader Setup now allows the first pending/running model's thawing confirmation to be saved while the line is running, provided the model is enabled for thawing in Admin. Graph calculations reload the plan from the database so the updated setting applies on the next refresh.
- No changes to ideal-cycle-time OEE, Performance, Availability, production counts, or stored plan quantities. No schema migration or dependency change.


## v147 – Final 2h40m plan allocation

All remaining planned PCS after the configured capacity periods are added to the final 2h40m period. The graph no longer creates additional two-hour carry-forward periods. The same `metrics.plan_capacity_rows()` result is used by Line Board and email reporting.

## v148 — OEE Calculation Breakdown
History now has an **OEE Calculation Breakdown** tab. Select Area, Line, production date,
and a model that actually had a started plan on that date. It shows the exact daily
Availability, Performance, Quality and OEE calculation, including source time intervals,
Andon downtime, ideal cycle settings, count records, First Board/changeover setup windows,
defect records, formulas and intermediate totals. Multiple runs of the same model are
aggregated for the daily result and shown plan by plan. The feature uses the same
calculation path as Production / OEE History and requires no database migration.
See `README_V148_OEE_CALCULATION_BREAKDOWN.txt` for details.
## Latest revision — v150 OEE Calculation Breakdown history lookup

- OEE Calculation Breakdown now finds plans by actual `started_at` / `completed_at` overlap with the selected production-day window, rather than the date the plan was created.
- Plans created in advance on the previous day are therefore available for the day they actually ran.
- The Area, Line, Production date and Model filters are displayed together; the Model list is populated from plans that actually ran in the selected window.
- The same overlap lookup is used by the plan-aware historical OEE calculation paths.
- No database migration is required.

## Latest revision — v152 system-generated setup excess classification

Availability planned time now includes **RUNNING intervals only**. System-generated
First Board Confirmation and Changeover excess outside RUNNING time is classified
as downtime through the existing merged Andon downtime intervals, not added to
planned time. Overlapping downtime remains unioned once and capped at planned time.
The OEE Calculation Breakdown displays the revised formula and identifies setup
excess as a subset of downtime. Performance, Quality, stored records, and database
schema are unchanged. See `README_V152_SETUP_EXCESS_DOWNTIME_NOT_PLANNED.txt`.


## Latest revision — v154 period-based Availability and planned downtime

Admin → Models now has a six-period **Planned downtime by production period — Availability**
setting table per model. Periods 1–5 use 120 minutes each and Period 6 uses 160 minutes
(2h 40m). Availability uses the exact same fixed-shift period boundaries as the Target
Plan graph: the first model starts at the shift boundary, and each later model restarts
its own Admin profile in the target period containing its First Board / First 5 start.
Partial first buckets prorate the planned-downtime allowance to the target window; setup
lead-in remains downtime, not planned downtime. Availability is calculated period by
period using actual RUNNING time, planned downtime, and merged Andon downtime. Overall
Availability is weighted by total planned production time rather than averaging period
percentages.

The same calculation is used by live plan OEE, Line Board, Dashboard, OEE email summary,
History, and OEE Calculation Breakdown. System-generated First Board / Changeover excess
remains classified as downtime; event time outside RUNNING is not deducted twice because
it is already absent from actual RUNNING time. The new settings table is created
automatically on startup; no manual SQL migration is required. See
`README_V154_PERIOD_AVAILABILITY_PLANNED_DOWNTIME.txt` for the formula and validation notes.


## v158 — Changeover-anchored Performance and Availability time accounting

For later models, the first Availability and Performance period starts at the incoming Changeover Stop and ends at the existing fixed shift Target Plan boundary. The full actual setup clock runs until Production Start (or the latest First Board confirmation / current snapshot if Production Start is not yet saved), so time between Changeover Done, First Board, and Production Start cannot be mistaken for processing time.

Only the configured Changeover and First Board allowances are planned setup downtime. Actual setup overrun is unplanned downtime. Admin planned downtime accrues progressively only over the processing time elapsed after the full actual setup duration, including overrun. Example: a 90-minute period with actual 30-minute Changeover and 30-minute First Board leaves 30 processing minutes; an Admin entry of 75.5 minutes accrues 18.875 minutes and leaves 11.125 planned production minutes. When actual setup takes 40 + 35 minutes, only 15 minutes remain for processing; Admin downtime accrues 9.4375 minutes and the 15-minute overrun remains unplanned downtime.

Setup excess is derived from actual timestamps and merged with existing automatic/manual downtime events outside allowed setup. Missing legacy auto-events therefore cannot hide setup overrun, and overlapping time is counted once. Performance uses actual net operating time after Admin planned downtime, setup, and Andon losses. Counts during the entire actual setup envelope, paused/stopped states, and Andon intervals are excluded. History now displays actual setup elapsed, allowed setup, setup excess, remaining processing time, accrued Admin downtime, planned production time, and Performance Run Time by period. The first model's 07:00–09:00 offsets and thawing behavior remain unchanged. No database migration or production-history rewrite is required. See `README_V158_CHANGEOVER_PERFORMANCE_TIME_ACCOUNTING.txt`.


## v167 — Hide automatic setup excess from the email Andon detail table

The Production Summary email's Andon downtime detail table no longer displays
system-generated First Board Confirmation or Changeover allowance-excess rows.
These records remain saved in Raw Andon for traceability and continue to feed
the existing Availability / Performance calculations. Technician-reported
Andon downtime rows remain visible. This is a report-presentation-only change;
no database records, downtime totals, or OEE formulas are changed.
