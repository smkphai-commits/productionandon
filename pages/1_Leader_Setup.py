from datetime import date, datetime
import pandas as pd
import streamlit as st
import auth, branding, db, metrics, plc_service, sched
branding.apply(); auth.require_role("leader","admin"); auth.sidebar_user_box(); user=auth.current_user()


def _reset_solder_thawing_checkbox(state_key):
    """Clear the per-line thawing confirmation whenever the selected model changes."""
    st.session_state[state_key] = False
st.title("🧑‍💼 Leader Setup — Planning Board")
st.caption("The production shift runs from 07:00 AM to 06:59 AM. Each 07:00 AM starts a new planning queue; previous-shift plans remain in history but are not shown here.")
locked=auth.scoped_area_id(); areas=db.list_areas()
if not areas: st.warning("No Areas set up yet."); st.stop()
area=db.get_area(locked) if locked else st.selectbox("Area",areas,format_func=lambda a:a["name"])
shift_start=db.production_shift_start(); shift_date=shift_start.date(); all_area_lines=db.list_lines(area_id=area["id"]); lines=db.list_lines(area_id=area["id"],active_only=True)
if not all_area_lines: st.info("No Lines set up yet."); st.stop()

# Explicit recovery for plans/changeovers left open from a prior production shift.
st.markdown("### 0. Previous-shift recovery")
st.caption(
    f"If yesterday's production was left active, recover it here before starting today's plan. "
    f"Recovery closes prior-shift workflows at the production-day boundary ({shift_start:%Y-%m-%d %H:%M}); "
    "it does not delete plans or count records and does not automatically close anything."
)
recovery_candidates = []
for recovery_line in all_area_lines:
    recovery_state = db.previous_shift_recovery_state(recovery_line["id"], shift_start)
    if recovery_state.get("requires_recovery"):
        recovery_candidates.append((recovery_line, recovery_state))
if recovery_candidates:
    st.warning("Stale state from a previous production shift was found. Confirm that the prior shift is finished before recovering a line.")
    for recovery_line, recovery_state in recovery_candidates:
        with st.container(border=True):
            st.markdown(f"**🏭 {recovery_line['name']}**")
            for stale_plan in recovery_state.get("active_plans", []):
                if stale_plan.get("started_at"):
                    started_label = stale_plan["started_at"].strftime("%Y-%m-%d %H:%M")
                else:
                    started_label = "time unknown"
                st.write(
                    f"Active from previous shift: Plan #{stale_plan['seq']} · "
                    f"{stale_plan['model_name']} · started {started_label}"
                )
            if recovery_state.get("changeovers"):
                st.write(f"Previous-shift changeovers to retire: {len(recovery_state['changeovers'])}")
            if recovery_state.get("first_board_gates"):
                st.write(f"Unfinished previous-shift 1st Board / 1st 5 checks (kept as historical records): {len(recovery_state['first_board_gates'])}")
            if recovery_state.get("stale_status"):
                st.write(f"Last recorded line status was **{recovery_state['stale_status']['status'].upper()}** before today's shift.")
            confirm_recovery = st.checkbox(
                f"I confirm {recovery_line['name']} is no longer running under yesterday's plan",
                key=f"confirm_previous_shift_recovery_{recovery_line['id']}",
            )
            if st.button(
                f"🧹 Recover {recovery_line['name']} for today's production",
                key=f"recover_previous_shift_{recovery_line['id']}",
                disabled=not confirm_recovery,
                type="primary",
                width="stretch",
            ):
                try:
                    recovered = db.recover_previous_shift_line(
                        recovery_line["id"], user["id"], shift_start=shift_start
                    )
                    st.success(
                        f"{recovery_line['name']} recovered. Closed {recovered['active_closed']} stale active plan(s) "
                        f"and retired {recovered['changeovers_closed']} stale changeover(s). "
                        "Today's production plan can now be started."
                    )
                    st.rerun()
                except Exception as exc:
                    st.error(f"Could not recover {recovery_line['name']}: {exc}")
else:
    st.success("No stale previous-shift production state was found for this Area.")

if not lines:
    st.warning("No lines are currently available for daily running-line activation.")
    inactive_names = [str(x.get("name") or "") for x in all_area_lines if not bool(x.get("active"))]
    if inactive_names:
        st.info(
            "To make these lines selectable, open Admin → Lines, edit each line, and enable "
            "'Available for daily running-line activation (Andon / downtime)'. "
            "Production Planning can remain OFF and OEE can remain No. Affected lines: "
            + ", ".join(inactive_names)
        )
    st.stop()

