from datetime import date, datetime

import streamlit as st
from streamlit_autorefresh import st_autorefresh

import auth
import branding
import db
import metrics
import sched

branding.apply()
auth.require_role("leader", "manager", "admin")
auth.sidebar_user_box()

st.title("📊 Main Dashboard")
st_autorefresh(interval=8000, key="main_dash_refresh")

locked_area_id = auth.scoped_area_id()
today = date.today()
if locked_area_id:
    active_lines = db.get_active_lines_today(locked_area_id, today)
else:
    active_lines = db.list_all_active_lines_today(today)

# The Admin availability switch controls whether a line may be activated as
# running today. Planning eligibility remains a separate setting below.
active_lines = [line for line in active_lines if bool(line.get("active", 1))]

if not active_lines:
    st.warning("No lines have been activated for today yet. Ask a Leader to activate today's lines on the Leader Setup page.")
    st.stop()

planning_lines = [line for line in active_lines if bool(line.get("planning_enabled", 1))]
snapshots = [metrics.line_today_snapshot(l) for l in planning_lines]

line_tab, machine_tab, oee_tab = st.tabs(["📋 Line Status", "🖥️ Machine Status", "📈 OEE"])


def safe_num(v):
    try:
        return float(v or 0)
    except Exception:
        return 0.0


def line_status_text(status, active_plan, open_co, next_plan, first_board=None):
    """Production-board status used consistently on both dashboard tabs."""
    if first_board:
        return "🧪 1ST BOARD / 1ST 5"
    if open_co:
        return "🔄 CHANGEOVER"
    if active_plan:
        if status in ("paused", "pause"):
            return "🟡 PAUSED"
        if status in ("stopped", "stop"):
            return "🔴 STOPPED"
        return "🟢 RUNNING"
    if next_plan:
        return "🔵 READY"
    return "⚪ WAITING"


def line_status_priority(status):
    return {
        "changeover": 60,
        "stopped": 50,
        "paused": 40,
        "running": 30,
        "ready": 20,
        "waiting": 10,
        "first_board": 55,
    }.get(status, 0)


def machine_driven_line_status(line, active_plan, open_co, next_plan, first_board=None):
    """Return the line-level status for the Machine Status tab.

    Any active machine downtime is promoted to the line so a single failed
    machine immediately makes the whole line easy to identify. Production
    states (changeover/paused/running/ready/waiting) are then used when there
    is no machine downtime event.
    """
    if first_board:
        return "first_board"
    if open_co:
        return "changeover"

    events = db.list_events(
        area_id=line["area_id"],
        line_id=line["id"],
        stage=["open", "in_progress", "stopped"],
        limit=100,
    )
    if events:
        return "stopped"

    raw = db.current_line_status(line["id"])
    if active_plan:
        if raw == "paused":
            return "paused"
        if raw == "stopped":
            return "stopped"
        return "running"
    if next_plan:
        return "ready"
    return "waiting"


def status_label(status):
    return {
        "running": "🟢 RUNNING",
        "paused": "🟡 PAUSED",
        "stopped": "🔴 STOPPED",
        "changeover": "🔄 CHANGEOVER",
        "ready": "🔵 READY",
        "waiting": "⚪ WAITING",
        "first_board": "🧪 1ST BOARD / 1ST 5",
    }.get(status, "⚪ WAITING")


