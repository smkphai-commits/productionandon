from datetime import date, timedelta, datetime
import calendar

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import auth
import branding
import db
import metrics
import sched

branding.apply()
auth.require_role("leader", "admin")
auth.sidebar_user_box()

st.title("📜 History")

locked_area_id = auth.scoped_area_id()
areas = db.list_areas()
if not areas:
    st.warning("No Areas set up yet.")
    st.stop()

visible_areas = [a for a in areas if not locked_area_id or a["id"] == locked_area_id]
if not visible_areas:
    st.error("Your account's Area no longer exists. Contact an Admin.")
    st.stop()

history_tab, breakdown_tab, defect_tab = st.tabs([
    "📈 Production / OEE History",
    "🧮 OEE Calculation Breakdown",
    "🔍 Defect Summary",
])

# ---------------------------------------------------------------------------
# OEE Calculation Breakdown — one production day, models that actually ran
# ---------------------------------------------------------------------------
with breakdown_tab:
    st.subheader("🧮 OEE Calculation Breakdown")
    st.caption(
        "Trace the exact inputs used by the Production / OEE History calculation. "
        "Use the same Area, Line and production-date filters as Production / OEE History, "
        "plus the Model selector. Models are discovered from plans whose actual production "
        "timestamps overlap the selected shift, even when the plan was created on an earlier date. "
        "If the same model ran in multiple plans, the daily result aggregates those runs and "
        "shows each plan separately below."
    )

    b1, b2, b3, b4 = st.columns([1.5, 1.5, 1.5, 2.0])
    with b1:
        if locked_area_id:
            breakdown_area = db.get_area(locked_area_id)
            st.text_input("Area", value=breakdown_area["name"], disabled=True,
                          key="oee_breakdown_area_locked")
        else:
            breakdown_area = st.selectbox(
                "Area", visible_areas, format_func=lambda a: a["name"],
                key="oee_breakdown_area",
            )

    breakdown_lines = db.list_lines(area_id=breakdown_area["id"])
    if not breakdown_lines:
        st.info(f"No Lines are configured in {breakdown_area['name']}.")
    else:
        with b2:
            breakdown_line = st.selectbox(
                "Line", breakdown_lines, format_func=lambda l: l["name"],
                key="oee_breakdown_line",
            )
        with b3:
            breakdown_day = st.date_input(
                "Production date", value=date.today() - timedelta(days=1),
                max_value=date.today(), key="oee_breakdown_day",
            )

        breakdown_activation = db.get_line_activation(breakdown_line["id"], breakdown_day)
        breakdown_line_for_day = dict(breakdown_line)
        if breakdown_activation:
            breakdown_line_for_day["shift_start_override"] = breakdown_activation["shift_start_override"]
        breakdown_anchor, breakdown_windows = sched.windows_for_date(
            breakdown_line_for_day, breakdown_day
        )
        breakdown_start = breakdown_windows[0]["start"] if breakdown_windows else breakdown_anchor
        breakdown_end = breakdown_windows[-1]["end"] if breakdown_windows else breakdown_anchor

        running_models = metrics.oee_history_running_models(
            breakdown_line["id"], breakdown_start, breakdown_end
        )

        def _breakdown_model_label(item):
            plan_count = len(item.get("plans") or [])
            if plan_count:
                return f"{item['model_name']} · {plan_count} plan run{'s' if plan_count != 1 else ''}"
            legacy_count = len(item.get("legacy_intervals") or [])
            return f"{item['model_name']} · {legacy_count} legacy interval{'s' if legacy_count != 1 else ''}"

        with b4:
            if running_models:
                selected_running_model = st.selectbox(
                    "Model", running_models,
                    format_func=_breakdown_model_label,
                    key="oee_breakdown_running_model",
                )
            else:
                selected_running_model = None
                st.text_input(
                    "Model", value="No started model found", disabled=True,
                    key="oee_breakdown_model_empty",
                )

        if not running_models:
            st.info(
                f"No production plans overlapping {breakdown_line['name']} on "
                f"{breakdown_day:%Y-%m-%d} were found. The breakdown searches by "
                "actual Started and Completed timestamps, regardless of when the plan was created."
            )
        else:
            result = metrics.oee_calculation_breakdown(
                breakdown_line["id"], breakdown_start, breakdown_end,
                int(selected_running_model["model_id"]),
            )
            plan_details = result.get("plan_breakdowns") or []

            st.markdown(
                f"**{breakdown_area['name']} · {breakdown_line['name']} · "
                f"{selected_running_model['model_name']} · {breakdown_day:%Y-%m-%d}**"
            )
            st.caption(
                f"Calculation window: {breakdown_start:%Y-%m-%d %H:%M:%S} "
                f"to {breakdown_end:%Y-%m-%d %H:%M:%S} · "
                f"Source: {result.get('calculation_source', 'Production plan intervals')}"
            )

            k1, k2, k3, k4 = st.columns(4)
            k1.metric("Availability", f"{result['availability']:.2f}%" if result.get("availability") is not None else "—")
            k2.metric("Performance", f"{result['performance']:.2f}%" if result.get("performance") is not None else "—")
            k3.metric("Quality", f"{result['quality']:.2f}%" if result.get("quality") is not None else "—")
            k4.metric("OEE", f"{result['oee']:.2f}%" if result.get("oee") is not None else "—")

            if plan_details:
                total_running_seconds = sum(float(x.get("running_seconds_for_availability") or 0) for x in plan_details)
                total_planned_downtime_seconds = float(result.get("planned_downtime_seconds") or 0)
                total_downtime_deducted_seconds = float(result.get("downtime_deducted_seconds") or 0)
                total_actual_admin_deduction_seconds = sum(
                    float(period.get("actual_admin_downtime_deducted_seconds") or 0)
                    for item in plan_details for period in (item.get("availability_periods") or [])
                )
                total_first_period_offset_seconds = sum(
                    float(period.get("first_period_setup_offset_seconds") or 0)
                    for item in plan_details for period in (item.get("availability_periods") or [])
                )
                total_combined_running_loss_seconds = sum(
                    float(period.get("combined_running_loss_seconds") or 0)
                    for item in plan_details for period in (item.get("availability_periods") or [])
                )
                total_performance_seconds = float(result.get("performance_operating_seconds") or 0)
                total_performance_actual = int(result.get("performance_actual") or 0)
                total_target = float(result.get("target") or 0)
                quality_actual = int(result.get("actual") or 0)
                defects = int(result.get("defects") or 0)
                good = int(result.get("good") or 0)

                st.markdown("#### 1. Availability — actual length of run vs ideal uptime")
                av_cols = st.columns(6)
                av_cols[0].metric("Actual RUNNING time", sched.fmt_hms(total_running_seconds))
                av_cols[1].metric("Declared planned downtime", sched.fmt_hms(total_planned_downtime_seconds))
                av_cols[2].metric("1st-period setup/board offset", sched.fmt_hms(total_first_period_offset_seconds))
                av_cols[3].metric("Adjusted Admin deduction", sched.fmt_hms(total_actual_admin_deduction_seconds))
                av_cols[4].metric("Actual length of run", sched.fmt_hms(result.get("operating_seconds") or 0))
                av_cols[5].metric("Ideal uptime", sched.fmt_hms(result.get("planned_seconds") or 0))
                if result.get("availability") is not None:
                    availability_formula = (
                        "Availability uses the Target Plan shift buckets (120 minutes × 5, then 160 minutes). The ideal-time denominator follows elapsed scheduled bucket time, even when the model starts after a bucket begins.\n"
                        "Ideal uptime = planned target-window elapsed time − accrued adjusted Admin / thawing planned downtime. For the first model's 07:00–09:00 period, subtract standard setup + First Board from the Admin setting first, then accrue the remainder over the remaining 60-minute processing window (normally 08:00–09:00). That same adjusted accrual is used in both Actual Length of Run and Ideal Uptime. An early start such as 07:50 contributes 10 minutes before 08:00 without planned-downtime accrual. For later models, the target window begins at Changeover Stop + matrix allowance + First Board allowance, so those setup minutes are before the ideal window and are not deducted again.\n"
                        "Actual length of run = actual RUNNING time − adjusted Admin / thawing planned-downtime deduction − setup / Andon losses overlapping RUNNING. Time already outside RUNNING is not deducted twice.\n"
                        "First-model Period 1: reduce the Admin setting by First Board + standard setup first; prorate that adjusted amount over the 60-minute 08:00–09:00 processing basis.\n"
                        "For later models, Changeover Stop + matrix allowance + First Board allowance sets the expected production start and determines the fixed 2-hour bucket receiving the model's first Admin profile period. Reduce that Admin value by standard setup + First Board allowance, then prorate the remainder over the full 120/160-minute period using only the time from expected start to bucket end. Actual production starting late reduces actual length of run, not the expected window.\n"
                        "Example: Changeover starts 12:30; matrix allowance 60 min + First Board 30 min = expected start 14:00 in the 13:00–15:00 bucket. Admin PD 79.5 − standard setup 30 − First Board 30 = 19.5 min; 60 remaining minutes ÷ 120 full period × 19.5 = 9.75 min accrued. Ideal uptime = 60 − 9.75 = 50.25 min. If actual production starts 14:10, actual RUNNING time to 15:00 is 50 min; actual length = 50 − 9.75 = 40.25 min; Availability = 40.25 ÷ 50.25 = 80.10%.\n"
                        f"Adjusted Admin deduction = {sched.fmt_hms(total_actual_admin_deduction_seconds)} total; first-period setup/board offset = {sched.fmt_hms(total_first_period_offset_seconds)}.\n"
                        f"Andon downtime deducted from RUNNING = {sched.fmt_hms(total_downtime_deducted_seconds)}\n"
                        f"Combined allowed-setup + Andon RUNNING losses = {sched.fmt_hms(total_combined_running_loss_seconds)}\n"
                        f"Actual length of run = {sched.fmt_hms(result.get('operating_seconds') or 0)}\n"
                        f"Ideal uptime = {sched.fmt_hms(result.get('planned_seconds') or 0)}\n"
                        "Availability = Actual length of run ÷ Ideal uptime × 100\n"
                        f"             = {sched.fmt_hms(result.get('operating_seconds') or 0)} ÷ {sched.fmt_hms(result.get('planned_seconds') or 0)}"
                        f" × 100 = {result['availability']:.2f}%"
                    )
                else:
                    availability_formula = "Availability is unavailable because ideal uptime is zero."
                st.code(availability_formula)

                availability_period_rows = []
                for plan_item in plan_details:
                    for period_item in plan_item.get("availability_periods") or []:
                        availability_period_rows.append({
                            "Plan": f"#{plan_item.get('seq')} · {plan_item.get('model_name')}",
                            "Target period": period_item.get("period_name"),
                            "Admin profile period": f"{period_item.get('profile_period')} (model period)",
                            "Changeover start": period_item.get("changeover_start_at"),
                            "Start": period_item.get("start"),
                            "Expected production start / target window": period_item.get("target_start"),
                            "Changeover matrix allowance (min)": round(float(period_item.get("changeover_matrix_allowance_minutes") or 0), 2),
                            "First Board allowance (min)": round(float(period_item.get("first_board_allowance_minutes") or 0), 2),
                            "Standard setup allowance (min)": round(float(period_item.get("standard_setup_allowance_minutes") or 0), 2),
                            "Admin planned-downtime offset (min)": round(float(period_item.get("planned_downtime_offset_minutes") or 0), 2),
                            "Effective Admin setting (min)": round(float(period_item.get("planned_downtime_effective_configured_minutes") or 0), 2),
                            "Target productive start": period_item.get("productive_start_at"),
                            "End": period_item.get("end"),
                            "Actual period from plan start (min)": round(float(period_item.get("elapsed_seconds") or 0) / 60.0, 2),
                            "Scheduled target time elapsed (min)": round(float(period_item.get("scheduled_elapsed_seconds") or 0) / 60.0, 2),
                            "Expected production window elapsed (min)": round(float(period_item.get("target_window_seconds") or 0) / 60.0, 2),
                            "Actual RUNNING (min)": round(float(period_item.get("runtime_seconds") or 0) / 60.0, 2),
                            "Admin planned downtime accrued (min)": round(float(period_item.get("admin_planned_downtime_seconds") or 0) / 60.0, 2),
                            "Setup + First Board offset from Admin setting (min)": round(float(period_item.get("first_period_setup_offset_seconds") or 0) / 60.0, 2),
                            "Admin downtime accrual start": period_item.get("admin_planned_downtime_start"),
                            "Admin downtime proration basis (min)": round(float(period_item.get("admin_planned_downtime_basis_minutes") or 0), 2),
                            "Admin downtime deducted from actual (min)": round(float(period_item.get("actual_admin_downtime_deducted_seconds") or 0) / 60.0, 2),
                            "Actual length before cross-period balance (min)": round(float(period_item.get("actual_length_before_cross_period_balance_seconds") or period_item.get("actual_length_uncapped_seconds") or 0) / 60.0, 2),
                            "Cross-period balance adjustment (min)": round(float(period_item.get("cross_period_balance_adjustment_seconds") or 0) / 60.0, 2),
                            "Thawing added (min)": round(float(period_item.get("planned_downtime_extra_minutes") or 0), 2),
                            "Changeover planned (min)": round(float(period_item.get("changeover_planned_downtime_seconds") or 0) / 60.0, 2),
                            "1st Board planned (min)": round(float(period_item.get("first_board_planned_downtime_seconds") or 0) / 60.0, 2),
                            "Admin + allowed setup planned time (audit min)": round(float(period_item.get("planned_downtime_total_minutes") or 0), 2),
                            "Andon downtime (min)": round(float(period_item.get("downtime_seconds") or 0) / 60.0, 2),
                            "Andon downtime deducted from RUNNING (min)": round(float(period_item.get("downtime_deducted_seconds") or 0) / 60.0, 2),
                            "Ideal uptime (min)": round(float(period_item.get("ideal_uptime_seconds") or 0) / 60.0, 2),
                            "Actual length of run (min)": round(float(period_item.get("actual_length_seconds") or 0) / 60.0, 2),
                            "Availability (%)": round(float(period_item.get("availability") or 0), 2) if period_item.get("availability") is not None else None,
                        })
                if availability_period_rows:
                    st.markdown("**Availability computation by production period**")
                    st.dataframe(pd.DataFrame(availability_period_rows), width="stretch", hide_index=True)
                    st.caption(
                        "Overall Availability = cross-period-balanced actual length of run ÷ total ideal uptime. "
                        "For the first model's 07:00–09:00 period, the standard-setup + First Board allowance is removed from the Admin setting first; the adjusted downtime is prorated only over the remaining processing window (normally 08:00–09:00). "
                        "For example, 79.50 − 30 − 30 = 19.50 minutes, then 19.50 is accrued across 60 minutes. An early production start (e.g. 07:50) adds no planned-downtime accrual before 08:00. "
                        "Later 120-minute periods and the final 160-minute period prorate their Admin settings over their full period durations. A deficit in one period carries into the plan total instead of being discarded at that period boundary."
                    )

                downtime_rows = []
                for plan_item in plan_details:
                    for event in plan_item.get("downtime_events") or []:
                        downtime_rows.append({
                            "Plan": f"#{plan_item.get('seq')} · {plan_item.get('model_name')}",
                            **event,
                        })
                if downtime_rows:
                    st.markdown("**Downtime records deducted**")
                    st.dataframe(pd.DataFrame(downtime_rows), width="stretch", hide_index=True)
                    union_rows = [{
                        "Merged downtime interval": f"{a:%Y-%m-%d %H:%M:%S} – {b:%Y-%m-%d %H:%M:%S}",
                        "Counted downtime": sched.fmt_hms((b - a).total_seconds()),
                        "Seconds": round((b - a).total_seconds(), 3),
                    } for a, b in result.get("downtime_union_intervals", [])]
                    if union_rows:
                        st.markdown("**Merged downtime intervals used in the Availability calculation**")
                        st.dataframe(pd.DataFrame(union_rows), width="stretch", hide_index=True)
                    st.caption("Overlapping Andon events are merged before total downtime is calculated, so the same minute is not deducted twice.")
                else:
                    st.caption("No Andon downtime intervals overlapped the selected plan period.")

                st.markdown("#### 2. Performance — actual output ÷ ideal output")
                perf_cols = st.columns(4)
                perf_cols[0].metric("Planned operation time", sched.fmt_hms(total_performance_seconds))
                perf_cols[1].metric("Eligible actual output", f"{total_performance_actual:,} PCS")
                perf_cols[2].metric("Ideal output", f"{total_target:,.2f} PCS")
                perf_cols[3].metric("Performance", f"{result['performance']:.2f}%" if result.get("performance") is not None else "—")

                st.markdown("**Performance formula**")
                with st.container(border=True):
                    st.latex(r"\Large \text{Performance (\%)} = \frac{\text{Actual eligible output}}{\text{Ideal output}} \times 100")
                    st.latex(
                        r"\Large \text{Ideal output} = \sum \left("
                        r"\frac{\text{Planned operation time (sec)}}{\text{Ideal cycle time (sec/count)}}"
                        r"\times \text{PCS per count}\right)"
                    )
                    st.caption(
                        "Planned operation time is built from the Admin planned-downtime settings period by period. "
                        "For the first model's 07:00–09:00 period, subtract standard setup + First Board from the Admin entry first, "
                        "then accrue the adjusted downtime over the remaining 60-minute 08:00–09:00 processing window; "
                        "an early start before 08:00 contributes time without planned-downtime accrual. The existing 80-minute thawing "
                        "addition is still applied when checked. For a later model, expected production starts at "
                        "Changeover Stop + matrix allowance + First Board allowance, and profile period 1 is assigned "
                        "to the fixed bucket containing that expected start. The Admin input is reduced by standard "
                        "setup + First Board allowance and prorated over the remaining part of that bucket. Unplanned "
                        "Andon downtime during processing does not "
                        "shrink ideal output; it reduces eligible actual output. Counts during setup, paused/stopped "
                        "states, or Andon downtime are excluded from the Performance numerator."
                    )
                    if result.get("performance") is not None:
                        st.markdown("**Actual calculation — selected model**")
                        st.latex(
                            rf"\Large = \frac{{{total_performance_actual:,}}}{{{total_target:,.2f}}}"
                            rf" \times 100 = {result['performance']:.2f}\%"
                        )
                        st.caption(
                            f"Eligible actual output = {total_performance_actual:,} PCS · "
                            f"Ideal output = {total_target:,.2f} PCS · "
                            f"Planned operation time = {sched.fmt_hms(total_performance_seconds)}."
                        )
                    else:
                        st.warning("Performance is unavailable because there is no valid ideal cycle time or planned operation time.")

                performance_period_rows = []
                for plan_item in plan_details:
                    for period_item in plan_item.get("performance_periods") or []:
                        performance_period_rows.append({
                            "Plan": f"#{plan_item.get('seq')} · {plan_item.get('model_name')}",
                            "Period": period_item.get("period_name"),
                            "Expected production start": period_item.get("expected_production_start_at") or period_item.get("target_start"),
                            "Elapsed from": period_item.get("start"),
                            "To": period_item.get("end"),
                            "Elapsed incl. setup (min)": round(float(period_item.get("elapsed_seconds") or 0) / 60.0, 2),
                            "Changeover matrix allowance (min)": round(float(period_item.get("changeover_matrix_allowance_minutes") or 0), 2),
                            "First Board allowance (min)": round(float(period_item.get("first_board_allowance_offset_minutes") or 0), 2),
                            "Standard setup allowance (min)": round(float(period_item.get("standard_setup_offset_minutes") or 0), 2),
                            "Actual setup elapsed incl. excess (min)": round(float(period_item.get("actual_setup_elapsed_minutes") or 0), 2),
                            "Expected production window elapsed (min)": round(float(period_item.get("processing_window_elapsed_minutes") or period_item.get("target_window_seconds", 0) / 60.0), 2),
                            "Admin planned downtime setting (min)": round(float(period_item.get("configured_planned_downtime_minutes") or 0), 2),
                            "Admin downtime offset (min)": round(float(period_item.get("admin_planned_downtime_offset_minutes") or 0), 2),
                            "Effective full-period Admin setting (min)": round(float(period_item.get("effective_full_period_planned_minutes") or 0), 2),
                            "Thawing extra (min)": round(float(period_item.get("thawing_extra_minutes") or 0), 2),
                            "Allowed Changeover (min)": round(float(period_item.get("changeover_planned_downtime_minutes") or 0), 2),
                            "Allowed First Board (min)": round(float(period_item.get("first_board_planned_downtime_minutes") or 0), 2),
                            "Allowed setup total (min)": round(float(period_item.get("setup_planned_downtime_minutes") or 0), 2),
                            "Setup excess (min)": round(float(period_item.get("setup_excess_minutes") or 0), 2),
                            "Admin PD accrued (min)": round(float(period_item.get("planned_downtime_accrued_minutes") or 0), 2),
                            "Unplanned downtime (min)": round(float(period_item.get("unplanned_downtime_minutes") or 0), 2),
                            "Planned operation time (min)": round(float(period_item.get("planned_operation_minutes") or period_item.get("performance_run_minutes") or 0), 2),
                            "Ideal output target (PCS)": round(float(period_item.get("ideal_output_target") or 0), 2),
                        })
                if performance_period_rows:
                    st.markdown("**Performance time accounting by period**")
                    st.dataframe(pd.DataFrame(performance_period_rows), width="stretch", hide_index=True)

                # Keep a per-plan audit table linking planned operation time to ideal output.
                performance_plan_rows = []
                for x in plan_details:
                    cycle_used = float(x.get("ideal_cycle_time_seconds") or 0)
                    pcs_per_count = max(1, int(x.get("pieces_per_count") or 1))
                    actual_pcs = int(x.get("performance_actual") or 0)
                    planned_operation_seconds = float(x.get("performance_planned_operation_seconds") or x.get("performance_operating_seconds") or 0)
                    performance_plan_rows.append({
                        "Plan": f"#{x.get('seq')} · {x.get('model_name')}",
                        "Ideal cycle time used (sec/count)": (
                            f"{cycle_used:g}" if cycle_used > 0 else "MISSING / ZERO"
                        ),
                        "PCS per count": pcs_per_count,
                        "Actual PCS used": actual_pcs,
                        "Planned operation time": sched.fmt_hms(planned_operation_seconds),
                        "Ideal output PCS": round(x.get("performance_target") or 0, 3),
                        "Plan Performance (%)": round((actual_pcs / float(x.get("performance_target") or 0) * 100.0), 2) if float(x.get("performance_target") or 0) > 0 else None,
                    })
                st.markdown("**Ideal cycle time and count inputs used (per plan)**")
                st.dataframe(pd.DataFrame(performance_plan_rows), width="stretch", hide_index=True)
                st.caption(
                    "Cycle time and PCS-per-count are read from each saved production-plan snapshot. "
                    "Each plan's ideal output = planned operation seconds ÷ ideal cycle seconds/count × PCS/count. "
                    "A missing/zero cycle-time snapshot contributes no ideal output."
                )
                st.caption(
                    "First Board / First 5 pieces remain in total plan output and Quality, "
                    "but are excluded from Performance when counted before formal Start Production."
                )

                st.markdown("#### 3. Quality — good output vs total counted output")
                qcols = st.columns(4)
                qcols[0].metric("Total actual (Quality basis)", f"{quality_actual:,} PCS")
                qcols[1].metric("Defects", f"{defects:,} PCS")
                qcols[2].metric("Good output", f"{good:,} PCS")
                qcols[3].metric("Quality", f"{result['quality']:.2f}%" if result.get("quality") is not None else "—")
                if result.get("quality") is not None:
                    quality_formula = (
                        "Good output = Total actual in each plan's count window − defects attributed to the selected model\n"
                        f"            = {quality_actual:,} − {defects:,} = {good:,} PCS\n"
                        "Quality = Good output ÷ Total actual × 100\n"
                        f"         = {good:,} ÷ {quality_actual:,} × 100 = {result['quality']:.2f}%"
                    )
                else:
                    quality_formula = "Quality is unavailable because total actual is zero."
                st.code(quality_formula)

                st.markdown("#### 4. Overall Equipment Effectiveness")
                st.code(
                    "OEE = Availability × Performance × Quality ÷ 10,000\n"
                    f"    = {result['availability']:.2f}% × {result['performance']:.2f}% × {result['quality']:.2f}% ÷ 10,000"
                    f" = {result['oee']:.2f}%" if result.get("oee") is not None else
                    "OEE is unavailable because at least one component is unavailable."
                )

                st.markdown("#### Plan-by-plan source data")
                for plan_item in plan_details:
                    plan_title = (
                        f"Plan #{plan_item.get('seq')} · ID {plan_item.get('plan_id')} · {plan_item.get('model_name')} · "
                        f"{plan_item.get('plan_status') or '—'} · {int(plan_item.get('planned_qty') or 0):,} PCS"
                    )
                    with st.expander(plan_title, expanded=len(plan_details) == 1):
                        p1, p2, p3 = st.columns(3)
                        p1.write(f"**Availability starts:** {plan_item['availability_start']:%Y-%m-%d %H:%M:%S}")
                        p2.write(f"**Formal production starts:** {plan_item['production_start']:%Y-%m-%d %H:%M:%S}")
                        p3.write(f"**Count start:** {plan_item['count_start']:%Y-%m-%d %H:%M:%S}")
                        st.write(f"**Plan end used:** {plan_item['completed_at']:%Y-%m-%d %H:%M:%S}")
                        if plan_item.get("reset_at"):
                            st.write(
                                f"**Latest counter reset logged before plan end:** "
                                f"{plan_item['reset_at']:%Y-%m-%d %H:%M:%S}"
                            )
                            st.info(
                                f"Recorded PCS before that reset: "
                                f"{int(plan_item.get('reset_excluded_quantity_old_logic') or 0):,}. "
                                "These quantities are retained in historical plan totals; a counter "
                                "rebaseline does not erase previously recorded production."
                            )
                        else:
                            st.write("**Counter resets logged before plan end:** None")

                        st.markdown("**Performance — exact cycle time used for this plan**")
                        used_cycle = float(plan_item.get("ideal_cycle_time_seconds") or 0)
                        used_multiplier = max(1, int(plan_item.get("pieces_per_count") or 1))
                        if used_cycle > 0:
                            cycle_cols = st.columns(3)
                            cycle_cols[0].metric("IDEAL CYCLE TIME USED", f"{used_cycle:g} sec/count")
                            cycle_cols[1].metric("PCS per count", str(used_multiplier))
                            cycle_cols[2].metric("Equivalent ideal cycle", f"{used_cycle / used_multiplier:g} sec/PCS")
                            st.caption(
                                "Source: ideal cycle time stored in this production plan's model snapshot. "
                                "This exact value is used to calculate the ideal target below."
                            )
                        else:
                            st.error(
                                "No valid ideal cycle time was saved in this production plan snapshot. "
                                "The plan contributes zero ideal target, so Performance cannot be calculated correctly for this run."
                            )
                        plan_operation_seconds = float(plan_item.get("performance_planned_operation_seconds") or plan_item.get("performance_operating_seconds") or 0)
                        plan_actual_pcs = int(plan_item.get("performance_actual") or 0)
                        plan_target_pcs = float(plan_item.get("performance_target") or 0)
                        st.markdown("**This plan's Performance calculation**")
                        detail_cols = st.columns(3)
                        detail_cols[0].metric("Planned operation time", sched.fmt_hms(plan_operation_seconds))
                        detail_cols[1].metric("Actual eligible output", f"{plan_actual_pcs:,} PCS")
                        detail_cols[2].metric("Ideal output", f"{plan_target_pcs:,.2f} PCS")
                        if used_cycle > 0 and plan_target_pcs > 0:
                            plan_performance_value = (plan_actual_pcs / plan_target_pcs) * 100.0
                            st.latex(
                                rf"\Large \text{{Performance}} = \frac{{{plan_actual_pcs:,}}}"
                                rf"{{{plan_target_pcs:,.2f}}} \times 100 = {plan_performance_value:.2f}\%"
                            )
                            st.caption(
                                f"Ideal output = ({plan_operation_seconds:,.0f} sec ÷ {used_cycle:g} sec/count) "
                                f"× {used_multiplier} PCS/count = {plan_target_pcs:,.2f} PCS."
                            )
                        else:
                            st.warning("This plan has no valid ideal cycle time or planned operation time for Performance.")

                        plan_performance_period_rows = []
                        for period_item in plan_item.get("performance_periods") or []:
                            plan_performance_period_rows.append({
                                "Period": period_item.get("period_name"),
                                "Elapsed incl. setup (min)": round(float(period_item.get("elapsed_seconds") or 0) / 60.0, 2),
                                "Actual setup elapsed incl. excess (min)": round(float(period_item.get("actual_setup_elapsed_minutes") or 0), 2),
                                "Processing window (min)": round(float(period_item.get("processing_window_elapsed_minutes") or period_item.get("target_window_seconds", 0) / 60.0), 2),
                                "Admin PD setting (min)": round(float(period_item.get("configured_planned_downtime_minutes") or 0), 2),
                                "Allowed Changeover (min)": round(float(period_item.get("changeover_planned_downtime_minutes") or 0), 2),
                                "Allowed First Board (min)": round(float(period_item.get("first_board_planned_downtime_minutes") or 0), 2),
                                "Allowed setup total (min)": round(float(period_item.get("setup_planned_downtime_minutes") or 0), 2),
                                "Setup excess (min)": round(float(period_item.get("setup_excess_minutes") or 0), 2),
                                "Admin PD accrued (min)": round(float(period_item.get("planned_downtime_accrued_minutes") or 0), 2),
                                "Unplanned downtime (min)": round(float(period_item.get("unplanned_downtime_minutes") or 0), 2),
                                "Planned operation time (min)": round(float(period_item.get("planned_operation_minutes") or period_item.get("performance_run_minutes") or 0), 2),
                                "Ideal output target (PCS)": round(float(period_item.get("ideal_output_target") or 0), 2),
                            })
                        if plan_performance_period_rows:
                            st.markdown("**Performance period time accounting (real time)**")
                            st.dataframe(pd.DataFrame(plan_performance_period_rows), width="stretch", hide_index=True)

                        if plan_item.get("first_board_started_at"):
                            fb_duration = plan_item.get("first_board_duration_seconds")
                            fb_minutes = plan_item.get("first_board_planned_minutes")
                            st.markdown("**First Board / First 5 confirmation**")
                            st.write(
                                f"Started: {plan_item['first_board_started_at']:%Y-%m-%d %H:%M:%S} · "
                                f"Confirmed: {plan_item['first_board_confirmed_at']:%Y-%m-%d %H:%M:%S} · "
                                f"Result: {plan_item.get('first_board_result') or 'Pending'}"
                                if plan_item.get("first_board_confirmed_at") else
                                f"Started: {plan_item['first_board_started_at']:%Y-%m-%d %H:%M:%S} · Not confirmed in this record."
                            )
                            if fb_duration is not None:
                                st.write(
                                    f"Elapsed: {sched.fmt_hms(fb_duration)} · "
                                    f"Planned downtime: {fb_minutes if fb_minutes is not None else 30} min · "
                                    f"Excess: {sched.fmt_hms(max(0, int(fb_duration) - int(fb_minutes if fb_minutes is not None else 30) * 60))}"
                                )
                            if plan_item.get("first_board_remarks"):
                                st.write(f"Operator remarks: {plan_item['first_board_remarks']}")

                        incoming = plan_item.get("incoming_changeover") or {}
                        if incoming:
                            st.markdown("**Incoming changeover**")
                            st.write(
                                f"Stopped: {incoming.get('stopped_at') or '—'} · "
                                f"Changeover done: {incoming.get('changeover_done_at') or '—'} · "
                                f"Production started: {incoming.get('production_started_at') or '—'}"
                            )
                            if incoming.get("duration_seconds") is not None:
                                allowance = plan_item.get("changeover_planned_minutes")
                                st.write(
                                    f"Actual: {sched.fmt_hms(incoming['duration_seconds'])} · "
                                    f"Planned downtime: {allowance if allowance is not None else 30} min · "
                                    f"Excess: {sched.fmt_hms(max(0, int(incoming['duration_seconds']) - int(allowance if allowance is not None else 30) * 60))}"
                                )
                            if incoming.get("operator_remarks"):
                                st.write(f"Operator remarks: {incoming['operator_remarks']}")

                        st.markdown("**Line status history used for Availability**")
                        status_audit = []
                        if plan_item.get("status_before_interval"):
                            status_audit.append({**plan_item["status_before_interval"], "Scope": "Status at interval start"})
                        status_audit.extend({**row, "Scope": "Change inside interval"}
                                            for row in plan_item.get("status_changes", []))
                        if status_audit:
                            st.dataframe(pd.DataFrame(status_audit), width="stretch", hide_index=True)
                        else:
                            st.caption("No status history was recorded before or during this plan interval.")

                        st.markdown("**Availability time intervals**")
                        status_rows = [
                            {"Interval": f"{a:%H:%M:%S}–{b:%H:%M:%S}",
                             "Duration": sched.fmt_hms((b - a).total_seconds())}
                            for a, b in plan_item.get("running_segments_for_availability", [])
                        ]
                        setup_planned_seconds = sum(
                            float(period_item.get("setup_planned_downtime_seconds") or 0)
                            for period_item in (plan_item.get("availability_periods") or [])
                        )
                        st.write(
                            f"RUNNING time: {sched.fmt_hms(plan_item['running_seconds_for_availability'])} · "
                            f"Allowed Changeover / First Board setup included in planned downtime: {sched.fmt_hms(setup_planned_seconds)} · "
                            f"System-generated setup excess included in downtime: {sched.fmt_hms(plan_item['setup_downtime_seconds'])} · "
                            f"Ideal uptime subtotal: {sched.fmt_hms(plan_item['planned_seconds'])}"
                        )
                        setup_interval_rows = []
                        for item in (plan_item.get("availability_setup_intervals") or []):
                            allowed_start, allowed_end = item.get("start"), item.get("end")
                            actual_start = item.get("actual_start") or allowed_start
                            actual_end = item.get("actual_end") or allowed_end
                            if not allowed_start or not allowed_end or allowed_end <= allowed_start:
                                continue
                            allowed_seconds = (allowed_end - allowed_start).total_seconds()
                            actual_seconds = max(0.0, (actual_end - actual_start).total_seconds()) if actual_start and actual_end else allowed_seconds
                            setup_interval_rows.append({
                                "Setup allowance": "Changeover" if item.get("source") == "changeover" else "First Board confirmation",
                                "Actual setup start": actual_start,
                                "Actual setup end": actual_end,
                                "Allowed setup end": allowed_end,
                                "Actual duration": sched.fmt_hms(actual_seconds),
                                "Allowed duration": sched.fmt_hms(allowed_seconds),
                                "Excess": sched.fmt_hms(max(0.0, actual_seconds - allowed_seconds)),
                            })
                        if setup_interval_rows:
                            st.markdown("**Allowed setup intervals included in planned downtime**")
                            st.dataframe(pd.DataFrame(setup_interval_rows), width="stretch", hide_index=True)
                        if status_rows:
                            st.dataframe(pd.DataFrame(status_rows), width="stretch", hide_index=True)
                        else:
                            st.caption("No RUNNING status interval was found; this plan contributes zero base RUNNING time for the interval.")

                        plan_availability_rows = []
                        for period_item in plan_item.get("availability_periods") or []:
                            plan_availability_rows.append({
                                "Target period": period_item.get("period_name"),
                                "Admin profile period": f"{period_item.get('profile_period')} (model period)",
                                "Start": period_item.get("start"),
                                "Target window start": period_item.get("target_start"),
                                "End": period_item.get("end"),
                                "Runtime (min)": round(float(period_item.get("runtime_seconds") or 0) / 60.0, 2),
                                "Actual setup elapsed incl. excess (min)": round(float(period_item.get("setup_elapsed_seconds") or 0) / 60.0, 2),
                                "Setup excess (min)": round(float(period_item.get("setup_excess_seconds") or 0) / 60.0, 2),
                                "Admin planned (min)": round(float(period_item.get("admin_planned_downtime_seconds") or 0) / 60.0, 2),
                                "Changeover planned (min)": round(float(period_item.get("changeover_planned_downtime_seconds") or 0) / 60.0, 2),
                                "1st Board planned (min)": round(float(period_item.get("first_board_planned_downtime_seconds") or 0) / 60.0, 2),
                                "Planned downtime total (min)": round(float(period_item.get("planned_downtime_seconds") or 0) / 60.0, 2),
                                "Downtime (min)": round(float(period_item.get("downtime_seconds") or 0) / 60.0, 2),
                                "Downtime deducted (min)": round(float(period_item.get("downtime_deducted_seconds") or 0) / 60.0, 2),
                                "Planned production (min)": round(float(period_item.get("planned_production_seconds") or 0) / 60.0, 2),
                                "Operating (min)": round(float(period_item.get("operating_seconds") or 0) / 60.0, 2),
                                "Availability (%)": round(float(period_item.get("availability") or 0), 2) if period_item.get("availability") is not None else None,
                            })
                        if plan_availability_rows:
                            st.markdown("**Availability calculation by period**")
                            st.dataframe(pd.DataFrame(plan_availability_rows), width="stretch", hide_index=True)

                        st.markdown("**RUNNING / non-Andon intervals used to qualify Performance counts**")
                        net_rows = [
                            {"Interval": f"{a:%H:%M:%S}–{b:%H:%M:%S}",
                             "Duration": sched.fmt_hms((b - a).total_seconds())}
                            for a, b in plan_item.get("net_operating_segments", [])
                        ]
                        if net_rows:
                            st.dataframe(pd.DataFrame(net_rows), width="stretch", hide_index=True)
                        else:
                            st.caption("No eligible RUNNING intervals were available for Performance count attribution.")
                        st.write(
                            f"Planned operation time: {sched.fmt_hms(plan_item.get('performance_planned_operation_seconds', plan_item['performance_operating_seconds']))} · "
                            f"Performance actual: {plan_item['performance_actual']:,} PCS · "
                            f"Ideal target: {plan_item['performance_target']:.2f} PCS"
                        )

                        st.markdown("**Downtime events within this plan's Availability window**")
                        if plan_item.get("downtime_events"):
                            st.dataframe(pd.DataFrame(plan_item["downtime_events"]), width="stretch", hide_index=True)
                        else:
                            st.caption("No downtime event overlapped this plan's Availability window.")

                        st.markdown("**Production count records and inclusion**")
                        st.caption(
                            "Every saved product-count increment inside this plan's count window "
                            "is included in the historical total. Later counter resets do not "
                            "remove earlier recorded PCS. Performance inclusion is evaluated "
                            "separately against net RUNNING intervals."
                        )
                        count_audit_cols = st.columns(3)
                        count_audit_cols[0].metric(
                            "Count-row total", f"{int(plan_item.get('count_record_quantity') or 0):,} PCS"
                        )
                        count_audit_cols[1].metric(
                            "PCS old reset filter would omit",
                            f"{int(plan_item.get('reset_excluded_quantity_old_logic') or 0):,} PCS"
                        )
                        count_audit_cols[2].metric(
                            "Resets inside count window", len(plan_item.get("count_reset_events") or [])
                        )
                        if plan_item.get("count_reset_events"):
                            st.dataframe(
                                pd.DataFrame({"Counter reset timestamp": plan_item["count_reset_events"]}),
                                width="stretch", hide_index=True,
                            )
                        if plan_item.get("count_records"):
                            st.dataframe(pd.DataFrame(plan_item["count_records"]), width="stretch", hide_index=True)
                        else:
                            st.caption("No product count records were returned for the plan's count window.")

                        st.markdown("**Quality / defect inputs**")
                        st.write(
                            f"Total actual in count window: {plan_item['quality_actual']:,} PCS · "
                            f"Defects attributed to this model: {plan_item['defects']:,} PCS · "
                            f"Good output: {plan_item['good']:,} PCS"
                        )
                        if plan_item.get("defect_records"):
                            defect_df = pd.DataFrame([{
                                "Defect Log ID": row.get("id"),
                                "Date Entered": row.get("created_at"),
                                "Plan ID": row.get("plan_id"),
                                "Defect Code": row.get("defect_code") or "",
                                "Description": row.get("description") or "",
                                "Quantity": int(row.get("quantity") or 0),
                                "Logged By": row.get("logged_by_name") or "—",
                                "Notes": row.get("notes") or "",
                            } for row in plan_item["defect_records"]])
                            st.dataframe(defect_df, width="stretch", hide_index=True)
                        else:
                            st.caption("No defect log rows matched the selected model's OEE period.")

                st.caption(
                    "The summary values above are produced by the same metrics.oee_history_row calculation "
                    "used by the Production / OEE History tab. The breakdown exposes its plan intervals, "
                    "RUNNING status time, overlapping downtime events, count records, cycle settings and defect totals."
                )
            else:
                if result.get("calculation_source") == "Legacy model-log intervals":
                    st.info(
                        "This production date uses legacy model-timeline records rather than a started "
                        "production-plan snapshot. The OEE values above use the same legacy calculation "
                        "as Production / OEE History. The model timeline and calculation inputs are shown below."
                    )
                    legacy_rows = [{
                        "Model interval start": row.get("start_at"),
                        "Model interval end": row.get("end_at"),
                        "Interval duration": sched.fmt_hms(row.get("duration_seconds") or 0),
                    } for row in result.get("legacy_model_intervals") or []]
                    if legacy_rows:
                        st.dataframe(pd.DataFrame(legacy_rows), width="stretch", hide_index=True)
                    legacy_model = db.get_model(int(selected_running_model["model_id"])) or {}
                    legacy_cycle = float(result.get("legacy_ideal_cycle_time_seconds") or 0)
                    legacy_multiplier = int(result.get("legacy_pieces_per_count") or 1)
                    st.markdown("#### Legacy Performance inputs")
                    legacy_perf_cols = st.columns(4)
                    legacy_perf_cols[0].metric(
                        "Ideal cycle time used",
                        f"{legacy_cycle:g} sec/count" if legacy_cycle > 0 else "Missing / zero",
                    )
                    legacy_perf_cols[1].metric("PCS per count", f"{legacy_multiplier:,}")
                    legacy_perf_cols[2].metric(
                        "Legacy time basis", sched.fmt_hms(result.get("performance_operating_seconds") or 0)
                    )
                    legacy_perf_cols[3].metric(
                        "Performance actual", f"{int(result.get('performance_actual') or 0):,} PCS"
                    )
                    legacy_target = float(result.get("target") or 0)
                    legacy_actual_pcs = int(result.get("performance_actual") or 0)
                    if legacy_cycle > 0 and legacy_target > 0:
                        legacy_formula_value = legacy_actual_pcs / legacy_target * 100.0
                        st.latex(r"\Large \text{Performance} = \frac{\text{Actual eligible output}}{\text{Ideal output}} \times 100")
                        st.latex(
                            rf"\Large = \frac{{{legacy_actual_pcs:,}}}{{{legacy_target:,.2f}}}"
                            rf" \times 100 = {legacy_formula_value:.2f}\%"
                        )
                        st.caption(
                            f"Legacy ideal output target = {legacy_target:,.2f} PCS. "
                            "Legacy records do not have plan-level Admin downtime snapshots, so this target "
                            "uses the historical RUNNING-time fallback rather than the new planned-downtime profile."
                        )
                    else:
                        st.warning("Performance cannot be reconstructed because the legacy model has no valid ideal output target.")
                    st.caption(
                        "Legacy records have no saved per-plan cycle-time snapshot. The historical calculation "
                        "therefore uses the current model master cycle time, matching the existing OEE History fallback."
                    )
                else:
                    st.warning(
                        "No plan-level calculation detail is available for this model/date. "
                        "Check the production start/completion timestamps and the line's model history."
                    )


