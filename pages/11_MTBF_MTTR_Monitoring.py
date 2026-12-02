from datetime import date, datetime, timedelta, time

import pandas as pd
import streamlit as st

import auth
import branding
import db
import mtbf_reporting

branding.apply()
auth.require_role("technician", "engineer", "admin")
auth.sidebar_user_box()
user = auth.current_user()

st.title("📊 MTBF & MTTR Monitoring")
st.caption(
    "Daily raw inputs for No. of failures, Total downtime, and Operating time. "
    "MTBF and MTTR are calculated in hours. Fiscal year runs April through March."
)

areas = db.list_areas()
if not areas:
    st.info("No Areas are configured yet. Contact an Admin.")
    st.stop()

locked_area_id = auth.scoped_area_id()
if locked_area_id:
    area = next((a for a in areas if a["id"] == locked_area_id), None)
    if not area:
        st.error("Your account's Area no longer exists. Contact an Admin.")
        st.stop()
else:
    area = st.selectbox("Area", areas, format_func=lambda a: a["name"], key="mtbf_page_area")

area_id = area["id"]
MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December"
]


def _month_name(m):
    return MONTH_NAMES[m - 1]


def _fiscal_year_label(start_year):
    """Company fiscal-year numbering: Apr 2026-Mar 2027 = FY105."""
    return f"FY{int(start_year) - 1921}"


def _safe_filename(value):
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in str(value)).strip("_") or "Area"


def _combine_source_rows(daily_rows, history_rows, machine_rows):
    """Merge daily raw and manual historical monthly totals per machine."""
    agg = {}
    for m in machine_rows:
        agg[m["id"]] = {
            "Machine": m["machine_name"],
            "Failures": 0,
            "Downtime (hr)": 0.0,
            "Operating time (hr)": 0.0,
            "Source": "No data",
        }
    seen_daily = set()
    seen_history = set()
    for r in history_rows:
        row = agg.get(r["machine_id"])
        if row is None:
            continue
        row["Failures"] += int(r.get("failures") or 0)
        row["Downtime (hr)"] += float(r.get("downtime_hours") or 0)
        row["Operating time (hr)"] += float(r.get("operating_hours") or 0)
        seen_history.add(r["machine_id"])
    for r in daily_rows:
        row = agg.get(r["machine_id"])
        if row is None:
            continue
        row["Failures"] += int(r.get("failures") or 0)
        row["Downtime (hr)"] += float(r.get("downtime_hours") or 0)
        row["Operating time (hr)"] += float(r.get("operating_hours") or 0)
        seen_daily.add(r["machine_id"])
    for mid, row in agg.items():
        if mid in seen_daily and mid in seen_history:
            row["Source"] = "Historical + Daily"
        elif mid in seen_daily:
            row["Source"] = "Daily"
        elif mid in seen_history:
            row["Source"] = "Historical"
        uptime = max(0.0, row["Operating time (hr)"] - row["Downtime (hr)"])
        row["UP Time (hr)"] = uptime
        failures = row["Failures"]
        row["MTBF (hr)"] = uptime / failures if failures else uptime
        row["MTTR (hr)"] = row["Downtime (hr)"] / failures if failures else 0.0
    return list(agg.values())


def _kpis(rows):
    failures = sum(r["Failures"] for r in rows)
    downtime = sum(r["Downtime (hr)"] for r in rows)
    operating = sum(r["Operating time (hr)"] for r in rows)
    uptime = max(0.0, operating - downtime)
    mtbf = uptime / failures if failures else uptime
    mttr = downtime / failures if failures else 0.0
    return failures, downtime, operating, uptime, mtbf, mttr


tab_daily, tab_monthly, tab_fy, tab_reporting = st.tabs([
    "📝 Daily Input", "📅 Monthly Summary", "📊 Fiscal Year Summary", "📧 Reporting"
])

