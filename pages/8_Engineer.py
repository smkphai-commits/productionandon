import streamlit as st
from streamlit_autorefresh import st_autorefresh

import auth
import db

auth.require_role("engineer", "admin")
auth.sidebar_user_box()
user = auth.current_user()

st.title("✅ Engineer Review")

st_autorefresh(interval=6000, key="eng_refresh")

areas = db.list_areas()
if user["area_id"]:
    area = next((a for a in areas if a["id"] == user["area_id"]), None)
    if not area:
        st.error("Your account's Area no longer exists. Contact an Admin.")
        st.stop()
    area_id = area["id"]
    st.subheader(f"Area: {area['name']}")
else:
    area = st.selectbox("Area", areas, format_func=lambda a: a["name"])
    area_id = area["id"] if area else None

if not area_id:
    st.stop()

pending = [e for e in db.list_events(area_id=area_id, stage="engineer_review")
           if e["engineer_status"] == "pending" and bool(e.get("include_in_official"))]

if not pending:
    st.info("No Andon downtime records are waiting for Engineer review.")

for ev in pending:
    with st.container(border=True):
        st.markdown(f"### {ev['machine_name']}  ·  {ev['line_name']}")
        st.caption(f"Reported {ev['reported_at']:%Y-%m-%d %H:%M:%S} by {ev['reported_by_name']}  "
                   f"·  Technician: {ev['technician_name']}  "
                   f"·  Signed by {ev['leader_signed_name']} at {ev['leader_signed_at']:%H:%M:%S}")
        duration = (ev["stop_at"] - ev["start_at"]).total_seconds() if ev["start_at"] else 0
        total_down = (ev["stop_at"] - ev["reported_at"]).total_seconds() if ev["stop_at"] else 0
        c1, c2 = st.columns(2)
        c1.metric("Repair time", f"{int(duration // 60)} min")
        c2.metric("Total downtime", f"{int(total_down // 60)} min")
        st.write(f"**Downtime details:** {ev['downtime_details']}")
        st.write(f"**Action taken:** {ev['action_taken']}")
        if ev.get("include_in_official"):
            st.info("The Technician requested official inclusion. Approving this report will create a linked Official Downtime Register entry while retaining the original event in Raw Andon Logs.")
        else:
            st.info("Raw Andon only. This event was not selected for official review.")

        with st.form(f"eng_{ev['id']}"):
            comment = st.text_area("Comment (required if rejecting)")
            c1, c2 = st.columns(2)
            confirm = c1.form_submit_button("✅ Approve & Add to Official", width='stretch', type="primary")
            reject = c2.form_submit_button("❌ Reject", width='stretch')
            if confirm:
                if db.engineer_decide(ev["id"], user["id"], True, comment or None):
                    st.success(
                        "Approved. A linked record was added to the Official Downtime Register, and the original "
                        "event remains available in Raw Andon Logs."
                    )
                    st.rerun()
                else:
                    st.error(
                        "Approval was not completed. Confirm that the technician record has a start time, "
                        "stop time, and downtime details, then ask the Technician to correct and resend it."
                    )
            if reject:
                if not comment:
                    st.error("Please add a comment explaining the rejection.")
                else:
                    if db.engineer_decide(ev["id"], user["id"], False, comment):
                        st.warning("Rejected — retained in Raw Andon Logs and sent back to Technician for correction. No Official Register entry was created.")
                        st.rerun()
                    else:
                        st.error("This event could not be rejected because it is no longer awaiting Engineer review.")


# ---------------------------------------------------------------------------
# Manual downtime report submissions — official records are only published
# after Engineer confirmation.
# ---------------------------------------------------------------------------
st.divider()
st.subheader("📝 Manual Downtime Reports — Official Register Review")
manual_pending = db.list_official_downtime_records(
    area_id=area_id, approval_status="pending", source_type="manual", limit=1000
)
if not manual_pending:
    st.info("No manual downtime reports are waiting for Engineer approval.")
for rec in manual_pending:
    with st.container(border=True):
        st.markdown(f"### {rec['machine_name']} · {rec['line_name']} · {rec['area_name']}")
        st.caption(
            f"Manual report #{rec['id']} · Reported {rec['reported_at']:%Y-%m-%d %H:%M} · "
            f"Entered by {rec.get('created_by_full_name') or rec.get('reported_by_name') or '—'}"
        )
        repair_seconds = max(0, int((rec['repair_end_at'] - rec['repair_start_at']).total_seconds())) if rec.get('repair_start_at') else 0
        downtime_seconds = max(0, int((rec['repair_end_at'] - rec['reported_at']).total_seconds()))
        c1, c2 = st.columns(2)
        c1.metric("Repair time", f"{repair_seconds // 60} min")
        c2.metric("Total downtime", f"{downtime_seconds // 60} min")
        st.write(f"**Downtime details:** {rec.get('downtime_details') or '—'}")
        st.write(f"**Action taken:** {rec.get('action_taken') or '—'}")
        st.caption(f"Technician: {rec.get('technician_name') or '—'} · Time responded: {rec.get('time_responded') or '—'}")
        with st.form(f"approve_manual_official_{rec['id']}"):
            comment = st.text_area("Engineer comment (required if rejecting)", key=f"manual_eng_comment_{rec['id']}")
            ac1, ac2 = st.columns(2)
            approve = ac1.form_submit_button("✅ Approve as Official", type="primary", width="stretch")
            reject = ac2.form_submit_button("↩️ Reject for correction", width="stretch")
            if approve:
                if db.decide_manual_downtime_report(rec['id'], user['id'], True, comment or None):
                    st.success("Approved. This report is now official downtime data.")
                else:
                    st.warning("This report is no longer pending.")
                st.rerun()
            if reject:
                if not comment.strip():
                    st.error("Please provide a reason for rejection.")
                else:
                    db.decide_manual_downtime_report(rec['id'], user['id'], False, comment.strip())
                    st.warning("Returned to the Downtime Report page for correction.")
                    st.rerun()
