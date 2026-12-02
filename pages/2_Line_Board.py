from datetime import date, datetime
import pandas as pd
import streamlit as st
import auth, branding, db, metrics, capacity_graph, plc_service, sched

branding.apply(); auth.require_role("operator","leader","admin"); auth.sidebar_user_box()
user=auth.current_user()

locked=auth.scoped_area_id(); areas=db.list_areas()
if not areas: st.warning("No Areas set up yet."); st.stop()
area=db.get_area(locked) if locked else st.selectbox("Area",areas,format_func=lambda a:a["name"])
if not area: st.error("Area not found."); st.stop()
today=date.today(); active_lines=db.get_active_lines_today(area["id"],today)
active_lines = [
    line for line in active_lines
    if bool(line.get("active", 1)) and bool(line.get("planning_enabled", 1))
]
if not active_lines: st.warning("No production-planning-enabled lines have been activated for today. Downtime-only lines remain available on the Andon and Downtime Report pages."); st.stop()
params=st.query_params; qp=params.get("line_id")
idx=next((i for i,l in enumerate(active_lines) if str(l["id"])==str(qp)),0)
line=active_lines[0] if len(active_lines)==1 else st.selectbox("Line",active_lines,index=idx,format_func=lambda l:l["name"],key="line_board_select")
st.query_params["line_id"]=str(line["id"])
line_id=line["id"]
st.title(f"🖥️ {area['name']} — {line['name']}")


def _start():
    co=db.get_awaiting_start_changeover(line_id); plan=db.get_plan(co["to_plan_id"]) if co and hasattr(db,"get_plan") else None
    if co and plan is None: plan=db.next_pending_plan_for_shift(line_id)
    if plan is None: plan=db.next_pending_plan_for_shift(line_id)
    if not plan: st.session_state["_action_msg"]=(False,"No pending production plan. Ask the Leader to add one."); return
    if bool(line.get("first_board_5_required")):
        gate=db.first_board_5_for_plan(plan["id"])
        if not gate or (gate.get("first_board_5_result") or "pending").lower() != "ok":
            st.session_state["_action_msg"]=(False,"Production start is blocked until the 1st Board and 1st 5 result is confirmed OK."); return
    # When 1st Board / 1st 5 is required, the counter was deliberately
    # reset/re-baselined when the test started. Those test pieces are part of
    # the plan's final total quantity, so DO NOT reset the counter again here.
    # For lines without this gate, keep the legacy Start-production reset.
    preserve_first_board_count = bool(line.get("first_board_5_required")) and bool(
        gate and gate.get("first_board_5_started_at") and
        (gate.get("first_board_5_result") or "pending").lower() == "ok"
    ) if bool(line.get("first_board_5_required")) else False
    if not preserve_first_board_count:
        if line.get("counting_source") in ("plc","both"):
            ok,msg=plc_service.reset_plc_and_rebaseline(line_id,user["id"],note=f"Start Plan #{plan['seq']}")
            if not ok: st.session_state["_action_msg"]=(False,msg); return
        else:
            db.reset_count(line_id,user["id"],note=f"Start Plan #{plan['seq']}")
    try:
        db.start_plan(plan["id"],user["id"])
        db.set_line_status(line_id,"running",user["id"],note=f"Start Plan #{plan['seq']}")
        if co: db.mark_changeover_started(co["id"],user["id"])
        st.session_state["_action_msg"]=(True,f"Plan #{plan['seq']} started — {plan['model_name']} · {plan['planned_qty']:,} PCS.")
    except Exception as e:
        st.session_state["_action_msg"]=(False,f"Could not start plan: {e}")


def _pause():
    ap=db.active_plan_for_shift(line_id)
    if not ap: st.session_state["_action_msg"]=(False,"There is no active plan to pause."); return
    db.set_line_status(line_id,"paused",user["id"],note=f"Paused Plan #{ap['seq']}")
    st.session_state["_action_msg"]=(True,f"Plan #{ap['seq']} paused.")

