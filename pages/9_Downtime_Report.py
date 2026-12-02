from datetime import date, datetime, time, timedelta
import base64

import pandas as pd
import streamlit as st

import auth
import branding
import db
import downtime_reporting
import legacy_downtime_import

branding.apply()
auth.require_login()
auth.sidebar_user_box()
user = auth.current_user()

st.title("📝 Downtime Report")
st.caption(
    "The Official Downtime Register contains Engineer-approved manual submissions, Technician-submitted Andon events approved by an Engineer, and clearly labeled legacy imports. "
    "Legacy imports retain historical workbook data without being represented as Engineer-approved. Approved Andon events also remain in Raw Andon Logs."
)

areas = db.list_areas()
if not areas:
    st.info("No Areas are configured yet.")
    st.stop()
# Technician accounts must always use their assigned Area. They are not
# offered an Area selector, even if their account is incorrectly configured
# without one. Other area-scoped accounts are likewise locked to their Area.
locked_area_id = auth.scoped_area_id()
if user.get("role") == "technician":
    if not user.get("area_id"):
        st.error("This Technician account has no Area assigned. Ask Admin to assign an Area before entering downtime.")
        st.stop()
    locked_area_id = user["area_id"]
if locked_area_id:
    area = next((a for a in areas if int(a["id"]) == int(locked_area_id)), None)
    if not area:
        st.error("Your account's assigned Area no longer exists.")
        st.stop()
    st.caption(f"Area: **{area['name']}** · Automatically assigned from your account")
else:
    area = st.selectbox("Area", areas, format_func=lambda x: x["name"], key="official_downtime_area")
area_id = int(area["id"])


def _time_label(v):
    return v.strftime("%Y-%m-%d %H:%M") if v else "—"


def _hours_between(a, b):
    if not a or not b:
        return 0.0
    return max(0.0, (b - a).total_seconds() / 3600.0)


tab_input, tab_register, tab_reports, tab_fy_trend, tab_legacy_import, tab_email = st.tabs([
    "✍️ Manual Input", "📚 Official Register", "📊 Monthly Cumulative / FY",
    "📈 FY Monthly Trend", "📥 Legacy Data Import", "📧 Email Reporting"
])