# ---------------------------------------------------------------------------
# Production / OEE history — existing functionality retained
# ---------------------------------------------------------------------------
with history_tab:
    c1, c2, c3, c4, c5 = st.columns([2, 2, 2, 2, 1.5])
    with c1:
        if locked_area_id:
            area = db.get_area(locked_area_id)
            st.text_input("Area", value=area["name"], disabled=True)
        else:
            area = st.selectbox("Area", visible_areas, format_func=lambda a: a["name"], key="history_area")

    lines = db.list_lines(area_id=area["id"])
    if not lines:
        st.warning(f"No Lines set up in {area['name']} yet.")
        st.stop()
    with c2:
        line = st.selectbox("Line", lines, format_func=lambda l: l["name"], key="history_line")

    models = db.list_models_for_line(line["id"], include_archived=True)
    if not models:
        st.warning(f"No models are assigned to {line['name']}.")
        st.stop()
    with c3:
        model = st.selectbox("Model", models, format_func=lambda m: m["name"], key="history_model")

    with c4:
        view = st.selectbox("History", ["Production Output", "OEE"], key="history_view")
    with c5:
        basis = st.selectbox("Basis", ["Per Day", "Per Month"], key="history_basis")

    if basis == "Per Day":
        day = st.date_input("Date", value=date.today() - timedelta(days=1), max_value=date.today(), key="history_day")
        activation = db.get_line_activation(line["id"], day)
        line_for_day = dict(line)
        if activation:
            line_for_day["shift_start_override"] = activation["shift_start_override"]

        snap = metrics.line_date_snapshot(line_for_day, day, model_id=model["id"])
        rows = snap["rows"]
        if view == "Production Output":
            hide_empty = st.checkbox("Hide empty hours", value=True, key="history_hide_empty")
            if hide_empty:
                rows = [r for r in rows if r["target"] > 0.001 or r["actual"] > 0]
            st.subheader(f"{area['name']} · {line['name']} · {model['name']} — {day:%Y-%m-%d}")
            m1, m2, m3, m4 = st.columns(4)
            m1.metric("Ideal production target", f"{snap['cum_performance_target']:.1f}")
            m2.metric("Total plan actual", int(snap["cum_actual"]))
            m3.metric("Performance actual", int(snap["cum_performance_actual"]))
            m4.metric("Performance", f"{snap['cum_efficiency']:.1f}%" if snap["cum_efficiency"] is not None else "—")
            st.caption("For plans with saved production-plan snapshots, Performance = eligible actual PCS ÷ planned-time ideal output. Hourly ideal output uses the Admin planned-downtime profile and saved model cycle / PCS-per-count settings, prorated through each period. Counts during First Board setup, paused/stopped time, and Andon downtime are excluded. Total plan actual still includes First Board / First 5 quantities. Legacy dates without plan snapshots retain the labeled RUNNING-time fallback.")
            if rows:
                df = pd.DataFrame([{
                    "Hour": f"{r['start']:%H:%M}–{r['end']:%H:%M}",
                    "Target": round(r["target"], 1),
                    "Actual (plan total)": r["actual"],
                    "Performance actual": r.get("performance_actual", r["actual"]),
                    "Performance %": round(r["efficiency"], 1) if r["efficiency"] is not None else None,
                } for r in rows])
                if df["Performance actual"].sum() > 0:
                    fig = go.Figure()
                    fig.add_bar(name="Ideal target", x=df["Hour"], y=df["Target"], marker_color="#B0BEC5",
                                text=df["Target"].map(lambda v: f"{v:g}"), textposition="outside", cliponaxis=False)
                    fig.add_bar(name="Performance actual", x=df["Hour"], y=df["Performance actual"], marker_color="#1B5E20",
                                text=df["Performance actual"].map(lambda v: f"{v:g}"), textposition="outside", cliponaxis=False)
                    fig.update_layout(barmode="group", height=420, margin=dict(t=35, b=20, l=20, r=20),
                                      uniformtext_minsize=9, uniformtext_mode="hide")
                    st.plotly_chart(fig, width="stretch")
                else:
                    st.info("No actual production data for this model on the selected day — graph hidden.")
                st.dataframe(df, width="stretch", hide_index=True)
                st.download_button("⬇️ Download CSV", data=df.to_csv(index=False).encode("utf-8"),
                                   file_name=f"{area['name']}_{line['name']}_{model['name']}_{day:%Y-%m-%d}.csv",
                                   mime="text/csv", key="history_day_output_csv")
            else:
                st.caption("No data for this model on this day.")
        else:
            anchor, _ = sched.windows_for_date(line_for_day, day)
            day_end = anchor + timedelta(minutes=sched.max_windows(line_for_day["shift_length_minutes"], line_for_day["window_minutes"]) * line_for_day["window_minutes"])
            o = metrics.oee_history_row(line["id"], anchor, day_end, model_id=model["id"])
            st.subheader(f"{area['name']} · {line['name']} · {model['name']} — OEE · {day:%Y-%m-%d}")
            a, b, c, d = st.columns(4)
            a.metric("Availability", f"{o['availability']:.1f}%" if o["availability"] is not None else "—")
            b.metric("Performance", f"{o['performance']:.1f}%" if o["performance"] is not None else "—")
            c.metric("Quality", f"{o['quality']:.1f}%" if o["quality"] is not None else "—")
            d.metric("OEE", f"{o['oee']:.1f}%" if o["oee"] is not None else "—")
            st.caption(f"Actual: {o['actual']:,} PCS · Good: {o['good']:,} PCS · Defects: {o['defects']:,} PCS · Downtime: {sched.fmt_hms(o['downtime_seconds'])}")
            _, windows = sched.windows_for_date(line_for_day, day)
            orows = []
            for w in windows:
                x = metrics.oee_history_row(line["id"], w["start"], w["end"], model_id=model["id"])
                if any(x[k] is not None for k in ("availability", "performance", "quality", "oee")):
                    orows.append({"Hour": f"{w['start']:%H:%M}–{w['end']:%H:%M}",
                                  "Availability": x["availability"], "Performance": x["performance"],
                                  "Quality": x["quality"], "OEE": x["oee"]})
            if orows:
                odf = pd.DataFrame(orows)
                fig = go.Figure()
                for col in ["Availability", "Performance", "Quality", "OEE"]:
                    fig.add_scatter(x=odf["Hour"], y=odf[col], mode="lines+markers", name=col)
                fig.update_yaxes(range=[0, 100], title="Percent")
                fig.update_layout(height=440, margin=dict(t=35, b=20, l=20, r=20))
                st.plotly_chart(fig, width="stretch")
                st.dataframe(odf.round(1), width="stretch", hide_index=True)
                st.download_button("⬇️ Download OEE CSV", data=odf.to_csv(index=False).encode("utf-8"),
                                   file_name=f"{area['name']}_{line['name']}_{model['name']}_{day:%Y-%m-%d}_oee.csv",
                                   mime="text/csv", key="history_day_oee_csv")
            else:
                st.info("No OEE production data for the selected day/model.")
    else:
        month_value = st.date_input("Month", value=date.today().replace(day=1), max_value=date.today(), key="history_month")
        month_start = month_value.replace(day=1)
        next_month = (month_start.replace(day=28) + timedelta(days=4)).replace(day=1)
        month_end = min(next_month, datetime.now().date() + timedelta(days=1))
        dates = []
        d = month_start
        while d < month_end:
            dates.append(d)
            d += timedelta(days=1)

        if view == "Production Output":
            records = []
            for day in dates:
                activation = db.get_line_activation(line["id"], day)
                lf = dict(line)
                if activation:
                    lf["shift_start_override"] = activation["shift_start_override"]
                snap = metrics.line_date_snapshot(lf, day, model_id=model["id"])
                records.append({"Date": day.strftime("%Y-%m-%d"),
                                "Ideal production target": snap.get("cum_performance_target", snap["cum_target"]),
                                "Actual (plan total)": snap["cum_actual"],
                                "Performance actual": snap.get("cum_performance_actual", snap["cum_actual"]),
                                "Performance %": snap["cum_efficiency"]})
            df = pd.DataFrame(records)
            st.subheader(f"{area['name']} · {line['name']} · {model['name']} — Production Output · {month_start:%B %Y}")
            fig = go.Figure()
            fig.add_bar(name="Ideal production target", x=df["Date"], y=df["Ideal production target"], marker_color="#B0BEC5",
                        text=df["Ideal production target"].map(lambda v: f"{v:g}"), textposition="outside", cliponaxis=False)
            fig.add_bar(name="Performance actual", x=df["Date"], y=df["Performance actual"], marker_color="#1B5E20",
                        text=df["Performance actual"].map(lambda v: f"{v:g}"), textposition="outside", cliponaxis=False)
            fig.update_layout(barmode="group", height=440, margin=dict(t=35, b=20, l=20, r=20))
            st.plotly_chart(fig, width="stretch")
            st.dataframe(df.round(1), width="stretch", hide_index=True)
            st.download_button("⬇️ Download CSV", data=df.to_csv(index=False).encode("utf-8"),
                               file_name=f"{area['name']}_{line['name']}_{model['name']}_{month_start:%Y-%m}_output.csv",
                               mime="text/csv", key="history_month_output_csv")
        else:
            records = []
            for day in dates:
                activation = db.get_line_activation(line["id"], day)
                lf = dict(line)
                if activation:
                    lf["shift_start_override"] = activation["shift_start_override"]
                anchor, _ = sched.windows_for_date(lf, day)
                day_end = anchor + timedelta(minutes=sched.max_windows(lf["shift_length_minutes"], lf["window_minutes"]) * lf["window_minutes"])
                o = metrics.oee_history_row(line["id"], anchor, day_end, model_id=model["id"])
                records.append({"Date": day.strftime("%Y-%m-%d"), "Availability": o["availability"],
                                "Performance": o["performance"], "Quality": o["quality"], "OEE": o["oee"],
                                "Actual": o["actual"], "Defects": o["defects"]})
            df = pd.DataFrame(records)
            st.subheader(f"{area['name']} · {line['name']} · {model['name']} — OEE · {month_start:%B %Y}")
            fig = go.Figure()
            for col in ["Availability", "Performance", "Quality", "OEE"]:
                fig.add_scatter(x=df["Date"], y=df[col], mode="lines+markers", name=col)
            fig.update_yaxes(range=[0, 100], title="Percent")
            fig.update_layout(height=460, margin=dict(t=35, b=20, l=20, r=20))
            st.plotly_chart(fig, width="stretch")
            st.dataframe(df.round(1), width="stretch", hide_index=True)
            st.download_button("⬇️ Download OEE CSV", data=df.to_csv(index=False).encode("utf-8"),
                               file_name=f"{area['name']}_{line['name']}_{model['name']}_{month_start:%Y-%m}_oee.csv",
                               mime="text/csv", key="history_month_oee_csv")

    st.divider()
    st.subheader("Raw tap / adjustment log")
    if basis == "Per Day":
        raw_start = snap["anchor"]
        raw_end = snap["rows"][-1]["end"] if snap["rows"] else snap["anchor"]
    else:
        raw_start = datetime.combine(month_start, datetime.min.time())
        raw_end = datetime.combine(month_end, datetime.min.time())
    with db.get_cursor() as cur:
        cur.execute("""
            SELECT pc.*, u.full_name AS counted_by_name
            FROM product_counts pc LEFT JOIN users u ON u.id=pc.counted_by
            WHERE pc.line_id=%s AND pc.counted_at >= %s AND pc.counted_at < %s
            ORDER BY pc.counted_at
        """, (line["id"], raw_start, raw_end))
        log_rows = cur.fetchall()
    if log_rows:
        ldf = pd.DataFrame([{"Time": r["counted_at"], "Qty": r["qty"], "Source": r["source"],
                             "By": r["counted_by_name"] or "—", "Note": r["note"] or ""} for r in log_rows])
        st.dataframe(ldf, width="stretch", hide_index=True)
    else:
        st.caption("No individual entries logged for this period.")


