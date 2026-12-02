SMK Production + Andon Monitoring System — Revision v176
================================================================================
Release Title : Unscheduled Catch-Up Extension (Overrun) OEE Deduction &
                Gmail Deliverability Hardening
Package       : SMK_Production_Andon_v176_Extension_Overrun_And_Gmail_Deliverability.zip
Modified Files: metrics.py, mail.py, scheduler.py (plus db.py retained from v174/v175)

1. UNSCHEDULED CATCH-UP EXTENSION (OVERRUN) HANDLING IN OEE AVAILABILITY
--------------------------------------------------------------------------------
Problem Observed (v175):
  When a plan started late (or suffered slow speed / downtime) and extended past
  its planned finish time to finish the planned quantity, v173–v175 correctly
  capped Ideal Uptime at the remaining planned PCS (e.g., 204.24 min for a
  700-PCS plan finishing at 12:30:46, with 0.00 min scheduled in 13:00–15:00),
  but still credited the extended catch-up run time into Availability's
  Actual Length of Run.

  Example (700-PCS first schedule, thawing ON, 17.500s cycle, 09:20:45–13:45:53):
    - Scheduled window : 08:35:00–12:30:46 -> 235.77m sched - 31.53m PD = 204.24m Ideal Uptime
    - Actual run       : 09:20:45–13:45:53 -> 265.13m run - 31.53m PD = 233.60m total net run
    - v175 Availability: 233.60 / 204.24 = 114.4% (falsely >100% despite 45.75m late start!)

Confirmed Correct OEE Handling (v176):
  1) Measure exact net active running time AFTER the plan's qty-capped scheduled
     finish cutoff (`scheduled_cap_end`) — covering both the overrun tail of the
     final scheduled period (29.23 min in 11:00–13:00) and any zero-scheduled
     extension period after it (45.88 min in 13:00–15:00) = 75.12 min total.
  2) Deduct that unscheduled extension ONCE from Availability's Actual Length of
     Run:
       Actual Length (Availability) = 265.13 - 31.53 PD - 0.00 DT - 75.12 ext
                                    = 158.49 min
       (Mathematically identical to 204.24m Ideal Uptime - 45.75m late start!)
       Availability = 158.49 / 204.24 = 77.6%
     Note: Deducting it twice would double-penalize slow speed and could drive
     Availability toward 0%. Deducting it once cleanly removes unscheduled
     overrun credit so Availability accurately reflects missed scheduled uptime.
  3) Retain the FULL net active running time (`performance_operating_seconds` =
     233.60 min) in Performance Ideal Output:
       Ideal Output = 233.60 × 60 / 17.500 × 1 = 800.9 PCS
       Performance  = 700 / 800.9 = 87.4%
     (Reducing Performance's run time too would falsely inflate Performance >100%.)
  4) Genuine early starts (before 07:30 / 08:50 / changeover reference) and
     early finishes still keep >100% uncapped Availability with zero extension
     deduction.

Mail Report Visibility (`mail.py`):
  - `Actual Length of Run` formula explicitly shows `− X.XX min unscheduled extension`.
  - `Ideal Output` formula labels the basis `total net run` when extension occurred.
  - `Period Breakdown` keeps zero-scheduled overrun periods visible as
    `<clock> (extension)` with `0.00 min` Actual Length so totals reconcile cleanly.
  - `Applied Schedule Adjustments` adds an amber `Unscheduled Extension (Overrun)`
    row listing the per-period extension minutes and confirming full net run is
    retained for Performance.

2. GMAIL BLOCKED-MAIL ROOT CAUSE AUDIT & DELIVERABILITY HARDENING
--------------------------------------------------------------------------------
What Changed in Mail Reporting (v172–v175):
  SMTP transport (`send_email`, `_smtp_send_message`) and `scheduler.py` had NOT
  changed since v167. However, v172–v175 replaced the short text OEE note with
  three nested inline-styled HTML tables per plan plus full-width downtime cards,
  which pushed four latent Gmail spam/block triggers over Google's threshold:

  1) Base64 + Inline-CSS HTML Payload Bloat:
     Each plan embedded a full 1560×630 24-bit RGB PNG via `data:image/png;base64`
     plus repetitive per-cell inline styles, easily exceeding Gmail's ~102 KB
     clipping / markup-to-text thresholds on multi-line Areas.
     FIX: Downsample charts to 1040×420 (`LANCZOS`) and quantize to an adaptive
     64-color palette (`optimize=True, compress_level=9`) — ~65–70% smaller PNG
     payloads — and strip redundant per-cell inline styles (`font-family` hoisted
     to `<body>`).
  2) Corrupted `text/plain` Pipe-Soup:
     `_EmailPlainTextExtractor` emitted `"  |  "` on both start and end of every
     `<td>`/`<th>`, turning nested tables into spam-flagged `|  |  |  |` noise.
     FIX: Rebuilt `_EmailPlainTextExtractor` to collect cells per row and join
     non-empty cells cleanly with `" | "`.
  3) Anti-Spam Header & Hidden-Text Triggers:
     - Removed hidden `<div style="display:none;max-height:0;overflow:hidden;opacity:0;">`
       preheader block in `_wrap()`.
     - Removed custom `X-Mailer: SMK Production Planning Dashboard` bot header.
     - Stopped forging `Message-ID: <...@gmail.com>` for `@gmail.com` /
       `@googlemail.com` senders so `smtp.gmail.com` stamps its own authentic
       Message-ID.
  4) Multi-Area SMTP Burst Logins (`scheduler.py`):
     Added a 2.5-second inter-send pause (`AREA_SEND_PACE_SECONDS = 2.5`)
     between scheduled Area emails dispatched in the same minute slot.

3. VERIFICATION SUMMARY
--------------------------------------------------------------------------------
- Python `py_compile` verified across all `.py` files in the release ZIP.
- Test 1 (700-PCS thawing overrun 09:20:45–13:45:53): Ideal 204.24m, Ext 75.12m,
  Actual(A) 158.49m -> Availability 77.6%, PerfOp 233.60m -> Performance 87.4%.
- Test 2 (1,700-PCS 2-PCS-in-P6 overrun + 20.17m Andon): Ext 44.32m deducted ->
  Availability 95.9% (no longer falsely >100%), Performance 95.3%.
- Test 3 (Early start 07:28 vs 07:30): Zero extension, Availability 102.7%.
- Test 4 (v175 Changeover 14:09:25 -> ref 15:09:25): Slot 15:00–17:00 PD 11.52m intact.
- Test 5 (`mail.py`): Clean `text/plain` without `| | |`, no `display:none`,
  no `X-Mailer`, no forged `@gmail.com` Message-ID.