# ---------------------------------------------------------------------------
# Manual input: a manual report is submitted directly to the Official Register.
# Technician Andon reports enter the same register only after Engineer approval.
# ---------------------------------------------------------------------------
with tab_input:
    st.subheader(f"Manual Downtime Entry — {area['name']}")
    st.caption(
        "Select the Line and a Machine already registered under that Line. "
        "Downtime duration is calculated automatically as you enter or change the times. "
        "Submitted manual reports appear in the daily mail under the separate 'Downtime Reports' table; "
        "pending entries are clearly marked until Engineer approval."
    )
    lines = db.list_lines(area_id=area_id)
    leaders = db.list_area_leaders(area_id)
    if not lines:
        st.warning("No lines are registered for this Area.")
    elif not leaders:
        st.warning(f"No active Leader account is assigned to {area['name']}. Ask Admin to assign a Leader to this Area.")
    else:
        line = st.selectbox(
            "Line", lines, format_func=lambda x: x["name"],
            key=f"manual_dt_line_{area_id}"
        )
        machines = db.list_machines(line_id=line["id"])
        if not machines:
            st.warning("No machines are registered on this Line. Register the machine under Admin → Machines first.")
        else:
            leader = st.selectbox(
                "Leader", leaders,
                format_func=lambda x: x.get("full_name") or x.get("username"),
                key=f"manual_dt_leader_{area_id}"
            )
            machine = st.selectbox(
                "Machine", machines,
                format_func=lambda x: x["name"],
                key=f"manual_dt_machine_{area_id}_{line['id']}"
            )
            today = date.today()
            now_dt = datetime.now().replace(second=0, microsecond=0)
            st.markdown("#### Downtime occurrence")
            c1, c2 = st.columns(2)
            reported_date = c1.date_input(
                "Downtime start date", value=today, key=f"manual_dt_start_date_{area_id}"
            )
            reported_time = c2.time_input(
                "Downtime start time", value=time(8, 0), key=f"manual_dt_start_time_{area_id}"
            )
            c3, c4 = st.columns(2)
            responded_date = c3.date_input(
                "Time responded date", value=today, key=f"manual_dt_respond_date_{area_id}"
            )
            responded_time = c4.time_input(
                "Time responded", value=time(8, 5), key=f"manual_dt_respond_time_{area_id}"
            )
            c5, c6 = st.columns(2)
            repair_end_date = c5.date_input(
                "Repair completed date", value=today, key=f"manual_dt_end_date_{area_id}"
            )
            repair_end_time = c6.time_input(
                "Repair completed time", value=now_dt.time(), key=f"manual_dt_end_time_{area_id}"
            )

            reported_at = datetime.combine(reported_date, reported_time)
            responded_at = datetime.combine(responded_date, responded_time)
            repair_end_at = datetime.combine(repair_end_date, repair_end_time)
            downtime_seconds = (repair_end_at - reported_at).total_seconds()
            repair_seconds = (repair_end_at - responded_at).total_seconds()

            def _duration_label(total_seconds):
                if total_seconds < 0:
                    return "Invalid time sequence"
                total_minutes = int(total_seconds // 60)
                hours, minutes = divmod(total_minutes, 60)
                return f"{hours} hr {minutes:02d} min ({total_minutes:,} min)"

            d1, d2 = st.columns(2)
            d1.metric("Calculated downtime duration", _duration_label(downtime_seconds))
            d2.metric("Calculated repair time", _duration_label(repair_seconds))
            st.caption("Downtime = Repair completed − Downtime start. Repair time = Repair completed − Time responded.")

            details = st.text_area(
                "Downtime details", placeholder="Describe the failure / downtime reason...",
                key=f"manual_dt_details_{area_id}"
            )
            action = st.text_area(
                "Action taken", placeholder="Describe troubleshooting, repair, and corrective action...",
                key=f"manual_dt_action_{area_id}"
            )
            submitted = st.button(
                "📥 Submit for Engineer Approval", type="primary", width="stretch",
                key=f"manual_dt_submit_{area_id}"
            )
            if submitted:
                if not details.strip():
                    st.error("Downtime details are required.")
                elif downtime_seconds <= 0:
                    st.error("Repair completion must be later than the downtime start time. Check both dates and times.")
                elif responded_at < reported_at or responded_at > repair_end_at:
                    st.error("Time responded must be between downtime start and repair completion.")
                else:
                    try:
                        record_id = db.create_manual_downtime_report(
                            area_id=area_id,
                            line_id=line["id"],
                            machine_id=machine["id"],
                            reported_at=reported_at,
                            time_responded=responded_at,
                            repair_end_at=repair_end_at,
                            downtime_details=details.strip(),
                            action_taken=action.strip(),
                            reported_by_name=user["full_name"],
                            created_by=user["id"],
                            leader_name=leader.get("full_name") or leader.get("username"),
                        )
                        st.success(f"Manual downtime report #{record_id} submitted. Calculated downtime: {_duration_label(downtime_seconds)}. It will become official after Engineer approval.")
                        st.rerun()
                    except Exception as exc:
                        st.error(f"Could not save manual downtime report: {type(exc).__name__}: {exc}")

    st.divider()
    st.subheader("My / Area Manual Submissions")
    my_rows = db.list_official_downtime_records(area_id=area_id, source_type="manual", limit=500)
    if not my_rows:
        st.caption("No manual downtime submissions for this Area yet.")
    else:
        view_rows = []
        for r in my_rows:
            repair_start = r.get("repair_start_at") or r.get("time_responded")
            view_rows.append({
                "ID": r["id"], "Machine": r["machine_name"], "Line": r["line_name"],
                "Leader": r.get("leader_name") or "—",
                "Reported At": r["reported_at"], "Downtime Details": r.get("downtime_details") or "",
                "Action Taken": r.get("action_taken") or "",
                "Start of Repair Time": repair_start,
                "End of Repair Time": r.get("repair_end_at"),
                "Total Repair Time (hr)": round(_hours_between(repair_start, r.get("repair_end_at")), 2),
                "Downtime (hr)": round(_hours_between(r.get("reported_at"), r.get("repair_end_at")), 2),
                "Status": str(r.get("approval_status") or "").title(),
                "Entered By": r.get("created_by_full_name") or r.get("reported_by_name") or "—",
                "Engineer Comment": r.get("engineer_comment") or "",
            })
        st.dataframe(pd.DataFrame(view_rows), width="stretch", hide_index=True)
        editable = [r for r in my_rows if r.get("approval_status") in ("pending", "rejected")]
        if editable:
            selected = st.selectbox(
                "Correct a pending / rejected manual report",
                editable,
                format_func=lambda r: f"#{r['id']} · {r['machine_name']} · {r['reported_at']:%Y-%m-%d %H:%M} · {r['approval_status'].title()}",
                key=f"manual_dt_edit_select_{area_id}",
            )
            with st.expander("Edit selected submission", expanded=False):
                edit_leaders = db.list_area_leaders(area_id)
                with st.form(f"edit_manual_dt_{selected['id']}"):
                    rd = st.date_input("Reported date", value=selected["reported_at"].date())
                    rt = st.time_input("Reported time", value=selected["reported_at"].time())
                    rs = selected.get("repair_start_at") or selected["reported_at"]
                    re = selected.get("repair_end_at") or selected["reported_at"]
                    sd = st.date_input("Time responded date", value=rs.date())
                    stime = st.time_input("Time responded", value=rs.time())
                    ed = st.date_input("Repair completed date", value=re.date())
                    etime = st.time_input("Repair completed time", value=re.time())
                    edit_leader = st.selectbox(
                        "Leader", edit_leaders,
                        index=next((i for i, x in enumerate(edit_leaders) if x.get("full_name") == selected.get("leader_name")), 0),
                        format_func=lambda x: x.get("full_name") or x.get("username"),
                        key=f"edit_manual_dt_leader_{selected['id']}",
                    ) if edit_leaders else None
                    det = st.text_area("Downtime details", value=selected.get("downtime_details") or "")
                    act = st.text_area("Action taken", value=selected.get("action_taken") or "")
                    save_correction = st.form_submit_button("Save correction and resend to Engineer", type="primary")
                if save_correction:
                    try:
                        ok = db.update_manual_downtime_report(
                            selected["id"], datetime.combine(rd, rt), datetime.combine(sd, stime),
                            datetime.combine(ed, etime), det.strip(), act.strip(),
                            leader_name=(edit_leader.get("full_name") or edit_leader.get("username")) if edit_leader else None,
                        )
                        if ok:
                            st.success("Corrected and returned to Pending Engineer Approval.")
                        else:
                            st.warning("This entry can no longer be edited.")
                        st.rerun()
                    except Exception as exc:
                        st.error(str(exc))
                with st.form(f"delete_manual_dt_{selected['id']}"):
                    delete_confirm = st.checkbox("Confirm permanent deletion of this pending / rejected manual report")
                    delete_manual = st.form_submit_button("Delete manual submission")
                if delete_manual:
                    if not delete_confirm:
                        st.error("Please confirm deletion.")
                    elif db.delete_manual_downtime_report(selected["id"]):
                        st.success("Manual submission deleted.")
                        st.rerun()
                    else:
                        st.warning("This submission can no longer be deleted.")

# ---------------------------------------------------------------------------
# Official register: approved items only count as official. Pending/rejected
# submissions are also listed separately for transparency.
# ---------------------------------------------------------------------------
with tab_register:
    st.subheader(f"Official Downtime Register — {area['name']}")
    register_today = date.today()
    register_fy_start = date(register_today.year if register_today.month >= 4 else register_today.year - 1, 4, 1)
    date_from = st.date_input("Register from", value=register_fy_start, key=f"official_register_from_{area_id}")
    date_to = st.date_input("Register to", value=register_today, key=f"official_register_to_{area_id}")
    if date_from > date_to:
        st.error("From date cannot be later than To date.")
    else:
        approved = db.list_official_downtime_records(
            area_id=area_id, approval_status=["approved", "legacy_imported"], source_type=["manual", "andon", "legacy"],
            date_from=datetime.combine(date_from, time.min),
            date_to=datetime.combine(date_to, time.max), limit=10000,
        )
        pending_rejected = db.list_official_downtime_records(
            area_id=area_id, approval_status=["pending", "rejected"], source_type="manual",
            date_from=datetime.combine(date_from, time.min),
            date_to=datetime.combine(date_to, time.max), limit=10000,
        )
        if approved:
            official_rows = []
            for r in approved:
                official_rows.append({
                    "ID": r["id"],
                    "Source": ("Legacy Import" if r.get("source_type") == "legacy" else "Andon (Technician)" if r.get("source_type") == "andon" else "Manual"),
                    "Status": ("Legacy Imported — not Engineer reviewed" if r.get("approval_status") == "legacy_imported" else "Engineer Approved — Andon" if r.get("source_type") == "andon" else "Engineer Approved"),
                    "Workbook Area": r.get("legacy_area_name") or "",
                    "Workbook Month": r.get("legacy_month") or "",
                    "Workbook Section": r.get("legacy_section") or "",
                    "Workbook Remarks": r.get("legacy_remarks") or "",
                    "Source File": r.get("source_file_name") or "",
                    "Source Sheet / Row": (f"{r.get('legacy_source_sheet')}!{r.get('legacy_source_row')}" if r.get("legacy_source_sheet") else ""),
                    "Area": r["area_name"], "Line": r["line_name"], "Machine": r["machine_name"],
                    "Leader": r.get("leader_name") or "—",
                    "Reported At": r["reported_at"], "Time Responded": r.get("time_responded"),
                    "Downtime Details": r["downtime_details"], "Action Taken": r.get("action_taken"),
                    "Start of Repair Time": r.get("repair_start_at") or r.get("time_responded"),
                    "End of Repair Time": r["repair_end_at"],
                    "Total Repair Time (hr)": round(_hours_between(r.get("repair_start_at") or r.get("time_responded"), r["repair_end_at"]), 2),
                    "Technician": r.get("technician_name"),
                    "Downtime (hr)": round(_hours_between(r["reported_at"], r["repair_end_at"]), 2),
                    "Engineer": r.get("engineer_name") or "—",
                })
            df = pd.DataFrame(official_rows)
            st.metric("Official occurrences", len(df))
            st.dataframe(df, width="stretch", hide_index=True)
            st.download_button(
                "⬇️ Export Official Register CSV", df.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"official_downtime_{area['name'].replace(' ','_')}_{date_from:%Y%m%d}_{date_to:%Y%m%d}.csv",
                mime="text/csv", key=f"official_register_csv_{area_id}",
            )
        else:
            st.info("No Official Downtime records in this period.")
        if pending_rejected:
            st.markdown("#### Not yet official — awaiting / returned by Engineer")
            st.dataframe(pd.DataFrame([{
                "ID": r["id"], "Machine": r["machine_name"], "Line": r["line_name"],
                "Source": r["source_type"], "Reported At": r["reported_at"],
                "Status": r["approval_status"].title(), "Engineer Comment": r.get("engineer_comment") or "",
            } for r in pending_rejected]), width="stretch", hide_index=True)

# ---------------------------------------------------------------------------
# Cumulative monthly and FY reporting. Data source is approved official register.
# ---------------------------------------------------------------------------
with tab_reports:
    st.subheader(f"Official Downtime Analysis — {area['name']}")
    period_choice = st.radio("Reporting basis", ["Monthly cumulative", "Fiscal Year"], horizontal=True, key=f"official_dt_basis_{area_id}")
    today = date.today()
    if period_choice == "Monthly cumulative":
        c1, c2 = st.columns(2)
        year = c1.number_input("Year", min_value=2000, max_value=2100, value=today.year, step=1, key=f"official_dt_month_year_{area_id}")
        month = c2.selectbox("Month", list(range(1, 13)), index=today.month - 1, format_func=lambda m: date(2000, m, 1).strftime("%B"), key=f"official_dt_month_month_{area_id}")
        selected_month = date(int(year), int(month), 1)
        if selected_month.year == today.year and selected_month.month == today.month:
            period_end = today
        else:
            if selected_month.month == 12:
                period_end = date(selected_month.year + 1, 1, 1) - timedelta(days=1)
            else:
                period_end = date(selected_month.year, selected_month.month + 1, 1) - timedelta(days=1)
        period_start = selected_month
        label = f"{selected_month:%B %Y} · Cumulative"
    else:
        default_start = downtime_reporting.fiscal_start_year(today)
        fy_start_year = st.selectbox("Fiscal Year", list(range(2000, 2101)), index=default_start - 2000,
                                     format_func=downtime_reporting.fiscal_year_label, key=f"official_dt_fy_{area_id}")
        period_start = date(int(fy_start_year), 4, 1)
        period_end = min(date(int(fy_start_year) + 1, 3, 31), today if date(int(fy_start_year), 4, 1) <= today else date(int(fy_start_year) + 1, 3, 31))
        label = downtime_reporting.fiscal_year_label(fy_start_year)

    if period_start > period_end:
        st.info("The selected reporting period is in the future.")
    else:
        raw_df = downtime_reporting.records_dataframe(area_id, period_start, period_end)
        summary_df = downtime_reporting.machine_summary(raw_df)
        total_occ = len(raw_df)
        total_repair = float(raw_df["Repair Time (hr)"].sum()) if not raw_df.empty else 0.0
        average_repair = total_repair / total_occ if total_occ else 0.0
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Occurrences", f"{total_occ:,}")
        k2.metric("Total repair time", f"{total_repair:,.2f} hr")
        k3.metric("Average repair / occurrence", f"{average_repair:,.2f} hr")
        k4.metric("Machines affected", f"{raw_df['Machine'].nunique() if not raw_df.empty else 0}")
        st.caption(f"{label} · {period_start:%Y-%m-%d} to {period_end:%Y-%m-%d} · Engineer-approved manual and Andon + Legacy Imported historical records")
        st.markdown("#### Machine summary and ranking — based on repair time")
        if summary_df.empty:
            st.info("No official downtime records for this period.")
        else:
            st.dataframe(summary_df, width="stretch", hide_index=True)
            st.markdown("#### Largest contributors by total repair time")
            st.dataframe(summary_df.sort_values(["Repair Time (hr)", "Occurrences"], ascending=[False, False]).head(10), width="stretch", hide_index=True)
            st.markdown("#### Largest contributors by number of occurrences")
            st.dataframe(summary_df.sort_values(["Occurrences", "Repair Time (hr)"], ascending=[False, False]).head(10), width="stretch", hide_index=True)
            st.download_button(
                "⬇️ Export Machine Downtime Ranking CSV", summary_df.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"official_downtime_{area['name'].replace(' ','_')}_{period_start:%Y%m%d}_{period_end:%Y%m%d}.csv",
                mime="text/csv", key=f"official_dt_rank_csv_{area_id}_{period_choice}_{period_start}",
            )
        if not raw_df.empty:
            with st.expander("Official detail records", expanded=False):
                st.dataframe(raw_df, width="stretch", hide_index=True)

# ---------------------------------------------------------------------------
# Fiscal-year monthly downtime trend for the selected Area.
# ---------------------------------------------------------------------------
with tab_fy_trend:
    st.subheader(f"Fiscal Year Monthly Downtime — {area['name']}")
    today_fy = date.today()
    default_fy_start = downtime_reporting.fiscal_start_year(today_fy)
    fy_start_year = st.selectbox(
        "Fiscal Year (April–March)",
        list(range(2000, 2101)),
        index=default_fy_start - 2000,
        format_func=downtime_reporting.fiscal_year_label,
        key=f"official_dt_trend_fy_{area_id}",
    )
    fy_label = downtime_reporting.fiscal_year_label(fy_start_year)
    fy_summary, fy_records = downtime_reporting.fiscal_monthly_summary(area_id, fy_start_year)
    fy_total_downtime = float(fy_summary["Downtime (hr)"].sum()) if not fy_summary.empty else 0.0
    fy_total_occurrences = int(fy_summary["Occurrences"].sum()) if not fy_summary.empty else 0
    elapsed_fy_months = 12
    if int(fy_start_year) == default_fy_start:
        elapsed_fy_months = max(1, (today_fy.year - int(fy_start_year)) * 12 + today_fy.month - 4 + 1)
        elapsed_fy_months = min(12, elapsed_fy_months)
    avg_monthly_downtime = fy_total_downtime / float(elapsed_fy_months)
    if not fy_summary.empty and fy_summary["Downtime (hr)"].max() > 0:
        peak = fy_summary.loc[fy_summary["Downtime (hr)"].idxmax()]
        peak_month_label = f"{peak['Month']} · {float(peak['Downtime (hr)']):,.2f} hr"
    else:
        peak_month_label = "—"
    k1, k2, k3, k4 = st.columns(4)
    k1.metric(f"{fy_label} total downtime", f"{fy_total_downtime:,.2f} hr")
    k2.metric("Downtime occurrences", f"{fy_total_occurrences:,}")
    k3.metric("Average / elapsed month", f"{avg_monthly_downtime:,.2f} hr")
    k4.metric("Highest month", peak_month_label)
    st.caption(
        f"{fy_label}: April 1, {int(fy_start_year)} through March 31, {int(fy_start_year) + 1}. "
        "Includes Engineer-approved manual and Andon records plus Legacy Imported records for this Area. Unapproved Raw Andon events are excluded."
    )
    st.markdown("#### Monthly total downtime (hours)")
    import plotly.express as px
    downtime_fig = px.bar(
        fy_summary, x="Month", y="Downtime (hr)", text="Downtime (hr)",
        title=f"{area['name']} — {fy_label} Monthly Downtime",
    )
    downtime_fig.update_traces(texttemplate="%{y:.2f}", textposition="outside", cliponaxis=False)
    downtime_fig.update_layout(
        xaxis_title="Fiscal month (April–March)", yaxis_title="Downtime (hours)",
        yaxis_rangemode="tozero", margin=dict(l=20, r=20, t=55, b=20),
    )
    st.plotly_chart(downtime_fig, width="stretch")

    st.markdown("#### Monthly occurrence trend")
    occurrence_fig = px.line(
        fy_summary, x="Month", y="Occurrences", markers=True,
        title=f"{area['name']} — {fy_label} Downtime Occurrences",
    )
    occurrence_fig.update_layout(
        xaxis_title="Fiscal month (April–March)", yaxis_title="Occurrences",
        yaxis_rangemode="tozero", margin=dict(l=20, r=20, t=55, b=20),
    )
    st.plotly_chart(occurrence_fig, width="stretch")
    st.dataframe(
        fy_summary[["Month", "Occurrences", "Downtime (hr)", "Repair Time (hr)"]],
        width="stretch", hide_index=True,
    )
    st.download_button(
        "⬇️ Export FY Monthly Downtime Summary (CSV)",
        fy_summary[["Month", "Occurrences", "Downtime (hr)", "Repair Time (hr)"]].to_csv(index=False).encode("utf-8-sig"),
        file_name=f"{area['name'].replace(' ', '_')}_{fy_label}_Monthly_Downtime.csv",
        mime="text/csv", key=f"official_dt_trend_export_{area_id}_{fy_start_year}",
    )
    if not fy_records.empty:
        with st.expander("Official records included in the selected FY", expanded=False):
            st.dataframe(fy_records, width="stretch", hide_index=True)
    st.info(
        "Legacy workbook rows contain the calendar date and total repair minutes, but not the original time-of-day "
        "or time-responded value. Their imported duration is preserved exactly and used as the historical downtime "
        "basis; those rows are labeled Legacy Import in the Official Register."
    )


# ---------------------------------------------------------------------------
# Controlled legacy Excel migration. Imported records are clearly labeled and
# are not represented as Engineer-approved. The unique import key prevents
# duplicate re-imports of the same workbook rows.
# ---------------------------------------------------------------------------
with tab_legacy_import:
    st.subheader(f"Migrate Legacy Downtime Workbook — {area['name']}")
    if user.get("role") not in ("admin", "engineer", "manager"):
        st.warning("Legacy downtime migration is restricted to Admin, Engineer, and Manager accounts.")
    else:
        st.caption(
            "Upload the monthly RC downtime-monitoring workbook. Rows are imported as Legacy Import records "
            "in the Official Downtime Register, not as Engineer-approved manual reports. Machine matching "
            "ignores punctuation (including #) and leading zeros in machine numbers. XLSX parsing uses "
            "Python's built-in ZIP/XML support and does not require openpyxl."
        )
        st.warning(
            "The legacy workbook contains a date and Total Repair Time in minutes, but no original time-of-day "
            "or time-responded values. The importer preserves the exact duration and uses date-only midnight "
            "placeholders. Do not treat the reconstructed times as actual event timestamps."
        )
        legacy_file = st.file_uploader(
            "Upload legacy downtime workbook (.xlsx)", type=["xlsx"],
            key=f"legacy_dt_upload_{area_id}",
        )
        if legacy_file is not None:
            legacy_parse_error = None
            try:
                legacy_records, legacy_issues, legacy_sheets = legacy_downtime_import.parse_legacy_downtime_workbook(legacy_file.getvalue())
            except Exception as exc:
                legacy_records, legacy_issues, legacy_sheets = [], [], []
                legacy_parse_error = exc
                st.error(f"Could not read the legacy workbook: {type(exc).__name__}: {exc}")

            if legacy_parse_error is None and legacy_records:
                source_areas = sorted({r["source_area"] for r in legacy_records}, key=str.casefold)
                source_area = st.selectbox(
                    "Workbook AREA value to migrate", source_areas,
                    key=f"legacy_dt_source_area_{area_id}_{legacy_file.name}",
                )
                selected_records = [r for r in legacy_records if r["source_area"] == source_area]
                selected_minutes = sum(float(r["repair_minutes"]) for r in selected_records)
                c1, c2, c3 = st.columns(3)
                c1.metric("Valid records", f"{len(selected_records):,}")
                c2.metric("Total repair time", f"{selected_minutes / 60.0:,.2f} hr")
                c3.metric("Source sheets", len({r["source_sheet"] for r in selected_records}))
                st.caption(
                    f"Workbook Area '{source_area}' will be mapped to application Area '{area['name']}'. "
                    f"Processed monthly sheets: {', '.join(legacy_sheets)}."
                )
                preview_df = pd.DataFrame([{
                    "Sheet / Row": f"{r['source_sheet']}!{r['source_row']}",
                    "Date": r["record_date"], "Workbook Machine": r["machine_name"],
                    "Downtime Details": r["downtime_details"], "Total Repair Time (min)": r["repair_minutes"],
                    "Technician / PIC": r["technician_name"],
                    "Remarks": r.get("remarks") or "",
                } for r in selected_records])
                with st.expander("Preview legacy workbook rows", expanded=False):
                    st.dataframe(preview_df, width="stretch", hide_index=True)
                if legacy_issues:
                    st.warning(f"{len(legacy_issues)} row(s) were skipped because required fields were missing or invalid.")
                    with st.expander("Rows skipped during workbook parsing"):
                        st.dataframe(pd.DataFrame(legacy_issues), width="stretch", hide_index=True)

                try:
                    existing_keys = db.list_existing_legacy_import_keys([r["legacy_import_key"] for r in selected_records])
                except Exception as exc:
                    existing_keys = set()
                    st.error(f"Could not check for previously imported rows: {type(exc).__name__}: {exc}")
                new_records = [r for r in selected_records if r["legacy_import_key"] not in existing_keys]
                duplicate_count = len(selected_records) - len(new_records)
                st.caption(f"Already imported: {duplicate_count:,} · New rows available: {len(new_records):,}")

                area_lines = db.list_lines(area_id=area_id)
                valid_line_ids = {int(line["id"]) for line in area_lines}
                available_machines = [m for m in db.list_machines() if int(m.get("line_id") or 0) in valid_line_ids]
                if not available_machines:
                    st.error("No registered machines exist under this Area. Register the machines and assign them to Lines before migration.")
                elif new_records:
                    source_machine_names = sorted({r["machine_name"] for r in new_records}, key=str.casefold)
                    normalized_matches = {}
                    for source_machine in source_machine_names:
                        source_key = legacy_downtime_import.normalize_machine_name(source_machine)
                        matches = [
                            m for m in available_machines
                            if legacy_downtime_import.normalize_machine_name(m.get("name")) == source_key
                        ]
                        normalized_matches[source_machine] = matches

                    machine_mapping = {}
                    with st.form(f"legacy_dt_import_form_{area_id}_{legacy_file.name}"):
                        st.markdown("#### Match workbook machines to registered machines")
                        for index, source_machine in enumerate(source_machine_names):
                            matches = normalized_matches[source_machine]
                            if len(matches) == 1:
                                machine_mapping[source_machine] = matches[0]
                                st.write(
                                    f"**{source_machine}** → {matches[0].get('line_name')} / "
                                    f"{matches[0].get('name')} · normalized match"
                                )
                            else:
                                st.warning(
                                    f"'{source_machine}' has {'no normalized match' if not matches else 'multiple normalized matches'}. "
                                    "Choose the correct registered machine."
                                )
                                options = [None] + available_machines
                                machine_mapping[source_machine] = st.selectbox(
                                    f"Map workbook machine: {source_machine}", options,
                                    format_func=lambda m: "— Select registered machine —" if m is None else f"{m.get('line_name')} / {m.get('name')}",
                                    key=f"legacy_dt_machine_map_{area_id}_{index}_{legacy_file.name}",
                                )
                        area_confirmed = True
                        if legacy_downtime_import.normalize_machine_name(source_area) != legacy_downtime_import.normalize_machine_name(area.get("name")):
                            area_confirmed = st.checkbox(
                                f"I confirm workbook Area '{source_area}' belongs in application Area '{area['name']}'.",
                                key=f"legacy_dt_area_confirm_{area_id}_{legacy_file.name}",
                            )
                        import_confirmed = st.checkbox(
                            "I understand these are historical legacy records and will be labeled Legacy Imported, not Engineer-approved.",
                            key=f"legacy_dt_import_confirm_{area_id}_{legacy_file.name}",
                        )
                        import_clicked = st.form_submit_button(
                            f"📥 Import {len(new_records):,} legacy record(s) into Official Downtime",
                            type="primary", disabled=not new_records,
                        )
                    if import_clicked:
                        missing_mappings = [name for name, machine in machine_mapping.items() if not machine]
                        if not area_confirmed:
                            st.error("Confirm the workbook-to-application Area mapping before importing.")
                        elif not import_confirmed:
                            st.error("Confirm that the records will be imported as Legacy Imported, not Engineer-approved.")
                        elif missing_mappings:
                            st.error("Choose a registered machine for: " + ", ".join(missing_mappings))
                        else:
                            import_batch = []
                            for record in new_records:
                                target_machine = machine_mapping[record["machine_name"]]
                                import_batch.append({
                                    **record,
                                    "area_id": area_id,
                                    "line_id": int(target_machine["line_id"]),
                                    "machine_id": int(target_machine["id"]),
                                    "source_file_name": legacy_file.name,
                                })
                            try:
                                result = db.import_legacy_downtime_records(import_batch, user["id"])
                                st.success(
                                    f"Legacy migration complete: {result['inserted']:,} record(s) imported; "
                                    f"{result['duplicates']:,} duplicate(s) skipped."
                                )
                                st.rerun()
                            except Exception as exc:
                                st.error(f"Legacy import failed and was rolled back: {type(exc).__name__}: {exc}")
            elif legacy_file is not None and legacy_parse_error is None:
                if legacy_issues:
                    st.warning(
                        "The workbook sheets were read, but no valid downtime rows were found. "
                        "Review the skipped-row details above and confirm the header is on Excel row 2."
                    )
                    with st.expander("Workbook parsing issues", expanded=True):
                        st.dataframe(pd.DataFrame(legacy_issues), width="stretch", hide_index=True)
                else:
                    st.info("The workbook was read successfully, but it contains no valid legacy downtime rows.")


# ---------------------------------------------------------------------------
# Area-based merged cumulative-monthly mail profile. Uses the common sender.
# ---------------------------------------------------------------------------
with tab_email:
    st.subheader(f"📧 Official Downtime Email Reporting — {area['name']}")
    if user.get("role") not in ("admin", "engineer", "manager"):
        st.info("Area email recipients and sending schedules are managed by Admin / Engineer / Manager. You can still view the official register and reporting summaries in the other tabs.")
    else:
        st.caption("One merged cumulative monthly report is sent on your selected weekday (Monday-Friday). Sending uses the shared account configured in Admin → Mail Alerts.")
        settings = db.get_downtime_reporting_settings(area_id) or {}
        def _as_time(value, default=time(17, 0)):
            if isinstance(value, time):
                return value.replace(microsecond=0)
            if hasattr(value, "total_seconds"):
                secs = int(value.total_seconds()) % 86400
                return time(secs // 3600, (secs % 3600) // 60, secs % 60)
            if value:
                try:
                    return datetime.strptime(str(value)[:8], "%H:%M:%S").time()
                except Exception:
                    try:
                        return datetime.strptime(str(value)[:5], "%H:%M").time()
                    except Exception:
                        pass
            return default
        merged_enabled_default = bool(settings.get("weekly_enabled") or settings.get("monthly_enabled"))
        merged_time_default = settings.get("weekly_time") if settings.get("weekly_enabled") else settings.get("monthly_time")
        cumulative_enabled = st.checkbox(
            "Enable cumulative monthly downtime report",
            value=merged_enabled_default,
            key=f"downtime_cumulative_enabled_{area_id}_{settings.get('updated_at')}",
        )
        weekday_labels = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
        try:
            default_weekday = int(settings.get("weekly_day", 4))
        except (TypeError, ValueError):
            default_weekday = 4
        if default_weekday < 0 or default_weekday > 4:
            default_weekday = 4
        cumulative_day = st.selectbox(
            "Cumulative report send day",
            options=list(range(5)),
            index=default_weekday,
            format_func=lambda day_index: weekday_labels[day_index],
            key=f"downtime_cumulative_day_{area_id}_{settings.get('updated_at')}",
        )
        cumulative_time = st.time_input(
            f"Cumulative report send time — {weekday_labels[cumulative_day]}",
            value=_as_time(merged_time_default),
            key=f"downtime_cumulative_time_{area_id}_{settings.get('updated_at')}",
        )
        st.caption(
            "Weekly and monthly emails are combined. The report is sent on the selected weekday and "
            "accumulates all official downtime from the 1st day of that month through the report date. "
            "The separate month-end email is disabled."
        )
        recipients = st.text_area("To recipients (comma-separated)", value=settings.get("recipients") or "", key=f"downtime_report_to_{area_id}")
        cc = st.text_area("Cc recipients (comma-separated)", value=settings.get("cc") or "", key=f"downtime_report_cc_{area_id}")
        if st.button("💾 Save Area Downtime Reporting Settings", type="primary", key=f"save_downtime_report_settings_{area_id}"):
            # Persist the merged configuration in the legacy weekly columns.
            # The monthly columns are kept for backward-compatible DB schema only.
            db.save_downtime_reporting_settings(
                area_id, cumulative_enabled, cumulative_time,
                False, cumulative_time, recipients, cc, user["id"], cumulative_day
            )
            st.success(f"Cumulative monthly downtime reporting settings saved. The report will be sent every {weekday_labels[cumulative_day]}.")
            st.rerun()

        st.divider()
        st.markdown("#### Cumulative monthly report preview")
        preview_date = st.date_input("Report as-of date", value=today, key=f"downtime_preview_date_{area_id}")
        c1, c2 = st.columns(2)
        with c1:
            if st.button("👁️ Generate email preview", key=f"downtime_preview_{area_id}"):
                st.session_state[f"downtime_preview_html_{area_id}"] = downtime_reporting.build_report_html(area_id, "weekly", preview_date)
        with c2:
            if st.button("📧 Send report now", key=f"downtime_send_now_{area_id}"):
                ok, msg = downtime_reporting.send_report(area_id, "weekly", preview_date, report_now=True)
                (st.success if ok else st.error)(msg)
        preview = st.session_state.get(f"downtime_preview_html_{area_id}")
        if preview:
            src = "data:text/html;charset=utf-8;base64," + base64.b64encode(preview.encode("utf-8")).decode("ascii")
            st.iframe(src, height=850)
        if st.button("Prepare Excel attachment preview", key=f"prepare_downtime_attachment_{area_id}_{preview_date:%Y%m%d}"):
            try:
                preview_start, preview_end, _ = downtime_reporting.period_bounds("weekly", preview_date)
                preview_records = downtime_reporting.records_dataframe(area_id, preview_start, preview_end)
                st.session_state[f"downtime_attachment_bytes_{area_id}"] = downtime_reporting.build_monthly_detail_xlsx(preview_records)
                st.session_state[f"downtime_attachment_filename_{area_id}"] = f"SMK_Downtime_Details_{'_'.join(area['name'].split())}_{preview_date:%Y_%m}_MTD.xlsx"
                st.session_state[f"downtime_attachment_count_{area_id}"] = len(preview_records)
                st.session_state[f"downtime_attachment_range_{area_id}"] = (preview_start, preview_end)
                st.session_state[f"downtime_attachment_preview_date_{area_id}"] = preview_date
            except Exception as preview_excel_error:
                st.error(f"Could not prepare the Excel attachment preview: {type(preview_excel_error).__name__}: {preview_excel_error}")
        attachment_preview = st.session_state.get(f"downtime_attachment_bytes_{area_id}")
        attachment_preview_date = st.session_state.get(f"downtime_attachment_preview_date_{area_id}")
        if attachment_preview and attachment_preview_date == preview_date:
            st.download_button(
                "⬇️ Download current-month Excel attachment preview",
                attachment_preview,
                file_name=st.session_state.get(f"downtime_attachment_filename_{area_id}", "SMK_Downtime_Details.xlsx"),
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                key=f"download_downtime_attachment_{area_id}",
            )
            attachment_range = st.session_state.get(f"downtime_attachment_range_{area_id}")
            if attachment_range:
                st.caption(
                    f"Excel preview covers {attachment_range[0]:%d %b %Y} through {attachment_range[1]:%d %b %Y} "
                    f"and contains {st.session_state.get(f'downtime_attachment_count_{area_id}', 0):,} detail record(s)."
                )
        logs = db.recent_downtime_reporting_logs(area_id=area_id, limit=50)
        st.markdown("#### Send History")
        if logs:
            st.dataframe(pd.DataFrame([{
                "Sent At": r.get("sent_at"),
                "Type": ("Cumulative Monthly" if r.get("report_type") in ("weekly", "monthly", "cumulative_monthly") else r.get("report_type")),
                "Period": r.get("report_period"),
                "Status": r.get("status"), "Recipients": r.get("recipients"), "Message": r.get("message"),
            } for r in logs]), width="stretch", hide_index=True)
        else:
            st.caption("No official downtime reports have been sent for this Area yet.")