# ---------------------------------------------------------------------------
# Daily input
# ---------------------------------------------------------------------------
with tab_daily:
    st.subheader(f"Daily Raw MTBF / MTTR Input — {area['name']}")
    entry_date = st.date_input("Date", value=date.today(), key="mtbf_entry_date")
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    if not machines:
        st.warning("No machines are enabled for MTBF / MTTR monitoring in this Area. Ask Admin to enable machines first.")
    else:
        existing = db.list_mtbf_daily_records(area_id=area_id, date_from=entry_date, date_to=entry_date)
        existing_by_machine = {r["machine_id"]: r for r in existing}
        rows = []
        for m in machines:
            r = existing_by_machine.get(m["id"])
            downtime_hours = float(r.get("downtime_hours") or 0) if r else 0.0
            rows.append({
                "Machine": m["machine_name"],
                "No. of failures": int(r.get("failures") or 0) if r else 0,
                "Total downtime (min)": downtime_hours * 60.0,
                "Operating time (hr)": float(r.get("operating_hours") or 0) if r else 0.0,
            })
        edited = st.data_editor(
            pd.DataFrame(rows),
            width="stretch",
            hide_index=True,
            num_rows="fixed",
            disabled=["Machine"],
            column_config={
                "No. of failures": st.column_config.NumberColumn(min_value=0, step=1, format="%d"),
                "Total downtime (min)": st.column_config.NumberColumn(min_value=0.0, step=1, format="%.0f"),
                "Operating time (hr)": st.column_config.NumberColumn(min_value=0.0, step=0.01, format="%.3f"),
            },
            key=f"mtbf_daily_editor_{area_id}_{entry_date.isoformat()}",
        )
        st.caption("Daily input: Total downtime is entered in minutes. The database stores downtime in hours, and MTBF / MTTR calculations remain in hours. UP Time = Operating time − Downtime. MTBF = UP Time ÷ Failures. MTTR = Downtime ÷ Failures.")
        if st.button("💾 Save daily MTBF / MTTR data", type="primary", key=f"save_mtbf_daily_{area_id}_{entry_date}"):
            machine_map = {m["machine_name"]: m["id"] for m in machines}
            errors = []
            saved = 0
            for _, row in edited.iterrows():
                try:
                    downtime_minutes = float(row["Total downtime (min)"] or 0)
                    downtime_hours = downtime_minutes / 60.0
                    db.upsert_mtbf_daily_record(
                        machine_map[row["Machine"]],
                        entry_date,
                        int(row["No. of failures"] or 0),
                        downtime_hours,
                        float(row["Operating time (hr)"] or 0),
                        user["id"],
                    )
                    saved += 1
                except Exception as exc:
                    errors.append(f"{row['Machine']}: {exc}")
            if saved:
                st.success(f"Saved {saved} daily machine record(s) for {entry_date:%Y-%m-%d}.")
            if errors:
                st.error("Some rows were not saved:\n" + "\n".join(errors))

# ---------------------------------------------------------------------------
# Monthly summary
# ---------------------------------------------------------------------------
with tab_monthly:
    st.subheader(f"Monthly Summary — {area['name']}")
    mc1, mc2 = st.columns(2)
    month_year = mc1.number_input("Year", min_value=2000, max_value=2100, value=date.today().year, step=1, key="mtbf_month_year")
    month_num = mc2.selectbox("Month", list(range(1,13)), index=date.today().month-1, format_func=_month_name, key="mtbf_month_num")
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    month_start = date(int(month_year), int(month_num), 1)
    next_month = date(int(month_year) + (1 if int(month_num) == 12 else 0), 1 if int(month_num) == 12 else int(month_num)+1, 1)
    month_end = next_month - timedelta(days=1)
    daily = db.list_mtbf_daily_records(area_id=area_id, date_from=month_start, date_to=month_end)
    history = db.list_mtbf_monthly_history(area_id=area_id, year=int(month_year), month=int(month_num))
    rows = _combine_source_rows(daily, history, machines)
    failures, downtime, operating, uptime, mtbf, mttr = _kpis(rows)
    k1,k2,k3,k4,k5,k6 = st.columns(6)
    k1.metric("Failures", f"{failures:,}")
    k2.metric("Downtime", f"{downtime:,.2f} h")
    k3.metric("Operating time", f"{operating:,.2f} h")
    k4.metric("UP Time", f"{uptime:,.2f} h")
    k5.metric("MTBF", f"{mtbf:,.2f} h")
    k6.metric("MTTR", f"{mttr:,.2f} h")
    monthly_df = pd.DataFrame(rows)[[
        "Machine","Failures","Downtime (hr)","Operating time (hr)","UP Time (hr)","MTBF (hr)","MTTR (hr)","Source"
    ]]
    st.dataframe(monthly_df, width="stretch", hide_index=True)
    st.download_button(
        "⬇️ Export Monthly Summary (CSV)",
        monthly_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"MTBF_MTTR_{_safe_filename(area['name'])}_{int(month_year):04d}-{int(month_num):02d}.csv",
        mime="text/csv",
        key=f"mtbf_monthly_export_{area_id}_{month_year}_{month_num}",
        width="stretch",
    )
    st.caption("Historical rows are manual migrated totals. Daily rows are summed with historical values when both exist for the same machine-month. Export values use hours for all time-based calculations.")