with line_tab:
    st.subheader("Line performance")
    st.caption("Immediate live performance insights for each production line · refreshed every 8 seconds")

    if not planning_lines:
        st.info("No production-planning-enabled lines are active today. Downtime-only lines remain visible in the Machine Status tab.")

    # Deliberately no factory-wide KPI block here. Each line is evaluated on
    # its own current plan, current hour and actual production result.
    for s in snapshots:
        line = s["line"]
        active_plan = db.active_plan_for_shift(line["id"])
        next_plan = db.next_pending_plan_for_shift(line["id"])
        open_co = db.get_open_changeover(line["id"])
        first_board = db.get_open_first_board_5(line["id"])
        state = line_status_text(s["status"], active_plan, open_co, next_plan, first_board)
        cur = s.get("current") or {}

        hour_target = safe_num(cur.get("target"))
        hour_actual = safe_num(cur.get("actual"))
        hour_eff = cur.get("performance_efficiency", cur.get("efficiency", metrics.efficiency(hour_actual, hour_target)))

        plan_actual = None
        plan_eff = None
        plan_progress = None
        remaining = None
        if active_plan:
            plan_actual = metrics.plan_actual(line["id"], active_plan)
            plan_eff = metrics.plan_efficiency(line["id"], active_plan)
            planned_qty = safe_num(active_plan.get("planned_qty"))
            plan_progress = (plan_actual / planned_qty) if planned_qty else 0.0
            remaining = max(0, int(planned_qty - plan_actual))

        with st.container(border=True):
            top_left, top_right = st.columns([4, 1])
            with top_left:
                st.markdown(f"### 🏭 {line['area_name']} · {line['name']}")
                if active_plan:
                    st.caption(
                        f"Plan #{active_plan['seq']} · {active_plan['model_name']} · "
                        f"{int(plan_actual or 0):,} / {int(active_plan['planned_qty']):,} PCS"
                    )
                elif open_co:
                    st.caption(
                        f"Changeover · Next Plan #{open_co.get('to_seq') or '—'} · "
                        f"{open_co.get('to_model_name') or '—'}"
                    )
                elif next_plan:
                    st.caption(
                        f"Ready for Plan #{next_plan['seq']} · {next_plan['model_name']} · "
                        f"{next_plan['planned_qty']:,} PCS"
                    )
                else:
                    st.caption("No active or pending production plan")
            with top_right:
                st.markdown(f"## {state}")

            if active_plan:
                p1, p2, p3, p4, p5 = st.columns(5)
                p1.metric("This hour ideal target", f"{safe_num(cur.get('performance_target', hour_target)):.1f} PCS")
                p2.metric("This hour production output", f"{safe_num(cur.get('performance_actual', hour_actual)):.0f} PCS")
                p3.metric("This hour performance", f"{hour_eff:.0f}%" if hour_eff is not None else "—")
                p4.metric("Plan performance", f"{plan_eff:.0f}%" if plan_eff is not None else "—")
                p5.metric("Remaining", f"{remaining:,} PCS" if remaining is not None else "—")
                st.progress(min(1.0, max(0.0, plan_progress or 0.0)))
                st.caption("Performance = eligible actual PCS ÷ ideal output × 100. For a later model, expected production starts at Changeover Stop + changeover-matrix allowance + First Board allowance. The first Admin profile period is assigned to the fixed 2-hour bucket containing that expected start. Its Admin downtime is reduced by the model's standard-setup + First Board components, then prorated over the full period basis. Actual setup excess and other Andon downtime reduce eligible actual output, not the ideal target. For the first model's 07:00–09:00 period, standard setup + First Board are deducted from the Admin entry first; the remainder is prorated across the remaining 60-minute window, with thawing added when checked.")

                cycle = safe_num(active_plan.get("ideal_cycle_time_seconds"))
                ppc = int(active_plan.get("pieces_per_count") or 1)
                unit = active_plan.get("count_unit") or "piece"
                st.caption(
                    f"Model: {active_plan['model_name']} · Ideal cycle: {cycle:g} sec/{unit} · "
                    f"Count rule: 1 {unit} = {ppc:,} PCS"
                )
            else:
                p1, p2, p3 = st.columns(3)
                p1.metric("This hour ideal target", f"{safe_num(cur.get('performance_target', hour_target)):.1f} PCS")
                p2.metric("This hour production output", f"{safe_num(cur.get('performance_actual', hour_actual)):.0f} PCS")
                p3.metric("This hour performance", f"{hour_eff:.0f}%" if hour_eff is not None else "—")


with machine_tab:
    st.subheader("Line status")
    st.caption("One line status represents the condition of the whole line. Any active machine downtime is promoted to the line status.")

    # Line-level overview first, so downtime can be identified without opening
    # individual machine cards.
    overview_cols = st.columns(min(3, len(active_lines)))
    for i, line in enumerate(active_lines):
        active_plan = db.active_plan_for_shift(line["id"])
        next_plan = db.next_pending_plan_for_shift(line["id"])
        open_co = db.get_open_changeover(line["id"])
        line_state = machine_driven_line_status(line, active_plan, open_co, next_plan, db.get_open_first_board_5(line["id"]))
        with overview_cols[i % len(overview_cols)]:
            with st.container(border=True):
                st.markdown(f"### {line['area_name']} · {line['name']}")
                st.markdown(f"## {status_label(line_state)}")
                if active_plan:
                    st.caption(f"Plan #{active_plan['seq']} · {active_plan['model_name']}")
                elif next_plan:
                    st.caption(f"Ready for Plan #{next_plan['seq']} · {next_plan['model_name']}")
                else:
                    st.caption("No active/pending plan")

    st.divider()
    st.subheader("Machine status by line")
    st.caption("Select a production line to view every configured machine and its live Andon state.")

    line_options = [f"{l['area_name']} · {l['name']}" for l in active_lines]
    selected_idx = st.selectbox(
        "Production line",
        range(len(active_lines)),
        format_func=lambda i: line_options[i],
        key="machine_status_line",
    )
    line = active_lines[selected_idx]

    machines = db.list_machines(line_id=line["id"])
    events = db.list_events(
        area_id=line["area_id"],
        line_id=line["id"],
        stage=["open", "in_progress", "stopped"],
        limit=100,
    )
    by_machine = {e["machine_id"]: e for e in events}

    active_plan = db.active_plan_for_shift(line["id"])
    next_plan = db.next_pending_plan_for_shift(line["id"])
    open_co = db.get_open_changeover(line["id"])
    selected_line_state = machine_driven_line_status(line, active_plan, open_co, next_plan, db.get_open_first_board_5(line["id"]))

    st.markdown(f"### {line['area_name']} · {line['name']} — {status_label(selected_line_state)}")

    STAGE_LABEL = {
        "open": ("🔴 DOWN — waiting for technician", "error"),
        "in_progress": ("🟠 TROUBLESHOOTING", "warning"),
        "stopped": ("🟡 AWAITING SIGN-OFF", "warning"),
    }

    if not machines:
        st.info("No machines configured for this line.")
    else:
        cols = st.columns(min(4, len(machines)))
        for i, machine in enumerate(machines):
            ev = by_machine.get(machine["id"])
            with cols[i % len(cols)]:
                with st.container(border=True):
                    st.markdown(f"### {machine['name']}")
                    if ev:
                        label, kind = STAGE_LABEL.get(ev["stage"], (ev["stage"], "info"))
                        getattr(st, kind)(label)
                        if ev["stage"] == "in_progress" and ev["start_at"]:
                            elapsed = datetime.now() - ev["start_at"]
                            st.caption(
                                f"Timer: {int(elapsed.total_seconds() // 60):02d}:"
                                f"{int(elapsed.total_seconds() % 60):02d}"
                            )
                        else:
                            st.caption(f"Reported: {ev['reported_at']:%H:%M:%S}")
                    else:
                        st.success("🟢 RUNNING")
                        st.caption("No active Andon downtime")