def _resume():
    ap=db.active_plan_for_shift(line_id)
    if not ap: st.session_state["_action_msg"]=(False,"There is no active plan to resume."); return
    db.set_line_status(line_id,"running",user["id"],note=f"Resumed Plan #{ap['seq']}")
    st.session_state["_action_msg"]=(True,f"Plan #{ap['seq']} resumed.")

def _stop():
    ap=db.active_plan_for_shift(line_id)
    if not ap: st.session_state["_action_msg"]=(False,"There is no active plan to stop."); return
    now=datetime.now(); db.complete_plan(ap["id"],now)
    nxt=db.next_pending_plan_for_shift(line_id)
    # A changeover exists only when another plan is actually queued.  If this
    # was the final plan, stopping simply finishes production; no misleading
    # changeover timer is created.
    if nxt:
        db.create_changeover(line_id,from_plan_id=ap["id"],to_plan_id=nxt["id"],stopped_by=user["id"],stopped_at=now,note="Production stopped for next planned model")
        msg=f"Plan #{ap['seq']} stopped. Changeover timer started for Plan #{nxt['seq']}."
    else:
        msg=f"Plan #{ap['seq']} completed. No next plan is queued."
    db.set_line_status(line_id,"stopped",user["id"],note=f"Stopped Plan #{ap['seq']}")
    st.session_state["_action_msg"]=(True,msg)


def _request_stop():
    """Open a confirmation dialog instead of stopping immediately."""
    st.session_state["_show_stop_confirm"] = True


@st.dialog("Confirm stop production")
def _stop_confirmation_dialog():
    ap=db.active_plan_for_shift(line_id)
    if not ap:
        st.session_state["_show_stop_confirm"] = False
        st.info("There is no active production plan to stop.")
        if st.button("Close", width="stretch"):
            st.rerun()
        return

    actual=int(db.actual_qty_since(line_id, ap["started_at"]))
    planned=int(ap.get("planned_qty") or 0)
    st.warning(
        f"You are about to stop Plan #{ap['seq']} — {ap['model_name']}. "
        f"Current result: **{actual:,} / {planned:,} PCS**."
    )
    st.write("**Was the plan already achieved?**")
    achieved=st.radio(
        "Select confirmation",
        ["Yes — the plan was achieved", "No — the plan was not achieved"],
        key="stop_plan_achieved",
        label_visibility="collapsed",
    )
    if achieved.startswith("No"):
        st.caption("The plan will still be closed and, if another plan is queued, changeover will start.")

    c1,c2=st.columns(2)
    if c1.button("Cancel", key="cancel_stop_dialog", width="stretch"):
        st.session_state["_show_stop_confirm"] = False
        st.rerun()
    if c2.button("⏹️ Confirm stop", type="primary", key="confirm_stop_dialog", width="stretch"):
        _stop()
        st.session_state["_show_stop_confirm"] = False
        st.rerun()


def _changeover_done():
    co=db.get_open_changeover(line_id)
    if not co: st.session_state["_action_msg"]=(False,"No open changeover found."); return
    remarks = st.session_state.get(f"changeover_operator_remarks_{co['id']}", "")
    if db.mark_changeover_done(co["id"],user["id"],operator_remarks=remarks):
        if bool(line.get("first_board_5_required")):
            st.session_state["_action_msg"]=(True,"Changeover marked done. Complete the 1st Board and 1st 5 confirmation before production start.")
        else:
            st.session_state["_action_msg"]=(True,"Changeover marked done. Press Start production to begin the next plan.")
    else: st.session_state["_action_msg"]=(False,"Changeover could not be completed.")


def _begin_first_board(plan):
    try:
        if not db.begin_first_board_5(plan["id"], user["id"]):
            st.session_state["_action_msg"]=(False,"The selected plan is no longer available for 1st Board confirmation."); return
        if line.get("counting_source") in ("plc","both"):
            ok,msg=plc_service.reset_plc_and_rebaseline(line_id,user["id"],note=f"Start 1st Board / 1st 5 · Plan #{plan['seq']}")
        else:
            db.reset_count(line_id,user["id"],note=f"Start 1st Board / 1st 5 · Plan #{plan['seq']}")
            ok,msg=True,"Count reset."
        if not ok:
            st.session_state["_action_msg"]=(False,msg); return
        db.set_line_status(line_id,"stopped",user["id"],note=f"1st Board / 1st 5 in progress · Plan #{plan['seq']}")
        st.session_state["_action_msg"]=(True,f"1st Board / 1st 5 confirmation started for Plan #{plan['seq']} — production target is paused while the test is running.")
    except Exception as e:
        st.session_state["_action_msg"]=(False,f"Could not start 1st Board confirmation: {e}")