# ---------------------------------------------------------------------------
# Fiscal year summary
# ---------------------------------------------------------------------------
with tab_fy:
    st.subheader(f"Fiscal Year Summary — {area['name']}")
    default_fy_start = date.today().year if date.today().month >= 4 else date.today().year - 1
    fy_start_year = st.selectbox(
        "Fiscal Year (April–March)",
        list(range(2000, 2101)),
        index=default_fy_start - 2000,
        format_func=_fiscal_year_label,
        key="mtbf_fy_start",
    )
    fy_label = _fiscal_year_label(fy_start_year)
    st.caption(f"{fy_label}: April 1, {int(fy_start_year)} through March 31, {int(fy_start_year)+1}")
    machines = db.list_mtbf_monitoring_machines(area_id=area_id, enabled_only=True)
    fy_start = date(int(fy_start_year), 4, 1)
    fy_end = date(int(fy_start_year)+1, 3, 31)
    daily = db.list_mtbf_daily_records(area_id=area_id, date_from=fy_start, date_to=fy_end)
    history = db.list_mtbf_monthly_history(area_id=area_id)
    history = [
        h for h in history
        if (h["period_year"], h["period_month"]) >= (int(fy_start_year), 4)
        and (h["period_year"], h["period_month"]) <= (int(fy_start_year)+1, 3)
    ]
    rows = _combine_source_rows(daily, history, machines)
    failures, downtime, operating, uptime, mtbf, mttr = _kpis(rows)
    k1,k2,k3,k4,k5,k6 = st.columns(6)
    k1.metric("FY Failures", f"{failures:,}")
    k2.metric("FY Downtime", f"{downtime:,.2f} h")
    k3.metric("FY Operating time", f"{operating:,.2f} h")
    k4.metric("FY UP Time", f"{uptime:,.2f} h")
    k5.metric("FY MTBF", f"{mtbf:,.2f} h")
    k6.metric("FY MTTR", f"{mttr:,.2f} h")
    fy_machine_df = pd.DataFrame(rows)[[
        "Machine","Failures","Downtime (hr)","Operating time (hr)","UP Time (hr)","MTBF (hr)","MTTR (hr)","Source"
    ]]
    st.dataframe(fy_machine_df, width="stretch", hide_index=True)
    st.download_button(
        "⬇️ Export FY Machine Summary (Excel)",
        mtbf_reporting.dataframe_to_xlsx_bytes(fy_machine_df, sheet_name=f"{fy_label} FY Summary"),
        file_name=f"MTBF_MTTR_{_safe_filename(area['name'])}_{fy_label}_Machine_Summary.xlsx",
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        key=f"mtbf_fy_machine_export_{area_id}_{fy_start_year}",
        width="stretch",
    )

    st.markdown("#### Monthly Machine Trend")
    trend = []
    month_specs = [(int(fy_start_year), month) for month in range(4, 13)] + [(int(fy_start_year) + 1, month) for month in range(1, 4)]
    for y, month in month_specs:
        ms = date(y, month, 1)
        nm = date(y + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
        me = min(nm - timedelta(days=1), fy_end)
        if ms > fy_end:
            continue
        drows = db.list_mtbf_daily_records(area_id=area_id, date_from=ms, date_to=me)
        hrows = db.list_mtbf_monthly_history(area_id=area_id, year=y, month=month)
        trows = _combine_source_rows(drows, hrows, machines)
        for r in trows:
            trend.append({
                "Month": f"{_month_name(month)} {y}",
                "Machine": r["Machine"],
                "Failures": r["Failures"],
                "Downtime (hr)": r["Downtime (hr)"],
                "Operating time (hr)": r["Operating time (hr)"],
                "UP Time (hr)": r["UP Time (hr)"],
                "MTBF (hr)": r["MTBF (hr)"],
                "MTTR (hr)": r["MTTR (hr)"],
                "Source": r.get("Source", "No data"),
            })
    fy_trend_df = pd.DataFrame(trend)
    if fy_trend_df.empty:
        fy_trend_df = pd.DataFrame(columns=["Month", "Machine", "Failures", "Downtime (hr)", "Operating time (hr)", "UP Time (hr)", "MTBF (hr)", "MTTR (hr)", "Source"])
    st.dataframe(fy_trend_df, width="stretch", hide_index=True)
    st.download_button(
        "⬇️ Export FY Monthly Trend (CSV)",
        fy_trend_df.to_csv(index=False).encode("utf-8-sig"),
        file_name=f"MTBF_MTTR_{_safe_filename(area['name'])}_{fy_label}_Monthly_Trend.csv",
        mime="text/csv",
        key=f"mtbf_fy_trend_export_{area_id}_{fy_start_year}",
        width="stretch",
    )


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Independent email Reporting
# ---------------------------------------------------------------------------
with tab_reporting:
    st.subheader(f"📧 MTBF & MTTR Reporting — {area['name']}")
    st.caption(
        "This reporting function is independent from the Production / Andon alert schedule. "
        "Only the Weekly report is enabled: it runs every Friday at the configured time. "
        "The main email contains the cumulative FY summary plus cumulative machine-level FY details. "
        "The ZIP attachment contains only the FY machine summary and the cumulative MTBF / MTTR summary for the report month."
    )

    report_settings = db.get_mtbf_reporting_settings(area_id) or {}

    def _as_time(value, default=time(17, 0)):
        if isinstance(value, time):
            return value.replace(microsecond=0)
        if hasattr(value, "total_seconds"):
            secs = int(value.total_seconds()) % 86400
            return time(secs // 3600, (secs % 3600) // 60, secs % 60)
        if value:
            txt = str(value).strip()
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(txt[:8 if fmt == "%H:%M:%S" else 5], fmt).time()
                except Exception:
                    pass
        return default

    saved_weekly = _as_time(report_settings.get("weekly_time"))
    settings_version = f"{saved_weekly.isoformat()}|{report_settings.get('updated_at') or ''}"
    weekly_enabled = st.checkbox(
        "Enable Weekly Reporting",
        value=bool(report_settings.get("weekly_enabled")),
        key=f"mtbf_report_weekly_enabled_{area_id}_{settings_version}",
        help="Runs every Friday at the configured time.",
    )
    weekly_time = st.time_input(
        "Weekly send time (Friday)",
        value=saved_weekly,
        key=f"mtbf_report_weekly_time_{area_id}_{settings_version}",
    )

    st.markdown("#### Recipients")
    recipients = st.text_area(
        "To (comma-separated)",
        value=report_settings.get("recipients") or "",
        key=f"mtbf_report_recipients_{area_id}",
        placeholder="example1@smk.co.jp, example2@smk.co.jp",
    )
    cc = st.text_area(
        "Cc (comma-separated, optional)",
        value=report_settings.get("cc") or "",
        key=f"mtbf_report_cc_{area_id}",
        placeholder="optional",
    )

    st.info(
        "Weekly report = every Friday. The main email contains the cumulative fiscal-year summary "
        "through the report date plus machine-level FY details. The attached ZIP contains only the "
        "FY machine summary and the cumulative MTBF / MTTR summary for the report month. Email delivery is independent from Production / Andon alerts."
    )

    if st.button("💾 Save MTBF / MTTR Reporting Settings", type="primary", key=f"save_mtbf_reporting_{area_id}"):
        db.save_mtbf_reporting_settings(
            area_id,
            weekly_enabled,
            weekly_time,
            False,
            report_settings.get("monthly_time") or time(17, 0),
            recipients,
            cc,
            user["id"],
        )
        st.success("MTBF / MTTR weekly reporting settings saved.")
        st.rerun()

    st.divider()
    st.markdown("#### Weekly Report Preview / Manual Send")
    preview_date = st.date_input(
        "Report reference date",
        value=date.today(),
        key=f"mtbf_report_preview_date_{area_id}",
        help="The report uses the Monday–Friday week containing this date and FY data through the selected date.",
    )
    p1, p2 = st.columns(2)
    with p1:
        if st.button("👁️ Generate Preview", key=f"mtbf_reporting_preview_{area_id}"):
            st.session_state[f"mtbf_reporting_preview_html_{area_id}"] = mtbf_reporting.build_report_html(
                area_id, "weekly", preview_date
            )
    with p2:
        if st.button("📧 Send This Report Now", key=f"mtbf_reporting_send_now_{area_id}"):
            ok, msg = mtbf_reporting.send_report(area_id, "weekly", preview_date, report_now=True)
            (st.success if ok else st.error)(msg)

    preview_html = st.session_state.get(f"mtbf_reporting_preview_html_{area_id}")
    if preview_html:
        import base64
        preview_src = "data:text/html;charset=utf-8;base64," + base64.b64encode(preview_html.encode()).decode("ascii")
        st.iframe(preview_src, height=850)

    st.divider()
    st.markdown("#### Reporting Send History")
    logs = db.recent_mtbf_reporting_logs(area_id=area_id, limit=50)
    if logs:
        log_rows=[]
        for r in logs:
            log_rows.append({
                "Sent At": r.get("sent_at"),
                "Type": r.get("report_type"),
                "Period": r.get("report_period"),
                "Status": r.get("status"),
                "Recipients": r.get("recipients") or "",
                "Message": r.get("message") or "",
            })
        st.dataframe(pd.DataFrame(log_rows), width="stretch", hide_index=True)
    else:
        st.caption("No MTBF / MTTR reporting attempts have been recorded for this Area.")

