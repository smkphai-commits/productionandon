"""Helpers for defect-rate reporting using model-attributed production counts."""
import db
import metrics


def daily_test_counts(area_id, lines, models, days):
    """Return {date: production test count} for models/lines selected by the UI."""
    ids = [int(m["id"]) for m in (models or []) if m and m.get("id") is not None]
    dates = list(days or [])
    result = {d: 0 for d in dates}
    if not ids or not lines or not dates:
        return result
    model_cache = {int(m["id"]): m for m in (models or []) if m and m.get("id") is not None}
    from datetime import date as _date
    for line in lines:
        line_id = int(line["id"])
        for day in dates:
            if day > _date.today():
                continue
            line_for_day = dict(line)
            activation = db.get_line_activation(line_id, day)
            if activation and activation.get("shift_start_override"):
                line_for_day["shift_start_override"] = activation["shift_start_override"]
            counts_by_model = metrics.line_date_actuals_by_model(line_for_day, day, ids, model_cache=model_cache)
            result[day] += sum(int(counts_by_model.get(mid, 0) or 0) for mid in ids)
    return result


def make_daily_rate_rows(days, defect_pivot, test_counts):
    """Build daily total defects, test-count and defect-rate records."""
    rows = []
    for day in days:
        try:
            defects = int(defect_pivot.loc[day].sum()) if day in defect_pivot.index else 0
        except Exception:
            defects = 0
        tests = int(test_counts.get(day, 0) or 0)
        rate = (defects / tests * 100.0) if tests > 0 else None
        rows.append({"Date": day, "Total Defects": defects, "Test Count": tests, "Defect Rate %": rate})
    return rows


def defect_entry_plan_options(plans, active_plan=None, gate_plan=None, pending_plan=None):
    """Return today's plans that can accept inspection defects and a default ID.

    A plan remains eligible after production is marked complete when it actually
    started during the current production shift. Pending plans are eligible only
    once their First Board / First 5 gate has started. If no plan has started yet,
    keep the existing first-pending-plan workflow available.
    """
    by_id = {}
    for plan in plans or []:
        if not plan or plan.get("id") is None:
            continue
        if str(plan.get("status") or "").lower() == "cancelled":
            continue
        started = bool(plan.get("started_at"))
        gate_started = bool(plan.get("first_board_5_started_at"))
        status = str(plan.get("status") or "").lower()
        if status == "active" or started or gate_started:
            by_id[int(plan["id"])] = plan

    # Explicit current-plan lookups may include a row not returned by the
    # shift list in older/partially migrated databases; preserve those options.
    for plan in (active_plan, gate_plan):
        if plan and plan.get("id") is not None and str(plan.get("status") or "").lower() != "cancelled":
            by_id[int(plan["id"])] = plan

    if not by_id and pending_plan and pending_plan.get("id") is not None:
        by_id[int(pending_plan["id"])] = pending_plan

    options = sorted(
        by_id.values(),
        key=lambda p: (int(p.get("seq") or 0), int(p.get("id") or 0)),
    )
    if not options:
        return [], None

    active_id = int(active_plan["id"]) if active_plan and active_plan.get("id") is not None else None
    gate_id = int(gate_plan["id"]) if gate_plan and gate_plan.get("id") is not None else None
    option_ids = {int(p["id"]) for p in options}
    if active_id in option_ids:
        default_id = active_id
    elif gate_id in option_ids:
        default_id = gate_id
    else:
        # Default to the most recently started / completed plan so inspection
        # can continue against the last model even when no plan is running.
        eligible = [p for p in options if p.get("started_at") or p.get("first_board_5_started_at")]
        if eligible:
            latest = max(
                eligible,
                key=lambda p: (p.get("started_at") or p.get("first_board_5_started_at"),
                               int(p.get("seq") or 0), int(p.get("id") or 0)),
            )
            default_id = int(latest["id"])
        else:
            default_id = int(options[0]["id"])
    return options, default_id


def defect_plan_status_label(plan):
    """Human-readable production status for defect inspection plan selector."""
    status = str((plan or {}).get("status") or "").lower()
    if status == "active":
        return "RUNNING"
    if status == "done":
        return "COMPLETED"
    if (plan or {}).get("first_board_5_result") == "ok":
        return "1ST BOARD / 1ST 5 OK — AWAITING START"
    if (plan or {}).get("first_board_5_started_at"):
        return "1ST BOARD / 1ST 5 IN PROGRESS"
    return "NOT STARTED"
