"""
metrics.py — glue between sched.py (pure window math) and db.py (data),
producing the numbers every dashboard page needs: target vs actual per
hourly window, shift-cumulative totals, efficiency %, current model, etc.
"""

from datetime import datetime, timedelta, time as dtime
import math

import db
import sched


def normalized_line(line):
    """Return a copy of a `lines` row with shift_start_time coerced to a
    real datetime.time (pymysql hands TIME columns back as timedelta).
    If the row carries a `shift_start_override` (from active_lines, i.e. a
    Leader confirmed/edited today's start time), that takes precedence over
    the line's own default."""
    line = dict(line)
    # Production timing is controlled by the actual Start production event.
    # Hourly efficiency remains a fixed 60-minute wall-clock window; the old
    # per-line default start/shift-length controls are intentionally ignored.
    line["shift_start_time"] = sched.as_time(dtime(0, 0))
    line["window_minutes"] = 60
    line["shift_length_minutes"] = 1440
    return line


def running_segments(status_log, start, end):
    """List of (seg_start, seg_end) tuples where the line's status was
    'running', clipped to [start, end). `status_log` is the line's full
    status history (ascending, already fetched by the caller) — no DB
    access happens in here. An empty status_log is treated as running for
    the whole range (backward compatible with lines that predate the
    Start/Pause/Stop feature). Once a line has at least one status row, any
    time before that very first row is *also* treated as running (nothing
    had explicitly stopped it yet)."""
    if not status_log:
        return []

    segs = []
    first_change = status_log[0]["changed_at"]
    if start < first_change:
        c_end = min(end, first_change)
        if c_end > start:
            segs.append((start, c_end))

    for i, entry in enumerate(status_log):
        if entry["status"] != "running":
            continue
        seg_start = entry["changed_at"]
        seg_end = status_log[i + 1]["changed_at"] if i + 1 < len(status_log) else end
        c_start = max(seg_start, start)
        c_end = min(seg_end, end)
        if c_end > c_start:
            segs.append((c_start, c_end))
    return segs


def target_for_range(model_log, status_log, start, end, reset_at=None):
    """Ideal target pieces for [start, end), split by model and RUNNING time.

    Counter resets are not production stops and must not truncate target time.
    ``reset_at`` remains in the signature for compatibility with existing
    callers, but is intentionally ignored.
    """
    if end <= start:
        return 0.0
    if not model_log:
        return 0.0
    target = 0.0
    run_segments = running_segments(status_log, start, end)
    if not status_log:
        run_segments = [(start, end)]

    for i, entry in enumerate(model_log):
        seg_start = entry["set_at"]
        seg_end = model_log[i + 1]["set_at"] if i + 1 < len(model_log) else end
        m_start = max(seg_start, start)
        m_end = min(seg_end, end)
        if m_end <= m_start:
            continue
        cycle = float(entry["ideal_cycle_time_seconds"])
        pieces_per_count = int(entry.get("pieces_per_count") or 1)
        if cycle <= 0 or pieces_per_count <= 0:
            continue
        for run_start, run_end in run_segments:
            calc_start = max(m_start, run_start)
            calc_end = min(m_end, run_end)
            if calc_end <= calc_start:
                continue
            target += ((calc_end - calc_start).total_seconds() / cycle) * pieces_per_count
    return target


def _last_reset_at_or_before(reset_log, dt):
    """reset_log: ascending list of datetimes (already fetched). Returns the
    last one <= dt, or None — the in-memory equivalent of db.last_reset_before,
    used so we only fetch the reset log once per snapshot instead of once
    per hourly window."""
    result = None
    for r in reset_log:
        if r <= dt:
            result = r
        else:
            break
    return result


def _actual_from_counts(counts, start, end):
    """Sum qty for pre-fetched (counted_at, qty) rows falling in [start, end)."""
    return sum(c["qty"] for c in counts if start <= c["counted_at"] < end)


def efficiency(actual, target):
    if not target:
        return None
    return (float(actual) / float(target)) * 100.0



def plan_ideal_target(line_id, plan=None, at_dt=None):
    """Return ideal PCS output from planned operation time and model cycle.

    Admin planned downtime accrues progressively across each 120/160-minute
    period. For the first model's 07:00–09:00 period, subtract the model's
    standard-setup and First Board allowances from the Admin setting first,
    then accrue the adjusted amount only across the remaining processing
    window (normally 08:00–09:00, a 60-minute basis). A start before 08:00 can
    include early operation time without planned-downtime accrual before 08:00.
    Later periods use their full 120-minute basis; Period 6 uses 160 minutes.
    Later models retain their separate Changeover expected-start adjustment.
    """
    at_dt = at_dt or datetime.now()
    if plan is None:
        plan = db.active_plan_for_shift(line_id)
        if plan is None:
            plans = db.list_plans(line_id, include_cancelled=False)
            done = [x for x in plans if x.get("status") == "done"]
            plan = done[-1] if done else None
    if not plan or not plan.get("started_at"):
        return 0.0
    end_at = min(plan.get("completed_at") or at_dt, at_dt)
    if end_at <= plan["started_at"]:
        return 0.0
    return _plan_performance_snapshot(line_id, plan, end_at).get("target", 0.0)


def plan_efficiency(line_id, plan=None, at_dt=None):
    """Plan Performance = eligible actual PCS / ideal output from planned time.

    First Board quantities recorded before Start Production remain included in
    plan quantity/Quality totals, but are excluded from the Performance
    numerator. Ideal output uses the model's planned operation time: elapsed
    Target Plan period time less prorated Admin planned downtime (and, for a
    later model, the full actual Changeover / First Board setup envelope).
    """
    at_dt = at_dt or datetime.now()
    if plan is None:
        plan = db.active_plan_for_shift(line_id)
        if plan is None:
            plans = db.list_plans(line_id, include_cancelled=False)
            done = [x for x in plans if x.get("status") == "done"]
            plan = done[-1] if done else None
    if not plan or not plan.get("started_at"):
        return None
    end_at = min(plan.get("completed_at") or at_dt, at_dt)
    if end_at <= plan["started_at"]:
        return None
    data = _plan_performance_snapshot(line_id, plan, end_at)
    return efficiency(data.get("actual", 0), data.get("target", 0))

def plan_count_start_at(plan):
    """Return the quantity-counting start for a production plan.

    When 1st Board / 1st 5 is enabled, the counter is reset and counting
    begins when that verification starts. Those test pieces are part of the
    plan's final total quantity, so actual quantity must be measured from the
    1st Board start rather than the later Start-production timestamp.
    Target accumulation still begins only at ``plan['started_at']``.
    """
    if not plan:
        return None
    return plan.get("first_board_5_started_at") or plan.get("started_at")


def plan_actual(line_id, plan=None, at_dt=None):
    """Actual quantity belonging to the whole plan, including 1st Board /
    1st 5 pieces when that gate was used."""
    at_dt = at_dt or datetime.now()
    if plan is None:
        plan = db.active_plan_for_shift(line_id)
    if not plan or not plan.get("started_at"):
        return 0
    end_at = plan.get("completed_at") or at_dt
    count_start = plan_count_start_at(plan) or plan["started_at"]
    return db.actual_qty_since(line_id, count_start, end_at)

def production_start_hourly_rows(line_id, plan=None, at_dt=None, window_minutes=60):
    """Hourly KPI rows anchored to the actual production start of a plan.

    The normal daily snapshot is intentionally shift-anchored.  The Line Board
    chart, however, should start at the exact Start Production timestamp for
    the currently running plan.  Each following bucket is one hour from that
    timestamp, rather than from 00:00 or the 07:00 shift boundary.
    """
    at_dt = at_dt or datetime.now()
    if plan is None:
        plan = db.active_plan_for_shift(line_id)
    if not plan or not plan.get("started_at"):
        return []

    start = plan["started_at"]
    end = plan.get("completed_at") or at_dt
    if end <= start:
        return []

    # Fetch the same four event streams used by the dashboard KPI engine once.
    model_log = db.get_model_log(line_id, end)
    status_log = db.get_status_log(line_id, end)
    reset_log = db.get_reset_log(line_id, end)
    counts = db.get_counts_since(line_id, start, end)

    windows = []
    cursor = start
    idx = 0
    while cursor < end:
        window_end = min(cursor + timedelta(minutes=window_minutes), end)
        windows.append({
            "index": idx,
            "start": cursor,
            "end": cursor + timedelta(minutes=window_minutes),
            "is_current": window_end >= end and plan.get("completed_at") is None,
            "capped_end": window_end,
        })
        cursor = cursor + timedelta(minutes=window_minutes)
        idx += 1

    downtime_events = _list_line_downtime_events_overlapping(line_id, start, end, limit=5000)
    return line_window_rows(
        windows, model_log, status_log, reset_log, counts,
        downtime_events=downtime_events,
    )



def seven_am_hourly_rows(line, at_dt=None):
    """Hourly rows for the current production shift.

    The production shift still begins at 07:00, but the graph itself begins
    at the hour containing the actual start of the currently running plan.
    For example, a production start at 08:30 produces graph buckets starting
    at 08:00, while the UI separately reports the exact 08:30 start time.
    """
    at_dt = at_dt or datetime.now()

    # First determine today's 07:00 shift and locate the authoritative active
    # plan. The active plan's started_at is the source for the graph anchor.
    shift_line = dict(line)
    shift_line["shift_start_time"] = sched.as_time(dtime(7, 0))
    shift_line["window_minutes"] = 60
    shift_line["shift_length_minutes"] = 1440
    shift_anchor, shift_windows = sched.todays_windows(shift_line, at_dt)
    if not shift_windows:
        return shift_anchor, [], None

    day_start = shift_windows[0]["start"]
    day_end = max(shift_windows[-1]["end"], at_dt)
    model_log, status_log, reset_log, counts = _fetch_line_logs(
        line["id"], day_start, day_end
    )

    active_plan = db.active_plan_for_shift(line["id"])
    model_log = _authoritative_plan_model_log(model_log, active_plan)

    # Exact production start is the active plan's start when available. This
    # avoids accidentally using an older completed model's running event.
    production_start = active_plan.get("started_at") if active_plan else None
    if production_start is None:
        starts = [
            e["changed_at"] for e in status_log
            if e.get("status") == "running" and e.get("changed_at") >= shift_anchor
        ]
        production_start = min(starts) if starts else None

    # Anchor the visual graph to the beginning of the production-start hour:
    # 07:36 -> 07:00, 08:30 -> 08:00, 14:05 -> 14:00.
    graph_anchor = shift_anchor
    if production_start:
        graph_anchor = production_start.replace(minute=0, second=0, microsecond=0)
        if graph_anchor < shift_anchor:
            graph_anchor = shift_anchor

    graph_line = dict(line)
    graph_line["shift_start_time"] = graph_anchor.time()
    graph_line["window_minutes"] = 60
    graph_line["shift_length_minutes"] = 1440
    graph_anchor, windows = sched.todays_windows(graph_line, at_dt)
    if not windows:
        return graph_anchor, [], production_start

    # Counts/logs were fetched from 07:00 so the first displayed bucket can
    # still calculate correctly when the graph starts at 08:00 or later.
    downtime_events = _list_line_downtime_events_overlapping(line["id"], day_start, day_end, limit=5000)
    rows = line_window_rows(
        windows, model_log, status_log, reset_log, counts,
        downtime_events=downtime_events,
    )

    # When a current plan exists, keep the graph tied to that plan's actual
    # running interval; do not display bars from an older completed model.
    if active_plan and active_plan.get("started_at"):
        ps = active_plan["started_at"]
        pe = active_plan.get("completed_at") or at_dt
        rows = [
            r for r in rows
            if r.get("capped_end") > ps and r.get("start") < pe
        ]

    return graph_anchor, rows, production_start

def plan_seven_am_hourly_rows(line, plan, at_dt=None):
    """Return 07:00-anchored hourly rows scoped to one production plan.

    Supports both an active plan (using ``at_dt``) and a completed plan (using
    its ``completed_at`` timestamp as the end of the production interval).

    Target is derived directly from this plan model's ideal cycle time.
    For a full production hour:
        target = 3600 / ideal_cycle_time_seconds

    Thus a 24.49 s cycle produces 146.998 ~= 147 PCS/hour.  The first/current
    partial hour is prorated from the actual production start/current time.
    Actual counts remain the same PLC/database actuals used by Line Board.
    """
    at_dt = at_dt or datetime.now()
    if not plan or not plan.get("started_at"):
        return [], None

    graph_line = dict(line)
    graph_line["shift_start_time"] = sched.as_time(dtime(7, 0))
    graph_line["window_minutes"] = 60
    graph_line["shift_length_minutes"] = 1440
    anchor, windows = sched.todays_windows(graph_line, at_dt)
    if not windows:
        return [], plan.get("started_at")

    plan_start = plan["started_at"]
    plan_end = plan.get("completed_at") or at_dt
    if plan_end <= plan_start:
        return [], plan_start

    # The active production plan is authoritative for cycle time.
    cycle = float(plan.get("ideal_cycle_time_seconds") or 0)
    if cycle <= 0:
        # Fallback only for legacy plan rows that do not carry cycle time.
        model = db.get_model(plan["model_id"])
        cycle = float(model.get("ideal_cycle_time_seconds") or 0) if model else 0
    if cycle <= 0:
        return [], plan_start

    day_start = windows[0]["start"]
    day_end = max(windows[-1]["end"], at_dt)
    model_log, status_log, reset_log, counts = _fetch_line_logs(
        line["id"], day_start, day_end
    )

    # Actual quantity includes the 1st Board / 1st 5 counts when the gate was
    # used. Target calculations below still begin at the production start.
    count_start = plan_count_start_at(plan) or plan_start
    plan_counts = [
        c for c in counts
        if count_start <= c.get("counted_at") < plan_end
    ]

    rows = []
    for w in windows:
        bucket_start = w["start"]
        bucket_end = w["end"]
        # Target/actual scope for this plan in this displayed hour.
        calc_start = max(bucket_start, plan_start)
        calc_end = min(bucket_end, plan_end, at_dt)
        if calc_end <= calc_start:
            continue

        pieces_per_count = int(plan.get("pieces_per_count") or 1)
        target = ((calc_end - calc_start).total_seconds() / cycle) * pieces_per_count
        actual = sum(
            c["qty"] for c in plan_counts
            if max(bucket_start, count_start) <= c.get("counted_at") < calc_end
        )

        row = dict(w)
        row["start"] = bucket_start
        row["end"] = bucket_end
        row["capped_end"] = calc_end
        row["target"] = target
        row["actual"] = actual
        row["efficiency"] = efficiency(actual, target)
        rows.append(row)

    return rows, plan_start

# Six sequential capacity periods are relative to the model's actual
# Start Production timestamp. The final period covers the 17:00-19:40
# production window shown in the original shift example (160 minutes).
PLAN_CAPACITY_PERIODS = [
    (120, "1st 2 hours"),
    (120, "2nd 2 hours"),
    (120, "3rd 2 hours"),
    (120, "4th 2 hours"),
    (120, "5th 2 hours"),
    (160, "6th period (2h 40m)"),
]

# Solder-paste thawing + post-mixing First Board schedule for the first model
# of the shift (v169):
# - Thawing runs 06:00–08:00 (overlapping Period 1's 07:00–08:00 line setup).
# - Solder-paste mixing runs 20 minutes (08:00–08:20 -> 80 min from 07:00).
# - First Board confirmation starts immediately after mixing at 08:20 using the
#   model's configured DB allowance (default 30 min -> 08:20–08:50).
# - Remaining Period 1 processing window is 08:50–09:00 (10.00 min for a 30-min
#   First Board). Adjusted Admin planned downtime (Period 1 Admin PD − setup −
#   First Board, e.g. 75.50 − 60.00 = 15.50 min on the 60.00-min post-setup
#   basis) is prorated against that 60.00-min basis across the remaining window
#   (e.g. 15.50 × 10.00 / 60.00 = 2.58 min -> 10.00 − 2.58 = 7.42 min).
FIRST_MODEL_THAWING_START_OFFSET_MINUTES = -60  # 06:00 relative to 07:00 shift start
FIRST_MODEL_THAWING_END_OFFSET_MINUTES = 60     # 08:00 relative to 07:00 shift start
FIRST_MODEL_THAWING_MIXING_MINUTES = 20         # 08:00–08:20 solder-paste mixing
FIRST_MODEL_THAWING_MIX_END_OFFSET_MINUTES = (
    FIRST_MODEL_THAWING_END_OFFSET_MINUTES + FIRST_MODEL_THAWING_MIXING_MINUTES
)  # 80 minutes from 07:00 shift start -> 08:20
# Retained for backward compatibility with existing imports.
FIRST_MODEL_THAWING_EXTRA_PLANNED_DOWNTIME_MINUTES = FIRST_MODEL_THAWING_MIX_END_OFFSET_MINUTES


def _capacity_slot_for_time(reference_at, shift_start_at):
    """Return the fixed shift-capacity slot containing a timestamp."""
    elapsed_minutes = max(0.0, (reference_at - shift_start_at).total_seconds() / 60.0)
    offset = 0.0
    for index, (duration_minutes, _name) in enumerate(PLAN_CAPACITY_PERIODS):
        next_offset = offset + duration_minutes
        if elapsed_minutes < next_offset:
            bucket_start = shift_start_at + timedelta(minutes=offset)
            bucket_end = shift_start_at + timedelta(minutes=next_offset)
            return index, bucket_start, bucket_end
        offset = next_offset
    return len(PLAN_CAPACITY_PERIODS), shift_start_at + timedelta(minutes=offset), shift_start_at + timedelta(minutes=offset + 120)


def _changeover_expected_production_schedule(plan, incoming_changeover):
    """Resolve the scheduled first processing time for a later-model changeover.

    The changeover-matrix allowance plus the model's First Board allowance
    establish the expected production-start timestamp:

        expected_production_start_at = Changeover start + matrix + First Board.

    Starting v175, planned downtime is prorated directly from the Admin
    planned-downtime setting of the shift period containing
    ``expected_production_start_at`` (and each subsequent shift period in clock
    order), rather than restarting at Period 1's planned downtime.
    """
    if not plan or not incoming_changeover:
        return None
    changeover_start = incoming_changeover.get("stopped_at")
    if not changeover_start:
        return None

    try:
        changeover_matrix_minutes = float(
            db.get_changeover_allowed_minutes(incoming_changeover.get("id")) or 0.0
        )
    except Exception:
        changeover_matrix_minutes = 30.0
    try:
        first_board_minutes = float(
            db.get_model_first_board_allowed_minutes(plan.get("model_id"))
        )
    except Exception:
        first_board_minutes = 30.0
    try:
        standard_setup_minutes = float(
            db.get_model_standard_setup_minutes(plan.get("model_id"))
        )
    except Exception:
        standard_setup_minutes = 30.0

    changeover_matrix_minutes = max(0.0, changeover_matrix_minutes)
    first_board_minutes = max(0.0, first_board_minutes)
    standard_setup_minutes = max(0.0, standard_setup_minutes)
    expected_start = changeover_start + timedelta(
        minutes=changeover_matrix_minutes + first_board_minutes
    )
    return {
        "changeover_start_at": changeover_start,
        "expected_production_start_at": expected_start,
        "changeover_matrix_allowance_minutes": changeover_matrix_minutes,
        "first_board_allowance_minutes": first_board_minutes,
        "standard_setup_allowance_minutes": standard_setup_minutes,
        "admin_planned_downtime_offset_minutes": 0.0,
    }


def _cycle_time_target_for_period(duration_minutes, configured_planned_downtime_minutes,
                                  window_start, window_end, cycle_time_seconds,
                                  pieces_per_count=1, extra_planned_downtime_minutes=0):
    """Return the ideal PCS target for a period after planned-downtime inputs.

    For a partial first bucket, the configured downtime is prorated against the
    full 120/160-minute period, using only the time from ``window_start``.
    Target PCS = available planned production seconds / ideal cycle seconds
                 * pieces per count.
    """
    full_period_seconds = max(0.0, float(duration_minutes or 0) * 60.0)
    target_window_seconds = max(0.0, (window_end - window_start).total_seconds())
    fraction = min(1.0, target_window_seconds / full_period_seconds) if full_period_seconds else 0.0
    configured_minutes = max(0.0, float(configured_planned_downtime_minutes or 0))
    extra_minutes = max(0.0, float(extra_planned_downtime_minutes or 0))
    total_planned_downtime_seconds = min(
        target_window_seconds,
        (configured_minutes + extra_minutes) * 60.0 * fraction,
    )
    available_seconds = max(0.0, target_window_seconds - total_planned_downtime_seconds)
    try:
        cycle = float(cycle_time_seconds or 0)
        multiplier = max(1, int(pieces_per_count or 1))
    except (TypeError, ValueError):
        cycle, multiplier = 0.0, 1
    target_pcs = int(math.floor((available_seconds / cycle) * multiplier + 0.5)) if cycle > 0 else 0
    return {
        "target_pcs": max(0, target_pcs),
        "target_window_seconds": target_window_seconds,
        "planned_downtime_seconds": total_planned_downtime_seconds,
        "available_seconds": available_seconds,
        # The configured downtime accrues progressively throughout the target
        # window, so the ideal-output curve starts at the window boundary rather
        # than waiting until the full-period allowance has elapsed.
        "target_start": window_start,
        "planned_downtime_end_if_front_loaded": window_start + timedelta(seconds=total_planned_downtime_seconds),
        "fraction_elapsed": fraction,
    }


