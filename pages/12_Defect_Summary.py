from datetime import date, datetime, timedelta
import calendar

import pandas as pd
import streamlit as st

import auth
import branding
import db
import metrics
import defect_reporting
import plotly.graph_objects as go

branding.apply()
auth.require_role("operator", "engineer", "technician", "admin")
auth.sidebar_user_box()
user = auth.current_user()

st.title("🔍 Defect Summary")
st.caption("Log production defects by Model and view defect totals for the selected production plan. These model-specific defect logs are the source for OEE Quality. Defect codes are maintained by Admin per Model.")

areas = db.list_areas()
if not areas:
    st.warning("No Areas are configured yet.")
    st.stop()

locked_area_id = auth.scoped_area_id()
if locked_area_id:
    area = next((a for a in areas if a["id"] == locked_area_id), None)
    if not area:
        st.error("Your account's Area no longer exists. Contact an Admin.")
        st.stop()
else:
    area = st.selectbox("Area", areas, format_func=lambda a: a["name"], key="defect_area")

area_id = area["id"]
shift_start = db.production_shift_start()
active_lines = db.get_active_lines_today(area_id, date.today())
all_area_lines = db.list_lines(area_id=area_id)
active_line_ids = {int(l["id"]) for l in active_lines}

# Include lines that had plans during today's production shift even if the
# Leader has since deactivated them. Inspection may continue after SMT has
# finished and the line is no longer selected for live production monitoring.
plans_by_line_id = {}
for candidate_line in all_area_lines:
    candidate_plans = db.list_plans_for_shift(
        candidate_line["id"], shift_start=shift_start, include_cancelled=False
    )
    if candidate_plans:
        plans_by_line_id[int(candidate_line["id"])] = candidate_plans

lines = [
    l for l in all_area_lines
    if (bool(l.get("planning_enabled", 1)) and int(l["id"]) in active_line_ids)
    or int(l["id"]) in plans_by_line_id
]
if not lines:
    lines = [l for l in active_lines if bool(l.get("planning_enabled", 1))]
if not lines:
    lines = [l for l in all_area_lines if bool(l.get("planning_enabled", 1))]
if not lines:
    st.warning(f"No Lines are available in {area['name']}.")
    st.stop()

line = st.selectbox(
    "Line",
    lines,
    format_func=lambda l: l["name"],
    key="defect_line",
)
line_id = line["id"]

# Defect inspection can continue after a production plan is completed. Offer
# every plan that actually ran during this 07:00-to-07:00 production shift,
# plus a plan whose First Board / First 5 gate is already in progress. This
# lets SMT log inspection rejects against the correct previous model without
# reopening production or changing its production counts.
shift_plans = plans_by_line_id.get(int(line_id)) or db.list_plans_for_shift(
    line_id, shift_start=shift_start, include_cancelled=False
)
active_plan = db.active_plan_for_shift(line_id, shift_start=shift_start)
gate_plan = db.get_open_first_board_5(line_id)
pending_plan = db.next_pending_plan_for_shift(line_id, shift_start=shift_start)
plan_options, default_plan_id = defect_reporting.defect_entry_plan_options(
    shift_plans, active_plan=active_plan, gate_plan=gate_plan, pending_plan=pending_plan
)

if not plan_options:
    st.warning("No production plan is available for defect inspection on this line today. Add a plan from Leader Setup first.")
    st.stop()

plan_by_id = {int(p["id"]): p for p in plan_options}
plan_ids = [int(p["id"]) for p in plan_options]
plan_labels = {
    int(p["id"]): (
        f"Plan #{p.get('seq') or '—'} · {p.get('model_name') or 'Unknown model'} · "
        f"{defect_reporting.defect_plan_status_label(p)}"
    )
    for p in plan_options
}
if len(plan_ids) > 1:
    selected_plan_id = st.selectbox(
        "Inspection plan / model",
        plan_ids,
        index=plan_ids.index(default_plan_id),
        format_func=lambda pid: plan_labels.get(int(pid), str(pid)),
        key=f"defect_inspection_plan_{area_id}_{line_id}_{shift_start:%Y%m%d}",
        help="Select the model whose inspection is being completed. Completed plans from the current production shift remain available for late defect entry.",
    )
