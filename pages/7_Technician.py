from datetime import datetime, date, time, timedelta

import streamlit as st
from streamlit_autorefresh import st_autorefresh

import auth
import db
import notify

auth.require_role("technician", "admin")
auth.sidebar_user_box()
user = auth.current_user()

st.title("🔧 Technician")

notify.sound_unlock_button()

st_autorefresh(interval=4000, key="tech_refresh")

areas = db.list_areas()
if user["area_id"]:
    area = next((a for a in areas if a["id"] == user["area_id"]), None)
    if not area:
        st.error("Your account's Area no longer exists. Contact an Admin.")
        st.stop()
    st.subheader(f"Area: {area['name']}")
    area_id = area["id"]
else:
    area = st.selectbox("Area", areas, format_func=lambda a: a["name"])
    area_id = area["id"] if area else None

if not area_id:
    st.stop()

tab_new, tab_work, tab_records = st.tabs(["🔴 New Alarms", "🟠 My Work", "📝 Downtime Records"])

# --- New alarms -----------------------------------------------------------
with tab_new:
    open_events = db.list_events(area_id=area_id, stage="open")
    notify.alert_if(len(open_events) > 0)
    if not open_events:
        st.info("No open alarms right now.")
    for ev in open_events:
        waited = datetime.now() - ev["reported_at"]
        mins = int(waited.total_seconds() // 60)
        with st.container(border=True):
            st.markdown(f"### 🔴 {ev['machine_name']}  ·  {ev['line_name']}")
            st.caption(f"Reported by {ev['reported_by_name']} at "
                       f"{ev['reported_at']:%Y-%m-%d %H:%M:%S}  ·  waiting {mins} min")
            if st.button("▶️ Start troubleshooting", key=f"start_{ev['id']}", type="primary"):
                db.start_downtime(ev["id"], user["id"])
                st.rerun()

# --- My work: in progress, report, send, and any quick fixes --------------
with tab_work:
    in_progress = db.list_events(area_id=area_id, stage="in_progress")
    mine_in_progress = [e for e in in_progress if e["technician_id"] == user["id"]]
    for ev in mine_in_progress:
        elapsed = datetime.now() - ev["start_at"]
        mins = int(elapsed.total_seconds() // 60)
        secs = int(elapsed.total_seconds() % 60)
        with st.container(border=True):
            st.markdown(f"### 🟠 {ev['machine_name']}  ·  {ev['line_name']}")
            st.metric("⏱️ Live timer", f"{mins:02d}:{secs:02d}")
            if st.button("⏹️ Stop timer", key=f"stop_{ev['id']}", type="primary"):
                db.stop_downtime(ev["id"])
                st.rerun()

    stopped = db.list_events(area_id=area_id, stage="stopped")
    if stopped:
        st.divider()
    for ev in stopped:
        with st.container(border=True):
            duration = (ev["stop_at"] - ev["start_at"]).total_seconds() if ev["start_at"] else 0
            st.markdown(f"### 🟡 {ev['machine_name']}  ·  {ev['line_name']}")
            st.caption(f"Repair time: {int(duration // 60)} min {int(duration % 60)} s "
                       f"· stopped at {ev['stop_at']:%Y-%m-%d %H:%M:%S}")
            with st.form(f"report_{ev['id']}"):
                details = st.text_area("Downtime details", value=ev["downtime_details"] or "")
                action = st.text_area("Action taken", value=ev["action_taken"] or "")
                if st.form_submit_button("💾 Save report", width='stretch'):
                    db.save_report_details(ev["id"], details, action)
                    st.success("Saved. Ask the Line Leader to sign off on the tablet.")

    signed = db.list_events(area_id=area_id, stage="leader_signed")
    if signed:
        st.divider()
    for ev in signed:
        with st.container(border=True):
            st.markdown(f"### 🔵 {ev['machine_name']}  ·  {ev['line_name']}")
            st.caption(f"Signed by {ev['leader_signed_name']} at "
                       f"{ev['leader_signed_at']:%Y-%m-%d %H:%M:%S}")
            st.write(f"**Downtime details:** {ev['downtime_details']}")
            st.write(f"**Action taken:** {ev['action_taken']}")
            with st.form(f"send_eng_form_{ev['id']}"):
                include_official = st.checkbox(
                    "Require Engineer approval for this Andon downtime",
                    value=bool(ev.get("include_in_official")),
                    key=f"include_official_{ev['id']}",
                    help="Checked = send this Andon event to Engineer Review. If approved, it remains in Raw Andon Logs and is also added to the Official Downtime Register. Unchecked = close as Raw Andon only; no Engineer approval or Official Register entry is created.",
                )
                sent = st.form_submit_button("📤 Submit downtime report", width="stretch", type="primary")
                if sent:
                    if db.send_to_engineer(ev["id"], include_in_official=include_official):
                        st.success(
                            "Submitted. " + (
                                "This Andon event was sent to Engineer Review. If approved, it will appear in both Raw Andon Logs and the Official Downtime Register."
                                if include_official else
                                "This report is complete as Raw Andon data only. Engineer approval was not requested, so it will not enter the Official Downtime Register."
                            )
                        )
                    else:
                        st.warning("This record has already moved from Leader sign-off.")
                    st.rerun()

    # --- Quick fixes after a rejection, folded into this same tab ---------
    eng_rejected = [e for e in db.list_events(area_id=area_id, stage="engineer_review")
                    if e["engineer_status"] == "rejected"]
    if eng_rejected:
        st.divider()
        st.subheader("↩️ Sent back — needs a quick fix")

    for ev in eng_rejected:
        with st.container(border=True):
            st.markdown(f"### {ev['machine_name']}  ·  {ev['line_name']}  — rejected by Engineer")
            st.warning(f"Engineer's comment: {ev['engineer_comment']}")
            with st.form(f"fix_eng_{ev['id']}"):
                details = st.text_area("Downtime details", value=ev["downtime_details"] or "")
                action = st.text_area("Action taken", value=ev["action_taken"] or "")
                if st.form_submit_button("Fix & resend to Engineer", width='stretch'):
                    db.save_report_details(ev["id"], details, action)
                    db.resend_to_engineer(ev["id"])
                    st.success("Resent to Engineer.")

    if not mine_in_progress and not stopped and not signed and not eng_rejected:
        st.info("Nothing active right now. New alarms will appear in the other tab.")

# --- Today's downtime records --------------------------------------------
with tab_records:
    st.subheader("📝 Today's Downtime Records")
    st.caption("Review today's downtime entries and correct technician-entered report details if there was a mistake.")

    today = date.today()
    start_of_day = datetime.combine(today, time.min)
    end_of_day = datetime.combine(today + timedelta(days=1), time.min)
    records = db.list_events(
        area_id=area_id,
        date_from=start_of_day,
        date_to=end_of_day - timedelta(microseconds=1),
        limit=500,
    )

    if not records:
        st.info("No downtime records reported today.")
    else:
        st.caption(f"{len(records)} downtime record(s) reported today.")
        for ev in records:
            status = str(ev.get("stage") or "").replace("_", " ").title()
            with st.container(border=True):
                st.markdown(f"### {ev['machine_name']} · {ev['line_name']}")
                st.caption(
                    f"Reported: {ev['reported_at']:%Y-%m-%d %H:%M:%S} · "
                    f"Reported by: {ev['reported_by_name'] or '—'} · "
                    f"Status: {status}"
                )
                if ev.get("system_generated"):
                    st.caption("PIC: System Generated · Automatic setup-time overrun")
                    st.write(f"**Downtime details:** {ev.get('downtime_details') or '—'}")
                    st.write(f"**Action taken:** {ev.get('action_taken') or '—'}")
                    if ev.get("operator_remarks"):
                        st.write(f"**Operator remarks:** {ev['operator_remarks']}")
                    st.info("This Andon downtime was generated automatically from the First Board or Changeover time allowance. It is already closed and cannot be edited or deleted from the Technician page.")
                    continue
                if ev.get("technician_name"):
                    st.caption(f"Technician: {ev['technician_name']}")
                if ev.get("start_at") and ev.get("stop_at"):
                    repair_seconds = max(0, int((ev["stop_at"] - ev["start_at"]).total_seconds()))
                    st.caption(
                        f"Repair time: {repair_seconds // 3600:02d}:"
                        f"{(repair_seconds % 3600) // 60:02d}:{repair_seconds % 60:02d}"
                    )

                if ev.get("stage") == "approved" and ev.get("engineer_status") == "confirmed":
                    if ev.get("include_in_official"):
                        st.success("Engineer approved — this event is retained in Raw Andon Logs and linked to the Official Downtime Register. Technician editing and deletion are locked.")
                    else:
                        st.warning("This event was Engineer-approved, but an Admin later removed its Official Register entry. The Raw Andon audit record is retained and Technician editing/deletion remain locked.")
                else:
                    with st.form(f"edit_record_{ev['id']}"):
                        details = st.text_area(
                            "Downtime details",
                            value=ev.get("downtime_details") or "",
                            key=f"record_details_{ev['id']}",
                        )
                        action = st.text_area(
                            "Action taken",
                            value=ev.get("action_taken") or "",
                            key=f"record_action_{ev['id']}",
                        )
                        if st.form_submit_button("💾 Save correction", width='stretch'):
                            if db.update_downtime_record(ev["id"], details, action):
                                st.success("Downtime record corrected successfully.")
                            else:
                                st.warning("This record can no longer be edited because it has been approved or moved to another stage.")

                    st.divider()
                    if ev.get("stage") == "in_progress":
                        st.info("This record cannot be deleted while the troubleshooting timer is running. Stop the timer first.")
                    else:
                        with st.form(f"delete_record_{ev['id']}"):
                            confirm_delete = st.checkbox(
                                "I confirm this downtime record should be permanently deleted.",
                                key=f"confirm_delete_{ev['id']}",
                            )
                            if st.form_submit_button("🗑️ Delete downtime record", width='stretch'):
                                if not confirm_delete:
                                    st.warning("Please confirm the deletion first.")
                                elif db.delete_downtime_record(ev["id"]):
                                    st.success("Downtime record deleted.")
                                    st.rerun()
                                else:
                                    st.warning("This record could not be deleted. Approved records, linked Official Register events, and active troubleshooting events are protected.")