st.markdown("### 1. Activate today's lines for Andon / downtime monitoring")
st.caption(
    "Select every line that is running today, including downtime-only lines. "
    "For a downtime-only line, Admin → Lines must be set to: availability ON, "
    "Production Planning OFF, and OEE No. It will be activated for Andon / downtime "
    "and Machine Status without receiving a production plan or using Line Board / OEE."
)
already = [
    x for x in db.get_active_lines_today(area["id"], shift_date)
    if bool(x.get("active", 1))
]
existing={x["id"] for x in already}
with st.form("activate_lines"):
    selected=st.multiselect(
        "Lines running today", lines,
        default=[x for x in lines if x["id"] in existing],
        format_func=lambda x: (
            f"{x['name']} — DOWNTIME ONLY (no plan/OEE)"
            if not bool(x.get("planning_enabled", 1)) else x["name"]
        ),
    )
    if st.form_submit_button("Save active lines"):
        db.set_active_lines_today(area["id"],[x["id"] for x in selected],user["id"],shift_date); st.rerun()

active = [
    line for line in db.get_active_lines_today(area["id"], shift_date)
    if bool(line.get("active", 1))
]
planning_active = [line for line in active if bool(line.get("planning_enabled", 1))]

# Plan preparation is intentionally independent of today's Line Board activation.
# This lets Leaders prepare a queue or edit the live target before activating the
# line for production monitoring. Line Board itself still requires daily activation.
planning_board_lines = [
    line for line in lines
    if bool(line.get("planning_enabled", 1))
]
planning_active_ids = {int(line["id"]) for line in planning_active}

st.divider(); st.markdown("### 2. Production planning board")
st.caption(
    "Plan queues can be prepared for any available line with Production Planning enabled. "
    "To make the line available on Line Board for today's production, also select it in "
    "Section 1 (Lines running today). Downtime-only lines do not receive production plans."
)
if not planning_board_lines:
    st.info(
        "No available lines have Production Planning enabled. Check Admin → Lines and enable "
        "Production Planning for the lines that should receive production plans."
    )