def plan_capacity_rows(line_id, plan, at_dt=None, graph_start_at=None, shift_start_at=None):
    """Build plan/output buckets from ideal cycle time and planned downtime.

    Admin's per-model planned-downtime profile is now the sole editable
    period-by-period capacity input. The theoretical target for each period is
    derived from its planned production time and the model's ideal cycle time.
    Periods 1-5 are 120 minutes; period 6 is 160 minutes.

    The first plan of the shift is anchored at the shift boundary. For a later
    model with incoming Changeover, the matrix allowance + First Board allowance
    establish the expected production-start timestamp. Its six-period profile
    restarts in the fixed shift bucket containing that expected start. The first
    Admin planned-downtime entry is reduced by the model's standard-setup + First
    Board allowances, then prorated over the remaining part of that 120/160-minute
    bucket. If the first shift model has thawing confirmed, thawing (06:00–08:00)
    plus 20 minutes of mixing (08:00–08:20) followed by the model's First Board
    confirmation (default 30 min -> 08:20–08:50) leave a 10-minute Period 1
    processing window (08:50–09:00). Adjusted Admin planned downtime (Admin PD −
    setup − First Board) is prorated against the 60-minute post-setup basis over
    that remaining window (e.g. 15.5 × 10 / 60 = 2.58 min -> 7.42 min).

    Target PCS = max(0, period minutes - planned downtime) * 60
                 / ideal cycle time * PCS per count.
    The plan's ordered quantity caps the displayed targets; unused target
    capacity is not transferred to a later period.
    """
    at_dt = at_dt or datetime.now()
    if not plan or not plan.get("started_at"):
        return {"rows": [], "uncovered_qty": 0, "capacity_source": "none"}

    plan = dict(plan)
    plan_start = plan["started_at"]
    completed_at = plan.get("completed_at")

    if plan.get("id"):
        try:
            latest_plan = db.get_plan(plan["id"])
            if latest_plan:
                plan.update(latest_plan)
                plan_start = plan.get("started_at") or plan_start
                completed_at = plan.get("completed_at")
        except Exception:
            pass

    plan_end = completed_at or at_dt
    if completed_at and completed_at <= plan_start:
        return {"rows": [], "uncovered_qty": 0, "capacity_source": "none"}
    if not completed_at and at_dt < plan_start:
        return {"rows": [], "uncovered_qty": 0, "capacity_source": "none"}

    cycle = plan.get("ideal_cycle_time_seconds")
    pieces_per_count = plan.get("pieces_per_count")
    model = None
    needs_model_values = cycle is None or pieces_per_count is None
    try:
        needs_model_values = needs_model_values or float(cycle or 0) <= 0 or int(pieces_per_count or 0) <= 0
    except (TypeError, ValueError):
        needs_model_values = True
    if plan.get("model_id") and needs_model_values:
        model = db.get_model(plan["model_id"])
        if model:
            if cycle is None or float(cycle or 0) <= 0:
                cycle = model.get("ideal_cycle_time_seconds")
            if pieces_per_count is None or int(pieces_per_count or 0) <= 0:
                pieces_per_count = model.get("pieces_per_count")
    try:
        cycle = float(cycle or 0)
        pieces_per_count = max(1, int(pieces_per_count or 1))
    except (TypeError, ValueError):
        cycle, pieces_per_count = 0.0, 1

    try:
        planned_downtime_profile = db.get_model_plan_availability_profile(plan.get("model_id"))
    except Exception:
        planned_downtime_profile = [0.0] * len(PLAN_CAPACITY_PERIODS)
    planned_downtime_profile = list(planned_downtime_profile or [0.0] * len(PLAN_CAPACITY_PERIODS))[:len(PLAN_CAPACITY_PERIODS)]
    if len(planned_downtime_profile) < len(PLAN_CAPACITY_PERIODS):
        planned_downtime_profile.extend([0.0] * (len(PLAN_CAPACITY_PERIODS) - len(planned_downtime_profile)))

    planned_qty = max(0, int(plan.get("planned_qty") or 0))
    count_start = plan_count_start_at(plan) or plan_start
    incoming_changeover = None
    changeover_schedule = None
    if plan.get("id"):
        try:
            incoming_changeover = db.changeover_for_plan(plan.get("id"))
        except Exception:
            incoming_changeover = None
        if incoming_changeover and incoming_changeover.get("stopped_at"):
            changeover_schedule = _changeover_expected_production_schedule(plan, incoming_changeover)
    is_first_shift_model = (graph_start_at is not None) and (changeover_schedule is None)
    thawing_applied = bool(plan.get("solder_paste_thawing_applied")) and is_first_shift_model

    if is_first_shift_model:
        shift_start = graph_start_at
        first_slot_index = 0
        target_reference_at = shift_start
    else:
        shift_start = shift_start_at or db.production_shift_start(plan_start)
        target_reference_at = (
            changeover_schedule.get("expected_production_start_at")
            if changeover_schedule else
            (plan.get("first_board_5_started_at") or plan_start)
        )
        first_slot_index, _first_bucket_start, _first_bucket_end = _capacity_slot_for_time(
            target_reference_at, shift_start
        )

    period_specs = []
    theoretical_total = 0
    if first_slot_index < len(PLAN_CAPACITY_PERIODS):
        offset = sum(duration for duration, _ in PLAN_CAPACITY_PERIODS[:first_slot_index])
        for slot_index in range(first_slot_index, len(PLAN_CAPACITY_PERIODS)):
            duration_minutes, period_name = PLAN_CAPACITY_PERIODS[slot_index]
            bucket_start = shift_start + timedelta(minutes=offset)
            bucket_end = bucket_start + timedelta(minutes=duration_minutes)
            # v175: Always index the Admin planned-downtime profile by the actual
            # shift clock period (slot_index) so changeover plans prorate from the
            # planned downtime configured for that specific shift time window.
            profile_index = slot_index
            is_first_plan_slot = (slot_index == first_slot_index)
            target_window_start = target_reference_at if is_first_plan_slot else bucket_start
            configured_pd = float(planned_downtime_profile[profile_index] or 0) if profile_index < len(planned_downtime_profile) else 0.0
            # v171/v175: Admin planned downtime is declared directly per shift period
            # because Standard Setup / Changeover and First Board are configured
            # separately and establish the reference production start time.
            admin_pd_offset = 0.0
            first_model_thaw_period = bool(is_first_shift_model and thawing_applied and is_first_plan_slot)
            thaw_mixing_minutes = 0.0
            thaw_window_minutes = 0.0
            thaw_pd_basis_minutes = float(duration_minutes)
            thaw_standard_setup_minutes = 0.0
            thaw_first_board_minutes = 0.0
            thaw_mix_end_at = None
            thaw_window_start_at = None
            p1_setup_window_offset = 0.0
            p1_post_setup_basis = float(duration_minutes)
            p1_scheduled_start_at = None
            if first_model_thaw_period:
                try:
                    thaw_first_board_minutes = max(
                        0.0, float(db.get_model_first_board_allowed_minutes(plan.get("model_id")) or 0.0)
                    )
                except Exception:
                    thaw_first_board_minutes = 30.0
                try:
                    thaw_standard_setup_minutes = max(
                        0.0, float(db.get_model_standard_setup_minutes(plan.get("model_id")) or 0.0)
                    )
                except Exception:
                    thaw_standard_setup_minutes = 30.0
                p1_setup_window_offset = min(
                    float(duration_minutes),
                    thaw_standard_setup_minutes + thaw_first_board_minutes,
                )
                thaw_pd_basis_minutes = max(0.0, float(duration_minutes) - p1_setup_window_offset)
                p1_post_setup_basis = thaw_pd_basis_minutes
                thaw_mix_end_offset = min(
                    float(duration_minutes),
                    float(FIRST_MODEL_THAWING_MIX_END_OFFSET_MINUTES),
                )
                thaw_mixing_minutes = float(FIRST_MODEL_THAWING_MIXING_MINUTES)
                thaw_window_offset = min(
                    float(duration_minutes),
                    max(p1_setup_window_offset, thaw_mix_end_offset + thaw_first_board_minutes),
                )
                thaw_mix_end_at = bucket_start + timedelta(minutes=thaw_mix_end_offset)
                target_window_start = bucket_start + timedelta(minutes=thaw_window_offset)
                thaw_window_start_at = target_window_start
                p1_scheduled_start_at = target_window_start
                thaw_window_minutes = max(0.0, (bucket_end - target_window_start).total_seconds() / 60.0)
                effective_configured_pd = max(0.0, configured_pd)
                thaw_extra = 0.0
                prorated_pd_minutes = (
                    min(
                        thaw_window_minutes,
                        effective_configured_pd * (thaw_window_minutes / thaw_pd_basis_minutes),
                    )
                    if thaw_pd_basis_minutes > 0 else 0.0
                )
                available_seconds = max(0.0, (thaw_window_minutes - prorated_pd_minutes) * 60.0)
                target_pcs = (
                    int(math.floor((available_seconds / cycle) * pieces_per_count + 0.5))
                    if cycle > 0 else 0
                )
                period_target = {
                    "target_pcs": max(0, target_pcs),
                    "target_window_seconds": thaw_window_minutes * 60.0,
                    "planned_downtime_seconds": prorated_pd_minutes * 60.0,
                    "available_seconds": available_seconds,
                    "target_start": target_window_start,
                    "planned_downtime_end_if_front_loaded": target_window_start + timedelta(seconds=prorated_pd_minutes * 60.0),
                    "fraction_elapsed": (thaw_window_minutes / thaw_pd_basis_minutes) if thaw_pd_basis_minutes > 0 else 0.0,
                }
            else:
                effective_configured_pd = max(0.0, configured_pd)
                thaw_extra = 0.0
                if is_first_shift_model and is_first_plan_slot:
                    try:
                        p1_first_board_min = max(
                            0.0, float(db.get_model_first_board_allowed_minutes(plan.get("model_id")) or 0.0)
                        )
                    except Exception:
                        p1_first_board_min = 30.0
                    try:
                        p1_std_setup_min = max(
                            0.0, float(db.get_model_standard_setup_minutes(plan.get("model_id")) or 0.0)
                        )
                    except Exception:
                        p1_std_setup_min = 30.0
                    thaw_standard_setup_minutes = p1_std_setup_min
                    thaw_first_board_minutes = p1_first_board_min
                    p1_setup_window_offset = min(float(duration_minutes), p1_std_setup_min + p1_first_board_min)
                    p1_post_setup_basis = max(0.0, float(duration_minutes) - p1_setup_window_offset)
                    p1_scheduled_start_at = bucket_start + timedelta(minutes=p1_setup_window_offset)
                    # v173: Period 1 scheduled window is always fixed at
                    # 120 - standard_setup - first_board (e.g. 90m for 15+15, 60m for 30+30).
                    target_window_start = p1_scheduled_start_at
                    applied_p1_pd = min(p1_post_setup_basis, effective_configured_pd)
                    available_minutes = max(0.0, p1_post_setup_basis - applied_p1_pd)
                    available_seconds = available_minutes * 60.0
                    target_pcs = (
                        int(math.floor((available_seconds / cycle) * pieces_per_count + 0.5))
                        if cycle > 0 else 0
                    )
                    period_target = {
                        "target_pcs": max(0, target_pcs),
                        "target_window_seconds": p1_post_setup_basis * 60.0,
                        "planned_downtime_seconds": applied_p1_pd * 60.0,
                        "available_seconds": available_seconds,
                        "target_start": target_window_start,
                        "planned_downtime_end_if_front_loaded": target_window_start + timedelta(seconds=applied_p1_pd * 60.0),
                        "fraction_elapsed": 1.0 if p1_post_setup_basis > 0 else 0.0,
                    }
                elif changeover_schedule and is_first_plan_slot:
                    scheduled_start = changeover_schedule["expected_production_start_at"]
                    target_window_start = scheduled_start
                    period_target = _cycle_time_target_for_period(
                        duration_minutes, effective_configured_pd, scheduled_start, bucket_end,
                        cycle, pieces_per_count, extra_planned_downtime_minutes=0.0,
                    )
                else:
                    period_target = _cycle_time_target_for_period(
                        duration_minutes, effective_configured_pd, target_window_start, bucket_end,
                        cycle, pieces_per_count, extra_planned_downtime_minutes=thaw_extra,
                    )
            theoretical_total += period_target["target_pcs"]
            period_time_label = f"{bucket_start:%H:%M}–{bucket_end:%H:%M}"
            period_specs.append({
                "period": slot_index + 1,
                "period_name": period_name + (
                    " (partial)" if (not is_first_shift_model) and slot_index == first_slot_index and target_window_start > bucket_start else ""
                ),
                "period_time_label": period_time_label,
                "start": bucket_start,
                "full_end": bucket_end,
                "duration_minutes": duration_minutes,
                "target_window_start": target_window_start,
                "target_start": period_target["target_start"],
                "capacity": period_target["target_pcs"],
                "planned_downtime_configured_minutes": configured_pd,
                "planned_downtime_offset_minutes": admin_pd_offset,
                "planned_downtime_effective_configured_minutes": effective_configured_pd,
                "planned_downtime_extra_minutes": thaw_extra,
                "planned_downtime_effective_minutes": period_target["planned_downtime_seconds"] / 60.0,
                "available_production_minutes": period_target["available_seconds"] / 60.0,
                "changeover_matrix_allowance_minutes": changeover_schedule.get("changeover_matrix_allowance_minutes", 0.0) if changeover_schedule and is_first_plan_slot else 0.0,
                "first_board_allowance_minutes": (
                    changeover_schedule.get("first_board_allowance_minutes", 0.0)
                    if changeover_schedule and is_first_plan_slot
                    else thaw_first_board_minutes if is_first_shift_model and is_first_plan_slot else 0.0
                ),
                "standard_setup_allowance_minutes": (
                    changeover_schedule.get("standard_setup_allowance_minutes", 0.0)
                    if changeover_schedule and is_first_plan_slot
                    else thaw_standard_setup_minutes if is_first_shift_model and is_first_plan_slot else 0.0
                ),
                "expected_production_start_at": (
                    changeover_schedule.get("expected_production_start_at")
                    if changeover_schedule and is_first_plan_slot
                    else p1_scheduled_start_at if is_first_shift_model and is_first_plan_slot else None
                ),
                "post_setup_basis_minutes": p1_post_setup_basis if is_first_shift_model and is_first_plan_slot else float(duration_minutes),
                "thawing_mixing_minutes": thaw_mixing_minutes if first_model_thaw_period else 0.0,
                "thawing_window_minutes": thaw_window_minutes if first_model_thaw_period else 0.0,
                "thawing_pd_basis_minutes": thaw_pd_basis_minutes if first_model_thaw_period else p1_post_setup_basis,
                "thawing_standard_setup_minutes": thaw_standard_setup_minutes if is_first_shift_model and is_first_plan_slot else 0.0,
                "thawing_first_board_minutes": thaw_first_board_minutes if is_first_shift_model and is_first_plan_slot else 0.0,
                "thawing_mix_end_at": thaw_mix_end_at if first_model_thaw_period else None,
                "thawing_window_start_at": thaw_window_start_at if first_model_thaw_period else None,
                "profile_index": profile_index,
            })
            offset += duration_minutes
    else:
        # A model first introduced beyond the configured six shift buckets is
        # represented in the final 160-minute bucket, starting at its gate time
        # and using the final shift period's configured planned downtime.
        duration_minutes = PLAN_CAPACITY_PERIODS[-1][0]
        bucket_start = target_reference_at
        bucket_end = bucket_start + timedelta(minutes=duration_minutes)
        profile_index = len(PLAN_CAPACITY_PERIODS) - 1
        configured_pd = float(planned_downtime_profile[profile_index] or 0) if profile_index < len(planned_downtime_profile) else 0.0
        admin_pd_offset = 0.0
        effective_configured_pd = max(0.0, configured_pd)
        scheduled_target = _cycle_time_target_for_period(
            duration_minutes, effective_configured_pd, target_reference_at, bucket_end,
            cycle, pieces_per_count,
        )
        effective_window_start = target_reference_at
        if changeover_schedule and plan_start < target_reference_at:
            effective_window_start = max(changeover_schedule["changeover_start_at"], plan_start)
            window_seconds = max(0.0, (bucket_end - effective_window_start).total_seconds())
            available_seconds = scheduled_target["available_seconds"]
            window_pd_seconds = max(0.0, window_seconds - available_seconds)
            period_target = {
                "target_pcs": scheduled_target["target_pcs"],
                "target_window_seconds": window_seconds,
                "planned_downtime_seconds": window_pd_seconds,
                "available_seconds": available_seconds,
                "target_start": effective_window_start,
                "planned_downtime_end_if_front_loaded": effective_window_start + timedelta(seconds=window_pd_seconds),
                "fraction_elapsed": scheduled_target["fraction_elapsed"],
            }
        else:
            period_target = scheduled_target
        theoretical_total += period_target["target_pcs"]
        period_specs.append({
            "period": len(PLAN_CAPACITY_PERIODS),
            "period_name": PLAN_CAPACITY_PERIODS[-1][1],
            "start": bucket_start,
            "full_end": bucket_end,
            "duration_minutes": duration_minutes,
            "target_window_start": effective_window_start,
            "target_start": period_target["target_start"],
            "capacity": period_target["target_pcs"],
            "planned_downtime_configured_minutes": configured_pd,
            "planned_downtime_offset_minutes": admin_pd_offset,
            "planned_downtime_effective_configured_minutes": effective_configured_pd,
            "planned_downtime_extra_minutes": 0.0,
            "planned_downtime_effective_minutes": period_target["planned_downtime_seconds"] / 60.0,
            "available_production_minutes": period_target["available_seconds"] / 60.0,
            "changeover_matrix_allowance_minutes": changeover_schedule.get("changeover_matrix_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "first_board_allowance_minutes": changeover_schedule.get("first_board_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "standard_setup_allowance_minutes": changeover_schedule.get("standard_setup_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "expected_production_start_at": changeover_schedule.get("expected_production_start_at") if changeover_schedule else None,
            "profile_index": profile_index,
        })

    actual_query_end = min(plan_end, at_dt)
    counts = (
        db.get_counts_since(line_id, count_start, actual_query_end)
        if actual_query_end > count_start else []
    )

    def actual_for_interval(bucket_start, bucket_end):
        actual_start = max(bucket_start, count_start)
        actual_end = min(bucket_end, actual_query_end)
        if actual_end > actual_start:
            return sum(
                int(item.get("qty") or 0)
                for item in counts
                if item.get("counted_at") is not None
                and actual_start <= item.get("counted_at") < actual_end
            )
        if completed_at and bucket_start >= completed_at:
            return 0
        return None if bucket_start >= actual_query_end else 0

    rows = []
    remaining = planned_qty
    cumulative_target = 0
    cumulative_actual = 0
    for spec in period_specs:
        bucket_start = spec["start"]
        bucket_end = spec["full_end"]
        display_end = min(bucket_end, completed_at) if completed_at else bucket_end
        if completed_at and display_end <= bucket_start:
            break
        period_capacity = max(0, int(spec.get("capacity") or 0))
        period_target = min(period_capacity, remaining)
        actual_value = actual_for_interval(bucket_start, bucket_end)
        cumulative_target += period_target
        if actual_value is not None:
            cumulative_actual += int(actual_value or 0)
        target_window_seconds = max(
            0.0, (bucket_end - spec["target_start"]).total_seconds()
        )
        rows.append({
            "period": spec["period"],
            "period_name": spec["period_name"],
            "start": bucket_start,
            "end": display_end,
            "full_end": bucket_end,
            "target_window_start": spec["target_window_start"],
            "target_start": spec["target_start"],
            "target": period_target,
            "base_target": period_target,
            "cumulative_target": cumulative_target,
            "hourly_average_target": (period_target / (target_window_seconds / 3600.0)) if target_window_seconds > 0 else 0.0,
            "actual": actual_value,
            "cumulative_actual": cumulative_actual if actual_value is not None else None,
            "duration_minutes": spec["duration_minutes"],
            "planned_downtime_configured_minutes": spec["planned_downtime_configured_minutes"],
            "planned_downtime_extra_minutes": spec["planned_downtime_extra_minutes"],
            "planned_downtime_effective_minutes": spec["planned_downtime_effective_minutes"],
            "available_production_minutes": spec["available_production_minutes"],
            "capacity_profile_index": spec["profile_index"],
            "is_future": bucket_start >= actual_query_end,
            "is_partial": spec["target_window_start"] > bucket_start,
        })
        remaining -= period_target

    allocated_qty = sum(int(row.get("target") or 0) for row in rows)
    uncovered_qty = max(0, planned_qty - min(planned_qty, theoretical_total))
    if is_first_shift_model:
        first_spec = period_specs[0] if period_specs else None
        if first_spec:
            first_period_available_minutes = float(first_spec["available_production_minutes"])
            period_minutes = float(first_spec["duration_minutes"] or 120)
            admin_minutes = float(first_spec["planned_downtime_configured_minutes"] or 0)
            applied_minutes = float(first_spec["planned_downtime_effective_minutes"] or 0)
            if thawing_applied:
                effective_admin = float(first_spec.get("planned_downtime_effective_configured_minutes") or 0)
                thaw_window = float(first_spec.get("thawing_window_minutes") or 10.0)
                thaw_mixing = float(first_spec.get("thawing_mixing_minutes") or 20.0)
                thaw_fb = float(first_spec.get("thawing_first_board_minutes") or 30.0)
                pd_basis = float(first_spec.get("thawing_pd_basis_minutes") or 60.0)
                mix_end_at = first_spec.get("thawing_mix_end_at")
                win_start_at = first_spec.get("thawing_window_start_at")
                fb_span = f"{mix_end_at:%H:%M}–{win_start_at:%H:%M}" if mix_end_at and win_start_at else "08:20–08:50"
                prod_span = f"{win_start_at:%H:%M}–09:00" if win_start_at else "08:50–09:00"
                first_period_adjustment_note = (
                    f"Period {first_spec['period']} ({period_minutes:g} min, thawing 06:00–08:00 + "
                    f"{thaw_mixing:.2f} min mixing 08:00–08:20 + {thaw_fb:.2f} min First Board {fb_span} "
                    f"→ {thaw_window:.2f} min window {prod_span}): "
                    f"Declared Period 1 planned downtime {effective_admin:.2f} min ({pd_basis:.2f}-min post-setup basis), "
                    f"prorated over {thaw_window:.2f} min = {applied_minutes:.2f} min. "
                    f"Available production = {first_period_available_minutes:.2f} min. "
                    f"Ideal target = available minutes × 60 ÷ ideal cycle time ({cycle:.3f} sec) "
                    f"× {pieces_per_count} PCS/count."
                )
            else:
                std_setup_m = float(first_spec.get("standard_setup_allowance_minutes") or 0)
                fb_m = float(first_spec.get("first_board_allowance_minutes") or 0)
                post_basis = float(first_spec.get("post_setup_basis_minutes") or max(0.0, period_minutes - std_setup_m - fb_m))
                sched_start = first_spec.get("expected_production_start_at")
                sched_label = f"{sched_start:%H:%M}" if sched_start else "08:00"
                first_period_adjustment_note = (
                    f"Period {first_spec['period']} ({period_minutes:g} min; setup {std_setup_m:.2f}m + First Board {fb_m:.2f}m "
                    f"→ target start {sched_label}, {post_basis:.2f}-min post-setup window): "
                    f"Declared planned downtime {admin_minutes:.2f} min applied. "
                    f"Available production = {first_period_available_minutes:.2f} min. "
                    f"Ideal target = available minutes × 60 ÷ ideal cycle time ({cycle:.3f} sec) "
                    f"× {pieces_per_count} PCS/count."
                )
        else:
            first_period_available_minutes = 0.0
            first_period_adjustment_note = None
    else:
        first_spec = period_specs[0] if period_specs else None
        first_period_available_minutes = float(first_spec["available_production_minutes"]) if first_spec else 0.0
        if first_spec and changeover_schedule:
            expected_at = changeover_schedule["expected_production_start_at"]
            effective_admin = float(first_spec.get("planned_downtime_effective_configured_minutes") or 0.0)
            window_minutes = max(0.0, (first_spec["full_end"] - expected_at).total_seconds() / 60.0)
            scheduled_prorated_pd = max(0.0, window_minutes - first_period_available_minutes)
            slot_label = first_spec.get("period_time_label") or first_spec.get("period_name") or f"Period {first_spec['period']}"
            first_period_adjustment_note = (
                f"Changeover start {changeover_schedule['changeover_start_at']:%H:%M}. "
                f"Reference production start {expected_at:%H:%M} after the "
                f"{changeover_schedule['changeover_matrix_allowance_minutes']:.2f}-min setup/changeover allowance "
                f"+ {changeover_schedule['first_board_allowance_minutes']:.2f}-min First Board allowance. "
                f"Declared {slot_label} planned downtime {effective_admin:.2f} min prorated over "
                f"{window_minutes:.2f} remaining minutes of the {first_spec['duration_minutes']:.0f}-min period "
                f"= {scheduled_prorated_pd:.2f} min. "
                f"Planned production time = {first_period_available_minutes:.2f} min. "
                f"Ideal target = planned production minutes × 60 ÷ ideal cycle time "
                f"({cycle:.3f} sec) × {pieces_per_count} PCS/count."
            )
        else:
            slot_label = first_spec.get("period_time_label") or first_spec.get("period_name") if first_spec else ""
            first_period_adjustment_note = (
                f"This model begins in the {slot_label} shift period and prorates planned downtime "
                f"from that shift period's configuration ({first_period_available_minutes:.2f} available production minutes). "
                f"Ideal target = available minutes × 60 ÷ ideal cycle time ({cycle:.3f} sec) × {pieces_per_count} PCS/count."
                if first_spec else None
            )

    return {
        "rows": rows,
        "uncovered_qty": uncovered_qty,
        "capacity_source": "ideal cycle time + planned downtime settings",
        "planned_qty": planned_qty,
        "allocated_qty": allocated_qty,
        "profile_total": theoretical_total,
        "theoretical_capacity_total": theoretical_total,
        "graph_start_at": rows[0]["start"] if rows else None,
        "reference_start_at": target_reference_at,
        "uses_shift_start_anchor": is_first_shift_model,
        "deferred_first_slot_capacity": 0,
        "final_period_carried_qty": 0,
        "final_period_name": PLAN_CAPACITY_PERIODS[-1][1],
        "first_period_available_minutes": first_period_available_minutes,
        "first_period_adjustment_note": first_period_adjustment_note,
        "solder_paste_thawing_applied": thawing_applied,
    }

def plan_capacity_insight(plan, capacity_result, at_dt=None):
    """Summarize a plan's actual start and current/final position vs target.

    For a running plan, the expected target is accumulated from the beginning
    of each displayed two-hour bucket, prorated through ``at_dt``. This means
    the first model's retained 07:00-09:00 target is included even when its
    Start Production timestamp is later; later models start accruing target
    from their own graph start. For completed plans, compare final actual with
    the complete planned quantity.

    This is an operational capacity-plan insight only. It does not feed or
    change cycle-time-based OEE/performance calculations.
    """
    if not plan:
        return None
    started_at = plan.get("started_at")
    if not started_at:
        return None

    rows = (capacity_result or {}).get("rows") or []
    if not rows:
        return None

    completed_at = plan.get("completed_at")
    status = str(plan.get("status") or "").lower()
    is_completed = bool(completed_at) or status == "done"
    as_of = completed_at if is_completed and completed_at else (at_dt or datetime.now())

    actual_total = sum(
        int(row.get("actual") or 0)
        for row in rows
        if row.get("actual") is not None
    )

    if is_completed:
        expected_total = max(0, int(capacity_result.get("planned_qty") or plan.get("planned_qty") or 0))
        comparison_label = "Final result"
    else:
        expected_float = 0.0
        for row in rows:
            target = max(0.0, float(row.get("target") or 0))
            bucket_start = row.get("target_start") or row.get("start")
            bucket_end = row.get("full_end") or row.get("end")
            if not bucket_start or not bucket_end or bucket_end <= bucket_start:
                continue
            if as_of <= bucket_start:
                continue
            elapsed_seconds = min(
                (as_of - bucket_start).total_seconds(),
                (bucket_end - bucket_start).total_seconds(),
            )
            if elapsed_seconds <= 0:
                continue
            bucket_seconds = (bucket_end - bucket_start).total_seconds()
            expected_float += target * min(1.0, elapsed_seconds / bucket_seconds)
        expected_total = max(0, int(round(expected_float)))
        comparison_label = f"As of {as_of:%H:%M}"

    variance = actual_total - expected_total
    attainment = (actual_total / expected_total * 100.0) if expected_total > 0 else None
    if variance < 0:
        state = "behind"
        if is_completed:
            state_text = f"SHORT by {abs(variance):,} PCS"
        else:
            state_text = f"BEHIND plan by {abs(variance):,} PCS"
    elif variance > 0:
        state = "ahead"
        if is_completed:
            state_text = f"EXCEEDED plan by {variance:,} PCS"
        else:
            state_text = f"AHEAD of plan by {variance:,} PCS"
    else:
        state = "on_track"
        state_text = "PLAN ACHIEVED" if is_completed else "ON PLAN"

    start_text = f"Production started at {started_at:%H:%M:%S}"
    if is_completed and completed_at:
        timing_text = f"{start_text} · Completed at {completed_at:%H:%M:%S}"
    else:
        timing_text = f"{start_text} · {comparison_label}"

    if expected_total > 0:
        attainment_text = f" · {attainment:.1f}% of expected output"
    else:
        attainment_text = " · no scheduled target elapsed yet"

    if is_completed:
        comparison_text = (
            f"Actual {actual_total:,} / planned {expected_total:,} PCS — {state_text}"
        )
    elif expected_total > 0:
        comparison_text = (
            f"Target-to-date {expected_total:,} PCS vs actual {actual_total:,} PCS — {state_text}"
        )
    else:
        comparison_text = f"Actual output {actual_total:,} PCS; no scheduled target elapsed yet"

    return {
        "state": state,
        "is_completed": is_completed,
        "started_at": started_at,
        "as_of": as_of,
        "expected": expected_total,
        "actual": actual_total,
        "variance": variance,
        "attainment_pct": attainment,
        "message": f"{timing_text} · {comparison_text}{attainment_text}",
    }


def status_color(eff):
    if eff is None:
        return "gray"
    if eff >= 95:
        return "green"
    if eff >= 80:
        return "orange"
    return "red"


# Single source of truth for the run-state icon, shared by the Line Board
# (Start/Pause/Stop panel) and the Main Dashboard (per-line card) so the two
# pages always agree on what a given line's icon means.
STATUS_ICON = {"running": "🟢", "paused": "🟡", "stopped": "🔴"}


def status_icon(status):
    return STATUS_ICON.get(status, "⚪")


def line_window_rows(windows, model_log, status_log, reset_log, counts, downtime_events=None):
    """Build hourly rows with ideal target and production-only Performance.

    ``product_counts`` contains incremental PCS records. Counter resets only
    rebaseline the external counter; they do not invalidate quantities or
    running time already recorded in the same shift/plan. Therefore historical
    actuals and cycle-time targets are not clipped at reset timestamps.

    ``actual`` includes all counted PCS in the selected bucket/model scope.
    ``performance_actual`` includes only counts timestamped while the line was
    RUNNING, outside Andon downtime, and while a production model interval was
    active. This keeps First Board/pre-start samples out of Performance without
    deleting them from plan totals.
    """
    rows = []
    downtime_events = downtime_events or []
    for w in windows:
        operating_segments = _operating_segments_from_logs(
            status_log, downtime_events, w["start"], w["capped_end"]
        )
        model_intervals = _model_operating_intervals(
            model_log, operating_segments, w["start"], w["capped_end"]
        )
        target = sum(((b - a).total_seconds() / cycle) * multiplier
                     for a, b, cycle, multiplier in model_intervals)

        actual = _actual_from_counts(counts, w["start"], w["end"])
        performance_actual = _actual_from_count_rows_in_intervals(counts, model_intervals)
        performance_seconds = _union_seconds([(a, b) for a, b, _, _ in model_intervals])

        rows.append({
            **w,
            "target": target,
            "actual": actual,
            "performance_target": target,
            "performance_actual": performance_actual,
            "performance_operating_seconds": performance_seconds,
            "efficiency": efficiency(performance_actual, target),
            "performance_efficiency": efficiency(performance_actual, target),
        })
    return rows


def _fetch_line_logs(line_id, day_start, day_end):
    """One query each for model log, status log, reset log, and raw tap
    counts — the single place all four get fetched, so every caller shares
    the same round trips instead of each re-fetching its own copy."""
    return (
        db.get_model_log(line_id, day_end),
        db.get_status_log(line_id, day_end),
        db.get_reset_log(line_id, day_end),
        db.get_counts_since(line_id, day_start, day_end),
    )


def _authoritative_plan_model_log(model_log, plan):
    """Make the active plan's model settings authoritative from its start.

    A plan is linked to a model_id. The event/model log may still contain only
    the previous model's event when the plan starts, so merely changing entries
    whose set_at is after plan.started_at is not sufficient.  Insert a synthetic
    model event at the exact plan start using the model settings joined to the
    production plan.  This makes both ideal cycle time and count conversion
    model-specific and prevents the previous model's 27.9 s / x3 settings from
    leaking into a new 24.49 s / x1 plan.
    """
    if not plan or not plan.get("started_at"):
        return model_log

    cycle = float(plan.get("ideal_cycle_time_seconds") or 0)
    pieces = int(plan.get("pieces_per_count") or 1)
    unit = plan.get("count_unit") or "piece"
    if cycle <= 0 or pieces <= 0:
        model = db.get_model(plan.get("model_id")) if plan.get("model_id") else None
        if model:
            cycle = float(model.get("ideal_cycle_time_seconds") or 0)
            pieces = int(model.get("pieces_per_count") or 1)
            unit = model.get("count_unit") or "piece"
    if cycle <= 0:
        return model_log

    start = plan["started_at"]
    entries = [dict(e) for e in (model_log or []) if e.get("set_at") < start]
    synthetic = {
        "set_at": start,
        "model_id": plan.get("model_id"),
        "model_name": plan.get("model_name") or "",
        "ideal_cycle_time_seconds": cycle,
        "pieces_per_count": pieces,
        "count_unit": unit,
    }
    entries.append(synthetic)
    entries.sort(key=lambda e: e.get("set_at"))
    return entries

def line_today_snapshot(line, at_dt=None):
    """Full snapshot for the Line Board / Main Dashboard: anchor, all of
    today's windows with target/actual, plus shift-cumulative totals."""
    at_dt = at_dt or datetime.now()
    line = normalized_line(line)
    anchor, windows = sched.todays_windows(line, at_dt)

    if windows:
        day_start = windows[0]["start"]
        # `windows[-1]["end"]` is capped at shift_length_minutes and stops
        # advancing once the shift's declared window count is used up — it
        # does NOT keep tracking wall-clock time past that point. If we used
        # it as-is to bound the log fetch below, anything that happened
        # after the shift "officially" ended (a leader changing the model, a
        # tap, a status change) would be silently excluded from every query
        # forever, since the fetch window would already be in the past. Use
        # whichever is later so the fetch always covers up to right now,
        # while the windows themselves (for display) stay capped as designed.
        day_end = max(windows[-1]["end"], at_dt)
    else:
        day_start = day_end = anchor
    model_log, status_log, reset_log, counts = _fetch_line_logs(line["id"], day_start, day_end)
    downtime_events = _list_line_downtime_events_overlapping(line["id"], day_start, day_end, limit=5000)
    active_plan_for_target = db.active_plan_for_shift(line["id"])
    model_log = _authoritative_plan_model_log(model_log, active_plan_for_target)

    rows = line_window_rows(windows, model_log, status_log, reset_log, counts, downtime_events=downtime_events)

    cum_target = sum(r["target"] for r in rows)
    cum_actual = sum(r["actual"] for r in rows)
    cum_performance_target = sum(r.get("performance_target", r["target"]) for r in rows)
    cum_performance_actual = sum(r.get("performance_actual", r["actual"]) for r in rows)
    current = rows[-1] if rows else None
    if current and active_plan_for_target and active_plan_for_target.get("started_at"):
        plan_count_start = (
            plan_count_start_at(active_plan_for_target)
            or active_plan_for_target["started_at"]
        )
        perf_start = max(current["start"], plan_count_start)
        perf_end = min(current.get("capped_end") or current["end"], at_dt)
        cycle = float(active_plan_for_target.get("ideal_cycle_time_seconds") or 0)
        multiplier = max(1, int(active_plan_for_target.get("pieces_per_count") or 1))
        perf_actual = (
            int(db.actual_for_range(line["id"], perf_start, perf_end) or 0)
            if perf_end > perf_start else 0
        )
        performance_budget = _plan_performance_time_budget(
            line["id"], active_plan_for_target, perf_end,
            range_start_at=current["start"],
        )
        perf_seconds = float(performance_budget.get("run_seconds") or 0.0)
        perf_target = (perf_seconds / cycle * multiplier) if cycle > 0 else 0.0
        current["performance_actual"] = perf_actual
        current["performance_target"] = perf_target
        current["performance_operating_seconds"] = perf_seconds
        current["performance_efficiency"] = efficiency(perf_actual, perf_target)
        current["efficiency"] = current["performance_efficiency"]
    # Recalculate after the plan-specific current-hour correction so the
    # shift-cumulative Performance metric matches the rows shown on screen.
    cum_performance_target = sum(r.get("performance_target", r["target"]) for r in rows)
    cum_performance_actual = sum(r.get("performance_actual", r["actual"]) for r in rows)
    # Same logs already cover up to `at_dt` (real events can't be timestamped
    # in the future), so the current model/status can be read straight off
    # them instead of running two more queries.
    model = model_log[-1] if model_log else None
    status = status_log[-1]["status"] if status_log else "running"

    # If the shift's configured length has already elapsed, `windows` stops
    # growing (by design — it bounds how many hourly windows are shown), but
    # that means new taps/model changes/status changes have nowhere to land
    # in the displayed rows even though they're safely recorded in the DB.
    # Surface this so it doesn't look like the board silently broke.
    shift_end = anchor + timedelta(minutes=line["shift_length_minutes"])
    shift_length_exceeded = at_dt > shift_end

    return {
        "line": line,
        "anchor": anchor,
        "rows": rows,
        "current": current,
        "cum_target": cum_target,
        "cum_actual": cum_actual,
        "cum_performance_target": cum_performance_target,
        "cum_performance_actual": cum_performance_actual,
        "cum_efficiency": efficiency(cum_performance_actual, cum_performance_target),
        "model": model,
        "status": status,
        "shift_end": shift_end,
        "shift_length_exceeded": shift_length_exceeded,
        "now": at_dt,
    }


def _history_model_logs_and_counts(model_log, counts, model_id, day_start, day_end, line_id, plans=None, model_cache=None):
    """Build a reliable historical view for one selected model.

    Historical plans are authoritative for which model was actually running.
    This is important because the model timeline can contain an older model
    setting, while production_counts can still contain valid counts from a
    queued plan.  For the selected model we therefore build explicit model
    intervals from production_plans and use those intervals for both target
    and actual attribution.
    """
    if not model_id:
        return model_log, counts

    if plans is None:
        plans = db.list_plans_for_shift(line_id, shift_start=day_start, include_cancelled=False)
    selected_plans = [
        p for p in plans
        if p.get("model_id") == model_id and p.get("started_at")
    ]

    # If plan history is unavailable (for example, older data predating the
    # planning-board feature), retain the previous model-log fallback.
    if not selected_plans:
        selected_log = []
        for entry in model_log or []:
            e = dict(entry)
            if e.get("model_id") != model_id:
                e["ideal_cycle_time_seconds"] = 0
                e["pieces_per_count"] = 1
            selected_log.append(e)

        selected_counts = []
        for c in counts or []:
            active = None
            for entry in model_log or []:
                if entry["set_at"] <= c["counted_at"]:
                    active = entry
                else:
                    break
            if active and active.get("model_id") == model_id:
                selected_counts.append(c)
        return selected_log, selected_counts

    # Build selected-model intervals. A plan ends at completed_at; for a
    # still-open plan use the next plan's start or the history boundary.
    intervals = []
    count_intervals = []
    for p in sorted(selected_plans, key=lambda x: x["started_at"]):
        st = max(p["started_at"], day_start)
        en = p.get("completed_at") or day_end
        en = min(en, day_end)
        if en > st:
            intervals.append((st, en))
            count_st = max(plan_count_start_at(p) or p["started_at"], day_start)
            if count_st < en:
                count_intervals.append((count_st, en))

    # Actual history includes 1st Board / 1st 5 counts, but target history
    # remains anchored to the actual production start in ``intervals``.
    selected_counts = [
        c for c in counts or []
        if any(st <= c["counted_at"] < en for st, en in count_intervals)
    ]

    # target_for_range expects a model timeline. Put the selected model at
    # every selected-plan start and a zero-target marker at each end. The
    # caller's status log still controls running/paused time.
    selected_log = []
    model = (model_cache or {}).get(model_id) if model_cache is not None else db.get_model(model_id)
    cycle = float(model.get("ideal_cycle_time_seconds") or 0) if model else 0
    ppc = int(model.get("pieces_per_count") or 1) if model else 1

    for st, en in intervals:
        selected_log.append({
            "set_at": st,
            "model_id": model_id,
            "ideal_cycle_time_seconds": cycle,
            "pieces_per_count": ppc,
        })
        selected_log.append({
            "set_at": en,
            "model_id": None,
            "ideal_cycle_time_seconds": 0,
            "pieces_per_count": 1,
        })
    selected_log.sort(key=lambda x: x["set_at"])

    return selected_log, selected_counts


def _apply_plan_performance_to_history_rows(
    line_id, model_id, rows, status_log, downtime_events, counts, day_start, day_end,
):
    """Replace legacy hourly targets with plan-backed planned-time ideal output.

    Production Output History is also a Performance display. When plan snapshots
    exist, its hourly target must use the same Admin planned-operation budget as
    Line Board, current-plan OEE, shift-to-date OEE, and OEE Calculation
    Breakdown. Rows without a matching plan stay at zero for the selected model.
    """
    if not model_id or not rows or day_end <= day_start:
        return rows
    plan_intervals = _model_plan_intervals_for_range(
        line_id, model_id, day_start, day_end
    )
    if not plan_intervals:
        return rows

    setup_contexts = {}
    for item in plan_intervals:
        plan = item.get("performance_plan") or {}
        plan_id = item.get("plan_id")
        model_id_for_plan = plan.get("model_id") or model_id
        try:
            profile = db.get_model_plan_availability_profile(model_id_for_plan)
        except Exception:
            profile = [0.0] * len(PLAN_CAPACITY_PERIODS)
        setup_contexts[plan_id] = {
            "incoming_changeover": item.get("incoming_changeover"),
            "setup_intervals": item.get("availability_setup_intervals") or [],
            "status_log": status_log,
            "events": downtime_events,
            "planned_downtime_profile": profile,
        }

    for row in rows:
        bucket_start = row.get("start")
        bucket_end = row.get("capped_end") or row.get("end")
        if not bucket_start or not bucket_end or bucket_end <= bucket_start:
            continue

        bucket_ideal_output = 0.0
        bucket_planned_operation_seconds = 0.0
        bucket_performance_actual = 0
        for item in plan_intervals:
            plan = item.get("performance_plan") or {}
            incoming_changeover = item.get("incoming_changeover") or {}
            changeover_anchor = incoming_changeover.get("stopped_at")
            # Performance ideal output follows the model's planned period,
            # not its first count/production timestamp. For the first model,
            # period 1 can begin at the 07:00 shift boundary even when the
            # first production scan occurs later. For subsequent models, the
            # target clock starts at incoming Changeover Stop.
            target_start = max(bucket_start, changeover_anchor) if changeover_anchor else bucket_start
            target_end = min(bucket_end, item.get("end") or bucket_end)
            if target_end <= target_start:
                continue

            # Performance Actual uses the same plan count interval as Plan
            # Actual / Quality so the top summary table, Target-vs-Actual
            # graph, and Performance formula always reconcile identically.
            segment_start = max(
                bucket_start,
                item.get("count_start") or item.get("production_start") or bucket_start,
            )
            segment_end = min(bucket_end, item.get("end") or bucket_end)

            cycle = float(item.get("cycle") or plan.get("ideal_cycle_time_seconds") or 0.0)
            try:
                pcs_per_count = max(1, int(item.get("pieces_per_count") or plan.get("pieces_per_count") or 1))
            except (TypeError, ValueError):
                pcs_per_count = 1

            budget = _plan_performance_time_budget(
                line_id, plan, target_end,
                range_start_at=bucket_start,
                period_specs=item.get("performance_period_specs")
                    or item.get("availability_period_specs"),
                all_plans=plan_intervals,
                setup_context=setup_contexts.get(item.get("plan_id")),
            )
            planned_operation_seconds = max(
                0.0, float(budget.get("planned_operation_seconds")
                            or budget.get("run_seconds") or 0.0)
            )
            bucket_planned_operation_seconds += planned_operation_seconds
            if cycle > 0:
                bucket_ideal_output += planned_operation_seconds / cycle * pcs_per_count

            if segment_end > segment_start:
                bucket_performance_actual += _actual_from_count_rows_in_intervals(
                    counts, [(segment_start, segment_end, 0, 1)]
                )

        row["target"] = bucket_ideal_output
        row["performance_target"] = bucket_ideal_output
        row["performance_actual"] = bucket_performance_actual
        row["performance_planned_operation_seconds"] = bucket_planned_operation_seconds
        # Backward-compatible field name used by existing History widgets.
        row["performance_operating_seconds"] = bucket_planned_operation_seconds
        row["efficiency"] = efficiency(bucket_performance_actual, bucket_ideal_output)
        row["performance_efficiency"] = row["efficiency"]
    return rows


def line_date_snapshot(line, for_date, model_id=None):
    """Full-day History snapshot, optionally restricted to one model.

    When model_id is supplied, actual counts are restricted to that model's
    formal production/count interval. Plan-backed ideal output follows that
    model's Admin period profile: the first model accrues from the fixed shift
    start (even if formal production starts later), while a subsequent model
    starts its first target period at incoming Changeover Stop. Each plan uses
    its own saved cycle time and PCS/count conversion. Legacy rows without a
    saved production-plan snapshot retain the RUNNING-time fallback.
    """
    line = normalized_line(line)
    anchor, windows = sched.windows_for_date(line, for_date)

    if windows:
        day_start, day_end = windows[0]["start"], windows[-1]["end"]
    else:
        day_start = day_end = anchor
    model_log, status_log, reset_log, counts = _fetch_line_logs(line["id"], day_start, day_end)
    downtime_events = _list_line_downtime_events_overlapping(line["id"], day_start, day_end, limit=5000)

    model_log, counts = _history_model_logs_and_counts(
        model_log, counts, model_id, day_start, day_end, line["id"]
    )

    rows = line_window_rows(windows, model_log, status_log, reset_log, counts, downtime_events=downtime_events)
    rows = _apply_plan_performance_to_history_rows(
        line["id"], model_id, rows, status_log, downtime_events, counts, day_start, day_end,
    )
    cum_target = sum(r["target"] for r in rows)
    cum_actual = sum(r["actual"] for r in rows)
    cum_performance_target = sum(r.get("performance_target", r["target"]) for r in rows)
    cum_performance_actual = sum(r.get("performance_actual", r["actual"]) for r in rows)
    return {
        "line": line,
        "anchor": anchor,
        "rows": rows,
        "cum_target": cum_target,
        "cum_actual": cum_actual,
        "cum_performance_target": cum_performance_target,
        "cum_performance_actual": cum_performance_actual,
        "cum_efficiency": efficiency(cum_performance_actual, cum_performance_target),
        "model_id": model_id,
    }


# ---------------------------------------------------------------------------
# OEE
# ---------------------------------------------------------------------------

def _clip_interval(start, end, lo, hi):
    a=max(start,lo); b=min(end,hi)
    return (a,b) if b>a else None


def _union_seconds(intervals):
    if not intervals:
        return 0.0
    intervals=sorted(intervals, key=lambda x:x[0])
    total=0.0; a,b=intervals[0]
    for na,nb in intervals[1:]:
        if na <= b:
            if nb>b: b=nb
        else:
            total += (b-a).total_seconds(); a,b=na,nb
    total += (b-a).total_seconds()
    return total


def _list_line_downtime_events_overlapping(line_id, start_at, end_at, limit=5000):
    """Return Andon downtime events plus manual Downtime Reports for machines on ``line_id``.

    ``db.list_events_overlapping`` (v174+) already merges overlapping manual
    ``official_downtime_reports`` (pending/approved) whose machine belongs to
    ``line_id``. This helper also defensively merges ``db.list_manual_downtime_reports_overlapping``
    when available (deduplicating by ``official_report_id``) so Availability
    always deducts manual downtime entered for any machine under the running line.
    """
    if not line_id or end_at <= start_at:
        return []
    events = list(db.list_events_overlapping(line_id, start_at, end_at, limit=limit) or [])
    manual_loader = getattr(db, "list_manual_downtime_reports_overlapping", None)
    if callable(manual_loader):
        seen_official_ids = {
            item.get("official_report_id")
            for item in events
            if item.get("official_report_id") is not None
        }
        seen_ids = {item.get("id") for item in events if item.get("id") is not None}
        manual_rows = list(manual_loader(line_id, start_at, end_at, limit=limit) or [])
        added = False
        for row in manual_rows:
            off_id = row.get("official_report_id")
            row_id = row.get("id")
            if (off_id is not None and off_id in seen_official_ids) or (
                row_id is not None and row_id in seen_ids
            ):
                continue
            events.append(row)
            if off_id is not None:
                seen_official_ids.add(off_id)
            if row_id is not None:
                seen_ids.add(row_id)
            added = True
        if added:
            events.sort(
                key=lambda item: item.get("reported_at") or datetime.min,
                reverse=True,
            )
    return events


def oee_downtime_seconds(line_id, start_at, end_at):
    """Union of downtime intervals overlapping the requested period."""
    if end_at <= start_at:
        return 0.0
    events = _list_line_downtime_events_overlapping(line_id, start_at, end_at, limit=5000)
    intervals = []
    for event in events:
        if not event.get("reported_at"):
            continue
        clipped = _clip_interval(event.get("reported_at"), event.get("stop_at") or end_at, start_at, end_at)
        if clipped:
            intervals.append(clipped)
    return _union_seconds(intervals)

def _planned_running_seconds(line_id, start_at, end_at):
    """Planned production time = time the line is in RUNNING status.
    This intentionally excludes the operator's planned Pause interval, while
    actual Andon downtime occurrences are deducted separately for Availability.
    """
    if end_at <= start_at:
        return 0.0
    status_log=db.get_status_log(line_id,end_at)
    segs=running_segments(status_log,start_at,end_at)
    if not status_log:
        return (end_at-start_at).total_seconds()
    return sum((b-a).total_seconds() for a,b in segs)


def _system_setup_downtime_seconds(events, status_log, start_at, end_at):
    """Measure system-generated setup excess that falls outside RUNNING time.

    First Board and Changeover excess is already stored as Andon downtime.
    It must remain part of the downtime union and must never increase planned
    production time. This helper is for the breakdown's diagnostic subtotal;
    the Availability formula counts the source downtime event only once via
    the merged downtime intervals.
    """
    if end_at <= start_at:
        return 0.0
    setup_intervals = []
    for event in events or []:
        if not event.get("system_generated"):
            continue
        if event.get("auto_source") not in ("first_board", "changeover"):
            continue
        a = event.get("reported_at")
        b = event.get("stop_at")
        clipped = _clip_interval(a, b, start_at, end_at) if a and b else None
        if clipped:
            setup_intervals.append(clipped)
    if not setup_intervals:
        return 0.0

    # Backward-compatible lines without status history are already treated
    # as RUNNING for the full requested window by _planned_running_seconds().
    # Do not classify any part of their event as outside RUNNING.
    if not status_log:
        return 0.0

    setup_total = _union_seconds(setup_intervals)
    running = running_segments(status_log, start_at, end_at)
    overlap_intervals = []
    for sa, sb in setup_intervals:
        for ra, rb in running:
            a, b = max(sa, ra), min(sb, rb)
            if b > a:
                overlap_intervals.append((a, b))
    overlap = _union_seconds(overlap_intervals)
    return max(0.0, setup_total - overlap)


def _merge_intervals(intervals):
    """Return overlapping/touching datetime intervals as a sorted union."""
    items = sorted((a, b) for a, b in (intervals or []) if a and b and b > a)
    if not items:
        return []
    merged = []
    a, b = items[0]
    for na, nb in items[1:]:
        if na <= b:
            if nb > b:
                b = nb
        else:
            merged.append((a, b))
            a, b = na, nb
    merged.append((a, b))
    return merged


def _subtract_intervals(base_intervals, cut_intervals):
    """Subtract a union of downtime intervals from running-time intervals."""
    cuts = _merge_intervals(cut_intervals)
    result = []
    for base_start, base_end in _merge_intervals(base_intervals):
        cursor = base_start
        for cut_start, cut_end in cuts:
            if cut_end <= cursor or cut_start >= base_end:
                continue
            if cut_start > cursor:
                result.append((cursor, min(cut_start, base_end)))
            cursor = max(cursor, cut_end)
            if cursor >= base_end:
                break
        if cursor < base_end:
            result.append((cursor, base_end))
    return result


def _operating_segments_from_logs(status_log, events, start_at, end_at):
    """Return line RUNNING intervals after subtracting Andon downtime.

    If no status history exists, retain the application's legacy assumption
    that the full window was running. Downtime is only subtracted where it
    overlaps a running interval, avoiding double deduction during planned
    pauses/stops.
    """
    if end_at <= start_at:
        return []
    running = running_segments(status_log or [], start_at, end_at) if status_log else [(start_at, end_at)]
    downtime_cuts = []
    for event in events or []:
        event_start = event.get("reported_at")
        event_end = event.get("stop_at") or end_at
        if not event_start:
            continue
        clipped_event = _clip_interval(event_start, event_end, start_at, end_at)
        if not clipped_event:
            continue
        for run_start, run_end in running:
            overlap = _clip_interval(clipped_event[0], clipped_event[1], run_start, run_end)
            if overlap:
                downtime_cuts.append(overlap)
    return _subtract_intervals(running, downtime_cuts)


def _model_operating_intervals(model_log, operating_segments, start_at, end_at, reset_at=None):
    """Intersect active model intervals with net RUNNING production intervals.

    Each returned tuple is (start, end, ideal_cycle_seconds, pieces_per_count).
    This provides one source of truth for both ideal target and count
    attribution, so setup/pre-start counts cannot be paired with production
    target time.
    """
    if not model_log or not operating_segments or end_at <= start_at:
        return []
    result = []
    for index, entry in enumerate(model_log):
        model_start = max(entry.get("set_at") or start_at, start_at)
        model_end = model_log[index + 1].get("set_at") if index + 1 < len(model_log) else end_at
        model_end = min(model_end or end_at, end_at)
        if reset_at:
            model_start = max(model_start, reset_at)
        if model_end <= model_start:
            continue
        cycle = float(entry.get("ideal_cycle_time_seconds") or 0)
        multiplier = max(1, int(entry.get("pieces_per_count") or 1))
        if cycle <= 0:
            continue
        for run_start, run_end in operating_segments:
            a = max(model_start, run_start)
            b = min(model_end, run_end)
            if b > a:
                result.append((a, b, cycle, multiplier))
    return sorted(result, key=lambda item: item[0])


def _actual_from_count_rows_in_intervals(count_rows, intervals):
    """Sum PCS only when a count timestamp falls inside a valid production interval."""
    merged = _merge_intervals([(x[0], x[1]) for x in intervals])
    if not merged or not count_rows:
        return 0
    total = 0
    interval_index = 0
    for row in sorted(count_rows, key=lambda item: item.get("counted_at")):
        counted_at = row.get("counted_at")
        if counted_at is None:
            continue
        while interval_index < len(merged) and counted_at >= merged[interval_index][1]:
            interval_index += 1
        if interval_index >= len(merged):
            break
        a, b = merged[interval_index]
        if a <= counted_at < b:
            total += int(row.get("qty") or 0)
    return total


def _actual_for_operating_segments(line_id, operating_segments):
    """Fetch and sum PCS counted during net RUNNING/non-downtime intervals only."""
    merged = _merge_intervals(operating_segments)
    if not merged:
        return 0
    count_rows = db.get_counts_since(line_id, merged[0][0], merged[-1][1])
    return _actual_from_count_rows_in_intervals(count_rows, [(a, b, 0, 1) for a, b in merged])


def _target_for_operating_segments(model_log, operating_segments, start_at, end_at, reset_at=None):
    """Calculate ideal PCS output only across net operating time per model cycle."""
    intervals = _model_operating_intervals(
        model_log, operating_segments, start_at, end_at, reset_at=reset_at
    )
    return sum(((b - a).total_seconds() / cycle) * multiplier
               for a, b, cycle, multiplier in intervals)


def _plan_performance_snapshot(line_id, plan, end_at):
    """Return eligible actual PCS and the plan's ideal-output time budget."""
    start_at = plan.get("started_at")
    if not start_at or end_at <= start_at:
        return {"actual": 0, "target": 0.0, "operating_seconds": 0.0,
                "cycle_time_seconds": 0.0, "pieces_per_count": 1,
                "performance_periods": []}
    cycle = float(plan.get("ideal_cycle_time_seconds") or 0)
    try:
        raw_multiplier = int(plan.get("pieces_per_count") or 0)
    except (TypeError, ValueError):
        raw_multiplier = 0
    multiplier = raw_multiplier if raw_multiplier > 0 else 1
    if plan.get("model_id") and (cycle <= 0 or raw_multiplier <= 0):
        model = db.get_model(plan["model_id"])
        if model:
            if cycle <= 0:
                cycle = float(model.get("ideal_cycle_time_seconds") or 0)
            if raw_multiplier <= 0:
                multiplier = max(1, int(model.get("pieces_per_count") or 1))
    if cycle <= 0:
        return {"actual": 0, "target": 0.0, "operating_seconds": 0.0,
                "cycle_time_seconds": cycle, "pieces_per_count": multiplier,
                "performance_periods": []}

    # Plan Performance uses the same total Plan Actual output (from
    # plan_count_start_at through end_at) shown in the summary table, Target-vs-
    # Actual graph, and Quality total. Since the Performance denominator is
    # Planned Operation Time (which does not subtract Andon downtime), using
    # total Plan Actual prevents double-penalizing counts recorded during brief
    # Andon/pause overlaps or First Board verification.
    count_start = plan_count_start_at(plan) or start_at
    actual = int(db.actual_for_range(line_id, count_start, end_at) or 0) if end_at > count_start else 0
    performance_budget = _plan_performance_time_budget(line_id, plan, end_at)
    operating_seconds = float(performance_budget.get("run_seconds") or 0.0)
    target = ((operating_seconds / cycle) * multiplier) if operating_seconds > 0 else 0.0
    return {
        "actual": actual,
        "target": target,
        "operating_seconds": operating_seconds,
        "planned_operation_seconds": operating_seconds,
        "cycle_time_seconds": cycle,
        "pieces_per_count": multiplier,
        "performance_periods": performance_budget.get("periods") or [],
        "elapsed_seconds": performance_budget.get("elapsed_seconds", 0.0),
        "planned_downtime_seconds": performance_budget.get("planned_downtime_seconds", 0.0),
    }


def _availability_period_specs_for_plan(line_id, plan, all_plans=None, for_availability=False):
    """Return fixed shift-period specs for a plan.

    The first model remains anchored to the shift start. For a later model with
    an incoming Changeover, its first Admin profile period is assigned to the
    fixed 2-hour bucket containing the *expected production start*:

        Changeover Stop + changeover-matrix allowance + First Board allowance.

    The actual Availability window still begins at Changeover Stop so the
    complete setup lead-in remains auditable. The planned-production window,
    however, starts at the expected production time. This avoids charging the
    new model's Admin downtime against time that was already reserved for
    Changeover / First Board setup.
    """
    if not plan or not plan.get("started_at"):
        return None

    shift_start = db.production_shift_start(plan["started_at"])
    shift_end = shift_start + timedelta(days=1)
    if all_plans is None:
        try:
            all_plans = db.list_started_plans_overlapping_range(
                line_id, shift_start, shift_end, include_cancelled=False
            )
        except Exception:
            all_plans = []

    started_this_shift = [
        item for item in (all_plans or [])
        if item.get("started_at") is not None
        and shift_start <= item["started_at"] < shift_end
        and item.get("status") in ("active", "done")
    ]
    if not started_this_shift:
        started_this_shift = [plan]

    first_plan = min(
        started_this_shift,
        key=lambda item: (
            item.get("started_at"),
            int(item.get("seq") or 0),
            int(item.get("id") or 0),
        ),
    )
    is_first_shift_model = int(first_plan.get("id") or 0) == int(plan.get("id") or 0)

    incoming_changeover = None
    if plan.get("id"):
        try:
            incoming_changeover = db.changeover_for_plan(plan["id"])
        except Exception:
            incoming_changeover = None

    if incoming_changeover and incoming_changeover.get("stopped_at"):
        # Any plan with an incoming changeover record (including a 2nd schedule
        # plan whose predecessor started on the previous shift) is anchored to
        # its Changeover start, never to 07:00 shift start.
        is_first_shift_model = False

    changeover_schedule = (
        _changeover_expected_production_schedule(plan, incoming_changeover)
        if incoming_changeover else None
    )
    changeover_anchor = (
        changeover_schedule.get("changeover_start_at")
        if changeover_schedule else None
    )
    first_model_setup_allowance_minutes = 0.0
    first_model_first_board_allowance_minutes = 0.0
    first_model_standard_setup_allowance_minutes = 0.0
    first_model_post_setup_basis_minutes = float(PLAN_CAPACITY_PERIODS[0][0])
    first_model_planned_downtime_start = None
    first_model_planned_downtime_basis_minutes = None
    first_model_thawing_applied = False
    first_model_thawing_mixing_minutes = 0.0
    first_model_thawing_window_minutes = 0.0
    first_model_thawing_start_at = None
    first_model_thawing_end_at = None
    first_model_thawing_mix_end_at = None
    first_model_early_start_before_target = False
    first_model_early_credit_minutes = 0.0
    first_model_early_window_minutes = 0.0
    first_model_scheduled_target_at = None
    co_early_start_before_target = False
    co_early_credit_minutes = 0.0
    co_early_window_minutes = 0.0
    co_scheduled_window_minutes = 0.0
    if is_first_shift_model:
        first_slot_index = 0
        # v171: Target production start is derived directly from the model's
        # configured Standard Setup + First Board allowances:
        #   30m + 30m -> 08:00 (post-setup basis = 60.00 min, 08:00–09:00)
        #   15m + 15m -> 07:30 (post-setup basis = 90.00 min, 07:30–09:00)
        # Period 1's Admin planned downtime (e.g. 15.50 min) is declared
        # directly as actual planned downtime (no setup/First Board offset is
        # subtracted) and prorated over the post-setup basis, giving exact
        # 100.0% Availability when production starts on time at target_start.
        # When starting early before target_start (non-thawing), the active
        # window expands to W = 09:00 - max(07:00, started_at): Ideal Uptime
        # prorates (post_setup_basis - declared_PD) over W while Actual Running
        # deducts declared_PD over W, yielding steady uncapped Availability > 100%.
        try:
            first_board_allowance = float(
                db.get_model_first_board_allowed_minutes(plan.get("model_id")) or 0.0
            )
        except Exception:
            first_board_allowance = 30.0
        try:
            standard_setup_allowance = float(
                db.get_model_standard_setup_minutes(plan.get("model_id")) or 0.0
            )
        except Exception:
            standard_setup_allowance = 30.0
        first_period_duration = float(PLAN_CAPACITY_PERIODS[0][0])
        first_model_first_board_allowance_minutes = max(0.0, first_board_allowance)
        first_model_standard_setup_allowance_minutes = max(0.0, standard_setup_allowance)
        first_model_setup_allowance_minutes = min(
            first_period_duration,
            first_model_first_board_allowance_minutes
            + first_model_standard_setup_allowance_minutes,
        )
        first_model_post_setup_basis_minutes = max(
            0.0, first_period_duration - first_model_setup_allowance_minutes
        )
        first_model_planned_downtime_basis_minutes = first_model_post_setup_basis_minutes
        first_model_thawing_applied = bool(plan.get("solder_paste_thawing_applied"))
        if first_model_thawing_applied:
            mix_end_offset = min(
                first_period_duration,
                float(FIRST_MODEL_THAWING_MIX_END_OFFSET_MINUTES),
            )
            thawing_window_offset = min(
                first_period_duration,
                max(
                    first_model_setup_allowance_minutes,
                    mix_end_offset + first_model_first_board_allowance_minutes,
                ),
            )
            first_model_thawing_mixing_minutes = float(FIRST_MODEL_THAWING_MIXING_MINUTES)
            first_model_planned_downtime_start = (
                shift_start + timedelta(minutes=thawing_window_offset)
            )
            first_model_scheduled_target_at = first_model_planned_downtime_start
            first_model_thawing_window_minutes = max(
                0.0, first_period_duration - thawing_window_offset
            )
            first_model_thawing_start_at = shift_start + timedelta(
                minutes=FIRST_MODEL_THAWING_START_OFFSET_MINUTES
            )
            first_model_thawing_end_at = shift_start + timedelta(
                minutes=FIRST_MODEL_THAWING_END_OFFSET_MINUTES
            )
            first_model_thawing_mix_end_at = shift_start + timedelta(
                minutes=mix_end_offset
            )
        else:
            first_model_scheduled_target_at = (
                shift_start + timedelta(minutes=first_model_setup_allowance_minutes)
            )
            first_model_planned_downtime_start = first_model_scheduled_target_at
            first_model_thawing_window_minutes = first_model_planned_downtime_basis_minutes
        # v173: Period 1 scheduled window is always fixed at
        # shift_start + standard_setup + first_board (or thawing window start).
        # Starting early adds actual RUNNING time above the fixed Ideal Uptime
        # naturally (>100% Availability) without expanding Scheduled or Planned DT;
        # starting late reduces actual RUNNING time below Ideal Uptime (<100%).
        target_reference_at = max(shift_start, first_model_planned_downtime_start)
    elif changeover_schedule:
        # v173: Later-model first bucket stays anchored strictly at
        # expected_start = Changeover Stop + matrix allowance + First Board allowance.
        # Early completion naturally adds actual RUNNING minutes above the fixed
        # Ideal Uptime (>100% Availability) without phantom Planned DT.
        expected_start = changeover_schedule["expected_production_start_at"]
        first_slot_index, _co_bucket_start, co_bucket_end = _capacity_slot_for_time(
            expected_start, shift_start
        )
        if first_slot_index >= len(PLAN_CAPACITY_PERIODS):
            co_bucket_end = expected_start + timedelta(minutes=PLAN_CAPACITY_PERIODS[-1][0])
        target_reference_at = expected_start
    else:
        target_reference_at = (
            plan.get("first_board_5_started_at") or plan["started_at"]
        )
        first_slot_index = _capacity_slot_for_time(target_reference_at, shift_start)[0]

    plan_planned_qty = max(0, int(plan.get("planned_qty") or 0))
    plan_cycle_seconds = 0.0
    plan_pieces_per_count = 1
    try:
        plan_cycle_seconds = float(plan.get("ideal_cycle_time_seconds") or 0.0)
    except (TypeError, ValueError):
        plan_cycle_seconds = 0.0
    try:
        plan_pieces_per_count = max(1, int(plan.get("pieces_per_count") or 1))
    except (TypeError, ValueError):
        plan_pieces_per_count = 1
    if plan.get("model_id") and plan_cycle_seconds <= 0:
        try:
            _model_meta = db.get_model(plan.get("model_id"))
            if _model_meta:
                plan_cycle_seconds = float(_model_meta.get("ideal_cycle_time_seconds") or 0.0)
                plan_pieces_per_count = max(1, int(_model_meta.get("pieces_per_count") or plan_pieces_per_count or 1))
        except Exception:
            pass

    specs = []
    if first_slot_index < len(PLAN_CAPACITY_PERIODS):
        offset = sum(duration for duration, _ in PLAN_CAPACITY_PERIODS[:first_slot_index])
        for slot_index in range(first_slot_index, len(PLAN_CAPACITY_PERIODS)):
            duration_minutes, period_name = PLAN_CAPACITY_PERIODS[slot_index]
            bucket_start = shift_start + timedelta(minutes=offset)
            bucket_end = bucket_start + timedelta(minutes=duration_minutes)
            # v175: Always index the Admin planned-downtime profile by the actual
            # shift period (slot_index) so changeover / later plans prorate from
            # the planned downtime configured for that specific shift time window.
            profile_index = slot_index
            target_start = target_reference_at if slot_index == first_slot_index else bucket_start
            is_first_model_first_period = bool(is_first_shift_model and slot_index == 0)
            thaw_extra = 0.0
            period_start = (
                changeover_anchor
                if slot_index == first_slot_index and changeover_anchor
                else bucket_start
            )
            is_changeover_first_period = bool(
                changeover_schedule and slot_index == first_slot_index
            )
            period_time_label = f"{bucket_start:%H:%M}–{bucket_end:%H:%M}"
            if slot_index == first_slot_index and target_start > bucket_start:
                display_period_name = f"{period_name} (partial)"
            else:
                display_period_name = period_name
            specs.append({
                "period": slot_index + 1,
                "period_name": display_period_name,
                "period_time_label": period_time_label,
                "start": period_start,
                "end": bucket_end,
                "bucket_start": bucket_start,
                "bucket_end": bucket_end,
                "duration_minutes": duration_minutes,
                "target_start": target_start,
                "profile_index": profile_index,
                "profile_period": profile_index + 1,
                "shift_slot_index": slot_index,
                "is_first_shift_model": is_first_shift_model,
                "is_changeover_anchored": is_changeover_first_period,
                "changeover_start_at": changeover_schedule.get("changeover_start_at") if is_changeover_first_period else None,
                "expected_production_start_at": changeover_schedule.get("expected_production_start_at") if is_changeover_first_period else None,
                "changeover_matrix_allowance_minutes": changeover_schedule.get("changeover_matrix_allowance_minutes", 0.0) if is_changeover_first_period else 0.0,
                "first_board_allowance_minutes": (
                    changeover_schedule.get("first_board_allowance_minutes", 0.0) if is_changeover_first_period
                    else first_model_first_board_allowance_minutes if is_first_model_first_period else 0.0
                ),
                "standard_setup_allowance_minutes": (
                    changeover_schedule.get("standard_setup_allowance_minutes", 0.0) if is_changeover_first_period
                    else first_model_standard_setup_allowance_minutes if is_first_model_first_period else 0.0
                ),
                # v171/v173: Admin Period 1 planned downtime is entered directly (no offset subtracted).
                "admin_planned_downtime_offset_minutes": 0.0,
                "admin_planned_downtime_start": (
                    first_model_planned_downtime_start if is_first_model_first_period
                    else target_start
                ),
                "admin_planned_downtime_basis_minutes": (
                    first_model_planned_downtime_basis_minutes if is_first_model_first_period
                    else duration_minutes
                ),
                "post_setup_basis_minutes": (
                    first_model_post_setup_basis_minutes if is_first_model_first_period
                    else float(duration_minutes)
                ),
                "first_period_setup_offset_minutes": (
                    first_model_setup_allowance_minutes if is_first_model_first_period else 0.0
                ),
                "is_first_model_first_period": is_first_model_first_period,
                "early_start_before_target": False,
                "early_start_credit_minutes": 0.0,
                "early_start_window_minutes": 0.0,
                "early_start_scheduled_window_minutes": 0.0,
                "early_start_scheduled_target_at": (
                    first_model_scheduled_target_at if is_first_model_first_period
                    else changeover_schedule.get("expected_production_start_at") if is_changeover_first_period
                    else None
                ),
                "solder_paste_thawing_applied": bool(is_first_model_first_period and first_model_thawing_applied),
                "thawing_mixing_minutes": first_model_thawing_mixing_minutes if (is_first_model_first_period and first_model_thawing_applied) else 0.0,
                "thawing_window_minutes": first_model_thawing_window_minutes if (is_first_model_first_period and first_model_thawing_applied) else 0.0,
                "thawing_start_at": first_model_thawing_start_at if (is_first_model_first_period and first_model_thawing_applied) else None,
                "thawing_end_at": first_model_thawing_end_at if (is_first_model_first_period and first_model_thawing_applied) else None,
                "thawing_mix_end_at": first_model_thawing_mix_end_at if (is_first_model_first_period and first_model_thawing_applied) else None,
                "thawing_window_start_at": first_model_planned_downtime_start if (is_first_model_first_period and first_model_thawing_applied) else None,
                "extra_planned_downtime_minutes": thaw_extra,
                "is_partial": target_start > bucket_start,
                "plan_planned_qty": plan_planned_qty,
                "plan_cycle_seconds": plan_cycle_seconds,
                "plan_pieces_per_count": plan_pieces_per_count,
            })
            offset += duration_minutes
    else:
        # Match the target graph's final overflow slot, keeping its 160-minute
        # duration while anchoring a late-starting model at its expected time.
        final_duration = PLAN_CAPACITY_PERIODS[-1][0]
        scheduled_anchor = (
            changeover_schedule.get("expected_production_start_at")
            if changeover_schedule else target_reference_at
        )
        overflow_end = scheduled_anchor + timedelta(minutes=final_duration)
        specs.append({
            "period": len(PLAN_CAPACITY_PERIODS),
            "period_name": PLAN_CAPACITY_PERIODS[-1][1],
            "period_time_label": f"{scheduled_anchor:%H:%M}–{overflow_end:%H:%M}",
            "start": changeover_anchor or target_reference_at,
            "end": overflow_end,
            "bucket_start": scheduled_anchor,
            "bucket_end": overflow_end,
            "duration_minutes": final_duration,
            "target_start": target_reference_at,
            "profile_index": len(PLAN_CAPACITY_PERIODS) - 1,
            "profile_period": len(PLAN_CAPACITY_PERIODS),
            "shift_slot_index": len(PLAN_CAPACITY_PERIODS) - 1,
            "is_first_shift_model": is_first_shift_model,
            "is_changeover_anchored": bool(changeover_schedule),
            "changeover_start_at": changeover_schedule.get("changeover_start_at") if changeover_schedule else None,
            "expected_production_start_at": changeover_schedule.get("expected_production_start_at") if changeover_schedule else None,
            "changeover_matrix_allowance_minutes": changeover_schedule.get("changeover_matrix_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "first_board_allowance_minutes": changeover_schedule.get("first_board_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "standard_setup_allowance_minutes": changeover_schedule.get("standard_setup_allowance_minutes", 0.0) if changeover_schedule else 0.0,
            "admin_planned_downtime_offset_minutes": 0.0,
            "admin_planned_downtime_start": target_reference_at,
            "admin_planned_downtime_basis_minutes": final_duration,
            "early_start_before_target": False,
            "early_start_credit_minutes": 0.0,
            "early_start_window_minutes": 0.0,
            "early_start_scheduled_window_minutes": 0.0,
            "early_start_scheduled_target_at": scheduled_anchor if changeover_schedule else None,
            "extra_planned_downtime_minutes": 0.0,
            "is_partial": False,
            "plan_planned_qty": plan_planned_qty,
            "plan_cycle_seconds": plan_cycle_seconds,
            "plan_pieces_per_count": plan_pieces_per_count,
        })
    return specs


def _compute_plan_qty_period_caps(period_specs, profile):
    """Compute per-period scheduled/PD/ideal caps when remaining planned PCS is
    smaller than a period's full capacity (v173).

    Example: 1,700 PCS plan where Periods 1–5 allocate 1,698 PCS leaves 2 PCS
    for Period 6 (160m, 22.50m PD -> 137.50m ideal, net ratio 0.859375).
    At 17.5s/pc, 2 PCS require 35.0s (0.58m) ideal uptime -> scaled scheduled
    time = 35.0 / 0.859375 = 40.73s (0.68m), planned DT = 5.73s (0.10m).
    """
    if not period_specs:
        return {}
    first = period_specs[0]
    planned_qty = max(0, int(first.get("plan_planned_qty") or 0))
    cycle = float(first.get("plan_cycle_seconds") or 0.0)
    pieces_per_count = max(1, int(first.get("plan_pieces_per_count") or 1))
    if planned_qty <= 0 or cycle <= 0:
        return {}

    caps = {}
    remaining = planned_qty
    for spec_index, spec in enumerate(period_specs):
        profile_index = int(spec.get("profile_index", spec_index))
        configured_pd = (
            max(0.0, float(profile[profile_index] or 0.0))
            if 0 <= profile_index < len(profile) else 0.0
        )
        duration_min = max(0.0, float(spec.get("duration_minutes") or 0.0))
        if duration_min <= 0:
            continue

        if spec.get("is_first_model_first_period"):
            post_basis = max(
                0.0,
                float(
                    spec.get("post_setup_basis_minutes")
                    if spec.get("post_setup_basis_minutes") is not None
                    else duration_min
                ),
            )
            if spec.get("solder_paste_thawing_applied"):
                full_sched_min = max(0.0, float(spec.get("thawing_window_minutes") or 0.0))
                full_pd_min = (
                    min(full_sched_min, configured_pd * (full_sched_min / post_basis))
                    if post_basis > 0 else 0.0
                )
            else:
                full_sched_min = post_basis
                full_pd_min = min(full_sched_min, configured_pd)
        elif spec.get("is_changeover_anchored"):
            target_start = spec.get("expected_production_start_at") or spec.get("target_start") or spec.get("start")
            bucket_end = spec.get("end")
            full_sched_min = (
                max(0.0, (bucket_end - target_start).total_seconds() / 60.0)
                if target_start and bucket_end else duration_min
            )
            full_pd_min = (
                min(full_sched_min, configured_pd * (full_sched_min / duration_min))
                if duration_min > 0 else 0.0
            )
        else:
            full_sched_min = duration_min
            full_pd_min = min(full_sched_min, configured_pd)

        full_ideal_min = max(0.0, full_sched_min - full_pd_min)
        full_cap_pcs = int(math.floor(((full_ideal_min * 60.0) / cycle) * pieces_per_count + 0.5))

        if remaining <= 0:
            caps[spec_index] = {
                "capped": True,
                "allocated_pcs": 0,
                "capped_scheduled_seconds": 0.0,
                "capped_planned_downtime_seconds": 0.0,
                "capped_ideal_uptime_seconds": 0.0,
            }
        elif remaining < full_cap_pcs:
            req_ideal_sec = (float(remaining) / float(pieces_per_count)) * cycle
            net_ratio = (full_ideal_min / full_sched_min) if full_sched_min > 0 else 1.0
            req_sched_sec = (
                min(full_sched_min * 60.0, req_ideal_sec / net_ratio)
                if net_ratio > 0 else min(full_sched_min * 60.0, req_ideal_sec)
            )
            req_ideal_sec = min(req_ideal_sec, req_sched_sec)
            req_pd_sec = max(0.0, req_sched_sec - req_ideal_sec)
            caps[spec_index] = {
                "capped": True,
                "allocated_pcs": remaining,
                "capped_scheduled_seconds": req_sched_sec,
                "capped_planned_downtime_seconds": req_pd_sec,
                "capped_ideal_uptime_seconds": req_ideal_sec,
            }
            remaining = 0
        else:
            caps[spec_index] = {
                "capped": False,
                "allocated_pcs": full_cap_pcs,
            }
            remaining -= full_cap_pcs

    return caps


def _plan_availability_setup_intervals(plan, incoming_changeover=None, end_at=None):
    """Return allowed setup allocations plus the full elapsed setup envelope.

    Only the elapsed portion up to each standard allowance is planned setup
    downtime. A separate actual elapsed envelope runs from Changeover Stop to
    production start (or the latest confirmed Board/available time); its excess
    over the allowed intervals is unplanned downtime and is accounted even if
    an older record lacks its generated Andon event.
    """
    if not plan or not end_at:
        return []
    intervals = []

    def _append_allowed(start_at, actual_end_at, allowed_minutes, source):
        if not start_at:
            return
        actual_end = min(actual_end_at or end_at, end_at)
        if actual_end <= start_at:
            return
        allowed_seconds = max(0.0, float(allowed_minutes or 0.0) * 60.0)
        allowed_end = min(actual_end, start_at + timedelta(seconds=allowed_seconds))
        # Keep both the allowed interval and the full actual setup interval.
        # The allowed interval is planned setup time; the full interval is
        # needed to identify how much of the clock was actually consumed by
        # setup (including overrun) before Admin PD can accrue.
        intervals.append({
            "start": start_at,
            "end": allowed_end,
            "actual_start": start_at,
            "actual_end": actual_end,
            "source": source,
        })

    if incoming_changeover and incoming_changeover.get("stopped_at"):
        changeover_start = incoming_changeover.get("stopped_at")
        changeover_end = (
            incoming_changeover.get("changeover_done_at")
            or incoming_changeover.get("production_started_at")
            or end_at
        )
        try:
            changeover_allowed = db.get_changeover_allowed_minutes(incoming_changeover.get("id"))
        except Exception:
            changeover_allowed = 30.0
        _append_allowed(changeover_start, changeover_end, changeover_allowed, "changeover")

        # The Board confirmation belongs to the incoming model. Its standard
        # allowance is planned setup time; any overrun is already a system
        # generated First Board Andon event.
        first_board_start = plan.get("first_board_5_started_at")
        first_board_end = plan.get("first_board_5_confirmed_at")
        if not first_board_start and incoming_changeover.get("first_board_5_confirmed_at"):
            # Older changeover-gate records did not persist a separate Board
            # start timestamp. Their confirmation flow begins immediately
            # after Changeover Done, which is the best available audit anchor.
            first_board_start = incoming_changeover.get("changeover_done_at")
            first_board_end = incoming_changeover.get("first_board_5_confirmed_at")
        if first_board_start:
            first_board_end = first_board_end or end_at
            try:
                first_board_allowed = db.get_model_first_board_allowed_minutes(plan.get("model_id"))
            except Exception:
                first_board_allowed = 30.0
            _append_allowed(first_board_start, first_board_end, first_board_allowed, "first_board")

        # The full setup clock runs continuously from Changeover Stop until
        # production actually starts (or, for older records, until First Board
        # is confirmed). This captures gaps between Changeover Done and Board
        # start, and between Board confirmation and production start. Those
        # minutes are not silently treated as processing time.
        setup_end_candidates = [
            incoming_changeover.get("production_started_at"),
            first_board_end,
        ]
        setup_end_candidates = [value for value in setup_end_candidates if value]
        full_setup_end = max(setup_end_candidates) if setup_end_candidates else end_at
        full_setup_end = min(full_setup_end, end_at)
        if full_setup_end > changeover_start:
            intervals.append({
                "start": changeover_start,
                "end": changeover_start,
                "actual_start": changeover_start,
                "actual_end": full_setup_end,
                "source": "setup_elapsed",
            })

    return intervals


def _performance_budget_from_period_specs(
    period_specs, planned_downtime_profile, end_at, range_start_at=None,
):
    """Return planned operation time for ideal-output calculation.

    Normal periods accrue the Admin allowance over their full 120/160-minute
    period. For the first model's first shift period, the configured setup +
    First Board allowance is removed from the Admin value and from the accrual
    basis. The remaining Admin allowance is accrued only after that setup
    window, over the remaining first-period processing minutes.

    Example: 79.5 Admin minutes - 30 setup - 30 First Board = 19.5 minutes.
    The 19.5 minutes accrues over the remaining 60 minutes (08:00-09:00), so
    at 08:30 the accrued amount is 9.75 minutes. A production start at 07:50
    can accrue ideal operation from 07:50, but planned downtime does not begin
    accruing until 08:00.
    """
    profile = list(planned_downtime_profile or [0.0] * len(PLAN_CAPACITY_PERIODS))
    profile = profile[:len(PLAN_CAPACITY_PERIODS)]
    if len(profile) < len(PLAN_CAPACITY_PERIODS):
        profile.extend([0.0] * (len(PLAN_CAPACITY_PERIODS) - len(profile)))

    total_elapsed = total_base_planned = total_extra_planned = 0.0
    total_accrued_planned = total_planned_operation = 0.0
    rows = []

    for spec_index, spec in enumerate(period_specs or []):
        target_start = spec.get("target_start") or spec.get("start")
        bucket_end = spec.get("end")
        if not target_start or not bucket_end:
            continue
        segment_start = max(target_start, range_start_at) if range_start_at is not None else target_start
        segment_end = min(end_at, bucket_end)
        if segment_end <= segment_start:
            continue

        profile_index = int(spec.get("profile_index", spec_index))
        configured_minutes = (
            max(0.0, float(profile[profile_index] or 0.0))
            if 0 <= profile_index < len(profile) else 0.0
        )
        extra_minutes = max(0.0, float(spec.get("extra_planned_downtime_minutes") or 0.0))
        full_period_seconds = max(0.0, float(spec.get("duration_minutes") or 0.0) * 60.0)
        if full_period_seconds <= 0:
            continue

        is_first_model_first_period = bool(spec.get("is_first_model_first_period"))
        setup_offset_minutes = max(
            0.0,
            float(spec.get("admin_planned_downtime_offset_minutes") or 0.0)
            if is_first_model_first_period else 0.0,
        )
        effective_admin_minutes = max(0.0, configured_minutes - setup_offset_minutes)
        pd_basis_minutes = max(
            0.0,
            float(spec.get("admin_planned_downtime_basis_minutes")
                  if spec.get("admin_planned_downtime_basis_minutes") is not None
                  else float(spec.get("duration_minutes") or 0.0)),
        )
        pd_start = spec.get("admin_planned_downtime_start") or target_start
        pd_basis_seconds = pd_basis_minutes * 60.0

        elapsed_seconds = max(0.0, (segment_end - segment_start).total_seconds())
        if is_first_model_first_period:
            # Use cumulative fractions at both ends so hourly slices remain
            # consistent with a single full-period snapshot.
            fraction_start = min(1.0, max(0.0, (segment_start - pd_start).total_seconds() / pd_basis_seconds)) if pd_basis_seconds > 0 else 0.0
            fraction_end = min(1.0, max(0.0, (segment_end - pd_start).total_seconds() / pd_basis_seconds)) if pd_basis_seconds > 0 else 0.0
            fraction_included = max(0.0, fraction_end - fraction_start)
            if spec.get("early_start_before_target"):
                # Calibrated v171 early-start rule: Period 1's full scheduled
                # ideal uptime (post_setup_basis - declared_PD, e.g. 60 - 15.5 = 44.50
                # for 30+30 or 90 - 15.5 = 74.50 for 15+15) is prorated linearly
                # across W = 09:00 - started_at, so Ideal PD over W = W - full_p1_ideal.
                post_setup_basis = max(
                    0.0,
                    float(
                        spec.get("post_setup_basis_minutes")
                        if spec.get("post_setup_basis_minutes") is not None
                        else max(0.0, (full_period_seconds / 60.0) - float(spec.get("first_period_setup_offset_minutes") or 0.0))
                    ),
                )
                full_p1_ideal_minutes = max(
                    0.0, post_setup_basis - min(post_setup_basis, effective_admin_minutes)
                )
                effective_full_planned_minutes = min(
                    pd_basis_minutes,
                    max(0.0, pd_basis_minutes - full_p1_ideal_minutes),
                )
            else:
                effective_full_planned_minutes = min(
                    pd_basis_minutes, effective_admin_minutes + extra_minutes
                )
        elif spec.get("is_changeover_anchored") and spec.get("early_start_before_target"):
            # Calibrated v171 early-changeover rule: prorate the scheduled
            # changeover bucket's full ideal uptime across W = bucket_end - started_at
            # so Performance planned operation time stays synced with Availability
            # ideal uptime and the Target Graph.
            fraction_start = min(1.0, max(0.0, (segment_start - pd_start).total_seconds() / pd_basis_seconds)) if pd_basis_seconds > 0 else 0.0
            fraction_end = min(1.0, max(0.0, (segment_end - pd_start).total_seconds() / pd_basis_seconds)) if pd_basis_seconds > 0 else 0.0
            fraction_included = max(0.0, fraction_end - fraction_start)
            full_bucket_minutes = full_period_seconds / 60.0
            scheduled_window_minutes = max(
                0.0, float(spec.get("early_start_scheduled_window_minutes") or 0.0)
            )
            scheduled_bucket_pd_minutes = (
                min(
                    scheduled_window_minutes,
                    effective_admin_minutes * (scheduled_window_minutes / full_bucket_minutes),
                )
                if full_bucket_minutes > 0 else 0.0
            )
            full_co_ideal_minutes = max(
                0.0, scheduled_window_minutes - scheduled_bucket_pd_minutes
            )
            effective_full_planned_minutes = min(
                pd_basis_minutes,
                max(0.0, pd_basis_minutes - full_co_ideal_minutes),
            )
        else:
            fraction_start = min(1.0, max(0.0, (segment_start - target_start).total_seconds() / full_period_seconds))
            fraction_end = min(1.0, max(0.0, (segment_end - target_start).total_seconds() / full_period_seconds))
            fraction_included = max(0.0, fraction_end - fraction_start)
            effective_full_planned_minutes = min(
                max(0.0, configured_minutes + extra_minutes), full_period_seconds / 60.0
            )

        accrued_planned_seconds = effective_full_planned_minutes * 60.0 * fraction_included
        planned_operation_seconds = max(0.0, elapsed_seconds - accrued_planned_seconds)
        if is_first_model_first_period and pd_basis_seconds > 0:
            basis_elapsed_delta = (
                min(segment_end, pd_start + timedelta(seconds=pd_basis_seconds))
                - max(segment_start, pd_start)
            )
            planned_downtime_basis_elapsed = max(0.0, basis_elapsed_delta.total_seconds())
        else:
            planned_downtime_basis_elapsed = elapsed_seconds
        effective_admin_component_minutes = min(
            effective_admin_minutes, effective_full_planned_minutes
        )
        effective_extra_component_minutes = max(
            0.0, effective_full_planned_minutes - effective_admin_component_minutes
        )
        effective_admin_accrued_minutes = effective_admin_component_minutes * fraction_included
        effective_extra_accrued_minutes = effective_extra_component_minutes * fraction_included

        rows.append({
            "period": spec.get("period", spec_index + 1),
            "period_name": spec.get("period_name"),
            "profile_period": profile_index + 1,
            "start": segment_start,
            "target_start": target_start,
            "end": segment_end,
            "elapsed_seconds": elapsed_seconds,
            "period_duration_minutes": full_period_seconds / 60.0,
            "elapsed_fraction": fraction_included,
            "processing_window_elapsed_minutes": elapsed_seconds / 60.0,
            "actual_setup_elapsed_minutes": 0.0,
            "setup_planned_downtime_minutes": 0.0,
            "unplanned_downtime_minutes": 0.0,
            "planned_production_minutes": planned_operation_seconds / 60.0,
            "planned_operation_minutes": planned_operation_seconds / 60.0,
            "planned_operation_seconds": planned_operation_seconds,
            "configured_planned_downtime_minutes": configured_minutes,
            "solder_paste_thawing_applied": bool(spec.get("solder_paste_thawing_applied")),
            "thawing_mixing_minutes": float(spec.get("thawing_mixing_minutes") or 0.0),
            "thawing_window_minutes": float(spec.get("thawing_window_minutes") or 0.0),
            "thawing_extra_minutes": effective_extra_accrued_minutes,
            "first_board_allowance_offset_minutes": float(spec.get("first_board_allowance_minutes") or 0.0),
            "standard_setup_offset_minutes": float(spec.get("standard_setup_allowance_minutes") or 0.0),
            "admin_planned_downtime_offset_minutes": setup_offset_minutes,
            "admin_planned_downtime_start": pd_start,
            "admin_planned_downtime_basis_minutes": pd_basis_minutes,
            "admin_planned_downtime_basis_elapsed_minutes": planned_downtime_basis_elapsed / 60.0,
            "effective_full_period_planned_minutes": effective_full_planned_minutes,
            "planned_downtime_accrued_minutes": accrued_planned_seconds / 60.0,
            "performance_run_minutes": planned_operation_seconds / 60.0,
            "performance_run_seconds": planned_operation_seconds,
        })
        total_elapsed += elapsed_seconds
        total_base_planned += effective_admin_accrued_minutes
        total_extra_planned += effective_extra_accrued_minutes
        total_accrued_planned += accrued_planned_seconds
        total_planned_operation += planned_operation_seconds

    return {
        "elapsed_seconds": total_elapsed,
        "planned_downtime_configured_seconds": (total_base_planned + total_extra_planned) * 60.0,
        "first_board_allowance_offset_seconds": 0.0,
        "standard_setup_offset_seconds": 0.0,
        "planned_downtime_seconds": total_accrued_planned,
        "planned_operation_seconds": total_planned_operation,
        # Backward-compatible alias: this is now planned operation time.
        "run_seconds": total_planned_operation,
        "periods": rows,
    }

def _plan_performance_time_budget(
    line_id, plan, end_at, range_start_at=None, period_specs=None, all_plans=None,
    setup_context=None,
):
    """Return the Performance operating-time budget using the plan's time model.

    Return planned operation time for deriving ideal output.

    First model: in the first 07:00–09:00 period, subtract the model's standard
    setup + First Board allowances from the Admin planned-downtime setting
    first. Accrue the adjusted amount only over the remaining processing window
    (normally 08:00–09:00, 60 minutes). A start before 08:00 can contribute
    early planned operation without Admin downtime accruing before 08:00.
    Periods 2–5 use their full 120-minute basis and Period 6 uses 160 minutes.

    Later model: use Changeover Stop + matrix allowance + First Board allowance
    as the expected production-start time, then assign profile period 1 to the
    fixed shift bucket containing that timestamp. Reduce its Admin planned-
    downtime input by standard setup + First Board allowance and prorate the
    remainder against the full 120/160-minute bucket. The target window begins
    at the expected production start; actual setup overruns reduce actual output
    or Availability, but do not move the ideal target window later.

    ``range_start_at`` returns an incremental slice of the full plan-period
    budget. The earlier cumulative snapshot is subtracted, preserving setup
    time that began before an hourly/report range boundary.
    """
    empty = {
        "elapsed_seconds": 0.0, "planned_downtime_seconds": 0.0,
        "run_seconds": 0.0, "planned_operation_seconds": 0.0,
        "periods": [],
    }
    if not plan or not plan.get("started_at") or end_at is None:
        return empty

    incoming_changeover = None
    if setup_context is not None and "incoming_changeover" in setup_context:
        incoming_changeover = setup_context.get("incoming_changeover")
    elif plan.get("id"):
        try:
            incoming_changeover = db.changeover_for_plan(plan.get("id"))
        except Exception:
            incoming_changeover = None

    is_changeover_anchored = bool(
        incoming_changeover and incoming_changeover.get("stopped_at")
    )
    if period_specs is None:
        period_specs = _availability_period_specs_for_plan(
            line_id, plan, all_plans=all_plans,
            for_availability=is_changeover_anchored,
        ) or []

    # v173: Performance Ideal Output is derived from Actual Length of Run
    # (Availability operating_seconds = actual RUNNING - planned DT - setup/Andon)
    # consistently across Plan OEE, Shift OEE, History, Daily Mail, and Dashboard.
    availability_start = plan["started_at"]
    if plan.get("first_board_5_started_at"):
        availability_start = min(availability_start, plan["first_board_5_started_at"])
    if is_changeover_anchored and incoming_changeover.get("stopped_at"):
        availability_start = min(availability_start, incoming_changeover["stopped_at"])
    if availability_start is None or end_at <= availability_start:
        return empty

    if setup_context is not None and "setup_intervals" in setup_context:
        setup_intervals = setup_context.get("setup_intervals") or []
    elif is_changeover_anchored:
        setup_intervals = _plan_availability_setup_intervals(
            plan, incoming_changeover=incoming_changeover, end_at=end_at
        )
    else:
        setup_intervals = []
    status_log = (
        setup_context.get("status_log")
        if setup_context is not None and "status_log" in setup_context
        else db.get_status_log(line_id, end_at)
    )
    events = (
        setup_context.get("events")
        if setup_context is not None and "events" in setup_context
        else _list_line_downtime_events_overlapping(line_id, availability_start, end_at, limit=5000)
    )
    planned_downtime_profile = (
        setup_context.get("planned_downtime_profile")
        if setup_context is not None and "planned_downtime_profile" in setup_context
        else None
    )

    def _snapshot(snapshot_end):
        if snapshot_end <= availability_start:
            return {
                "runtime_seconds": 0.0, "planned_downtime_seconds": 0.0,
                "operating_seconds": 0.0, "planned_seconds": 0.0,
                "periods": [], "downtime_seconds": 0.0,
            }
        return _availability_period_calculation(
            line_id, plan.get("model_id"), availability_start,
            availability_start, snapshot_end,
            status_log=status_log, events=events,
            period_specs=period_specs,
            setup_planned_intervals=setup_intervals,
            planned_downtime_profile=planned_downtime_profile,
        )

    end_snapshot = _snapshot(end_at)
    baseline_at = min(
        end_at, max(availability_start, range_start_at)
    ) if range_start_at else availability_start
    start_snapshot = _snapshot(baseline_at) if baseline_at > availability_start else {
        "runtime_seconds": 0.0, "planned_downtime_seconds": 0.0,
        "operating_seconds": 0.0, "planned_seconds": 0.0,
        "periods": [], "downtime_seconds": 0.0,
    }

    start_rows = {int(row.get("period") or 0): row
                  for row in (start_snapshot.get("periods") or [])}
    period_rows = []
    for row in end_snapshot.get("periods") or []:
        period_key = int(row.get("period") or 0)
        prior = start_rows.get(period_key) or {}
        def _delta(field):
            return max(0.0, float(row.get(field) or 0.0) - float(prior.get(field) or 0.0))

        elapsed_delta = _delta("elapsed_seconds")
        processing_delta = _delta("processing_window_elapsed_seconds")
        admin_pd_delta = _delta("admin_planned_downtime_seconds")
        setup_pd_delta = _delta("setup_planned_downtime_seconds")
        planned_prod_delta = _delta("planned_production_seconds")
        # v176: Performance retains full net active run (including catch-up extension)
        # so Ideal Output reflects true machine run speed while Availability deducts
        # unscheduled extension beyond the qty-capped scheduled finish.
        perf_run_field = (
            "performance_actual_length_seconds"
            if row.get("performance_actual_length_seconds") is not None
            else "operating_seconds"
        )
        operating_delta = _delta(perf_run_field)
        period_rows.append({
            "period": row.get("period"),
            "period_name": row.get("period_name"),
            "period_time_label": row.get("period_time_label"),
            "profile_period": row.get("profile_period"),
            "start": max(row.get("start"), baseline_at) if row.get("start") else baseline_at,
            "target_start": row.get("target_start"),
            "end": row.get("end"),
            "elapsed_seconds": elapsed_delta,
            "period_duration_minutes": row.get("period_minutes"),
            "target_window_seconds": processing_delta,
            "processing_window_elapsed_minutes": processing_delta / 60.0,
            "actual_setup_elapsed_minutes": _delta("setup_elapsed_seconds") / 60.0,
            "setup_excess_minutes": _delta("setup_excess_seconds") / 60.0,
            "configured_planned_downtime_minutes": row.get("planned_downtime_configured_minutes", 0.0),
            "thawing_extra_minutes": row.get("planned_downtime_extra_minutes", 0.0),
            "first_board_allowance_offset_minutes": row.get("first_board_allowance_minutes", 0.0),
            "standard_setup_offset_minutes": row.get("standard_setup_allowance_minutes", 0.0),
            "admin_planned_downtime_offset_minutes": row.get("planned_downtime_offset_minutes", 0.0),
            "effective_full_period_planned_minutes": row.get(
                "planned_downtime_effective_configured_minutes",
                row.get("planned_downtime_configured_minutes", 0.0),
            ),
            "changeover_matrix_allowance_minutes": row.get("changeover_matrix_allowance_minutes", 0.0),
            "expected_production_start_at": row.get("expected_production_start_at"),
            "planned_downtime_accrued_minutes": admin_pd_delta / 60.0,
            "setup_planned_downtime_minutes": setup_pd_delta / 60.0,
            "changeover_planned_downtime_minutes": _delta("changeover_planned_downtime_seconds") / 60.0,
            "first_board_planned_downtime_minutes": _delta("first_board_planned_downtime_seconds") / 60.0,
            "unplanned_downtime_minutes": _delta("downtime_seconds") / 60.0,
            "planned_production_minutes": planned_prod_delta / 60.0,
            "planned_operation_minutes": operating_delta / 60.0,
            "planned_operation_seconds": operating_delta,
            "availability_planned_production_minutes": planned_prod_delta / 60.0,
            "actual_running_minutes": _delta("runtime_seconds") / 60.0,
            "actual_operating_minutes": operating_delta / 60.0,
            "performance_run_minutes": operating_delta / 60.0,
            "performance_run_seconds": operating_delta,
            "performance_run_seconds_cumulative": max(0.0, float(row.get(perf_run_field) or 0.0)),
        })

    elapsed_delta = sum(float(row.get("elapsed_seconds") or 0.0) for row in period_rows)
    end_perf_total = (
        end_snapshot.get("performance_operating_seconds")
        if end_snapshot.get("performance_operating_seconds") is not None
        else end_snapshot.get("operating_seconds")
    )
    start_perf_total = (
        start_snapshot.get("performance_operating_seconds")
        if start_snapshot.get("performance_operating_seconds") is not None
        else start_snapshot.get("operating_seconds")
    )
    total_actual_length_delta = max(
        0.0,
        float(end_perf_total or 0.0) - float(start_perf_total or 0.0),
    )
    return {
        "elapsed_seconds": elapsed_delta,
        "planned_downtime_seconds": sum(
            float(row.get("planned_downtime_accrued_minutes") or 0.0)
            + float(row.get("setup_planned_downtime_minutes") or 0.0)
            for row in period_rows
        ) * 60.0,
        "planned_downtime_configured_seconds": sum(
            float(row.get("planned_downtime_accrued_minutes") or 0.0)
            for row in period_rows
        ) * 60.0,
        "run_seconds": total_actual_length_delta,
        "planned_operation_seconds": total_actual_length_delta,
        "actual_operating_seconds": total_actual_length_delta,
        "periods": period_rows,
        "planned_production_seconds": sum(
            float(row.get("planned_production_minutes") or 0.0) for row in period_rows
        ) * 60.0,
        "setup_planned_seconds": sum(
            float(row.get("setup_planned_downtime_minutes") or 0.0) for row in period_rows
        ) * 60.0,
        "unplanned_downtime_seconds": sum(
            float(row.get("unplanned_downtime_minutes") or 0.0) for row in period_rows
        ) * 60.0,
    }


def _availability_period_calculation(line_id, model_id, period_anchor, start_at, end_at,
                                      status_log=None, events=None, period_specs=None,
                                      setup_planned_intervals=None,
                                      planned_downtime_profile=None):
    """Calculate Availability as actual length of run divided by ideal uptime.

    The target-period clock follows the same fixed shift buckets as the Target
    Plan (120 minutes x 5, then 160 minutes). A plan can start after a bucket
    begins: the denominator still includes the elapsed scheduled bucket time,
    while the actual numerator only includes the plan's real RUNNING interval.

    Ideal uptime = elapsed time from the scheduled production window - accrued
    Admin planned downtime. For a later-model first period, the scheduled
    production window begins at Changeover Stop + matrix allowance + First Board
    allowance. The Admin value is reduced by standard setup + First Board
    allowance and prorated over the full 120/160-minute bucket; the setup clock
    before expected production start is not deducted from ideal uptime again.

    Actual length of run = actual RUNNING time - adjusted Admin planned-time
    deduction - setup / Andon losses overlapping RUNNING. Times outside RUNNING
    are already absent from the numerator. All overlapping loss intervals are
    unioned so no minute is deducted twice.

    Special first-model Period 1 (07:00-09:00): subtract the configured
    standard-setup + First Board allowances from the Admin planned-downtime
    setting first. Accrue the remaining amount only over the remaining
    processing window (normally 08:00-09:00, 60 minutes). The same prorated,
    adjusted Admin deduction is used consistently in Actual Length of Run and
    Ideal Uptime. A production start before 08:00 may add early running time,
    but no adjusted Admin downtime accrues before 08:00.

    For later models, the Availability audit window starts at incoming
    Changeover Stop. The expected production start is Changeover Stop + matrix
    allowance + First Board allowance, and determines which fixed shift bucket
    receives profile period 1. For that bucket, the Admin planned-downtime input
    is reduced by standard setup + First Board allowance, then prorated over the
    full 120/160-minute basis using only the portion from expected start to the
    bucket end. Actual production starting after the expected time reduces the
    actual numerator; it does not move the ideal production window later.
    """
    if not period_anchor or not start_at or not end_at or end_at <= start_at:
        return {
            "availability": None, "runtime_seconds": 0.0,
            "planned_downtime_seconds": 0.0, "planned_seconds": 0.0,
            "ideal_uptime_seconds": 0.0, "actual_length_seconds": 0.0,
            "actual_admin_downtime_deducted_seconds": 0.0,
            "first_period_setup_offset_seconds": 0.0,
            "unscheduled_extension_seconds": 0.0,
            "performance_operating_seconds": 0.0,
            "downtime_seconds": 0.0, "downtime_deducted_seconds": 0.0,
            "operating_seconds": 0.0, "downtime_intervals": [], "periods": [],
        }

    if planned_downtime_profile is not None:
        profile = planned_downtime_profile
    else:
        try:
            profile = db.get_model_plan_availability_profile(model_id) if model_id else [0] * 6
        except Exception:
            profile = [0] * 6
    profile = list(profile or [0] * 6)[:len(PLAN_CAPACITY_PERIODS)]
    if len(profile) < len(PLAN_CAPACITY_PERIODS):
        profile.extend([0] * (len(PLAN_CAPACITY_PERIODS) - len(profile)))

    if status_log is None:
        status_log = db.get_status_log(line_id, end_at)
    if events is None:
        events = _list_line_downtime_events_overlapping(line_id, start_at, end_at, limit=5000)

    if period_specs is None:
        period_specs = []
        offset_minutes = 0
        for index, (period_minutes, period_name) in enumerate(PLAN_CAPACITY_PERIODS):
            bucket_start = period_anchor + timedelta(minutes=offset_minutes)
            bucket_end = bucket_start + timedelta(minutes=period_minutes)
            try:
                shift_anchor = db.production_shift_start(period_anchor)
                is_first_shift_anchor = (index == 0 and bucket_start == shift_anchor)
            except Exception:
                is_first_shift_anchor = False
            default_target_start = bucket_start
            default_setup_offset = 0.0
            default_pd_start = bucket_start
            default_pd_basis = float(period_minutes)
            default_post_setup_basis = float(period_minutes)
            default_first_board_allowance = 0.0
            default_standard_setup_allowance = 0.0
            default_early_start = False
            default_early_credit = 0.0
            default_early_window = 0.0
            default_scheduled_target_at = None
            if is_first_shift_anchor and index == 0:
                try:
                    default_first_board_allowance = max(
                        0.0, float(db.get_model_first_board_allowed_minutes(model_id) or 0.0)
                    )
                except Exception:
                    default_first_board_allowance = 30.0
                try:
                    default_standard_setup_allowance = max(
                        0.0, float(db.get_model_standard_setup_minutes(model_id) or 0.0)
                    )
                except Exception:
                    default_standard_setup_allowance = 30.0
                default_setup_offset = min(
                    float(period_minutes),
                    default_first_board_allowance + default_standard_setup_allowance,
                )
                default_scheduled_target_at = bucket_start + timedelta(minutes=default_setup_offset)
                default_post_setup_basis = max(0.0, float(period_minutes) - default_setup_offset)
                default_pd_start = default_scheduled_target_at
                default_pd_basis = default_post_setup_basis
                default_target_start = default_scheduled_target_at
            period_specs.append({
                "period": index + 1,
                "period_name": period_name,
                "period_time_label": f"{bucket_start:%H:%M}–{bucket_end:%H:%M}",
                "start": bucket_start,
                "end": bucket_end,
                "bucket_start": bucket_start,
                "bucket_end": bucket_end,
                "duration_minutes": period_minutes,
                "target_start": default_target_start,
                "profile_index": index,
                "profile_period": index + 1,
                "is_first_shift_model": is_first_shift_anchor,
                "is_first_model_first_period": bool(is_first_shift_anchor and index == 0),
                "admin_planned_downtime_offset_minutes": 0.0,
                "admin_planned_downtime_start": default_pd_start,
                "admin_planned_downtime_basis_minutes": default_pd_basis,
                "post_setup_basis_minutes": default_post_setup_basis,
                "first_period_setup_offset_minutes": default_setup_offset,
                "first_board_allowance_minutes": default_first_board_allowance,
                "standard_setup_allowance_minutes": default_standard_setup_allowance,
                "early_start_before_target": False,
                "early_start_credit_minutes": 0.0,
                "early_start_window_minutes": 0.0,
                "early_start_scheduled_window_minutes": 0.0,
                "early_start_scheduled_target_at": default_scheduled_target_at,
                "shift_slot_index": index,
                "is_partial": default_target_start > bucket_start,
            })
            offset_minutes += period_minutes

    qty_caps = _compute_plan_qty_period_caps(period_specs, profile)

    rows = []
    all_downtime_intervals = []
    total_runtime = 0.0
    total_planned_downtime = 0.0
    total_planned_production = 0.0
    total_actual_admin_deduction = 0.0
    total_first_period_setup_offset = 0.0
    total_scheduled_elapsed = 0.0
    total_downtime = 0.0
    total_downtime_deducted = 0.0
    total_unscheduled_extension = 0.0
    total_performance_net_run = 0.0
    total_operating = 0.0

    for spec_index, spec in enumerate(period_specs):
        bucket_start = spec["start"]
        bucket_end = spec["end"]
        # Preserve setup lead-in before the target slot in the first period.
        actual_bucket_start = min(bucket_start, start_at) if spec_index == 0 else bucket_start
        a = max(start_at, actual_bucket_start)
        b = min(end_at, bucket_end)
        if b <= a:
            continue

        elapsed_seconds = max(0.0, (b - a).total_seconds())
        full_period_seconds = float(spec.get("duration_minutes") or 0) * 60.0
        target_start = spec.get("target_start") or bucket_start
        # Planned-downtime accrual follows its configured accrual window.
        # For first-model Period 1 that starts at 08:00 and spans 60 minutes;
        # for later periods it follows the full 120/160-minute bucket. Actual
        # RUNNING remains clipped to the model's actual availability anchor.
        allowance_start = max(bucket_start, target_start)
        allowance_end = min(b, bucket_end)
        allowance_elapsed_seconds = max(
            0.0, (allowance_end - allowance_start).total_seconds()
        )
        profile_index = int(spec.get("profile_index", spec_index))
        configured_minutes = max(0.0, float(profile[profile_index] or 0)) if 0 <= profile_index < len(profile) else 0.0
        extra_planned_downtime_minutes = max(
            0.0, float(spec.get("extra_planned_downtime_minutes") or 0)
        )

        # Count configured Changeover / First Board allowances as planned setup.
        # Any elapsed setup beyond those allowances is derived below as
        # unplanned downtime, even when an older record has no generated event.
        setup_by_source = {"changeover": [], "first_board": []}
        actual_setup_intervals = []
        for setup_item in setup_planned_intervals or []:
            setup_start = setup_item.get("start")
            setup_end = setup_item.get("end")
            clipped_setup = _clip_interval(setup_start, setup_end, a, b) if setup_start and setup_end else None
            if clipped_setup:
                source = setup_item.get("source") or "setup"
                setup_by_source.setdefault(source, []).append(clipped_setup)
            actual_setup_start = setup_item.get("actual_start", setup_start)
            actual_setup_end = setup_item.get("actual_end", setup_end)
            clipped_actual_setup = (
                _clip_interval(actual_setup_start, actual_setup_end, a, b)
                if actual_setup_start and actual_setup_end else None
            )
            if clipped_actual_setup:
                actual_setup_intervals.append(clipped_actual_setup)
        all_setup_intervals = _merge_intervals(
            [interval for values in setup_by_source.values() for interval in values]
        )
        all_actual_setup_intervals = _merge_intervals(actual_setup_intervals)
        setup_elapsed_seconds = _union_seconds(all_actual_setup_intervals)

        if status_log:
            running = running_segments(status_log, a, b)
        else:
            running = [(a, b)]
        runtime_seconds = _union_seconds(running)

        period_downtime_intervals = []
        for event in events or []:
            event_start = event.get("reported_at")
            event_end = event.get("stop_at") or b
            if not event_start:
                continue
            clipped = _clip_interval(event_start, event_end, a, b)
            if clipped:
                period_downtime_intervals.append(clipped)
        period_downtime_intervals = _merge_intervals(period_downtime_intervals)

        # Derive setup excess from actual recorded Changeover / First Board
        # duration minus the allowed setup intervals. Union this with event
        # intervals outside allowed setup so excess is still accounted if a
        # legacy record is missing its auto-generated Andon row. Events inside
        # an allowed setup interval are overlaps, not additional downtime.
        setup_excess_intervals = _subtract_intervals(
            all_actual_setup_intervals, all_setup_intervals
        )
        event_outside_allowed_setup = _subtract_intervals(
            period_downtime_intervals, all_setup_intervals
        )
        accounted_downtime_intervals = _merge_intervals(
            [*setup_excess_intervals, *event_outside_allowed_setup]
        )
        setup_excess_seconds = _union_seconds(setup_excess_intervals)
        downtime_seconds = _union_seconds(accounted_downtime_intervals)

        # Allowed setup time is a planned-time allocation. An event may
        # overlap it, but that overlap must not create extra processing minutes
        # or change the Admin planned-downtime accrual. The actual setup clock
        # (including any overrun) determines when processing time really begins.
        setup_planned_seconds = _union_seconds(all_setup_intervals)
        changeover_planned_seconds = _union_seconds(setup_by_source.get("changeover", []))
        first_board_planned_seconds = _union_seconds(setup_by_source.get("first_board", []))

        # The ideal production window starts at the scheduled expected start.
        # The first model's first period is special: setup + First Board are
        # reserved first, and its adjusted Admin allowance is accrued only
        # across the remaining minutes of Period 1 (normally 60 minutes).
        processing_window_elapsed_seconds = allowance_elapsed_seconds
        is_first_shift_period = (
            bool(spec.get("is_first_shift_model"))
            and int(spec.get("shift_slot_index", profile_index)) == 0
        )
        is_first_model_first_period = bool(
            spec.get("is_first_model_first_period") or is_first_shift_period
        )
        admin_pd_offset_minutes = max(
            0.0,
            float(spec.get("admin_planned_downtime_offset_minutes") or 0.0)
            if (spec.get("is_changeover_anchored") or is_first_model_first_period)
            else 0.0,
        )
        effective_admin_minutes = max(0.0, configured_minutes - admin_pd_offset_minutes)
        admin_pd_start = spec.get("admin_planned_downtime_start") or allowance_start
        admin_pd_basis_minutes = max(
            0.0,
            float(spec.get("admin_planned_downtime_basis_minutes")
                  if spec.get("admin_planned_downtime_basis_minutes") is not None
                  else (full_period_seconds / 60.0)),
        )
        admin_pd_basis_seconds = admin_pd_basis_minutes * 60.0
        admin_pd_elapsed_seconds = max(
            0.0, (b - max(allowance_start, admin_pd_start)).total_seconds()
        )
        admin_pd_fraction = (
            min(1.0, admin_pd_elapsed_seconds / admin_pd_basis_seconds)
            if admin_pd_basis_seconds > 0 else 0.0
        )
        is_early_start_p1 = bool(
            is_first_model_first_period and spec.get("early_start_before_target")
        )
        is_early_start_co = bool(
            spec.get("is_changeover_anchored") and spec.get("early_start_before_target")
        )
        full_scheduled_ideal_minutes = None
        scheduled_pd_minutes_for_early = effective_admin_minutes
        if is_early_start_p1:
            # Calibrated v171 early-start Period 1 math (anchored to dynamic
            # target_start = 07:00 + setup + First Board = 100.0%):
            # Full Period 1 Ideal = post_setup_basis - declared_PD
            #   (e.g. 60 - 15.5 = 44.50 min for 30+30; 90 - 15.5 = 74.50 min for 15+15).
            # Ideal Uptime prorates full_p1_ideal linearly across W = 09:00 - started_at,
            # while Actual Running deducts declared_PD prorated across W.
            post_setup_basis = max(
                0.0,
                float(
                    spec.get("post_setup_basis_minutes")
                    if spec.get("post_setup_basis_minutes") is not None
                    else max(0.0, (full_period_seconds / 60.0) - float(spec.get("first_period_setup_offset_minutes") or 0.0))
                ),
            )
            full_p1_ideal_minutes = max(
                0.0, post_setup_basis - min(post_setup_basis, effective_admin_minutes)
            )
            full_scheduled_ideal_minutes = full_p1_ideal_minutes
            scheduled_pd_minutes_for_early = min(post_setup_basis, effective_admin_minutes)
            effective_period_pd_minutes = min(
                admin_pd_basis_minutes,
                max(0.0, admin_pd_basis_minutes - full_p1_ideal_minutes),
            )
            admin_planned_downtime_seconds = (
                effective_period_pd_minutes * 60.0 * admin_pd_fraction
            )
            actual_admin_downtime_deducted_seconds = (
                min(admin_pd_basis_minutes, scheduled_pd_minutes_for_early)
                * 60.0 * admin_pd_fraction
            )
        elif is_early_start_co:
            # Calibrated v171 early-changeover math (anchored to expected_start = 100.0%):
            # Scheduled bucket PD = declared_PD * (scheduled_window / full_bucket_duration).
            # Full bucket Ideal = scheduled_window - scheduled_bucket_PD.
            # Ideal Uptime prorates full_bucket_Ideal across W = bucket_end - started_at,
            # while Actual Running deducts scheduled_bucket_PD prorated across W.
            full_bucket_minutes = full_period_seconds / 60.0
            scheduled_window_minutes = max(
                0.0, float(spec.get("early_start_scheduled_window_minutes") or 0.0)
            )
            scheduled_bucket_pd_minutes = (
                min(
                    scheduled_window_minutes,
                    effective_admin_minutes * (scheduled_window_minutes / full_bucket_minutes),
                )
                if full_bucket_minutes > 0 else 0.0
            )
            full_co_ideal_minutes = max(
                0.0, scheduled_window_minutes - scheduled_bucket_pd_minutes
            )
            full_scheduled_ideal_minutes = full_co_ideal_minutes
            scheduled_pd_minutes_for_early = scheduled_bucket_pd_minutes
            effective_period_pd_minutes = min(
                admin_pd_basis_minutes,
                max(0.0, admin_pd_basis_minutes - full_co_ideal_minutes),
            )
            admin_planned_downtime_seconds = (
                effective_period_pd_minutes * 60.0 * admin_pd_fraction
            )
            actual_admin_downtime_deducted_seconds = (
                min(admin_pd_basis_minutes, scheduled_bucket_pd_minutes)
                * 60.0 * admin_pd_fraction
            )
        else:
            effective_period_pd_minutes = min(
                admin_pd_basis_minutes,
                max(0.0, effective_admin_minutes + extra_planned_downtime_minutes),
            )
            admin_planned_downtime_seconds = (
                effective_period_pd_minutes * 60.0 * admin_pd_fraction
            )
            actual_admin_downtime_deducted_seconds = admin_planned_downtime_seconds
        planned_downtime_seconds = admin_planned_downtime_seconds + setup_planned_seconds
        fraction_elapsed = admin_pd_fraction
        first_period_setup_offset_seconds = (
            float(spec.get("first_period_setup_offset_minutes") or 0.0) * 60.0
            if is_first_model_first_period else 0.0
        )
        # A changeover-anchored first period begins its IDEAL window at the
        # scheduled production start. The matrix + First Board allowances are
        # already represented by the time before ``allowance_start`` and must
        # not be deducted a second time from this denominator. Other periods
        # retain the normal bucket elapsed time less their Admin PD (and any
        # setup allowance explicitly overlapping their target window).
        ideal_setup_downtime_seconds = (
            0.0 if spec.get("is_changeover_anchored") else setup_planned_seconds
        )
        # v173/v176: Cap final-period Scheduled, Planned DT, and Ideal Uptime when
        # remaining planned PCS is less than full period capacity (e.g. 2 PCS
        # in Period 6 -> 0.68m scheduled, 0.10m PD, 0.58m ideal uptime, or 700 PCS
        # finishing at 12:30:46 in Period 3 with 0.00m scheduled in Period 4).
        # Starting v176, any active running time AFTER the qty-capped scheduled end
        # (unscheduled catch-up extension) is deducted from Availability so late
        # overrun lowers Availability instead of inflating it >100%, while full
        # net running time is retained for Performance Ideal Output.
        qty_cap = qty_caps.get(spec_index)
        planned_qty_cap_applied = bool(qty_cap and qty_cap.get("capped"))
        scheduled_cap_end = None
        if planned_qty_cap_applied:
            cap_sched_sec = max(0.0, float(qty_cap.get("capped_scheduled_seconds") or 0.0))
            cap_pd_sec = max(0.0, float(qty_cap.get("capped_planned_downtime_seconds") or 0.0))
            cap_ideal_sec = max(0.0, float(qty_cap.get("capped_ideal_uptime_seconds") or 0.0))
            if allowance_elapsed_seconds > cap_sched_sec or cap_sched_sec <= 0.0:
                scheduled_cap_end = (
                    allowance_start + timedelta(seconds=cap_sched_sec)
                    if cap_sched_sec > 0.0 else allowance_start
                )
                allowance_elapsed_seconds = cap_sched_sec
                processing_window_elapsed_seconds = cap_sched_sec
                admin_planned_downtime_seconds = cap_pd_sec
                actual_admin_downtime_deducted_seconds = cap_pd_sec
                planned_downtime_seconds = admin_planned_downtime_seconds + setup_planned_seconds
                ideal_uptime_seconds = max(0.0, cap_ideal_sec - ideal_setup_downtime_seconds)
            else:
                ideal_uptime_seconds = max(
                    0.0, allowance_elapsed_seconds
                    - admin_planned_downtime_seconds
                    - ideal_setup_downtime_seconds
                )
        else:
            ideal_uptime_seconds = max(
                0.0, allowance_elapsed_seconds
                - admin_planned_downtime_seconds
                - ideal_setup_downtime_seconds
            )
        planned_production_seconds = ideal_uptime_seconds

        downtime_running_overlaps = []
        for downtime_start, downtime_end in accounted_downtime_intervals:
            for run_start, run_end in running:
                overlap = _clip_interval(downtime_start, downtime_end, run_start, run_end)
                if overlap:
                    downtime_running_overlaps.append(overlap)
        downtime_deducted_seconds = _union_seconds(downtime_running_overlaps)
        setup_running_overlaps = []
        for setup_start, setup_end in all_setup_intervals:
            for run_start, run_end in running:
                overlap = _clip_interval(setup_start, setup_end, run_start, run_end)
                if overlap:
                    setup_running_overlaps.append(overlap)
        setup_deducted_from_running_seconds = _union_seconds(
            _subtract_intervals(setup_running_overlaps, downtime_running_overlaps)
        )
        # Setup and Andon intervals are unioned before subtracting from RUNNING
        # time. If the records overlap, that minute is removed only once.
        combined_running_loss = []
        for loss_start, loss_end in [*all_setup_intervals, *accounted_downtime_intervals]:
            for run_start, run_end in running:
                overlap = _clip_interval(loss_start, loss_end, run_start, run_end)
                if overlap:
                    combined_running_loss.append(overlap)
        combined_running_loss_seconds = _union_seconds(combined_running_loss)

        # v176: Measure unscheduled catch-up extension run time after the plan's
        # qty-capped scheduled finish cutoff (both the overrun tail of the final
        # scheduled period and any zero-uptime extension period after it).
        unscheduled_extension_seconds = 0.0
        if scheduled_cap_end is not None:
            ext_start = max(a, scheduled_cap_end)
            if b > ext_start:
                ext_running = []
                for run_start, run_end in running:
                    clipped_ext_run = _clip_interval(run_start, run_end, ext_start, b)
                    if clipped_ext_run:
                        ext_running.append(clipped_ext_run)
                ext_loss = []
                for loss_start, loss_end in combined_running_loss:
                    clipped_ext_loss = _clip_interval(loss_start, loss_end, ext_start, b)
                    if clipped_ext_loss:
                        ext_loss.append(clipped_ext_loss)
                unscheduled_extension_seconds = max(
                    0.0, _union_seconds(ext_running) - _union_seconds(ext_loss)
                )

        # Full net active run (including any catch-up extension) feeds Performance
        # Ideal Output so speed reflects true running minutes per PCS produced.
        # Availability deducts unscheduled_extension_seconds so extending past the
        # scheduled finish time never inflates Availability above 100%.
        full_net_run_uncapped_seconds = (
            runtime_seconds - actual_admin_downtime_deducted_seconds
            - combined_running_loss_seconds
        )
        actual_length_uncapped_seconds = (
            full_net_run_uncapped_seconds - unscheduled_extension_seconds
        )
        operating_seconds = actual_length_uncapped_seconds
        availability = (
            operating_seconds / ideal_uptime_seconds * 100.0
            if ideal_uptime_seconds > 0 else None
        )

        productive_start_at = (
            allowance_start if spec.get("is_changeover_anchored")
            else allowance_start + timedelta(seconds=planned_downtime_seconds)
        )
        row_bucket_start = spec.get("bucket_start") or bucket_start
        row_bucket_end = spec.get("bucket_end") or bucket_end
        row_time_label = spec.get("period_time_label") or (
            f"{row_bucket_start:%H:%M}–{row_bucket_end:%H:%M}"
            if row_bucket_start and row_bucket_end else spec.get("period_name")
        )
        rows.append({
            "period": spec.get("period", spec_index + 1),
            "period_name": spec.get("period_name"),
            "period_time_label": row_time_label,
            "bucket_start": row_bucket_start,
            "bucket_end": row_bucket_end,
            "profile_period": spec.get("profile_period", profile_index + 1),
            "start": a,
            "target_start": target_start,
            "productive_start_at": productive_start_at,
            "end": b,
            "period_minutes": spec.get("duration_minutes"),
            "elapsed_seconds": elapsed_seconds,
            "scheduled_elapsed_seconds": allowance_elapsed_seconds,
            "planned_qty_cap_applied": planned_qty_cap_applied,
            "planned_qty_allocated": int(qty_cap.get("allocated_pcs")) if qty_cap and qty_cap.get("allocated_pcs") is not None else None,
            "scheduled_cap_end_at": scheduled_cap_end,
            "unscheduled_extension_seconds": unscheduled_extension_seconds,
            "target_window_seconds": processing_window_elapsed_seconds,
            "processing_window_elapsed_seconds": processing_window_elapsed_seconds,
            "runtime_seconds": runtime_seconds,
            "planned_downtime_configured_minutes": configured_minutes,
            "planned_downtime_offset_minutes": admin_pd_offset_minutes,
            "planned_downtime_effective_configured_minutes": effective_period_pd_minutes,
            "admin_planned_downtime_start": admin_pd_start,
            "admin_planned_downtime_basis_minutes": admin_pd_basis_minutes,
            "admin_planned_downtime_fraction_elapsed": admin_pd_fraction,
            "admin_planned_downtime_elapsed_minutes": admin_pd_elapsed_seconds / 60.0,
            "is_first_model_first_period": is_first_model_first_period,
            "is_changeover_anchored": bool(spec.get("is_changeover_anchored")),
            "post_setup_basis_minutes": float(spec.get("post_setup_basis_minutes") or (full_period_seconds / 60.0)),
            "early_start_before_target": is_early_start_p1 or is_early_start_co,
            "early_start_credit_minutes": float(spec.get("early_start_credit_minutes") or 0.0),
            "early_start_window_minutes": float(spec.get("early_start_window_minutes") or 0.0),
            "early_start_scheduled_window_minutes": float(spec.get("early_start_scheduled_window_minutes") or 0.0),
            "early_start_full_ideal_minutes": float(full_scheduled_ideal_minutes) if full_scheduled_ideal_minutes is not None else 0.0,
            "early_start_scheduled_pd_minutes": float(scheduled_pd_minutes_for_early),
            "early_start_scheduled_target_at": spec.get("early_start_scheduled_target_at"),
            "solder_paste_thawing_applied": bool(spec.get("solder_paste_thawing_applied")),
            "thawing_mixing_minutes": float(spec.get("thawing_mixing_minutes") or 0.0),
            "thawing_window_minutes": float(spec.get("thawing_window_minutes") or 0.0),
            "thawing_start_at": spec.get("thawing_start_at"),
            "thawing_end_at": spec.get("thawing_end_at"),
            "thawing_mix_end_at": spec.get("thawing_mix_end_at"),
            "thawing_window_start_at": spec.get("thawing_window_start_at"),
            "planned_downtime_extra_minutes": extra_planned_downtime_minutes * fraction_elapsed,
            "admin_planned_downtime_seconds": admin_planned_downtime_seconds,
            "actual_admin_downtime_deducted_seconds": actual_admin_downtime_deducted_seconds,
            "first_period_setup_offset_seconds": first_period_setup_offset_seconds,
            "changeover_start_at": spec.get("changeover_start_at"),
            "expected_production_start_at": spec.get("expected_production_start_at"),
            "changeover_matrix_allowance_minutes": float(spec.get("changeover_matrix_allowance_minutes") or 0.0),
            "first_board_allowance_minutes": float(spec.get("first_board_allowance_minutes") or 0.0),
            "standard_setup_allowance_minutes": float(spec.get("standard_setup_allowance_minutes") or 0.0),
            "changeover_planned_downtime_seconds": changeover_planned_seconds,
            "first_board_planned_downtime_seconds": first_board_planned_seconds,
            "setup_planned_downtime_seconds": setup_planned_seconds,
            "setup_elapsed_seconds": setup_elapsed_seconds,
            "setup_deducted_from_running_seconds": setup_deducted_from_running_seconds,
            "combined_running_loss_seconds": combined_running_loss_seconds,
            "planned_downtime_total_minutes": planned_downtime_seconds / 60.0,
            "planned_downtime_seconds": planned_downtime_seconds,
            "ideal_uptime_seconds": ideal_uptime_seconds,
            "planned_production_seconds": ideal_uptime_seconds,
            "full_net_run_uncapped_seconds": full_net_run_uncapped_seconds,
            "performance_actual_length_seconds": max(0.0, full_net_run_uncapped_seconds),
            "actual_length_uncapped_seconds": actual_length_uncapped_seconds,
            "actual_length_before_cross_period_balance_seconds": actual_length_uncapped_seconds,
            "actual_length_seconds": max(0.0, actual_length_uncapped_seconds),
            "cross_period_balance_adjustment_seconds": 0.0,
            "downtime_seconds": downtime_seconds,
            "downtime_deducted_seconds": downtime_deducted_seconds,
            "downtime_intervals": accounted_downtime_intervals,
            "setup_excess_seconds": setup_excess_seconds,
            "operating_seconds": operating_seconds,
            "availability": availability,
        })
        all_downtime_intervals.extend(accounted_downtime_intervals)
        total_runtime += runtime_seconds
        total_planned_downtime += planned_downtime_seconds
        total_planned_production += planned_production_seconds
        total_actual_admin_deduction += actual_admin_downtime_deducted_seconds
        total_first_period_setup_offset += first_period_setup_offset_seconds
        total_scheduled_elapsed += allowance_elapsed_seconds
        total_downtime += downtime_seconds
        total_downtime_deducted += downtime_deducted_seconds
        total_unscheduled_extension += unscheduled_extension_seconds
        total_performance_net_run += full_net_run_uncapped_seconds
        total_operating += actual_length_uncapped_seconds

    # Apply zero-floor only after all periods have been added so a negative
    # first-period carry-forward reduces later periods. Starting v170, the 100%
    # upper cap is removed so genuine early starts (before 08:00, before 08:50
    # with thawing, or faster-than-expected changeovers) can report >100%
    # Availability and OEE. Starting v176, unscheduled catch-up extension past
    # the qty-capped scheduled end is excluded/deducted from Availability while
    # retained in Performance run time.
    total_actual_length_uncapped = total_operating
    total_operating = max(0.0, total_actual_length_uncapped)
    total_performance_operating = max(0.0, total_performance_net_run)
    # Allocate the cross-period-balanced actual length across positive period
    # contributions for readable period rows. The plan/shift total above is
    # authoritative and exactly equals the sum of the adjusted contributions.
    positive_period_raw_total = sum(
        max(0.0, float(row.get("actual_length_uncapped_seconds") or 0.0))
        for row in rows
    )
    allocation_scale = (
        min(1.0, total_operating / positive_period_raw_total)
        if positive_period_raw_total > 0 else 0.0
    )
    positive_perf_raw_total = sum(
        max(0.0, float(row.get("full_net_run_uncapped_seconds") or 0.0))
        for row in rows
    )
    perf_allocation_scale = (
        min(1.0, total_performance_operating / positive_perf_raw_total)
        if positive_perf_raw_total > 0 else 0.0
    )
    for row in rows:
        raw_period = float(row.get("actual_length_uncapped_seconds") or 0.0)
        allocated_period = max(0.0, raw_period) * allocation_scale
        row["actual_length_seconds"] = allocated_period
        row["operating_seconds"] = allocated_period
        row["cross_period_balance_adjustment_seconds"] = (
            allocated_period - max(0.0, raw_period)
        )
        raw_perf_period = float(row.get("full_net_run_uncapped_seconds") or 0.0)
        row["performance_actual_length_seconds"] = max(0.0, raw_perf_period) * perf_allocation_scale
        ideal_period = max(0.0, float(row.get("ideal_uptime_seconds") or 0.0))
        row["availability"] = (
            allocated_period / ideal_period * 100.0 if ideal_period > 0 else None
        )

    overall_availability = (
        total_operating / total_planned_production * 100.0
        if total_planned_production > 0 else None
    )
    return {
        "availability": overall_availability,
        "runtime_seconds": total_runtime,
        "planned_downtime_seconds": total_planned_downtime,
        "planned_seconds": total_planned_production,
        "ideal_uptime_seconds": total_planned_production,
        "scheduled_elapsed_seconds": total_scheduled_elapsed,
        "actual_admin_downtime_deducted_seconds": total_actual_admin_deduction,
        "first_period_setup_offset_seconds": total_first_period_setup_offset,
        "unscheduled_extension_seconds": total_unscheduled_extension,
        "performance_operating_seconds": total_performance_operating,
        "downtime_seconds": total_downtime,
        "downtime_deducted_seconds": total_downtime_deducted,
        "operating_seconds": total_operating,
        "actual_length_seconds": total_operating,
        "actual_length_uncapped_seconds": total_actual_length_uncapped,
        "downtime_intervals": _merge_intervals(all_downtime_intervals),
        "periods": rows,
    }

def _plan_availability_anchor(line_id, plan):
    """Resolve the plan's Availability period-1 anchor, including setup."""
    if not plan:
        return None
    candidates = [
        plan.get("started_at"),
        plan.get("first_board_5_started_at"),
    ]
    if plan.get("id"):
        try:
            incoming = db.changeover_for_plan(plan["id"])
        except Exception:
            incoming = None
        if incoming:
            candidates.append(incoming.get("stopped_at"))
    candidates = [value for value in candidates if value is not None]
    return min(candidates) if candidates else None


def oee_components(line_id, start_at, end_at, actual=None, defect_qty=None,
                   actual_start_at=None, model_id=None, plan_id=None,
                   performance_start_at=None, performance_cycle_time_seconds=None,
                   performance_pieces_per_count=1, availability_anchor_at=None,
                   performance_range_start_at=None):
    """Return Availability, Performance, Quality and OEE for a period.

    Plan-based Performance is eligible actual PCS divided by ideal output.
    Ideal output is calculated from planned operation time, using the per-model
    Admin planned-downtime profile and the plan's saved ideal cycle / PCS-count
    multiplier. For the first model's first 07:00–09:00 period, subtract the
    standard-setup + First Board allowances from the Admin entry and accrue
    the remainder over the remaining 60-minute processing window. Later periods
    use their full 120-minute basis, and the final period uses 160 minutes.
    Thawing remains additive when enabled. For a later model, Changeover Stop
    + matrix allowance + First Board allowance
    determine the expected production start and the fixed bucket receiving
    profile period 1. The Admin input is reduced by standard setup + First Board
    allowance, then prorated over the remaining portion of that full bucket.
    Actual Performance counts exclude First Board samples, setup, paused/stopped,
    and Andon intervals.
    """
    empty = {"availability": None, "performance": None, "quality": None, "oee": None,
             "planned_seconds": 0.0, "ideal_uptime_seconds": 0.0,
             "actual_length_seconds": 0.0, "downtime_seconds": 0.0,
             "downtime_deducted_seconds": 0.0,
             "operating_seconds": 0.0, "availability_runtime_seconds": 0.0,
             "planned_downtime_seconds": 0.0, "availability_periods": [],
             "performance_operating_seconds": 0.0,
             "performance_planned_operation_seconds": 0.0,
             "actual": 0, "performance_actual": 0, "defects": 0, "good": 0, "target": 0.0}
    if end_at <= start_at:
        return empty

    status_log = db.get_status_log(line_id, end_at)
    events_for_period = _list_line_downtime_events_overlapping(line_id, start_at, end_at, limit=5000)
    availability_plan = None
    availability_period_specs = None
    availability_setup_intervals = []
    if plan_id is not None:
        try:
            availability_plan = db.get_plan(plan_id)
        except Exception:
            availability_plan = None
        if availability_plan:
            availability_period_specs = _availability_period_specs_for_plan(
                line_id, availability_plan, for_availability=True
            )
            if availability_anchor_at is None:
                availability_anchor_at = _plan_availability_anchor(line_id, availability_plan)
            incoming_changeover = None
            try:
                incoming_changeover = db.changeover_for_plan(availability_plan.get("id"))
            except Exception:
                incoming_changeover = None
            availability_setup_intervals = _plan_availability_setup_intervals(
                availability_plan, incoming_changeover=incoming_changeover, end_at=end_at
            )
    availability_anchor_at = availability_anchor_at or start_at
    availability_result = _availability_period_calculation(
        line_id, model_id, availability_anchor_at, start_at, end_at,
        status_log=status_log, events=events_for_period,
        period_specs=availability_period_specs,
        setup_planned_intervals=availability_setup_intervals,
    )
    planned_seconds = availability_result["planned_seconds"]
    downtime_seconds = availability_result["downtime_seconds"]
    availability_operating_seconds = availability_result["operating_seconds"]

    # Plan/quality actual can include First Board samples from before Start
    # Production. Preserve that total for plan quantity and Quality reporting.
    quality_start = actual_start_at or start_at
    quality_actual = int(db.actual_for_range(line_id, quality_start, end_at) or 0) if actual is None else int(actual or 0)

    if defect_qty is None:
        if plan_id is not None:
            defect_qty = int(db.defect_qty_for_plan_and_model(plan_id, model_id) or 0)
        elif model_id is not None:
            defect_qty = int(db.defect_qty_for_line_model_periods(line_id, model_id, [(quality_start, end_at)]) or 0)
        else:
            defect_qty = 0
    else:
        defect_qty = int(defect_qty or 0)
    defects = max(0, min(defect_qty, quality_actual))
    good = max(0, quality_actual - defects)

    # Performance uses only output counted from the formal production start.
    # Setup/First Board counts remain in quality_actual but cannot inflate rate.
    perf_start = max(start_at, performance_start_at or start_at)
    # Counter rebaseline timestamps do not remove already-recorded output or
    # elapsed production time from this explicit performance interval.
    effective_perf_start = perf_start
    operating_segments = _operating_segments_from_logs(
        status_log, events_for_period, effective_perf_start, end_at
    ) if end_at > effective_perf_start else []
    if availability_plan:
        incoming_for_performance = None
        try:
            incoming_for_performance = db.changeover_for_plan(availability_plan.get("id"))
        except Exception:
            incoming_for_performance = None
        if incoming_for_performance and incoming_for_performance.get("stopped_at"):
            count_setup_intervals = _plan_availability_setup_intervals(
                availability_plan, incoming_changeover=incoming_for_performance,
                end_at=end_at,
            )
            operating_segments = _subtract_intervals(
                operating_segments,
                [
                    (item.get("actual_start") or item.get("start"),
                     item.get("actual_end") or item.get("end"))
                    for item in count_setup_intervals
                    if (item.get("actual_start") or item.get("start"))
                    and (item.get("actual_end") or item.get("end"))
                ],
            )
    performance_operating_seconds = _union_seconds(operating_segments)
    performance_actual = _actual_for_operating_segments(line_id, operating_segments) if end_at > perf_start else 0
    performance_periods = []
    performance_elapsed_seconds = performance_operating_seconds
    performance_planned_downtime_seconds = 0.0

    if availability_plan and performance_cycle_time_seconds is not None:
        # v173/v176: Performance Ideal Output uses full net active running time
        # (including any unscheduled catch-up extension so machine speed is accurate),
        # while Availability deducts unscheduled extension beyond the qty-capped end.
        performance_actual = quality_actual
        perf_run_total = (
            availability_result.get("performance_operating_seconds")
            if availability_result.get("performance_operating_seconds") is not None
            else availability_operating_seconds
        )
        performance_operating_seconds = max(0.0, float(perf_run_total or 0.0))
        performance_elapsed_seconds = max(0.0, float(availability_result.get("scheduled_elapsed_seconds") or 0.0))
        performance_planned_downtime_seconds = max(0.0, float(availability_result.get("planned_downtime_seconds") or 0.0))
        performance_periods = [
            {
                **row,
                "planned_operation_seconds": max(
                    0.0,
                    float(
                        row.get("performance_actual_length_seconds")
                        if row.get("performance_actual_length_seconds") is not None
                        else row.get("actual_length_seconds") or 0.0
                    ),
                ),
                "planned_operation_minutes": max(
                    0.0,
                    float(
                        row.get("performance_actual_length_seconds")
                        if row.get("performance_actual_length_seconds") is not None
                        else row.get("actual_length_seconds") or 0.0
                    ),
                ) / 60.0,
                "performance_run_seconds": max(
                    0.0,
                    float(
                        row.get("performance_actual_length_seconds")
                        if row.get("performance_actual_length_seconds") is not None
                        else row.get("actual_length_seconds") or 0.0
                    ),
                ),
                "performance_run_minutes": max(
                    0.0,
                    float(
                        row.get("performance_actual_length_seconds")
                        if row.get("performance_actual_length_seconds") is not None
                        else row.get("actual_length_seconds") or 0.0
                    ),
                ) / 60.0,
            }
            for row in (availability_result.get("periods") or [])
        ]
        cycle = float(performance_cycle_time_seconds or 0)
        multiplier = max(1, int(performance_pieces_per_count or 1))
        target = (performance_operating_seconds / cycle * multiplier) if cycle > 0 else 0.0
    elif performance_cycle_time_seconds is not None:
        cycle = float(performance_cycle_time_seconds or 0)
        multiplier = max(1, int(performance_pieces_per_count or 1))
        target = (performance_operating_seconds / cycle * multiplier) if cycle > 0 else 0.0
    else:
        model_log = db.get_model_log(line_id, end_at)
        target = _target_for_operating_segments(
            model_log, operating_segments, effective_perf_start, end_at,
        )
    performance = efficiency(performance_actual, target) if target > 0 else None
    availability = availability_result["availability"]
    quality = (good / quality_actual * 100.0) if quality_actual > 0 else None
    oee = (availability * performance * quality / 10000.0
           if availability is not None and performance is not None and quality is not None else None)
    return {
        "availability": availability, "performance": performance, "quality": quality, "oee": oee,
        "planned_seconds": planned_seconds, "ideal_uptime_seconds": planned_seconds,
        "downtime_seconds": downtime_seconds,
        "downtime_deducted_seconds": availability_result["downtime_deducted_seconds"],
        "unscheduled_extension_seconds": availability_result.get("unscheduled_extension_seconds", 0.0),
        "operating_seconds": availability_operating_seconds,
        "actual_length_seconds": availability_operating_seconds,
        "availability_runtime_seconds": availability_result["runtime_seconds"],
        "planned_downtime_seconds": availability_result["planned_downtime_seconds"],
        "actual_admin_downtime_deducted_seconds": availability_result.get("actual_admin_downtime_deducted_seconds", 0.0),
        "first_period_setup_offset_seconds": availability_result.get("first_period_setup_offset_seconds", 0.0),
        "availability_periods": availability_result["periods"],
        "solder_paste_thawing_applied": any(
            bool(row.get("solder_paste_thawing_applied"))
            for row in (availability_result.get("periods") or [])
        ) or bool((availability_plan or {}).get("solder_paste_thawing_applied")),
        "downtime_union_intervals": availability_result["downtime_intervals"],
        "performance_operating_seconds": performance_operating_seconds,
        "performance_planned_operation_seconds": performance_operating_seconds,
        "performance_elapsed_seconds": performance_elapsed_seconds,
        "performance_planned_downtime_seconds": performance_planned_downtime_seconds,
        "performance_periods": performance_periods,
        "actual": quality_actual, "performance_actual": performance_actual,
        "defects": defects, "good": good, "target": target,
    }

def _model_periods_for_range(line_id, model_id, start_at, end_at):
    """Return intervals where the selected model actually ran in a range.

    Production-plan history is authoritative when available. For older records
    without plan history, fall back to the model timeline.
    """
    if not model_id or end_at <= start_at:
        return []
    periods=[]
    plans = db.list_started_plans_overlapping_range(
        line_id, start_at, end_at, include_cancelled=False
    )
    selected = [
        p for p in plans
        if int(p.get("model_id") or 0) == int(model_id) and p.get("started_at")
    ]
    for p in selected:
        period_start = p["started_at"]
        if p.get("first_board_5_started_at"):
            period_start = min(period_start, p["first_board_5_started_at"])
        incoming_changeover = db.changeover_for_plan(p["id"])
        if incoming_changeover and incoming_changeover.get("stopped_at"):
            period_start = min(period_start, incoming_changeover["stopped_at"])
        a=max(period_start, start_at)
        b=min(p.get("completed_at") or end_at, end_at)
        if b>a:
            periods.append((a,b))
    if periods:
        return sorted(periods)

    # Legacy fallback: derive model intervals from line_model_log.
    log=db.get_model_log(line_id,end_at) or []
    log=[e for e in log if e.get("set_at") < end_at]
    for i,e in enumerate(log):
        if e.get("model_id") != model_id:
            continue
        a=max(e["set_at"],start_at)
        b=end_at
        for n in log[i+1:]:
            if n.get("set_at")>a:
                b=min(b,n["set_at"]); break
        if b>a:
            periods.append((a,b))
    return sorted(periods)


def oee_components_for_periods(line_id, periods, actual=None, defect_qty=None, model_id=None):
    """Legacy fallback for model intervals that predate production-plan snapshots.

    New plan-backed records use `_oee_for_model_plan_intervals` and the Admin
    planned-operation-time Performance target. Legacy intervals lack saved
    per-plan Admin profile snapshots, so they retain the documented RUNNING-time
    target fallback rather than inventing setup or period anchors.
    """
    periods = [(a, b) for a, b in periods if a and b and b > a]
    if not periods:
        return {"availability": None, "performance": None, "quality": None, "oee": None,
                "planned_seconds": 0.0, "ideal_uptime_seconds": 0.0,
                "actual_length_seconds": 0.0, "downtime_seconds": 0.0, "downtime_deducted_seconds": 0.0,
                "operating_seconds": 0.0,
                "availability_runtime_seconds": 0.0, "planned_downtime_seconds": 0.0,
                "availability_periods": [],
                "performance_operating_seconds": 0.0, "actual": 0, "performance_actual": 0,
                "defects": 0, "good": 0, "target": 0.0}

    planned_seconds = 0.0
    downtime_intervals = []
    availability_runtime_seconds = 0.0
    planned_downtime_seconds = 0.0
    availability_operating_total = 0.0
    availability_downtime_deducted_total = 0.0
    availability_period_rows = []
    total_target = 0.0
    total_actual = 0
    total_performance_actual = 0
    total_defects = 0
    total_performance_seconds = 0.0
    model = db.get_model(model_id) if model_id is not None else None
    cycle = float(model.get("ideal_cycle_time_seconds") or 0) if model else 0.0
    multiplier = max(1, int(model.get("pieces_per_count") or 1)) if model else 1

    for a, b in periods:
        events = _list_line_downtime_events_overlapping(line_id, a, b, limit=5000)
        status_log = db.get_status_log(line_id, b)
        availability_result = _availability_period_calculation(
            line_id, model_id, a, a, b, status_log=status_log, events=events,
        )
        planned_seconds += availability_result["planned_seconds"]
        availability_runtime_seconds += availability_result["runtime_seconds"]
        planned_downtime_seconds += availability_result["planned_downtime_seconds"]
        availability_operating_total += availability_result["operating_seconds"]
        availability_downtime_deducted_total += availability_result["downtime_deducted_seconds"]
        availability_period_rows.extend(availability_result["periods"])
        downtime_intervals.extend(availability_result["downtime_intervals"])

        # A counter reset is a hardware baseline event, not a break in the
        # historical production period.
        effective_start = a
        operating_segments = _operating_segments_from_logs(status_log, events, effective_start, b)
        operating_seconds = _union_seconds(operating_segments)
        total_performance_seconds += operating_seconds
        total_performance_actual += _actual_for_operating_segments(line_id, operating_segments)
        total_actual += int(db.actual_for_range(line_id, a, b) or 0)
        if cycle > 0:
            total_target += operating_seconds / cycle * multiplier
        else:
            model_log = db.get_model_log(line_id, b)
            total_target += _target_for_operating_segments(model_log, operating_segments, effective_start, b)
        if model_id is not None:
            total_defects += int(db.defect_qty_for_line_model_periods(line_id, model_id, [(a, b)]) or 0)

    if actual is not None:
        total_actual = int(actual or 0)
    if defect_qty is not None:
        total_defects = int(defect_qty or 0)
    downtime_seconds = _union_seconds(downtime_intervals)
    availability_operating_seconds = availability_operating_total
    defects = max(0, min(total_defects, total_actual))
    good = max(0, total_actual - defects)
    availability = availability_operating_seconds / planned_seconds * 100.0 if planned_seconds > 0 else None
    performance = efficiency(total_performance_actual, total_target) if total_target > 0 else None
    quality = good / total_actual * 100.0 if total_actual > 0 else None
    oee = availability * performance * quality / 10000.0 if availability is not None and performance is not None and quality is not None else None
    return {"availability": availability, "performance": performance, "quality": quality, "oee": oee,
            "planned_seconds": planned_seconds, "ideal_uptime_seconds": planned_seconds,
            "downtime_seconds": downtime_seconds,
            "downtime_deducted_seconds": availability_downtime_deducted_total,
            "operating_seconds": availability_operating_seconds,
            "actual_length_seconds": availability_operating_seconds,
            "availability_runtime_seconds": availability_runtime_seconds,
            "planned_downtime_seconds": planned_downtime_seconds,
            "availability_periods": availability_period_rows,
            "performance_operating_seconds": total_performance_seconds,
            "performance_planned_operation_seconds": total_performance_seconds,
            "actual": total_actual, "performance_actual": total_performance_actual,
            "defects": defects, "good": good, "target": total_target}

def oee_history_running_models(line_id, start_at, end_at):
    """Return models with production plans that actually overlapped the selected day.

    Selection uses started_at/completed_at overlap, independent of created_at.
    This includes plans prepared in advance on an earlier date, which the
    shift-created-at lookup incorrectly omitted from historical model filters.
    """
    if not line_id or end_at <= start_at:
        return []
    plans = db.list_started_plans_overlapping_range(
        line_id, start_at, end_at, include_cancelled=False
    )
    grouped = {}
    for plan in plans:
        production_start = plan.get("started_at")
        if not production_start:
            continue
        production_end = plan.get("completed_at") or end_at
        if production_start >= end_at or production_end <= start_at:
            continue
        model_id = int(plan.get("model_id") or 0)
        if not model_id:
            continue
        entry = grouped.setdefault(model_id, {
            "model_id": model_id,
            "model_name": plan.get("model_name") or f"Model {model_id}",
            "plans": [],
            "legacy_intervals": [],
        })
        entry["plans"].append(plan)

    # Older production days may have valid line-model timeline and count data
    # but no production_plans.started_at record. Keep those models selectable
    # so the existing legacy OEE-history fallback can still show their results.
    model_log = db.get_model_log(line_id, end_at) or []
    model_log = sorted(model_log, key=lambda row: row.get("set_at") or start_at)
    for index, entry_log in enumerate(model_log):
        set_at = entry_log.get("set_at")
        if not set_at or set_at >= end_at:
            continue
        next_set_at = next((
            row.get("set_at") for row in model_log[index + 1:]
            if row.get("set_at") and row.get("set_at") > set_at
        ), end_at)
        interval_start = max(set_at, start_at)
        interval_end = min(next_set_at, end_at)
        if interval_end <= interval_start:
            continue
        model_id = int(entry_log.get("model_id") or 0)
        if not model_id or model_id in grouped:
            # Plan snapshots are authoritative when a plan exists for the model.
            continue
        legacy_entry = grouped.setdefault(model_id, {
            "model_id": model_id,
            "model_name": entry_log.get("model_name") or f"Model {model_id}",
            "plans": [],
            "legacy_intervals": [],
        })
        legacy_entry["legacy_intervals"].append({
            "start_at": interval_start,
            "end_at": interval_end,
        })

    return sorted(grouped.values(), key=lambda x: str(x["model_name"]).casefold())


def _model_plan_intervals_for_range(line_id, model_id, start_at, end_at, plans=None):
    """Return plan-aware availability, production and count intervals for history.

    ``plans`` may be supplied by a shift-wide caller so all model buckets use
    the same single, complete set of plans when resolving their period anchors.
    """
    if not model_id or end_at <= start_at:
        return []
    if plans is None:
        plans = db.list_started_plans_overlapping_range(
            line_id, start_at, end_at, include_cancelled=False
        )
    intervals = []
    for plan in plans:
        if int(plan.get("model_id") or 0) != int(model_id) or not plan.get("started_at"):
            continue
        production_start = plan["started_at"]
        production_end = min(plan.get("completed_at") or end_at, end_at)
        if production_start >= end_at or production_end <= start_at:
            continue
        availability_start = production_start
        if plan.get("first_board_5_started_at"):
            availability_start = min(availability_start, plan["first_board_5_started_at"])
        incoming = db.changeover_for_plan(plan.get("id")) if plan.get("id") else None
        if incoming and incoming.get("stopped_at"):
            availability_start = min(availability_start, incoming["stopped_at"])
        availability_period_anchor = availability_start
        # Availability and Performance now share the same Changeover Stop
        # anchor for a later model's first period. Both use identical six-slot
        # boundaries and setup-aware planned-downtime accrual.
        performance_period_specs = _availability_period_specs_for_plan(
            line_id, plan, all_plans=plans, for_availability=True
        )
        availability_period_specs = _availability_period_specs_for_plan(
            line_id, plan, all_plans=plans, for_availability=True
        )
        availability_setup_intervals = _plan_availability_setup_intervals(
            plan, incoming_changeover=incoming, end_at=production_end
        )
        intervals.append({
            "availability_start": max(availability_start, start_at),
            "availability_period_anchor": availability_period_anchor,
            "availability_period_specs": availability_period_specs,
            "performance_period_specs": performance_period_specs,
            "availability_setup_intervals": availability_setup_intervals,
            "performance_plan": plan,
            "performance_range_start_at": start_at,
            "production_start": max(production_start, start_at),
            "count_start": max(plan_count_start_at(plan) or production_start, start_at),
            "end": production_end,
            "cycle": float(plan.get("ideal_cycle_time_seconds") or 0),
            "pieces_per_count": max(1, int(plan.get("pieces_per_count") or 1)),
            # Traceability metadata does not change any calculation below.
            "plan_id": plan.get("id"),
            "seq": plan.get("seq"),
            "model_name": plan.get("model_name"),
            "plan_status": plan.get("status"),
            "planned_qty": int(plan.get("planned_qty") or 0),
            "plan_started_at": plan.get("started_at"),
            "plan_completed_at": plan.get("completed_at"),
            "first_board_started_at": plan.get("first_board_5_started_at"),
            "first_board_confirmed_at": plan.get("first_board_5_confirmed_at"),
            "first_board_duration_seconds": plan.get("first_board_5_duration_seconds"),
            "first_board_result": plan.get("first_board_5_result"),
            "first_board_remarks": plan.get("first_board_5_remarks"),
            "incoming_changeover": incoming,
        })
    return [x for x in intervals if x["end"] > x["availability_start"]]



def _oee_for_model_plan_intervals(line_id, model_id, intervals, include_details=False):
    """Historical OEE using the same plan-based calculations and audit trail.

    Availability uses actual length of run divided by ideal uptime. Performance is
    total eligible actual PCS divided by the summed ideal PCS output generated
    from each plan's planned operation time, ideal cycle time, and PCS/count
    multiplier. Quality remains good PCS divided by total actual PCS.
    """
    if not intervals:
        empty = {"availability": None, "performance": None, "quality": None, "oee": None,
                 "planned_seconds": 0.0, "ideal_uptime_seconds": 0.0,
                 "downtime_seconds": 0.0, "operating_seconds": 0.0, "actual_length_seconds": 0.0,
                 "performance_operating_seconds": 0.0, "performance_planned_operation_seconds": 0.0,
                 "actual": 0, "performance_actual": 0,
                 "defects": 0, "good": 0, "target": 0.0}
        if include_details:
            empty["plan_breakdowns"] = []
        return empty

    planned_seconds = 0.0
    availability_runtime_seconds = 0.0
    planned_downtime_seconds = 0.0
    downtime_seconds = 0.0
    downtime_deducted_seconds = 0.0
    unscheduled_extension_seconds = 0.0
    operating_seconds_total = 0.0
    availability_period_rows = []
    availability_downtime = []
    performance_seconds = 0.0
    performance_elapsed_seconds = 0.0
    performance_planned_downtime_seconds = 0.0
    performance_period_rows = []
    performance_actual = 0
    quality_actual = 0
    defects = 0
    target = 0.0
    plan_breakdowns = []

    for item in intervals:
        a, b = item["availability_start"], item["end"]
        events = _list_line_downtime_events_overlapping(line_id, a, b, limit=5000)
        status_log = db.get_status_log(line_id, b)
        running_for_availability = (running_segments(status_log, a, b)
                                    if status_log else [(a, b)])
        availability_result = _availability_period_calculation(
            line_id, model_id,
            item.get("availability_period_anchor") or a,
            a, b, status_log=status_log, events=events,
            period_specs=item.get("availability_period_specs"),
            setup_planned_intervals=item.get("availability_setup_intervals"),
        )
        running_seconds = availability_result["runtime_seconds"]
        item_planned_seconds = availability_result["planned_seconds"]
        item_planned_downtime_seconds = availability_result["planned_downtime_seconds"]
        item_downtime_seconds = availability_result["downtime_seconds"]
        item_downtime_deducted_seconds = availability_result["downtime_deducted_seconds"]
        item_unscheduled_extension_seconds = float(availability_result.get("unscheduled_extension_seconds") or 0.0)
        item_operating_seconds = availability_result["operating_seconds"]
        item_performance_operating_seconds = (
            availability_result.get("performance_operating_seconds")
            if availability_result.get("performance_operating_seconds") is not None
            else item_operating_seconds
        )
        setup_downtime_seconds = sum(
            float(period_row.get("setup_excess_seconds") or 0.0)
            for period_row in availability_result.get("periods") or []
        )
        planned_seconds += item_planned_seconds
        availability_runtime_seconds += running_seconds
        planned_downtime_seconds += item_planned_downtime_seconds
        downtime_seconds += item_downtime_seconds
        downtime_deducted_seconds += item_downtime_deducted_seconds
        unscheduled_extension_seconds += item_unscheduled_extension_seconds
        operating_seconds_total += item_operating_seconds
        availability_period_rows.extend([
            {**period_row, "plan_id": item.get("plan_id"),
             "plan_seq": item.get("seq"), "model_name": item.get("model_name") or ""}
            for period_row in availability_result["periods"]
        ])

        event_rows = []
        item_downtime_intervals = []
        for event in events:
            clipped = _clip_interval(event.get("reported_at"), event.get("stop_at") or b,
                                     a, b) if event.get("reported_at") else None
            if not clipped:
                continue
            item_downtime_intervals.append(clipped)
            event_source_label = (
                event.get("auto_source")
                or ("Manual Downtime Report" if str(event.get("source_type") or "").lower() == "manual" else "Manual Andon")
            )
            event_rows.append({
                "Event ID": event.get("id"),
                "Downtime Details": event.get("downtime_details") or event.get("details") or "",
                "Start": clipped[0],
                "End": clipped[1],
                "Duration (sec)": round((clipped[1] - clipped[0]).total_seconds(), 3),
                "System Generated": bool(event.get("system_generated")),
                "Source": event_source_label,
                "Machine": event.get("machine_name") or "",
                "PIC": event.get("technician_name") or event.get("reported_by_name") or "",
            })
        availability_downtime.extend(availability_result.get("downtime_intervals") or [])

        pstart = item["production_start"]
        perf_events = _list_line_downtime_events_overlapping(line_id, pstart, b, limit=5000) if b > pstart else []
        reset_log = db.get_reset_log(line_id, b)
        reset_at = _last_reset_at_or_before(reset_log, b)
        # Reset metadata is audited below, but must not truncate historical
        # production time or discard recorded PCS before a later rebaseline.
        effective_pstart = pstart
        pre_downtime_running = (running_segments(status_log, effective_pstart, b)
                                if status_log else ([(effective_pstart, b)] if b > effective_pstart else []))
        run_segments = _operating_segments_from_logs(status_log, perf_events, effective_pstart, b)
        if item.get("incoming_changeover") and item["incoming_changeover"].get("stopped_at"):
            count_setup_intervals = _plan_availability_setup_intervals(
                item.get("performance_plan"),
                incoming_changeover=item.get("incoming_changeover"), end_at=b,
            )
            run_segments = _subtract_intervals(
                run_segments,
                [
                    (setup_item.get("actual_start") or setup_item.get("start"),
                     setup_item.get("actual_end") or setup_item.get("end"))
                    for setup_item in count_setup_intervals
                    if (setup_item.get("actual_start") or setup_item.get("start"))
                    and (setup_item.get("actual_end") or setup_item.get("end"))
                ],
            )
        cstart = item["count_start"]
        plan_quality_actual = int(db.actual_for_range(line_id, cstart, b) or 0)
        plan_performance_actual = (
            plan_quality_actual
            if item.get("performance_plan")
            else _actual_for_operating_segments(line_id, run_segments)
        )
        if item.get("performance_plan"):
            # v173/v176: Performance Ideal Output uses full net active run time
            # (including any catch-up extension) across Shift OEE and History.
            run_seconds = max(0.0, float(item_performance_operating_seconds or 0.0))
            performance_budget = {
                "run_seconds": run_seconds,
                "elapsed_seconds": float(availability_result.get("scheduled_elapsed_seconds") or 0.0),
                "planned_downtime_seconds": float(item_planned_downtime_seconds or 0.0),
                "actual_operating_seconds": run_seconds,
                "periods": [
                    {
                        **period_row,
                        "planned_operation_seconds": max(
                            0.0,
                            float(
                                period_row.get("performance_actual_length_seconds")
                                if period_row.get("performance_actual_length_seconds") is not None
                                else period_row.get("actual_length_seconds") or 0.0
                            ),
                        ),
                        "planned_operation_minutes": max(
                            0.0,
                            float(
                                period_row.get("performance_actual_length_seconds")
                                if period_row.get("performance_actual_length_seconds") is not None
                                else period_row.get("actual_length_seconds") or 0.0
                            ),
                        ) / 60.0,
                        "performance_run_seconds": max(
                            0.0,
                            float(
                                period_row.get("performance_actual_length_seconds")
                                if period_row.get("performance_actual_length_seconds") is not None
                                else period_row.get("actual_length_seconds") or 0.0
                            ),
                        ),
                        "performance_run_minutes": max(
                            0.0,
                            float(
                                period_row.get("performance_actual_length_seconds")
                                if period_row.get("performance_actual_length_seconds") is not None
                                else period_row.get("actual_length_seconds") or 0.0
                            ),
                        ) / 60.0,
                    }
                    for period_row in (availability_result.get("periods") or [])
                ],
            }
        else:
            performance_budget = {
                "run_seconds": _union_seconds(run_segments),
                "elapsed_seconds": _union_seconds(run_segments),
                "planned_downtime_seconds": 0.0,
                "actual_operating_seconds": _union_seconds(run_segments),
                "periods": [],
            }
            run_seconds = float(performance_budget.get("run_seconds") or 0.0)
        plan_target = (run_seconds / item["cycle"] * item["pieces_per_count"]
                       if item["cycle"] > 0 else 0.0)
        performance_seconds += run_seconds
        performance_elapsed_seconds += float(performance_budget.get("elapsed_seconds") or 0.0)
        performance_planned_downtime_seconds += float(performance_budget.get("planned_downtime_seconds") or 0.0)
        performance_period_rows.extend([
            {**period_row,
             "planned_operation_seconds": float(period_row.get("planned_operation_seconds") or period_row.get("performance_run_seconds") or 0.0),
             "ideal_output_target": (
                 float(period_row.get("planned_operation_seconds") or period_row.get("performance_run_seconds") or 0.0)
                 / item["cycle"] * item["pieces_per_count"] if item["cycle"] > 0 else 0.0
             ),
             "plan_id": item.get("plan_id"),
             "plan_seq": item.get("seq"), "model_name": item.get("model_name") or ""}
            for period_row in (performance_budget.get("periods") or [])
        ])
        performance_actual += plan_performance_actual
        target += plan_target

        plan_defects = int(db.defect_qty_for_line_model_periods(line_id, model_id, [(cstart, b)]) or 0)
        defect_records = (db.list_defect_logs_for_line_model_periods(line_id, model_id, [(cstart, b)])
                          if include_details else [])
        quality_actual += plan_quality_actual
        defects += plan_defects

        if include_details:
            count_records = db.get_counts_since(line_id, cstart, b) if b > cstart else []
            net_run_merged = _merge_intervals(run_segments)
            is_plan_backed_perf = bool(item.get("performance_plan"))
            count_audit = []
            reset_excluded_quantity = 0
            for count_row in count_records:
                counted_at = count_row.get("counted_at")
                performance_included = (
                    True if is_plan_backed_perf
                    else bool(counted_at and any(x <= counted_at < y for x, y in net_run_merged))
                )
                would_be_removed_by_old_reset_cutoff = bool(reset_at and counted_at and counted_at < reset_at)
                if would_be_removed_by_old_reset_cutoff:
                    reset_excluded_quantity += int(count_row.get("qty") or 0)
                count_audit.append({
                    "Counted At": counted_at,
                    "Quantity (PCS)": int(count_row.get("qty") or 0),
                    "Included in Performance": "Yes" if performance_included else "No",
                    "Included in Quality / Plan Total": "Yes",
                    "Before latest reset": "Yes" if would_be_removed_by_old_reset_cutoff else "No",
                    "Reason": (
                        "Included in Plan Actual, Performance, and Quality totals"
                        if is_plan_backed_perf
                        else (
                            "Inside RUNNING time after Andon downtime exclusions"
                            if performance_included
                            else "Outside net RUNNING production intervals; retained in total/Quality"
                        )
                    ),
                })

            incoming = item.get("incoming_changeover") or {}
            changeover_allowance = None
            if incoming.get("id"):
                try:
                    changeover_allowance = db.get_changeover_allowed_minutes(incoming["id"])
                except Exception:
                    changeover_allowance = None
            first_board_allowance = None
            if model_id:
                try:
                    first_board_allowance = db.get_model_first_board_allowed_minutes(model_id)
                except Exception:
                    first_board_allowance = 30

            plan_breakdowns.append({
                "plan_id": item.get("plan_id"),
                "seq": item.get("seq"),
                "model_name": item.get("model_name") or "",
                "status": item.get("plan_status") or "",
                "planned_qty": item.get("planned_qty", 0),
                "production_start": pstart,
                "availability_start": a,
                "count_start": cstart,
                "completed_at": b,
                "first_board_started_at": item.get("first_board_started_at"),
                "first_board_confirmed_at": item.get("first_board_confirmed_at"),
                "first_board_duration_seconds": item.get("first_board_duration_seconds"),
                "first_board_result": item.get("first_board_result"),
                "first_board_remarks": item.get("first_board_remarks") or "",
                "first_board_planned_minutes": first_board_allowance,
                "incoming_changeover": incoming,
                "changeover_planned_minutes": changeover_allowance,
                "ideal_cycle_time_seconds": item["cycle"],
                "pieces_per_count": item["pieces_per_count"],
                "status_changes": [
                    {"Changed At": row.get("changed_at"),
                     "Status": row.get("status"),
                     "Note": row.get("note") or ""}
                    for row in status_log
                    if row.get("changed_at") is not None and a <= row.get("changed_at") < b
                ],
                "status_before_interval": next((
                    {"Changed At": row.get("changed_at"), "Status": row.get("status"),
                     "Note": row.get("note") or ""}
                    for row in reversed(status_log)
                    if row.get("changed_at") is not None and row.get("changed_at") < a
                ), None),
                "running_segments_for_availability": running_for_availability,
                "running_seconds_for_availability": running_seconds,
                "availability_runtime_seconds": running_seconds,
                "planned_downtime_seconds": item_planned_downtime_seconds,
                "availability_periods": availability_result["periods"],
                "availability_period_specs": item.get("availability_period_specs") or [],
                "availability_setup_intervals": item.get("availability_setup_intervals") or [],
                "setup_downtime_seconds": setup_downtime_seconds,
                "planned_seconds": item_planned_seconds,
                "downtime_seconds": item_downtime_seconds,
                "downtime_deducted_seconds": item_downtime_deducted_seconds,
                "operating_seconds": item_operating_seconds,
                "downtime_events": event_rows,
                "downtime_intervals": availability_result.get("downtime_intervals") or [],
                "pre_downtime_running_segments": pre_downtime_running,
                "net_operating_segments": run_segments,
                "performance_operating_seconds": run_seconds,
                "performance_planned_operation_seconds": run_seconds,
                "performance_elapsed_seconds": float(performance_budget.get("elapsed_seconds") or 0.0),
                "performance_planned_downtime_seconds": float(performance_budget.get("planned_downtime_seconds") or 0.0),
                "performance_periods": performance_budget.get("periods") or [],
                "performance_actual": plan_performance_actual,
                "performance_target": plan_target,
                "performance_actual_operating_seconds": float(performance_budget.get("actual_operating_seconds") or 0.0),
                "reset_at": reset_at,
                "reset_excluded_quantity_old_logic": reset_excluded_quantity if include_details else 0,
                "count_record_quantity": sum(int(row.get("qty") or 0) for row in count_records) if include_details else plan_quality_actual,
                "count_reset_events": [r for r in reset_log if cstart <= r < b] if include_details else [],
                "quality_actual": plan_quality_actual,
                "defects": plan_defects,
                "defect_records": defect_records,
                "good": max(0, plan_quality_actual - max(0, min(plan_defects, plan_quality_actual))),
                "count_records": count_audit,
            })

    # Availability is weighted by ideal uptime across all periods,
    # not averaged as an unweighted mean of period percentages.
    # Period-level Andon downtime totals are already overlap-merged. Keep the
    # sum used by the formula; expose a separately merged interval list below.
    operating_seconds = operating_seconds_total
    defects = max(0, min(defects, quality_actual))
    good = max(0, quality_actual - defects)
    availability = operating_seconds / planned_seconds * 100.0 if planned_seconds > 0 else None
    performance = efficiency(performance_actual, target) if target > 0 else None
    quality = good / quality_actual * 100.0 if quality_actual > 0 else None
    oee = availability * performance * quality / 10000.0 if availability is not None and performance is not None and quality is not None else None
    result = {"availability": availability, "performance": performance, "quality": quality, "oee": oee,
              "planned_seconds": planned_seconds, "ideal_uptime_seconds": planned_seconds,
              "downtime_seconds": downtime_seconds,
              "downtime_deducted_seconds": downtime_deducted_seconds,
              "unscheduled_extension_seconds": unscheduled_extension_seconds,
              "operating_seconds": operating_seconds,
              "actual_length_seconds": operating_seconds,
              "availability_runtime_seconds": availability_runtime_seconds,
              "planned_downtime_seconds": planned_downtime_seconds,
              "availability_periods": availability_period_rows,
              "performance_operating_seconds": performance_seconds,
              "performance_planned_operation_seconds": performance_seconds,
              "performance_elapsed_seconds": performance_elapsed_seconds,
              "performance_planned_downtime_seconds": performance_planned_downtime_seconds,
              "performance_periods": performance_period_rows,
              "actual": quality_actual, "performance_actual": performance_actual,
              "defects": defects, "good": good, "target": target}
    if include_details:
        result["downtime_union_intervals"] = _merge_intervals(availability_downtime)
        result["plan_breakdowns"] = plan_breakdowns
    return result


def oee_calculation_breakdown(line_id, start_at, end_at, model_id):
    """Return the exact History OEE result plus the inputs and intervals behind it."""
    intervals = _model_plan_intervals_for_range(line_id, model_id, start_at, end_at)
    if intervals:
        result = _oee_for_model_plan_intervals(line_id, model_id, intervals, include_details=True)
        result["calculation_source"] = "Production plan intervals"
        return result

    # Legacy fallback: preserve the existing result and clearly report that
    # there is no plan-level audit trail for this selected model/day.
    summary = oee_history_row(line_id, start_at, end_at, model_id=model_id)
    legacy_periods = _model_periods_for_range(line_id, model_id, start_at, end_at)
    model = db.get_model(model_id) or {}
    summary["calculation_source"] = "Legacy model-log intervals"
    summary["plan_breakdowns"] = []
    summary["legacy_model_intervals"] = [{
        "start_at": a,
        "end_at": b,
        "duration_seconds": (b - a).total_seconds(),
    } for a, b in legacy_periods]
    summary["legacy_ideal_cycle_time_seconds"] = float(model.get("ideal_cycle_time_seconds") or 0)
    summary["legacy_pieces_per_count"] = max(1, int(model.get("pieces_per_count") or 1))
    summary["downtime_union_intervals"] = []
    return summary


def oee_history_row(line_id, start_at, end_at, model_id=None):
    """Return historical OEE, separating setup/verification from production Performance."""
    if model_id:
        plan_intervals = _model_plan_intervals_for_range(line_id, model_id, start_at, end_at)
        if plan_intervals:
            return _oee_for_model_plan_intervals(line_id, model_id, plan_intervals)
        periods = _model_periods_for_range(line_id, model_id, start_at, end_at)
        return oee_components_for_periods(line_id, periods, model_id=model_id)
    return oee_components(line_id, start_at, end_at)

def current_oee_for_line(line, at_dt=None):
    at_dt = at_dt or datetime.now()
    plan = db.active_plan_for_shift(line["id"])
    if not plan or not plan.get("started_at"):
        return None
    end = min(at_dt, plan.get("completed_at") or at_dt)
    hour_start = at_dt.replace(minute=0, second=0, microsecond=0)
    start = max(hour_start, plan["started_at"])
    if end <= start:
        return None
    # Actual Performance counts begin at the real production/count start,
    # but the ideal target for the current hour must begin at the scheduled
    # window start. For a model changeover this is the expected production
    # start (Changeover Stop + matrix + First Board allowance), even when the
    # machine actually starts late. For the first model it remains the fixed
    # current-hour boundary so delayed first production is not hidden.
    performance_target_start = hour_start
    if plan.get("id"):
        try:
            incoming_changeover = db.changeover_for_plan(plan.get("id"))
        except Exception:
            incoming_changeover = None
        if incoming_changeover and incoming_changeover.get("stopped_at"):
            schedule = _changeover_expected_production_schedule(plan, incoming_changeover)
            if schedule and schedule.get("expected_production_start_at"):
                expected_at = schedule["expected_production_start_at"]
                performance_target_start = max(hour_start, expected_at)
    d = oee_components(
        line["id"], start, end,
        actual_start_at=plan_count_start_at(plan),
        model_id=plan.get("model_id"), plan_id=plan.get("id"),
        performance_start_at=start,
        performance_cycle_time_seconds=plan.get("ideal_cycle_time_seconds"),
        performance_pieces_per_count=plan.get("pieces_per_count") or 1,
        performance_range_start_at=performance_target_start,
    )
    d.update({"period_start": start, "period_end": end, "plan": plan})
    return d

def plan_oee(line_id, plan, at_dt=None):
    if not plan or not plan.get("started_at"):
        return None
    end = min(plan.get("completed_at") or at_dt or datetime.now(), at_dt or plan.get("completed_at") or datetime.now())
    if end <= plan["started_at"]:
        return None

    # Availability and Performance use the incoming Changeover-to-production
    # window for a later model. Allowed setup and Admin planned downtime are
    # accounted in the period budget; excess remains Andon downtime. The
    # Performance numerator still begins at formal production / count start.
    availability_start = plan["started_at"]
    if plan.get("first_board_5_started_at"):
        availability_start = min(availability_start, plan["first_board_5_started_at"])
    incoming_changeover = db.changeover_for_plan(plan["id"]) if plan.get("id") else None
    if incoming_changeover and incoming_changeover.get("stopped_at"):
        availability_start = min(availability_start, incoming_changeover["stopped_at"])
    count_start = plan_count_start_at(plan) or plan["started_at"]
    d = oee_components(
        line_id, availability_start, end,
        actual_start_at=count_start,
        model_id=plan.get("model_id"), plan_id=plan.get("id"),
        performance_start_at=plan["started_at"],
        performance_cycle_time_seconds=plan.get("ideal_cycle_time_seconds"),
        performance_pieces_per_count=plan.get("pieces_per_count") or 1,
    )
    d.update({"period_start": availability_start, "production_start": plan["started_at"],
              "period_end": end, "plan": plan})
    return d

def shift_oee_for_line(line_id, at_dt=None):
    """Return weighted OEE accumulated from the 07:00 shift start through now.

    Every started production plan that overlaps the current production shift
    is included, even when a plan was created on a previous calendar date.
    Completed plans contribute their completed interval; the active plan is
    evaluated only through ``at_dt``. Each plan keeps its own model cycle time,
    PCS multiplier, planned-downtime profile, First Board / Changeover setup
    allowances, and defect attribution.

    Aggregation is time/output weighted rather than an arithmetic average of
    plan percentages:
      Availability = total actual length of run / total ideal uptime
      Performance = total eligible PCS / total ideal target PCS
      Quality = total good PCS / total plan PCS

    The open period is naturally prorated by the plan period calculations up
    to ``at_dt``; no future part of the shift is projected or counted.
    """
    at_dt = at_dt or datetime.now()
    shift_start = db.production_shift_start(at_dt)
    if at_dt <= shift_start:
        return None

    plans = db.list_started_plans_overlapping_range(
        line_id, shift_start, at_dt, include_cancelled=False
    )
    if not plans:
        return None

    totals = {
        "planned_seconds": 0.0,
        "ideal_uptime_seconds": 0.0,
        "operating_seconds": 0.0,
        "actual_length_seconds": 0.0,
        "availability_runtime_seconds": 0.0,
        "planned_downtime_seconds": 0.0,
        "downtime_seconds": 0.0,
        "downtime_deducted_seconds": 0.0,
        "unscheduled_extension_seconds": 0.0,
        "performance_operating_seconds": 0.0,
        "performance_planned_operation_seconds": 0.0,
        "performance_elapsed_seconds": 0.0,
        "performance_planned_downtime_seconds": 0.0,
        "actual": 0,
        "performance_actual": 0,
        "target": 0.0,
        "defects": 0,
        "good": 0,
    }
    availability_periods = []
    performance_periods = []
    included_plan_ids = set()
    included_models = {}

    model_ids = sorted({
        int(row.get("model_id")) for row in plans if row.get("model_id") is not None
    })
    for model_id in model_ids:
        intervals = _model_plan_intervals_for_range(
            line_id, model_id, shift_start, at_dt, plans=plans
        )
        if not intervals:
            continue
        summary = _oee_for_model_plan_intervals(line_id, model_id, intervals)
        for key in totals:
            totals[key] += float(summary.get(key) or 0.0)
        availability_periods.extend(summary.get("availability_periods") or [])
        performance_periods.extend(summary.get("performance_periods") or [])
        for item in intervals:
            if item.get("plan_id") is not None:
                included_plan_ids.add(int(item["plan_id"]))
            included_models[model_id] = item.get("model_name") or f"Model {model_id}"

    if not included_plan_ids:
        return None

    planned_seconds = totals["planned_seconds"]
    actual = int(totals["actual"])
    performance_actual = int(totals["performance_actual"])
    target = totals["target"]
    good = int(totals["good"])
    availability = (
        totals["operating_seconds"] / planned_seconds * 100.0
        if planned_seconds > 0 else None
    )
    performance = efficiency(performance_actual, target) if target > 0 else None
    quality = good / actual * 100.0 if actual > 0 else None
    oee = (
        availability * performance * quality / 10000.0
        if availability is not None and performance is not None and quality is not None
        else None
    )

    return {
        **totals,
        "availability": availability,
        "ideal_uptime_seconds": planned_seconds,
        "actual_length_seconds": totals["operating_seconds"],
        "performance": performance,
        "quality": quality,
        "oee": oee,
        "good": good,
        "actual": actual,
        "performance_actual": performance_actual,
        "target": target,
        "shift_start": shift_start,
        "as_of": at_dt,
        "shift_elapsed_seconds": max(0.0, (at_dt - shift_start).total_seconds()),
        "plan_count": len(included_plan_ids),
        "model_count": len(included_models),
        "model_names": list(included_models.values()),
        "availability_periods": availability_periods,
        "performance_periods": performance_periods,
    }


def line_date_actuals_by_model(line, for_date, model_ids, model_cache=None):
    """Return daily actual PCS keyed by actual model ID for one line/date.

    Uses the same history attribution as line_date_snapshot, including plan
    intervals, counter resets, and First Board / First 5 count quantities.
    Raw line logs are fetched once and reused for every requested model.
    """
    line = normalized_line(line)
    model_ids = list(dict.fromkeys(int(mid) for mid in (model_ids or []) if mid is not None))
    if not model_ids:
        return {}
    _, windows = sched.windows_for_date(line, for_date)
    if not windows:
        return {mid: 0 for mid in model_ids}
    day_start, day_end = windows[0]["start"], windows[-1]["end"]
    model_log, status_log, reset_log, counts = _fetch_line_logs(line["id"], day_start, day_end)
    plans = db.list_plans_for_shift(line["id"], shift_start=day_start, include_cancelled=False)
    results = {}
    for mid in model_ids:
        selected_log, selected_counts = _history_model_logs_and_counts(
            model_log, counts, mid, day_start, day_end, line["id"], plans=plans, model_cache=model_cache
        )
        rows = line_window_rows(windows, selected_log, status_log, reset_log, selected_counts)
        results[mid] = int(sum(row["actual"] for row in rows))
    return results
