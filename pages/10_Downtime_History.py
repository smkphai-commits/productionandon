from datetime import datetime, timedelta, time

import pandas as pd
import streamlit as st

import auth
import db
import report_pdf
import branding

branding.apply()
auth.require_login()
auth.sidebar_user_box()
user = auth.current_user()

st.title("📜 Downtime History")
st.caption("Official history includes Engineer-approved manual reports, Technician-submitted Andon events approved by an Engineer, and clearly labeled legacy imports. Approved Andon events remain visible in Raw Andon Logs as well.")

areas = db.list_areas()
locked_area_id = auth.scoped_area_id()
if locked_area_id:
    area = next((a for a in areas if int(a["id"]) == int(locked_area_id)), None)
    if not area:
        st.error("Your account's assigned Area no longer exists.")
        st.stop()
    area_id = area["id"]
    area_label = area["name"]
    st.info(f"Area: **{area_label}**")
else:
    choice = st.selectbox("Area", ["All Areas"] + areas, format_func=lambda x: x if isinstance(x, str) else x["name"])
    area_id = None if choice == "All Areas" else choice["id"]
    area_label = choice if isinstance(choice, str) else choice["name"]

f1, f2 = st.columns(2)
with f1:
    date_from = st.date_input("From", value=datetime.now().date() - timedelta(days=30))
with f2:
    date_to = st.date_input("To", value=datetime.now().date())
if date_from > date_to:
    st.error("From date cannot be later than To date.")
    st.stop()

lines = db.list_lines(area_id=area_id)
line_choice = st.selectbox("Line", ["All Lines"] + lines, format_func=lambda x: x if isinstance(x, str) else x["name"])
line_id = None if line_choice == "All Lines" else line_choice["id"]
machines = db.list_machines(line_id=line_id) if line_id else db.list_machines()
if area_id and not line_id:
    allowed_line_ids = {l["id"] for l in db.list_lines(area_id=area_id)}
    machines = [m for m in machines if m.get("line_id") in allowed_line_ids]
machine_choice = st.selectbox("Machine", ["All Machines"] + machines,
                              format_func=lambda x: x if isinstance(x, str) else x["name"])
machine_id = None if machine_choice == "All Machines" else machine_choice["id"]

start_dt = datetime.combine(date_from, time.min)
end_dt = datetime.combine(date_to, time.max)

# Tabs deliberately distinguish the official data set from all raw Andon events.
tab_official, tab_raw = st.tabs(["✅ Official Downtime", "🚨 Raw Andon Logs"])