def _confirm_first_board(result, plan_id, board_checked, first_five_checked, remarks):
    try:
        ok=db.confirm_first_board_5(
            plan_id,user["id"],result,first_board_checked=board_checked,
            first_five_checked=first_five_checked,remarks=remarks,
        )
    except Exception as e:
        st.session_state["_action_msg"]=(False,f"Could not save 1st Board confirmation: {e}"); return
    if ok:
        if str(result).lower()=="ok":
            st.session_state["_action_msg"]=(True,"1st Board and 1st 5 result confirmed OK. Production start is now available.")
        else:
            st.session_state["_action_msg"]=(False,"1st Board / 1st 5 result recorded as NG. Correct the issue and confirm OK before production start.")
    else:
        st.session_state["_action_msg"]=(False,"The 1st Board confirmation is no longer available.")

@st.fragment(run_every="4s")
def live():
    if line.get("counting_source") in ("plc","both"):
        try: plc_service.poll_line_now(line_id)
        except Exception: pass
    snap=metrics.line_today_snapshot(line); ap=db.active_plan_for_shift(line_id); pending=db.next_pending_plan_for_shift(line_id); co=db.get_open_changeover(line_id); await_start=db.get_awaiting_start_changeover(line_id); first_board=db.get_open_first_board_5(line_id)
    status="running" if ap and db.current_line_status(line_id)=="running" else ("stopped" if co or await_start or pending or first_board else "stopped")
    # The active production plan is authoritative for the running model.
    # During 1st Board confirmation, the pending plan model is the authoritative
    # test model so the operator sees the correct count rule before production.
    model=ap if ap else (first_board if first_board else snap["model"]); current=snap["current"]; is_plc=line.get("counting_source") in ("plc","both"); has_tap=line.get("counting_source") in ("manual","both")

    if "_action_msg" in st.session_state:
        ok,msg=st.session_state.pop("_action_msg"); (st.success if ok else st.error)(msg)

    st.subheader("📋 Production plan")
    if ap:
        actual=db.actual_qty_since(line_id,metrics.plan_count_start_at(ap)); planned_qty=float(ap.get("planned_qty") or 0)
        raw_progress_ratio=(float(actual or 0)/planned_qty) if planned_qty>0 else 0.0
        progress_value=max(0.0,min(1.0,raw_progress_ratio))
        progress_label_pct=max(0.0,raw_progress_ratio)*100.0
        c1,c2,c3,c4=st.columns(4); c1.metric("Plan",f"#{ap['seq']} · {ap['model_name']}"); c2.metric("Planned",f"{ap['planned_qty']:,} PCS"); c3.metric("Actual",f"{actual:,} PCS"); c4.metric("Remaining",f"{max(0,ap['planned_qty']-actual):,} PCS")
        st.progress(progress_value,text=f"{progress_label_pct:.0f}% complete")
    elif co:
        elapsed=max(0,int((datetime.now()-co["stopped_at"]).total_seconds()))
        allowed_minutes = db.get_changeover_allowed_minutes(co["id"])
        excess_seconds = max(0, elapsed - allowed_minutes * 60)
        st.warning(f"🔄 **CHANGEOVER IN PROGRESS** — {sched.fmt_hms(elapsed)}")
        c1,c2,c3=st.columns(3); c1.metric("Stopped",co["stopped_at"].strftime("%H:%M:%S")); c2.metric("From",co.get("from_model_name") or "—"); c3.metric("Next",co.get("to_model_name") or "Waiting for plan")
        st.caption(f"Planned changeover downtime: {allowed_minutes} min · " + (f"Excess downtime: {sched.fmt_hms(excess_seconds)} — excess will be logged as system-generated downtime." if excess_seconds else "Within planned changeover downtime."))
        st.text_area("Changeover operator remarks", key=f"changeover_operator_remarks_{co['id']}", height=75, placeholder="Enter the reason or action taken during changeover...")
        st.button("✅ Changeover done",type="primary",key="co_done",on_click=_changeover_done,width="stretch")
    elif first_board:
        gate_result=(first_board.get("first_board_5_result") or "pending").lower()
        st.markdown("#### 🧪 1st Board and 1st 5 Confirmation")
        st.caption(f"Plan #{first_board['seq']} · {first_board['model_name']} · {first_board['planned_qty']:,} PCS")
        elapsed=max(0,int((datetime.now()-first_board['first_board_5_started_at']).total_seconds()))
        allowed_minutes = db.get_model_first_board_allowed_minutes(first_board["model_id"])
        excess_seconds = max(0, elapsed - allowed_minutes * 60)
        test_actual=int(db.actual_qty_since(line_id, first_board['first_board_5_started_at']))
        g1,g2,g3,g4=st.columns(4); g1.metric("1st Board duration",sched.fmt_hms(elapsed)); g2.metric("Planned downtime",f"{allowed_minutes} min"); g3.metric("Excess downtime",sched.fmt_hms(excess_seconds)); g4.metric("Test count",f"{test_actual:,} PCS")
        if excess_seconds:
            st.warning("Confirmation time is over the model allowance. The excess will be automatically recorded as system-generated Andon downtime when the final OK confirmation is saved.")
        st.info("Product counting is active for the 1st Board / 1st 5 test. Production target accumulation does not start until **Start production**.")
        g1,g2=st.columns(2)
        g1.checkbox("✅ 1st Board checked",value=bool(first_board.get("first_board_checked")),key=f"first_board_check_{first_board['id']}")
        g2.checkbox("✅ 1st 5 pieces checked",value=bool(first_board.get("first_five_checked")),key=f"first_five_check_{first_board['id']}")
        result=st.radio("Result OK?",["OK","NG"],index=0 if gate_result=="ok" else 1,horizontal=True,key=f"first_board_5_result_{first_board['id']}")
        remarks=st.text_area("Why did the 1st Board take longer? / Operator remarks",value=first_board.get("first_board_5_remarks") or "",key=f"first_board_5_remarks_{first_board['id']}",height=90)
        board_checked=st.session_state.get(f"first_board_check_{first_board['id']}",False)
        first_five_checked=st.session_state.get(f"first_five_check_{first_board['id']}",False)
        ready_for_ok=board_checked and first_five_checked and test_actual>=5
        if has_tap and model:
            unit=model.get("count_unit") or "piece"; pcs=int(model.get("pieces_per_count") or 1)
            if st.button("➕ +1 " + unit.upper() + (f" · {pcs:,} PCS" if pcs!=1 else " PIECE"),type="primary",key=f"first_board_tap_{first_board['id']}",width="stretch"):
                db.add_count(line_id,pcs,user["id"],source="tap",note=f"1st Board / 1st 5 · Plan #{first_board['seq']}")
                st.rerun()
        if is_plc:
            ps=db.get_line_plc_state(line_id); dm=line.get("plc_dm_count"); mr=line.get("plc_mr_reset")
            if ps and ps.get("last_ok"): st.caption(f"📡 PLC test counter: DM{dm} = {int(ps.get('last_raw_value') or 0):,} · last poll {ps['last_polled_at']:%H:%M:%S} · MR{mr}")
            elif ps: st.error(f"📡 PLC read issue: {ps.get('last_message') or 'unknown'}")
        b1,b2=st.columns(2)
        if b1.button("✅ Confirm result",type="primary",key=f"confirm_first_board_5_{first_board['id']}",disabled=not ready_for_ok,width="stretch"):
            _confirm_first_board(result.lower(),first_board['id'],board_checked,first_five_checked,remarks)
            st.rerun()
        if not ready_for_ok:
            missing=[]
            if not board_checked: missing.append("1st Board check")
            if not first_five_checked: missing.append("1st 5 check")
            if test_actual<5: missing.append("at least 5 PCS counted")
            st.caption("Before confirmation: " + ", ".join(missing) + ".")
        if gate_result=="ok":
            st.success("1st Board and 1st 5 result is confirmed OK. You may start production.")
            b2.button("▶️ Start production",type="primary",key="start_after_first_board",on_click=_start,width="stretch")
        else:
            b2.button("▶️ Start production",type="primary",key="start_after_first_board_blocked",on_click=_start,disabled=True,width="stretch")
    elif await_start:
        st.info(f"🟡 Changeover completed at {await_start['changeover_done_at']:%H:%M:%S}.")
        target_plan=db.get_plan(await_start["to_plan_id"]) if await_start.get("to_plan_id") and hasattr(db,"get_plan") else None
        if bool(line.get("first_board_5_required")):
            gate=first_board or (db.first_board_5_for_plan(target_plan["id"]) if target_plan else None)
            if gate and (gate.get("first_board_5_result") or "pending").lower()=="ok":
                st.success("1st Board and 1st 5 result is confirmed OK. You may start production.")
                if target_plan:
                    st.caption(f"Next plan: #{target_plan['seq']} · {target_plan['model_name']} · {target_plan['planned_qty']:,} PCS")
                st.button("▶️ Start production",type="primary",key="start_after_co_gate",on_click=_start,width="stretch")
            elif gate and gate.get("first_board_5_started_at"):
                # Defensive path: the gate should normally be picked up by the
                # first_board branch above, but keep the changeover view clear.
                st.info("1st Board / 1st 5 confirmation is already in progress.")
            else:
                st.warning("Changeover is done. Production cannot start until the 1st Board and 1st 5 process is completed.")
                st.button("▶️ Proceed to 1st Board & 1st 5",type="primary",key="proceed_first_board_after_co",on_click=_begin_first_board,args=(target_plan,),disabled=not bool(target_plan),width="stretch")
        else:
            st.info("The line is ready for the next plan.")
            st.button("▶️ Start production",type="primary",key="start_after_co",on_click=_start,width="stretch")
    elif pending:
        st.info(f"⏳ Ready to start Plan #{pending['seq']} — **{pending['model_name']}** · {pending['planned_qty']:,} PCS")
        if bool(line.get("first_board_5_required")):
            gate=db.first_board_5_for_plan(pending["id"])
            gate_result=(gate.get("first_board_5_result") or "pending").lower() if gate else "pending"
            if gate_result == "ok":
                st.success("1st Board and 1st 5 result is confirmed OK. Production start is now available.")
                st.button("▶️ Start production",type="primary",key="start_first_after_first_board",on_click=_start,width="stretch")
            elif gate and gate.get("first_board_5_started_at"):
                st.warning("1st Board / 1st 5 confirmation is in progress. The Line Board will show the confirmation form below after refresh.")
            else:
                st.warning("This line requires a 1st Board and 1st 5 confirmation before every production plan starts.")
                st.button("▶️ Proceed to 1st Board & 1st 5",type="primary",key="proceed_first_board_first_plan",on_click=_begin_first_board,args=(pending,),width="stretch")
        else:
            st.button("▶️ Start production",type="primary",key="start_first",on_click=_start,width="stretch")
    else:
        st.warning("No production plan is queued. Ask the Leader to add a plan.")

    if ap:
        current_status=db.current_line_status(line_id)
        b1,b2=st.columns(2)
        if current_status == "paused":
            b1.button("▶️ Resume production",type="primary",key="resume_production",on_click=_resume,width="stretch")
            b2.button("⏹️ Stop production",key="stop_production_paused",on_click=_request_stop,width="stretch")
        else:
            b1.button("⏸️ Pause production",key="pause_production",on_click=_pause,width="stretch")
            b2.button("⏹️ Stop production",key="stop_production",on_click=_request_stop,width="stretch")

    if st.session_state.get("_show_stop_confirm"):
        _stop_confirmation_dialog()

    st.divider()
    c1,c2,c3=st.columns(3); c1.metric("Current model",model["model_name"] if model else "—"); c2.metric("Count rule",f"1 {model.get('count_unit','piece')} = {int(model.get('pieces_per_count') or 1):,} PCS" if model else "—"); _status=db.current_line_status(line_id); c3.metric("Status", "🟢 RUNNING" if _status=="running" else ("🟡 PAUSED" if _status=="paused" else ("🧪 1ST BOARD" if first_board else "🔴 STOPPED")))

    if ap and current:
        remaining=(current["end"]-snap["now"]).total_seconds(); eff=current.get("performance_efficiency", current["efficiency"])
        performance_target=current.get("performance_target", current["target"])
        performance_actual=current.get("performance_actual", current["actual"])
        st.subheader(f"Current hour performance — prorated · {current['start']:%H:%M} – {current['end']:%H:%M}")
        m1,m2,m3,m4=st.columns(4); m1.metric("Ideal target so far",f"{performance_target:.1f}"); m2.metric("Production output",int(performance_actual)); m3.metric("Performance",f"{eff:.0f}%" if eff is not None else "—"); m4.metric("Time left",sched.fmt_hms(remaining))
        st.caption(f"Current-hour result only, prorated through {snap['now']:%H:%M:%S}. Shift-to-date OEE across all model plans is shown below.")
        st.caption("Performance = Actual eligible output ÷ Ideal output × 100. Ideal output = Planned operation time × 60 ÷ ideal cycle time × PCS per count. For a later model, expected production starts at Changeover Stop + changeover-matrix allowance + First Board allowance. The first Admin profile period is assigned to the fixed 2-hour bucket containing that expected start. Its Admin downtime setting is reduced by the model's standard-setup + First Board components, then prorated over the full 120/160-minute period basis. For example, 79.5 − 30 − 30 = 19.5 minutes; with 60 processing minutes left in the 120-minute bucket, accrued planned downtime is 9.75 minutes and planned operation time is 50.25 minutes. Actual setup excess and other Andon downtime reduce eligible actual output, not the ideal-output time. For the first model's 07:00–09:00 period, standard setup + First Board are deducted from the Admin entry first; the remainder is prorated across 08:00–09:00, with the existing 80-minute thawing addition when checked.")
        hourly_progress_ratio=(float(performance_actual or 0)/float(performance_target or 0)) if float(performance_target or 0)>0 else 0.0
        st.progress(max(0.0,min(1.0,hourly_progress_ratio)))
        if is_plc:
            ps=db.get_line_plc_state(line_id); dm=line.get("plc_dm_count"); mr=line.get("plc_mr_reset")
            if ps and ps.get("last_ok"): st.success(f"📡 DM{dm} = {int(ps.get('last_raw_value') or 0):,} · last poll {ps['last_polled_at']:%H:%M:%S} · MR{mr}")
            elif ps: st.error(f"📡 PLC read issue: {ps.get('last_message') or 'unknown'}")
        if has_tap and model:
            unit=model.get("count_unit") or "piece"; pcs=int(model.get("pieces_per_count") or 1)
            st.button("➕ +1 " + unit.upper() + (f" · {pcs:,} PCS" if pcs!=1 else " PIECE"),type="primary",disabled=not(ap and db.current_line_status(line_id)=="running"),key="tap",on_click=lambda: db.add_count(line_id,pcs,user["id"],source="tap",note=f"1 {unit} count"))


    # Shift OEE is aggregated across every started model plan from 07:00 to
    # the live refresh time. Each plan uses its own cycle/multiplier and
    # planned-downtime profile; the open period is prorated to now.
    if bool(line.get("oee_enabled")):
        st.divider(); st.subheader("📈 OEE — shift to date (07:00–now, prorated)")
        shift_oee = metrics.shift_oee_for_line(line_id, at_dt=snap["now"])
        if shift_oee:
            q1,q2,q3,q4=st.columns(4)
            q1.metric("Availability",f"{shift_oee['availability']:.1f}%" if shift_oee['availability'] is not None else "—")
            q2.metric("Performance",f"{shift_oee['performance']:.1f}%" if shift_oee['performance'] is not None else "—")
            q3.metric("Quality",f"{shift_oee['quality']:.1f}%" if shift_oee['quality'] is not None else "—")
            q4.metric("OEE",f"{shift_oee['oee']:.1f}%" if shift_oee['oee'] is not None else "—")
            st.caption(
                f"Shift: {shift_oee['shift_start']:%H:%M}–{shift_oee['as_of']:%H:%M:%S} · "
                f"{shift_oee['plan_count']} plan(s) · {shift_oee['model_count']} model(s) · "
                f"Actual {shift_oee['actual']:,} PCS · Performance output {shift_oee['performance_actual']:,} PCS · "
                f"Ideal target {shift_oee['target']:.1f} PCS · Good {shift_oee['good']:,} PCS · "
                f"Defects {shift_oee['defects']:,} PCS · Downtime {sched.fmt_hms(shift_oee['downtime_seconds'])}"
            )
            st.caption(
                "Shift-to-date weighted OEE: Availability = total actual length of run ÷ total ideal uptime; "
                "Performance = total eligible production ÷ total ideal target; Quality = total good PCS ÷ total actual PCS. "
                "The current incomplete period is prorated through the displayed time. In the first model's 07:00–09:00 period, subtract First Board + standard setup from the Admin entry first, then accrue the adjusted downtime only over the remaining 60-minute window (normally 08:00–09:00). The same adjusted amount is used for Actual Length of Run and Ideal Uptime. An early start such as 07:50 adds 10 minutes before 08:00 without planned-downtime accrual. "
                "This is actual shift-to-date, not a full-shift forecast."
            )
            if ap and ap.get("started_at"):
                with st.expander("Current plan OEE — plan-to-date detail"):
                    plan_oee = metrics.plan_oee(line_id, ap, at_dt=snap["now"])
                    if plan_oee:
                        p1,p2,p3,p4=st.columns(4)
                        p1.metric("Availability",f"{plan_oee['availability']:.1f}%" if plan_oee['availability'] is not None else "—")
                        p2.metric("Performance",f"{plan_oee['performance']:.1f}%" if plan_oee['performance'] is not None else "—")
                        p3.metric("Quality",f"{plan_oee['quality']:.1f}%" if plan_oee['quality'] is not None else "—")
                        p4.metric("OEE",f"{plan_oee['oee']:.1f}%" if plan_oee['oee'] is not None else "—")
                        st.caption(
                            f"Plan #{ap['seq']} · Actual {plan_oee['actual']:,} PCS · "
                            f"Performance output {plan_oee.get('performance_actual', plan_oee['actual']):,} PCS · "
                            f"Ideal target {plan_oee['target']:.1f} PCS · "
                            f"Planned operation time {sched.fmt_hms(plan_oee.get('performance_planned_operation_seconds', plan_oee.get('performance_operating_seconds', 0)))} · "
                            f"Downtime {sched.fmt_hms(plan_oee['downtime_seconds'])}"
                        )
                    st.caption("Quality defects are sourced from the model-specific 🔍 Defect Summary page.")
        else:
            st.info("Shift OEE will appear after the first production plan starts.")

    st.divider(); st.subheader("📊 Plan vs actual output — planned downtime and ideal cycle time")
    st.caption(
        "Period targets are calculated automatically from each model's ideal cycle time and the planned-downtime entries in Admin → Models. "
        "Target PCS = (period minutes − planned downtime) × 60 ÷ ideal cycle time × PCS per count. "
        "Periods 1–5 are 2 hours; Period 6 is 2 hours 40 minutes."
    )
    if first_board:
        st.info(
            "1st Board / 1st 5 is in progress. The production plan insight will update "
            "when Start Production is confirmed. Completed plans remain visible below."
        )

    graph_plans = db.list_plans_for_shift(line_id, include_cancelled=False)
    graph_plans = [
        plan_row for plan_row in graph_plans
        if plan_row.get("started_at") and plan_row.get("status") in ("active", "done")
    ]
    if graph_plans:
        # The first model that actually ran in this 07:00 production shift
        # always receives the fixed 07:00 graph anchor. Models after
        # changeover use their First Board / First 5 start to prorate the
        # remaining portion of the corresponding fixed shift slot.
        first_started_plan = min(
            graph_plans,
            key=lambda item: (item.get("started_at"), int(item.get("seq") or 0), int(item.get("id") or 0)),
        )
        first_plan_id = first_started_plan.get("id")
        shift_graph_start = db.production_shift_start(snap["now"])
        for graph_plan in graph_plans:
            graph_at = graph_plan.get("completed_at") or snap["now"]
            is_first_shift_model = graph_plan.get("id") == first_plan_id
            capacity_result = metrics.plan_capacity_rows(
                line_id, graph_plan, graph_at,
                graph_start_at=shift_graph_start if is_first_shift_model else None,
                shift_start_at=shift_graph_start,
            )
            capacity_rows = capacity_result.get("rows") or []
            if not capacity_rows:
                st.caption(
                    f"Plan #{graph_plan['seq']} · {graph_plan.get('model_name') or 'Model'}: "
                    "No period target can be calculated. Check that this model has a valid ideal cycle time."
                )
                continue

            status_label = "RUNNING" if graph_plan.get("status") == "active" else "COMPLETED"
            st.markdown(
                f"**Plan #{graph_plan['seq']} · {graph_plan.get('model_name') or 'Model'} · {status_label}**"
            )
            st.caption(
                f"Target basis: {capacity_result.get('capacity_source', 'ideal cycle time + planned downtime')} · "
                f"Plan total: {capacity_result.get('planned_qty', graph_plan.get('planned_qty', 0)):,} PCS · "
                f"Time-based target: {capacity_result.get('profile_total', 0):,} PCS · "
                f"Target allocated to plan: {capacity_result.get('allocated_qty', 0):,} PCS"
            )
            if capacity_result.get("first_period_adjustment_note"):
                st.info(capacity_result["first_period_adjustment_note"])
            display_rows = capacity_graph.build_display_rows(capacity_rows)
            graph_df = pd.DataFrame(display_rows)
            # The Line Board uses the canonical Plotly figure. The email keeps
            # its existing standard-library PNG renderer and consumes the same
            # capacity rows, including cumulative target/actual series.
            fig = capacity_graph.build_capacity_figure(
                display_rows, plan_total=capacity_result.get("planned_qty")
            )
            st.plotly_chart(fig, width="stretch", key=f"capacity_plan_graph_{graph_plan['id']}")
            plan_insight = metrics.plan_capacity_insight(
                graph_plan, capacity_result, at_dt=graph_at
            )
            if plan_insight:
                st.caption(plan_insight["message"])
            st.dataframe(graph_df, width="stretch", hide_index=True)
            if capacity_result.get("uncovered_qty", 0) > 0:
                st.warning(
                    f"The plan quantity is {capacity_result['uncovered_qty']:,} PCS higher than the "
                    "available-time target calculated from planned downtime and ideal cycle time. "
                    "No extra target has been forced into the final period."
                )
    else:
        st.caption("The plan/output graph will appear after a production plan is started.")

    st.divider(); st.subheader("🔄 Changeover timeline")
    cos=db.recent_changeovers(line_id,20)
    if cos:
        st.dataframe(pd.DataFrame([{"From":c.get("from_model_name") or "—","To":c.get("to_model_name") or "—","Stopped":c["stopped_at"],"Changeover done":c.get("changeover_done_at"),"Production started":c.get("production_started_at"),"Changeover duration":sched.fmt_hms(c["duration_seconds"] or 0)} for c in cos]),width="stretch",hide_index=True)
    else: st.caption("No changeovers recorded yet.")
    st.divider(); st.subheader("Recent counts")
    rec=db.recent_counts(line_id,10)
    if rec:
        st.dataframe(
            pd.DataFrame([
                {
                    "Time": r["counted_at"],
                    "Qty": r["qty"],
                    "Source": r["source"],
                    "By": r["counted_by_name"] or "—",
                    "Note": r["note"] or "",
                }
                for r in rec
            ]),
            width="stretch",
            hide_index=True,
        )
    else:
        st.caption("No counts recorded yet.")

live()