else:
    selected_plan_id = plan_ids[0]
    st.caption(f"Inspection plan: {plan_labels[selected_plan_id]}")

current_plan = plan_by_id[int(selected_plan_id)]
model_id = current_plan["model_id"]
model_name = current_plan["model_name"]
plan_id = current_plan["id"]
model_config = db.get_model(model_id) or {"name": model_name}
base_model_group = db.defect_model_group_name(model_config)
plan_status_label = defect_reporting.defect_plan_status_label(current_plan)

if plan_status_label == "RUNNING":
    st.success(f"Selected model: **{model_name}** · Plan **#{current_plan['seq']}** · **RUNNING** · {current_plan['planned_qty']:,} PCS")
elif plan_status_label == "COMPLETED":
    completed_at = current_plan.get("completed_at")
    completed_text = completed_at.strftime("%I:%M %p") if completed_at else "completion time unavailable"
    st.info(
        f"Selected model: **{model_name}** · Plan **#{current_plan['seq']}** · **COMPLETED** at {completed_text}. "
        "Inspection is still open: you can continue logging defects against this completed plan."
    )
elif current_plan.get("first_board_5_started_at"):
    st.info(f"Selected model: **{model_name}** · Plan **#{current_plan['seq']}** · **{plan_status_label}**")
else:
    st.info(f"Next planned model: **{model_name}** · Plan **#{current_plan['seq']}** · **NOT STARTED** · {current_plan['planned_qty']:,} PCS")
st.caption(
    f"Monthly Defect Summary group: **{base_model_group}**. Defects are logged against the selected actual model and production plan, "
    "including plans marked Completed earlier in today's production shift. Late inspection entries do not change production counts; "
    "they remain linked to the original plan/model for defect and plan-quality calculations."
)

codes = db.list_defect_codes(model_id)
if not codes:
    st.warning(
        f"No defect codes are configured for **{model_name}**. Ask an Admin to add them under "
        "Admin → 🔍 Defect Codes."
    )
    st.stop()

code_labels = [
    f"{d['defect_code']} — {d['description']}" if d.get("description") else d["defect_code"]
    for d in codes
]

st.subheader("Log a defect")
with st.form(f"defect_log_form_{plan_id}"):
    choice = st.selectbox("Defect Code", code_labels, key=f"defect_code_pick_{plan_id}")
    quantity = st.number_input("Quantity", min_value=1, value=1, step=1, key=f"defect_qty_input_{plan_id}")
    notes = st.text_area("Notes (optional)", key=f"defect_notes_{plan_id}")
    submitted = st.form_submit_button("Log defect", type="primary")
    if submitted:
        selected_code = codes[code_labels.index(choice)]
        try:
            db.log_defect(
                area_id=area_id,
                line_id=line_id,
                model_id=model_id,
                defect_code_id=selected_code["id"],
                quantity=int(quantity),
                entered_by=user["id"],
                notes=notes.strip() or None,
                plan_id=plan_id,
            )
            st.success(f"Logged {int(quantity)} × {selected_code['defect_code']} for {model_name}.")
            st.rerun()
        except Exception as e:
            st.error(f"Could not log defect: {e}")

st.divider()
st.subheader("Selected plan / model defect totals")
summary = db.defect_summary_for_plan_and_model(plan_id, model_id)
if summary:
    df = pd.DataFrame(summary)
    df.columns = ["Defect Code", "Description", "Total Qty", "Entries"]
    st.dataframe(df[["Defect Code", "Description", "Total Qty", "Entries"]], width="stretch", hide_index=True)
    st.metric("Total defects — selected plan/model", f"{int(df['Total Qty'].sum()):,}")
else:
    st.caption("No defects logged for this selected plan/model yet.")