# ---------------------------------------------------------------------------
# Monthly Defect Summary with actual-model/Base Model grouping and rate chart
# ---------------------------------------------------------------------------
with defect_tab:
    import defect_reporting

    st.subheader("🔍 Defect Summary")
    st.caption("Monthly defect oversight by actual Model or Base Model. Base Model combines related actual models; blank Base Model assignments remain grouped by their actual model name. Defect Rate = total defect quantity ÷ model-attributed test count × 100%.")

    with st.container(border=True):
        if locked_area_id:
            defect_area = db.get_area(locked_area_id)
            st.text_input("Area", value=defect_area["name"], disabled=True, key="history_defect_area_locked")
        else:
            defect_area = st.selectbox("Area", visible_areas, format_func=lambda a: a["name"], key="history_defect_area")

        defect_lines = db.list_lines(area_id=defect_area["id"])
        defect_line_options = [{"id": None, "name": "All Lines"}] + defect_lines
        defect_line = st.selectbox("Line", defect_line_options, format_func=lambda l: l["name"], key="history_defect_line")
        defect_line_id = defect_line["id"]
        model_pool = db.list_models_for_line(defect_line_id, include_archived=True) if defect_line_id else db.list_models_for_area(defect_area["id"], include_archived=True)
        if not model_pool:
            st.info(f"No Models are available in {defect_area['name']} for the selected Line.")
            st.stop()

        ref1, ref2 = st.columns([1, 2])
        with ref1:
            defect_reference = st.selectbox("Reference", ["Base Model", "Actual Model"], key="history_defect_reference")
        if defect_reference == "Base Model":
            group_map = {}
            for m in model_pool:
                label = db.defect_model_group_name(m)
                group_map.setdefault(label.casefold(), label)
            reference_names = sorted(group_map.values(), key=str.casefold)
            selection_options = ["All Base Models"] + reference_names
            all_label = "All Base Models"
        else:
            reference_names = sorted({str(m["name"]) for m in model_pool}, key=str.casefold)
            selection_options = ["All Models"] + reference_names
            all_label = "All Models"
        with ref2:
            defect_model_choice = st.selectbox("Base Model" if defect_reference == "Base Model" else "Actual Model", selection_options, key="history_defect_model")

        today = date.today()
        dc1, dc2 = st.columns(2)
        defect_year = dc1.number_input("Year", min_value=2020, max_value=2100, value=today.year, key="history_defect_year")
        defect_month = dc2.selectbox("Month", list(range(1, 13)), index=today.month - 1,
                                     format_func=lambda m: calendar.month_name[m], key="history_defect_month")

    month_start = datetime(int(defect_year), int(defect_month), 1)
    days_in_month = calendar.monthrange(int(defect_year), int(defect_month))[1]
    month_end = month_start + timedelta(days=days_in_month)
    days = [month_start.date() + timedelta(days=i) for i in range(days_in_month)]
    selected_lines = [l for l in defect_lines if defect_line_id is None or l["id"] == defect_line_id]

    if defect_reference == "Base Model":
        if defect_model_choice == all_label:
            defect_rows = db.defect_totals_by_day_and_model(defect_area["id"], month_start, month_end, line_id=defect_line_id)
            selected_models_for_tests = model_pool
        else:
            selected_models_for_tests = [m for m in model_pool if db.defect_model_group_name(m).casefold() == defect_model_choice.casefold()]
            defect_rows = db.defect_totals_by_day_and_group_code(defect_area["id"], defect_model_choice, month_start, month_end, line_id=defect_line_id)
    else:
        if defect_model_choice == all_label:
            defect_rows = db.defect_totals_by_day_and_actual_model(defect_area["id"], month_start, month_end, line_id=defect_line_id)
            selected_models_for_tests = model_pool
        else:
            selected_models_for_tests = [m for m in model_pool if m["name"] == defect_model_choice]
            selected_model_id = selected_models_for_tests[0]["id"] if selected_models_for_tests else None
            defect_rows = db.defect_totals_by_day_and_actual_model_code(
                defect_area["id"], selected_model_id, month_start, month_end, line_id=defect_line_id
            ) if selected_model_id else []

    ddf = pd.DataFrame(defect_rows) if defect_rows else pd.DataFrame(columns=["day", "model_name", "defect_code", "total_qty"])
    if not ddf.empty:
        ddf["day"] = pd.to_datetime(ddf["day"]).dt.date

    if defect_model_choice == all_label:
        model_labels = sorted({db.defect_model_group_name(m) for m in model_pool}, key=str.casefold) if defect_reference == "Base Model" else sorted({m["name"] for m in model_pool}, key=str.casefold)
        daily_defect_pivot = pd.DataFrame(0, index=days, columns=model_labels, dtype=int)
        if not ddf.empty:
            for _, row in ddf.iterrows():
                day_key = row["day"]
                group_key = str(row.get("model_name") or "")
                if day_key in daily_defect_pivot.index and group_key in daily_defect_pivot.columns:
                    daily_defect_pivot.loc[day_key, group_key] += int(row.get("total_qty") or 0)
        daily_defect_pivot.index.name = "Date"
        table_out = daily_defect_pivot.copy()
        table_out["Total Defects"] = table_out.sum(axis=1)
        total_row = table_out.sum(axis=0)
        total_row.name = "Total"
        table_out = pd.concat([table_out, total_row.to_frame().T])
        table_out.index = table_out.index.map(lambda x: x.strftime("%b %d") if hasattr(x, "strftime") else str(x))
        st.caption(f"Daily defects by {'Base Model' if defect_reference == 'Base Model' else 'actual Model'} — {calendar.month_name[int(defect_month)]} {int(defect_year)}.")
        st.dataframe(table_out, width="stretch", height=min(700, 45 * (days_in_month + 2)))
        st.download_button("⬇️ Download CSV", data=table_out.to_csv().encode("utf-8"),
                           file_name=f"defect_data_{int(defect_year)}-{int(defect_month):02d}.csv",
                           mime="text/csv", key="history_defect_all_csv")
    else:
        defect_codes = sorted(ddf["defect_code"].astype(str).unique()) if not ddf.empty and "defect_code" in ddf.columns else []
        daily_defect_pivot = pd.DataFrame(0, index=days, columns=defect_codes, dtype=int)
        if not ddf.empty:
            for _, row in ddf.iterrows():
                day_key = row["day"]
                code_key = str(row.get("defect_code") or "—")
                if day_key in daily_defect_pivot.index and code_key in daily_defect_pivot.columns:
                    daily_defect_pivot.loc[day_key, code_key] += int(row.get("total_qty") or 0)
        daily_defect_pivot.index.name = "Date"
        table = daily_defect_pivot.T
        table.columns = [f"{calendar.month_abbr[int(defect_month)]}.{d.day}" for d in days]
        table.index.name = "NG Code"
        table["Total"] = table.sum(axis=1)
        total_row = table.sum(axis=0)
        total_row.name = "Total"
        table_out = pd.concat([table, total_row.to_frame().T])
        st.caption(f"Daily NG-code quantities for **{defect_model_choice}** — {calendar.month_name[int(defect_month)]} {int(defect_year)}. When Base Model is selected, the same NG code across all actual models is combined into one series.")
        st.dataframe(table_out, width="stretch", height=min(700, 45 * (len(defect_codes) + 2)))
        file_prefix = "defect_data_base_model" if defect_reference == "Base Model" else "defect_data_actual_model"
        st.download_button("⬇️ Download CSV", data=table_out.to_csv().encode("utf-8"),
                           file_name=f"{file_prefix}_{''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in defect_model_choice)}_{int(defect_year)}-{int(defect_month):02d}.csv",
                           mime="text/csv", key="history_defect_model_csv")

    daily_tests = defect_reporting.daily_test_counts(defect_area["id"], selected_lines, selected_models_for_tests, days)
    rate_df = pd.DataFrame(defect_reporting.make_daily_rate_rows(days, daily_defect_pivot, daily_tests))
    st.subheader("📊 Defects and Defect Rate")
    st.caption("Bars show daily defect quantities (by NG code for a selected model/Base Model, or by model when viewing all). The line is total defect quantity ÷ model-attributed production test count × 100%. Test count uses production history, including First Board / First 5 quantities.")
    chart = go.Figure()
    x_labels = [d.strftime("%b %d") for d in days]
    for category in daily_defect_pivot.columns:
        chart.add_bar(name=str(category), x=x_labels, y=daily_defect_pivot[category].tolist(), yaxis="y")
    chart.add_scatter(name="Defect Rate %", x=x_labels, y=rate_df["Defect Rate %"].tolist(),
                      mode="lines+markers", yaxis="y2", line=dict(width=3), connectgaps=False)
    chart.update_layout(barmode="stack", height=480, margin=dict(t=35, b=35, l=25, r=25),
                        xaxis_title="Day", yaxis=dict(title="Defects (qty)", rangemode="tozero"),
                        yaxis2=dict(title="Defect Rate (%)", overlaying="y", side="right", rangemode="tozero"),
                        legend_title="NG Code / Model", hovermode="x unified")
    st.plotly_chart(chart, width="stretch")
    st.dataframe(rate_df.assign(**{"Defect Rate %": rate_df["Defect Rate %"].round(3)}), width="stretch", hide_index=True)
    st.download_button("⬇️ Download Daily Defect Rate CSV", data=rate_df.to_csv(index=False, na_rep="").encode("utf-8"),
                       file_name=f"defect_rate_{int(defect_year)}-{int(defect_month):02d}.csv",
                       mime="text/csv", key="history_defect_rate_csv")

