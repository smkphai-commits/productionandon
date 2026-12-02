from datetime import datetime

import streamlit as st
from streamlit_autorefresh import st_autorefresh

import auth
import db

auth.require_role("leader", "admin")
auth.sidebar_user_box()
user = auth.current_user()

st.title("🚨 Line — Leader Station")

st_autorefresh(interval=5000, key="line_refresh")  # live view, refreshes every 5s

# --- Area selection -----------------------------------------------------
areas = db.list_areas()
if not areas:
    st.warning("No Areas set up yet. Ask an Admin to add Areas/Lines/Machines first.")
    st.stop()

if user["area_id"]:
    area = next((a for a in areas if a["id"] == user["area_id"]), None)
    if not area:
        st.error("Your account's Area no longer exists. Contact an Admin.")
        st.stop()
    st.subheader(f"Area: {area['name']}")
else:
    area = st.selectbox("Area", areas, format_func=lambda a: a["name"])

area_id = area["id"]

# --- Activate today's lines ---------------------------------------------
all_lines = db.list_lines(area_id, active_only=True)
if not all_lines:
    st.warning("No lines are available for Andon / downtime activation in this Area.")
    st.info(
        "Open Admin → Lines and enable 'Available for daily running-line activation (Andon / downtime)'. "
        "For downtime-only lines, Production Planning can stay OFF and OEE can stay No."
    )
    st.stop()

active_today = {l["id"] for l in db.get_active_lines(area_id)}

with st.expander("Activate today's running lines", expanded=len(active_today) == 0):
    with st.form("activate_lines"):
        selected = st.multiselect(
            "Lines running today",
            options=all_lines,
            default=[l for l in all_lines if l["id"] in active_today],
            format_func=lambda l: (
                f"{l['name']} — DOWNTIME ONLY (no plan/OEE)"
                if not bool(l.get("planning_enabled", 1)) else l["name"]
            ),
        )
        if st.form_submit_button("Save active lines"):
            db.set_active_lines(area_id, [l["id"] for l in selected], user["id"])
            st.success("Active lines updated.")
            st.rerun()

active_lines = [
    line for line in db.get_active_lines(area_id)
    if bool(line.get("active", 1))
]
if not active_lines:
    st.info("No lines activated yet today. Use the panel above to select today's running lines.")
    st.stop()

line = st.selectbox(
    "Line", active_lines,
    format_func=lambda l: (
        f"{l['name']} — DOWNTIME ONLY"
        if not bool(l.get("planning_enabled", 1)) else l["name"]
    ),
)
line_id = line["id"]

machines = db.list_machines(line_id)
if not machines:
    st.info("No machines set up on this line yet.")
    st.stop()

st.divider()
st.subheader(f"Machines on {line['name']}")

STAGE_LABEL = {
    "open": ("🔴 ALARM — waiting for technician", "error"),
    "in_progress": ("🟠 Technician troubleshooting", "warning"),
    "stopped": ("🟡 Report needed / awaiting your sign-off", "warning"),
}

# Once the Leader digitally signs the report, the machine counts as running
# again — it does NOT wait for Engineer approval, which is a record review
# after the fact, not a reason to keep the machine flagged as down. So only
# these three stages block the tile.
open_events = {e["machine_id"]: e for e in db.list_events(
    area_id=area_id, line_id=line_id,
    stage=["open", "in_progress", "stopped"],
)}

cols = st.columns(3)
for i, m in enumerate(machines):
    ev = open_events.get(m["id"])
    with cols[i % 3]:
        with st.container(border=True):
            st.markdown(f"### {m['name']}")
            if not ev:
                st.caption("🟢 Running normally")
                if st.button("🚨 ALARM", key=f"alarm_{m['id']}", type="primary",
                             width='stretch'):
                    db.raise_alarm(area_id, line_id, m["id"], user["id"])
                    st.rerun()
            else:
                label, kind = STAGE_LABEL.get(ev["stage"], (ev["stage"], "info"))
                getattr(st, kind)(label)
                st.caption(f"Reported: {ev['reported_at']:%Y-%m-%d %H:%M:%S}")
                if ev["stage"] == "open":
                    st.warning("Alarm is active — the technician buzzer is sounding.")
                    if st.button(
                        "❌ Cancel / Call Off Alarm",
                        key=f"calloff_{ev['id']}",
                        width="stretch",
                    ):
                        if db.cancel_alarm_calloff(ev["id"]):
                            st.success("Alarm called off. No downtime record was saved.")
                        else:
                            st.info("Alarm was already handled by the technician.")
                        st.rerun()

                if ev["stage"] == "in_progress" and ev["start_at"]:
                    elapsed = datetime.now() - ev["start_at"]
                    mins = int(elapsed.total_seconds() // 60)
                    secs = int(elapsed.total_seconds() % 60)
                    st.metric("Live timer", f"{mins:02d}:{secs:02d}")

                if ev["stage"] == "stopped":
                    st.write("**Technician's report:**")
                    st.write(f"Downtime details: {ev['downtime_details'] or '—'}")
                    st.write(f"Action taken: {ev['action_taken'] or '—'}")
                    if ev.get("system_generated"):
                        st.caption("PIC: System Generated · Automatic setup-time overrun")
                    with st.form(f"sign_{ev['id']}"):
                        st.caption("Digitally sign to confirm this report")
                        pwd = st.text_input("Re-enter your password to sign",
                                             type="password", key=f"pwd_{ev['id']}")
                        if st.form_submit_button("✍️ Sign & Confirm", width='stretch'):
                            me = db.get_user(user["id"])
                            if auth.verify_password(pwd, me["password_hash"]):
                                db.leader_sign(ev["id"], user["id"], user["full_name"])
                                st.success("Signed. Ready for Technician to send to Engineer.")
                                st.rerun()
                            else:
                                st.error("Incorrect password.")