with tab_official:
    official = db.list_official_downtime_records(
        area_id=area_id, approval_status=["approved", "legacy_imported"], source_type=["manual", "andon", "legacy"],
        date_from=start_dt, date_to=end_dt, limit=20000
    )
    if line_id:
        official = [r for r in official if int(r["line_id"]) == int(line_id)]
    if machine_id:
        official = [r for r in official if int(r["machine_id"]) == int(machine_id)]
    rows = []
    for r in official:
        downtime_sec = max(0.0, (r["repair_end_at"] - r["reported_at"]).total_seconds()) if r.get("repair_end_at") else 0.0
        repair_sec = max(0.0, (r["repair_end_at"] - r["repair_start_at"]).total_seconds()) if r.get("repair_end_at") and r.get("repair_start_at") else None
        rows.append({
            "ID": r["id"],
            "Source": ("Legacy Import" if r.get("source_type") == "legacy" else "Andon (Technician)" if r.get("source_type") == "andon" else "Manual"),
            "Status": ("Legacy Imported — not Engineer reviewed" if r.get("approval_status") == "legacy_imported" else "Engineer Approved — Andon" if r.get("source_type") == "andon" else "Engineer Approved"),
            "Workbook Area": r.get("legacy_area_name") or "",
            "Workbook Month": r.get("legacy_month") or "",
            "Workbook Section": r.get("legacy_section") or "",
            "Workbook Machine": r.get("legacy_machine_name") or "",
            "Workbook Remarks": r.get("legacy_remarks") or "",
            "Source File": r.get("source_file_name") or "",
            "Source Sheet / Row": (f"{r.get('legacy_source_sheet')}!{r.get('legacy_source_row')}" if r.get("legacy_source_sheet") else ""),
            "Machine": r["machine_name"],
            "Line": r["line_name"],
            "Area": r["area_name"],
            "Line ID": r["line_id"],
            "Reported At": r["reported_at"],
            "Reported By": r.get("reported_by_name") or r.get("created_by_full_name") or "—",
            "Time Responded": r.get("time_responded"),
            "Downtime Details": r.get("downtime_details") or "",
            "Action Taken": r.get("action_taken") or "",
            "Start of Repair Time": r.get("repair_start_at") or r.get("time_responded"),
            "End of Repair Time": r.get("repair_end_at"),
            "Total Repair Time": (
                f"{int(repair_sec // 3600):02d}:{int((repair_sec % 3600) // 60):02d}:{int(repair_sec % 60):02d}"
                if repair_sec is not None else ""
            ),
            "Technician": r.get("technician_name") or "",
            "Downtime (min)": round(downtime_sec / 60.0, 1),
            "Repair (min)": round((repair_sec or 0) / 60.0, 1),
        })
    official_df = pd.DataFrame(rows)
    if official_df.empty:
        st.info("No Official Downtime records found for this filter.")
    else:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Official occurrences", len(official_df))
        m2.metric("Total downtime", f"{official_df['Downtime (min)'].sum():.1f} min")
        m3.metric("Total repair time", f"{official_df['Repair (min)'].sum():.1f} min")
        m4.metric("Machines affected", official_df["Machine"].nunique())
        official_df = official_df.sort_values("Reported At", ascending=False).reset_index(drop=True)
        st.dataframe(official_df.drop(columns=["Line ID"]), width="stretch", hide_index=True)
        export_cols = [
            "Source", "Status", "Workbook Area", "Workbook Month", "Workbook Section",
            "Workbook Machine", "Workbook Remarks", "Source File", "Source Sheet / Row",
            "Machine", "Line", "Area", "Reported At", "Reported By", "Time Responded",
            "Downtime Details", "Action Taken", "Start of Repair Time", "End of Repair Time",
            "Total Repair Time", "Technician", "Downtime (min)",
        ]
        export_df = official_df[export_cols].copy()
        c1, c2 = st.columns(2)
        with c1:
            st.download_button(
                "⬇️ Download Official Downtime CSV", export_df.to_csv(index=False).encode("utf-8-sig"),
                file_name=f"SMK_official_downtime_{datetime.now():%Y%m%d_%H%M}.csv",
                mime="text/csv", width="stretch",
            )
        with c2:
            if st.button("📄 Generate Official SMK PDF", width="stretch", type="primary"):
                pdf_df = export_df.copy()
                pdf_df["Line ID"] = official_df["Line ID"].values
                st.session_state["_official_history_pdf"] = report_pdf.build_history_pdf(
                    pdf_df, area_label=area_label, date_from=date_from, date_to=date_to,
                    generated_by=user["full_name"],
                )
        if st.session_state.get("_official_history_pdf"):
            st.download_button(
                "⬇️ Download Official PDF", st.session_state["_official_history_pdf"],
                file_name=f"SMK_official_downtime_{datetime.now():%Y%m%d_%H%M}.pdf",
                mime="application/pdf", width="stretch",
            )