with st.expander("Defect log entries — selected plan/model", expanded=True):
    rows = db.defects_for_plan_and_model(plan_id, model_id)
    if rows:
        df2 = pd.DataFrame([
            {
                "Time": r["created_at"],
                "Defect Code": r["defect_code"],
                "Description": r.get("description") or "",
                "Qty": r["quantity"],
                "Logged By": r.get("logged_by_name") or "—",
                "Notes": r.get("notes") or "",
            }
            for r in rows
        ])
        st.dataframe(df2, width="stretch", hide_index=True)

        st.markdown("**Made a mistake?** Delete an entry below.")
        entry_labels = [
            f"#{r['id']} — {r['created_at']:%Y-%m-%d %I:%M:%S %p} — {r['defect_code']} ×{r['quantity']} (by {r.get('logged_by_name') or '—'})"
            for r in rows
        ]
        del_pick = st.selectbox("Select an entry to delete", entry_labels, key=f"del_defect_pick_{area_id}_{line_id}_{plan_id}")
        del_match = rows[entry_labels.index(del_pick)]
        confirm_key = f"confirm_delete_defect_{area_id}_{line_id}_{plan_id}"
        confirmed = st.session_state.get(confirm_key, False)
        if not confirmed:
            if st.button("🗑️ Delete this entry", key=f"delete_defect_btn_{plan_id}"):
                st.session_state[confirm_key] = True
                st.rerun()
        else:
            st.warning(f"Delete **{del_pick}**? This cannot be undone and will reduce the defect total.")
            c1, c2 = st.columns(2)
            if c1.button("✅ Yes, delete it", type="primary", key="delete_defect_confirm"):
                try:
                    db.delete_defect_log(del_match["id"])
                    st.session_state[confirm_key] = False
                    st.success("Defect entry deleted.")
                    st.rerun()
                except Exception as e:
                    st.error(f"Could not delete the defect entry: {e}")
            if c2.button("Cancel", key="delete_defect_cancel"):
                st.session_state[confirm_key] = False
                st.rerun()
    else:
        st.caption("No entries yet.")

st.caption("Defect logs are permanently stored by Area, Line, actual Model, and production Plan for model-specific input and OEE quality.")