with oee_tab:
    oee_lines = [l for l in planning_lines if bool(l.get("oee_enabled"))]
    st.subheader("Shift OEE by line")
    st.caption(
        "Shift-to-date OEE from 07:00 through the latest refresh. It combines all started model plans, "
        "weights Availability by ideal uptime, Performance by ideal target PCS, and Quality by actual PCS. "
        "The incomplete current period is prorated to now; future shift time is not forecast."
    )
    if not oee_lines:
        st.info("No active lines have OEE enabled. Enable OEE in Admin > Lines.")
    else:
        for line in oee_lines:
            ap = db.active_plan_for_shift(line["id"])
            shift_oee = metrics.shift_oee_for_line(line["id"])
            with st.container(border=True):
                st.markdown(f"### 🏭 {line['area_name']} · {line['name']}")
                if shift_oee:
                    st.caption(
                        f"Shift {shift_oee['shift_start']:%Y-%m-%d %H:%M}–{shift_oee['as_of']:%H:%M:%S} · "
                        f"{shift_oee['plan_count']} plan(s) · {shift_oee['model_count']} model(s)"
                    )
                    a,b,c,d=st.columns(4)
                    a.metric("Availability",f"{shift_oee['availability']:.1f}%" if shift_oee['availability'] is not None else "—")
                    b.metric("Performance",f"{shift_oee['performance']:.1f}%" if shift_oee['performance'] is not None else "—")
                    c.metric("Quality",f"{shift_oee['quality']:.1f}%" if shift_oee['quality'] is not None else "—")
                    d.metric("OEE",f"{shift_oee['oee']:.1f}%" if shift_oee['oee'] is not None else "—")
                    st.caption(
                        f"Shift-to-date · Actual {shift_oee['actual']:,} PCS · Performance output {shift_oee['performance_actual']:,} PCS · "
                        f"Ideal target {shift_oee['target']:.1f} PCS · Good {shift_oee['good']:,} · "
                        f"Defects {shift_oee['defects']:,} · Downtime {sched.fmt_hms(shift_oee['downtime_seconds'])}"
                    )
                else:
                    st.info("Shift OEE will appear after the first production plan starts.")
                if ap and ap.get("started_at"):
                    with st.expander("Current plan OEE — plan-to-date detail"):
                        plan_oee = metrics.plan_oee(line["id"], ap)
                        if plan_oee:
                            st.caption(f"Plan #{ap['seq']} · {ap['model_name']} · {int(ap.get('planned_qty') or 0):,} PCS")
                            p1,p2,p3,p4=st.columns(4)
                            p1.metric("Availability",f"{plan_oee['availability']:.1f}%" if plan_oee['availability'] is not None else "—")
                            p2.metric("Performance",f"{plan_oee['performance']:.1f}%" if plan_oee['performance'] is not None else "—")
                            p3.metric("Quality",f"{plan_oee['quality']:.1f}%" if plan_oee['quality'] is not None else "—")
                            p4.metric("OEE",f"{plan_oee['oee']:.1f}%" if plan_oee['oee'] is not None else "—")
                            st.caption(f"Plan-only · Good {plan_oee['good']:,} · Defects {plan_oee['defects']:,} · Downtime {sched.fmt_hms(plan_oee['downtime_seconds'])}")