with tab_raw:
    st.caption("Raw Andon logs retain every event. When a Technician requests official inclusion and an Engineer approves it, the same event also appears in the Official Downtime tab.")
    raw = db.list_events(
        area_id=area_id,
        line_id=line_id,
        machine_id=machine_id,
        date_from=start_dt,
        date_to=end_dt,
        limit=20000,
    )
    if not raw:
        st.info("No raw Andon events found for this filter.")
    else:
        raw_rows = []
        for e in raw:
            end_at = e.get("stop_at") or datetime.now()
            downtime_minutes = max(0.0, (end_at - e["reported_at"]).total_seconds() / 60.0)
            raw_system_flag = e.get("system_generated")
            is_system_generated = (
                raw_system_flag is True
                or raw_system_flag == 1
                or str(raw_system_flag or "").strip().lower() in {"1", "true", "yes"}
            )
            repair_start_at = None if is_system_generated else e.get("start_at")
            repair_end_at = None if is_system_generated else e.get("stop_at")
            repair_end_for_duration = repair_end_at or (
                datetime.now() if repair_start_at and e.get("stage") == "in_progress" else None
            )
            repair_minutes = (
                max(0.0, (repair_end_for_duration - repair_start_at).total_seconds() / 60.0)
                if repair_start_at and repair_end_for_duration else None
            )
            raw_rows.append({
                "ID": e["id"], "Area": e["area_name"], "Line": e["line_name"], "Machine": e["machine_name"],
                "Reported At": e["reported_at"], "Reported By": e.get("reported_by_name"),
                "Technician / PIC": "System Generated" if e.get("system_generated") else (e.get("technician_name") or "—"),
                "Stage": ("Engineer Approved — Official" if e.get("stage") == "approved" and e.get("engineer_status") == "confirmed" and e.get("include_in_official") else "Engineer Approved — Official Entry Removed by Admin" if e.get("stage") == "approved" and e.get("engineer_status") == "confirmed" else "Closed — Raw Andon (No Engineer Approval)" if e.get("stage") == "raw_closed" else str(e.get("stage") or "").replace("_", " ").title()),
                "Engineer Review Required": "Yes" if e.get("include_in_official") else "No",
                "Official Register": "Yes" if e.get("stage") == "approved" and e.get("engineer_status") == "confirmed" and e.get("include_in_official") else "No",
                "Engineer Status": e.get("engineer_status") or "—",
                "Downtime Details": e.get("downtime_details") or "", "Action Taken": e.get("action_taken") or "",
                "Start of Repair Time": repair_start_at,
                "Total Repair Time": (
                    f"Ongoing · {repair_minutes:.1f} min" if repair_minutes is not None and not repair_end_at
                    else f"{repair_minutes:.1f} min" if repair_minutes is not None else "—"
                ),
                "Operator Remarks": e.get("operator_remarks") or "—",
                "Downtime (min)": round(downtime_minutes, 1),
            })
        st.dataframe(pd.DataFrame(raw_rows), width="stretch", hide_index=True)

        # Raw Andon events remain listed here after approval. A completed
        # raw-only record can still be submitted for Engineer review; approval
        # creates a linked Official Register row while preserving this raw event.
        promotable_raw = [
            e for e in raw
            if e.get("stage") == "raw_closed"
            and e.get("stop_at")
            and (e.get("downtime_details") or "").strip()
            and not e.get("include_in_official")
            and not e.get("system_generated")
        ]
        if promotable_raw:
            st.divider()
            st.subheader("📤 Request Engineer Review for a Raw Andon Log")
            st.caption(
                "Choose a completed Raw Andon record to request Engineer approval. If approved, "
                "it will remain in Raw Andon history and also be added to the Official Downtime Register."
            )
            promotable_labels = {
                (
                    f'#{e["id"]} · {e.get("area_name") or "Area"} / '
                    f'{e.get("line_name") or "Line"} / {e.get("machine_name") or "Machine"} · '
                    f'{e.get("reported_at")} · {(e.get("downtime_details") or "").strip()[:90]}'
                ): e
                for e in promotable_raw
            }
            with st.form("request_raw_andon_official_form"):
                selected_raw_label = st.selectbox(
                    "Select completed Raw Andon log", list(promotable_labels),
                    key="history_promote_raw_andon_pick",
                )
                selected_raw = promotable_labels[selected_raw_label]
                st.write(f"**Downtime details:** {selected_raw.get('downtime_details') or '—'}")
                st.write(f"**Action taken:** {selected_raw.get('action_taken') or '—'}")
                repair_elapsed = (
                    max(0, int((selected_raw['stop_at'] - selected_raw['start_at']).total_seconds()))
                    if selected_raw.get('start_at') else 0
                )
                st.caption(
                    f"Technician: {selected_raw.get('technician_name') or '—'} · "
                    f"Repair time: {repair_elapsed // 3600:02d}:"
                    f"{(repair_elapsed % 3600) // 60:02d}:{repair_elapsed % 60:02d}"
                )
                confirm_promotion = st.checkbox(
                    "I confirm this completed Raw Andon record should be sent for Engineer approval and official inclusion if approved.",
                    key="history_confirm_promote_raw_andon",
                )
                promote_submit = st.form_submit_button(
                    "📤 Request Engineer Review", type="primary", width="stretch"
                )
            if promote_submit:
                if not confirm_promotion:
                    st.error("Please confirm before sending this record to Engineer Review.")
                elif db.request_raw_andon_official_review(selected_raw["id"]):
                    st.success(
                        f"Raw Andon record #{selected_raw['id']} was sent to Engineer Review. "
                        "If approved, a linked Official Downtime Register record will be created."
                    )
                    st.rerun()
                else:
                    st.warning(
                        "This record could not be submitted. It may no longer be a completed Raw Andon record, "
                        "may be missing downtime details, or may already be linked to an official report."
                    )
        else:
            st.caption(
                "There are no completed Raw Andon records available for official review in this filter. "
                "Only Leader-signed raw records with downtime details can be submitted."
            )