st.divider()
st.subheader("📅 Monthly Base Model / Actual Model Defect Summary")
st.caption("Choose Base Model to consolidate related actual models, or Actual Model to view one model only. This affects only the Defect Summary view, not defect logging or email reports.")
line_models_for_summary = db.list_models_for_line(line_id, include_archived=True)
if line_models_for_summary:
    sr1, sr2 = st.columns([1, 2])
    with sr1:
        monthly_reference = st.selectbox("Reference", ["Base Model", "Actual Model"], key=f"defect_monthly_reference_{area_id}_{line_id}")

    if monthly_reference == "Base Model":
        _summary_groups_by_key = {}
        for _model in line_models_for_summary:
            _group_name = db.defect_model_group_name(_model)
            if _group_name:
                _summary_groups_by_key.setdefault(_group_name.casefold(), _group_name)
        summary_group_names = sorted(_summary_groups_by_key.values(), key=str.casefold)
    else:
        summary_group_names = sorted({str(m["name"]) for m in line_models_for_summary}, key=str.casefold)

    default_name = base_model_group if monthly_reference == "Base Model" else model_name
    default_group_index = summary_group_names.index(default_name) if default_name in summary_group_names else 0
    with sr2:
        summary_group = st.selectbox(
            "Base Model" if monthly_reference == "Base Model" else "Actual Model",
            summary_group_names,
            index=default_group_index,
            key=f"defect_monthly_group_{area_id}_{line_id}_{monthly_reference.lower().replace(' ', '_')}",
        )

    today = date.today()
    sg1, sg2 = st.columns([1, 1])
    with sg1:
        summary_year = st.number_input("Year", min_value=2020, max_value=2100, value=today.year, step=1, key=f"defect_monthly_year_{area_id}_{line_id}")
    with sg2:
        summary_month = st.selectbox("Month", list(range(1, 13)), index=today.month - 1, format_func=lambda m: calendar.month_name[m], key=f"defect_monthly_month_{area_id}_{line_id}")
    summary_start = datetime(int(summary_year), int(summary_month), 1)
    summary_end = summary_start + timedelta(days=calendar.monthrange(int(summary_year), int(summary_month))[1])
    summary_days = [summary_start.date() + timedelta(days=i) for i in range(calendar.monthrange(int(summary_year), int(summary_month))[1])]

    if monthly_reference == "Base Model":
        summary_models = [m for m in line_models_for_summary if db.defect_model_group_name(m).casefold() == summary_group.casefold()]
        monthly_rows = db.defect_totals_by_day_and_group_code(area_id, summary_group, summary_start, summary_end, line_id=line_id)
    else:
        summary_models = [m for m in line_models_for_summary if m["name"] == summary_group]
        summary_model_id = summary_models[0]["id"] if summary_models else None
        monthly_rows = db.defect_totals_by_day_and_actual_model_code(area_id, summary_model_id, summary_start, summary_end, line_id=line_id) if summary_model_id else []

    monthly_df = pd.DataFrame(monthly_rows) if monthly_rows else pd.DataFrame(columns=["day", "defect_code", "total_qty"])
    if not monthly_df.empty:
        monthly_df["day"] = pd.to_datetime(monthly_df["day"]).dt.date
    codes = sorted(monthly_df["defect_code"].astype(str).unique()) if not monthly_df.empty else []
    monthly_pivot = pd.DataFrame(0, index=summary_days, columns=codes, dtype=int)
    if not monthly_df.empty:
        for _, row in monthly_df.iterrows():
            d = row["day"]
            code = str(row.get("defect_code") or "—")
            if d in monthly_pivot.index and code in monthly_pivot.columns:
                monthly_pivot.loc[d, code] += int(row.get("total_qty") or 0)
    monthly_pivot.index.name = "Date"

    if not monthly_df.empty:
        table = monthly_pivot.T
        table.columns = [f"{calendar.month_abbr[int(summary_month)]}.{d.day}" for d in summary_days]
        table.index.name = "NG Code"
        table["Total"] = table.sum(axis=1)
        total_row = table.sum(axis=0)
        total_row.name = "Total"
        table_out = pd.concat([table, total_row.to_frame().T])
        st.dataframe(table_out, width="stretch", height=min(600, 42 * (len(table_out) + 1)))
        st.download_button(
            "⬇️ Download Monthly CSV",
            data=table_out.to_csv().encode("utf-8"),
            file_name=f"defect_summary_{''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in summary_group)}_{int(summary_year)}-{int(summary_month):02d}.csv",
            mime="text/csv",
            key=f"defect_monthly_csv_{area_id}_{line_id}_{monthly_reference}",
        )
    else:
        st.info(f"No defect entries for {summary_group} in {calendar.month_name[int(summary_month)]} {int(summary_year)} yet. The graph can still show test count and defect rate for production days.")

    summary_test_counts = defect_reporting.daily_test_counts(area_id, [line], summary_models, summary_days)
    summary_rate_df = pd.DataFrame(defect_reporting.make_daily_rate_rows(summary_days, monthly_pivot, summary_test_counts))
    st.subheader("📊 Defects and Defect Rate")
    st.caption("Bars show daily quantities for each NG code; the line shows total defect quantity ÷ production test count × 100%. Base Model mode combines the same NG code across all actual models assigned to that Base Model.")
    monthly_fig = go.Figure()
    x_labels = [d.strftime("%b %d") for d in summary_days]
    for code in monthly_pivot.columns:
        monthly_fig.add_bar(name=str(code), x=x_labels, y=monthly_pivot[code].tolist())
    monthly_fig.add_scatter(name="Defect Rate %", x=x_labels, y=summary_rate_df["Defect Rate %"].tolist(),
                            mode="lines+markers", yaxis="y2", line=dict(width=3), connectgaps=False)
    monthly_fig.update_layout(barmode="stack", height=450, margin=dict(t=35, b=35, l=25, r=25),
                              xaxis_title="Day", yaxis=dict(title="Defects (qty)", rangemode="tozero"),
                              yaxis2=dict(title="Defect Rate (%)", overlaying="y", side="right", rangemode="tozero"),
                              legend_title="NG Code / Rate", hovermode="x unified")
    st.plotly_chart(monthly_fig, width="stretch")
    st.dataframe(summary_rate_df.assign(**{"Defect Rate %": summary_rate_df["Defect Rate %"].round(3)}), width="stretch", hide_index=True)
    st.download_button("⬇️ Download Daily Defect Rate CSV", data=summary_rate_df.to_csv(index=False, na_rep="").encode("utf-8"),
                       file_name=f"defect_rate_{''.join(ch if ch.isalnum() or ch in '-_' else '_' for ch in summary_group)}_{int(summary_year)}-{int(summary_month):02d}.csv",
                       mime="text/csv", key=f"defect_monthly_rate_csv_{area_id}_{line_id}_{monthly_reference}")
else:
    st.info("No models are assigned to this Line yet.")
