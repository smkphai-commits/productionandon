"""
sched.py — pure date/time math for the per-line hourly production windows.

Every line has its own:
  - shift_start_time  (e.g. 06:00, 07:30, 22:00 ...) — when its "hour 1" begins
  - window_minutes    (usually 60 — but a line can run 30-min buckets etc.)
  - shift_length_minutes — how many minutes the shift/board runs before it
                            resets to a fresh set of windows the next day

Because lines start at different times, "the 9am count" for one line and
another are different absolute clock windows — everything here is anchored
to *that line's* shift_start_time, not to the wall clock.

No DB or Streamlit imports here — keeps this trivially testable.
"""

from datetime import datetime, timedelta, time as dtime, date as ddate


def as_time(value):
    """Normalize a value coming back from MySQL's TIME column (pymysql hands
    back a datetime.timedelta by default) or a plain datetime.time into a
    datetime.time."""
    if isinstance(value, dtime):
        return value
    if isinstance(value, timedelta):
        total = int(value.total_seconds()) % 86400
        h, rem = divmod(total, 3600)
        m, s = divmod(rem, 60)
        return dtime(hour=h, minute=m, second=s)
    if isinstance(value, str):
        parts = [int(p) for p in value.split(":")]
        while len(parts) < 3:
            parts.append(0)
        return dtime(hour=parts[0], minute=parts[1], second=parts[2])
    raise TypeError(f"Cannot coerce {value!r} to a time")


def shift_anchor(shift_start_time, at_dt=None, for_date=None):
    """The datetime this line's shift/window-1 began.

    If `for_date` is given, anchor is pinned to that calendar date (used by
    History to look at a specific past day) regardless of `at_dt`.
    Otherwise: the most recent shift_start_time at or before `at_dt` (so if
    it's 03:00 and the shift starts at 07:00, we're still inside *yesterday's*
    shift window that hasn't reset yet).
    """
    start_t = as_time(shift_start_time)
    at_dt = at_dt or datetime.now()

    if for_date is not None:
        return datetime.combine(for_date, start_t)

    anchor_today = datetime.combine(at_dt.date(), start_t)
    if at_dt >= anchor_today:
        return anchor_today
    return anchor_today - timedelta(days=1)


def window_index(anchor, window_minutes, at_dt=None):
    at_dt = at_dt or datetime.now()
    elapsed_min = (at_dt - anchor).total_seconds() / 60.0
    if elapsed_min < 0:
        return 0
    return int(elapsed_min // window_minutes)


def window_bounds(anchor, window_minutes, idx):
    start = anchor + timedelta(minutes=window_minutes * idx)
    end = start + timedelta(minutes=window_minutes)
    return start, end


def max_windows(shift_length_minutes, window_minutes):
    if window_minutes <= 0:
        return 1
    return max(1, -(-shift_length_minutes // window_minutes))  # ceil div


def todays_windows(line, at_dt=None):
    """Windows from this line's shift anchor up through the current
    (possibly still in-progress) window, capped at shift_length_minutes.

    Returns (anchor, windows) where each window dict has:
      index, start, end (full window end), now_capped_end (end, but not
      beyond at_dt, for the still-running window)
    """
    at_dt = at_dt or datetime.now()
    anchor = shift_anchor(line["shift_start_time"], at_dt)
    window_minutes = line["window_minutes"]
    cap = max_windows(line["shift_length_minutes"], window_minutes) - 1
    cur_idx = min(window_index(anchor, window_minutes, at_dt), cap)

    windows = []
    for i in range(cur_idx + 1):
        start, end = window_bounds(anchor, window_minutes, i)
        windows.append({
            "index": i,
            "start": start,
            "end": end,
            "is_current": i == cur_idx,
            "capped_end": min(end, at_dt),
        })
    return anchor, windows


def windows_for_date(line, for_date):
    """Full set of windows for one specific past/given calendar day, capped
    at shift_length_minutes. Used by History (the whole shift is over, so
    every window's `capped_end` == `end`)."""
    anchor = shift_anchor(line["shift_start_time"], for_date=for_date)
    window_minutes = line["window_minutes"]
    n = max_windows(line["shift_length_minutes"], window_minutes)
    windows = []
    for i in range(n):
        start, end = window_bounds(anchor, window_minutes, i)
        windows.append({
            "index": i, "start": start, "end": end,
            "is_current": False, "capped_end": end,
        })
    return anchor, windows


def fmt_hms(seconds):
    seconds = max(0, int(seconds))
    m, s = divmod(seconds, 60)
    h, m = divmod(m, 60)
    if h:
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"