for line in planning_board_lines:
    lid = line["id"]
    plans = db.list_plans_for_shift(lid, shift_start=shift_start)
    ap = db.active_plan_for_shift(lid, shift_start=shift_start)
    pending = db.next_pending_plan_for_shift(lid, shift_start=shift_start)
    co = db.get_open_changeover(lid)
    ready = db.get_awaiting_start_changeover(lid)
    first_board = db.get_open_first_board_5(lid)

    with st.container(border=True):
        st.subheader(f"🏭 {line['name']}")
        if lid not in planning_active_ids:
            st.info(
                "Plan preparation is available, but this line is not activated for today's "
                "Line Board. Select it under Section 1 before starting production."
            )

        if ap:
            actual = db.actual_qty_since(lid, metrics.plan_count_start_at(ap))
            planned_qty = float(ap.get("planned_qty") or 0)
            # Streamlit progress accepts only a normalized value from 0.0 to 1.0.
            # Keep the text percentage uncapped so over-target production remains visible.
            raw_progress_ratio = (float(actual or 0) / planned_qty) if planned_qty > 0 else 0.0
            progress_value = max(0.0, min(1.0, raw_progress_ratio))
            progress_label_pct = max(0.0, raw_progress_ratio) * 100.0
            a, b, c = st.columns(3)
            a.metric("Active", f"Plan #{ap['seq']} · {ap['model_name']}")
            b.metric("Progress", f"{actual:,} / {ap['planned_qty']:,} PCS")
            c.metric("Status", "RUNNING" if db.current_line_status(lid) == "running" else "STOPPED")
            st.progress(progress_value, text=f"{progress_label_pct:.0f}% complete")
        elif co:
            elapsed = max(0, int((datetime.now() - co["stopped_at"]).total_seconds()))
            st.warning(
                f"🔄 Changeover in progress — {sched.fmt_hms(elapsed)} · "
                f"From {co.get('from_model_name') or '—'} → "
                f"{co.get('to_model_name') or 'waiting for next plan'}"
            )
        elif ready:
            if bool(line.get("first_board_5_required")):
                if first_board:
                    elapsed = max(0, int((datetime.now() - first_board["first_board_5_started_at"]).total_seconds()))
                    st.info(f"🧪 1st Board / 1st 5 in progress for Plan #{first_board['seq']} · {sched.fmt_hms(elapsed)}")
                else:
                    st.info(
                        f"🟡 Changeover done at {ready['changeover_done_at']:%H:%M:%S}; "
                        "waiting to proceed to 1st Board and 1st 5 confirmation."
                    )
            else:
                st.info(f"🟡 Changeover done at {ready['changeover_done_at']:%H:%M:%S}; waiting for Start production.")
        elif pending:
            st.info(f"⏳ Ready for Plan #{pending['seq']} — {pending['model_name']} · {pending['planned_qty']:,} PCS")
        else:
            st.info("No plan queued.")

        if plans:
            table = []
            for plan_row in plans:
                actual_qty = (
                    db.actual_qty_since(
                        lid,
                        metrics.plan_count_start_at(plan_row),
                        plan_row["completed_at"] or datetime.now(),
                    )
                    if plan_row["started_at"] else 0
                )
                table.append({
                    "Plan": plan_row["seq"],
                    "Model": plan_row["model_name"],
                    "Planned PCS": plan_row["planned_qty"],
                    "Actual PCS": actual_qty,
                    "Status": plan_row["status"],
                    "Started": plan_row["started_at"],
                    "Completed": plan_row["completed_at"],
                })
            st.dataframe(pd.DataFrame(table), width="stretch", hide_index=True)

        # Keep the editor independent from the history-table visibility. Include
        # the direct active/pending lookups as a safeguard if the list result is
        # temporarily incomplete, and never offer completed/cancelled plans.
        editable_by_id = {
            int(plan_row["id"]): plan_row
            for plan_row in plans
            if plan_row.get("status") in ("active", "pending")
        }
        for live_plan in (ap, pending):
            if live_plan and live_plan.get("status") in ("active", "pending"):
                editable_by_id.setdefault(int(live_plan["id"]), live_plan)
        editable_plans = sorted(
            editable_by_id.values(),
            key=lambda item: (0 if item.get("status") == "active" else 1, int(item.get("seq") or 0)),
        )
        if editable_plans:
            st.markdown("**✏️ Edit current running plan / pending plan target**")
            st.caption(
                "Change the planned PCS for the current running model or a succeeding queued plan. "
                "Actual production counts and history are not changed."
            )
            for editable_plan in editable_plans:
                with st.container(border=True):
                    c1, c2, c3 = st.columns([3, 2, 1])
                    status_label = "CURRENT RUNNING MODEL" if editable_plan.get("status") == "active" else "PENDING"
                    c1.write(f"Plan #{editable_plan['seq']} · **{editable_plan['model_name']}** · {status_label}")
                    new_qty = c2.number_input(
                        "Planned PCS / Target",
                        min_value=1,
                        value=int(editable_plan["planned_qty"] or 1),
                        step=1,
                        key=f"edit_plan_qty_{editable_plan['id']}",
                    )
                    if c3.button("💾 Save", key=f"save_plan_qty_{editable_plan['id']}", width="stretch"):
                        try:
                            if db.update_plan_quantity(editable_plan["id"], int(new_qty)):
                                st.success(
                                    f"Plan #{editable_plan['seq']} planned quantity updated to {int(new_qty):,} PCS."
                                )
                                st.rerun()
                            else:
                                st.error("Only active or pending plans can be edited.")
                        except Exception as exc:
                            st.error(f"Could not update planned quantity: {exc}")

        # The daily thawing confirmation defaults to OFF for every new plan.
        # If the first model is already pending or running, allow the Leader to
        # correct the same setting live without stopping the line. metrics.py
        # refreshes the plan row before graph calculations, so this is reflected
        # in the Line Board and email capacity graph on the next refresh.
        first_day_plan = next(
            (
                item for item in sorted(
                    plans,
                    key=lambda row: (int(row.get("seq") or 0), int(row.get("id") or 0)),
                )
                if str(item.get("status") or "").lower() != "cancelled"
            ),
            None,
        )
        if first_day_plan and str(first_day_plan.get("status") or "").lower() in ("pending", "active"):
            first_model_settings = db.get_model(first_day_plan.get("model_id")) if first_day_plan.get("model_id") else None
            if first_model_settings and bool(first_model_settings.get("solder_paste_thawing_required")):
                live_thaw_key = f"leader_live_solder_thaw_{lid}_{first_day_plan['id']}"
                if live_thaw_key not in st.session_state:
                    st.session_state[live_thaw_key] = bool(first_day_plan.get("solder_paste_thawing_applied", 0))
                st.markdown("**Daily solder paste thawing — first model**")
                live_thaw_value = st.checkbox(
                    "Solder paste thawing was conducted for this first model today",
                    key=live_thaw_key,
                    help=(
                        "Default is unchecked (No thawing). You can update this while the line is running. "
                        "When checked, an additional 80 minutes of planned downtime is added to Period 1 "
                        "for the first model. This reduces both the period's ideal PCS target and its "
                        "ideal uptime for Availability."
                    ),
                )
                live_thaw_col, live_thaw_note = st.columns([1, 3])
                if live_thaw_col.button(
                    "Save thawing setting",
                    key=f"save_live_solder_thaw_{lid}_{first_day_plan['id']}",
                    type="primary",
                ):
                    try:
                        updated = db.update_plan_solder_paste_thawing(
                            first_day_plan["id"], live_thaw_value
                        )
                        if updated:
                            st.success(
                                "First-model thawing setting updated. The additional 80-minute planned-downtime adjustment will apply to the Period 1 target and Availability on refresh."
                            )
                            st.rerun()
                        else:
                            st.error(
                                "Could not update thawing. Only the first pending/running model of the day can be changed, and its model must have thawing enabled in Admin."
                            )
                    except Exception as exc:
                        st.error(f"Could not update first-model thawing setting: {exc}")
                live_thaw_note.caption(
                    "Default: No thawing. When checked, the first model receives an additional 80 minutes of planned downtime in Period 1. This affects its expected PCS target, Availability, and the prorated planned-downtime budget used by Performance."
                )

        allowed_models = db.list_models_for_line(lid)
        if allowed_models:
            thaw_checkbox_key = f"leader_solder_thawing_{lid}"
            reset_thaw_key = f"_reset_leader_solder_thawing_{lid}"
            if st.session_state.pop(reset_thaw_key, False):
                st.session_state[thaw_checkbox_key] = False
            # The first non-cancelled plan is the first model of this production
            # day. Only that model can receive the per-day solder-thawing flag.
            first_model_of_day = not any(
                str(item.get("status") or "").lower() in ("pending", "active", "done")
                for item in plans
            )
            selected_model = st.selectbox(
                "Model", allowed_models,
                format_func=lambda item: item["name"],
                key=f"leader_plan_model_{lid}",
                on_change=_reset_solder_thawing_checkbox,
                args=(thaw_checkbox_key,),
            )
            solder_thawing_applied = False
            if first_model_of_day and bool(selected_model.get("solder_paste_thawing_required")):
                solder_thawing_applied = st.checkbox(
                    "Solder paste thawing was conducted for this first model today",
                    value=False,
                    key=thaw_checkbox_key,
                    help=(
                        "When checked, an additional 80 minutes of planned downtime is added to "
                        "the first 2-hour period of the first model. The period's remaining target "
                        "time is then converted to PCS using the model's ideal cycle time."
                    ),
                )
                st.caption(
                    "Checked: Period 1 planned downtime = Admin setting + 80 minutes. "
                    "The full additional 80 minutes is included in Availability ideal uptime; it is also deducted from actual length of run as planned downtime accrues."
                )
            with st.form(f"plan_form_{lid}", clear_on_submit=True):
                c1, c2 = st.columns([2, 1])
                c1.write(f"Selected model: **{selected_model['name']}**")
                plan_qty = c2.number_input("Plan quantity (PCS)", min_value=1, value=100, step=1)
                if st.form_submit_button("➕ Add next plan", type="primary"):
                    try:
                        db.create_plan(
                            lid, selected_model["id"], int(plan_qty), user["id"],
                            solder_paste_thawing_applied=solder_thawing_applied,
                        )
                        st.session_state[reset_thaw_key] = True
                        st.success(f"Plan added for {line['name']}: {selected_model['name']} · {int(plan_qty):,} PCS.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not add production plan: {exc}")
        else:
            st.warning("No models are assigned to this line. Configure model assignments under Admin → Models.")

        for plan_row in [item for item in plans if item["status"] == "pending"]:
            c1, c2 = st.columns([5, 1])
            c1.write(f"Plan #{plan_row['seq']} · **{plan_row['model_name']}** · {plan_row['planned_qty']:,} PCS")
            if c2.button("Remove", key=f"remove_plan_{plan_row['id']}"):
                db.cancel_plan(plan_row["id"], user["id"])
                st.rerun()

st.divider(); st.markdown("### 3. Count reset")
st.caption("Normal Start production automatically resets the dedicated PLC DM using the line's MR. Use this button only for a deliberate manual reset.")
for line in planning_active:
    if st.button(f"♻️ Reset count — {line['name']}",key=f"leader_reset_{line['id']}"):
        if line.get("counting_source") in ("plc","both"): ok,msg=plc_service.reset_plc_and_rebaseline(line["id"],user["id"],note="Leader manual count reset")
        else: ok,msg=plc_service.clear_and_rebaseline(line["id"],user["id"],note="Leader manual count reset")
        (st.success if ok else st.error)(msg); st.rerun()
